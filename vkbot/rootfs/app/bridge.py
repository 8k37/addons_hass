"""Private VK permission bridge. Never uses the public queue or HA events.

One process owns this database. The lock serializes cancellation, callbacks and
send claims; network delivery is deliberately serialized with invalidation.
Only generic, fixed diagnostics may leave this module.
"""
from functools import partial
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse

import requests

TTL = 3600
RETENTION = 7 * 86400
MAX_ROWS = 10000
MAX_CLIENTS = 1000
MAX_BODY = 32768
MAX_ATTEMPTS = 5
_ID = re.compile(r"^[\x21-\x7e]{1,200}$")
_BINDING = re.compile(r"^[0-9a-f]{32}$")


class BridgeError(Exception):
    def __init__(self, status, message="invalid request"):
        super().__init__(message)
        self.status = status
        self.message = message


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise BridgeError(400)
    return value


def _schema(data, fields):
    if not isinstance(data, dict) or set(data) != set(fields):
        raise BridgeError(400)
    for field in fields:
        if field != "text":
            _identifier(data[field])
    return data


def _text(value, limit):
    if not isinstance(value, str) or not value.strip():
        raise BridgeError(400)
    if len(value) > limit:
        raise BridgeError(413, "request too large")
    # Reject lone surrogates before SQLite/JSON encoding.
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise BridgeError(400) from None
    return value


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class BridgeStore:
    """Private durable bindings and outbox, with bounded deduplication retention."""

    def __init__(self, path, clock=time.time):
        self.clock = clock
        self.lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        try:
            self._initialize(path)
        except Exception:
            # Failed startup must release the file, never delete or recreate it.
            self._conn.close()
            raise

    def _initialize(self, path):
        os.chmod(path, 0o600)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA secure_delete=ON")
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS clients (
                client TEXT PRIMARY KEY, instance TEXT NOT NULL, touched REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, client TEXT NOT NULL, instance TEXT NOT NULL,
                request_id TEXT NOT NULL, digest TEXT NOT NULL,
                status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
                UNIQUE(client, instance, request_id)
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY, client TEXT NOT NULL, instance TEXT NOT NULL,
                request_key TEXT, report_id TEXT, digest TEXT NOT NULL,
                text TEXT NOT NULL, random_id INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued', created REAL NOT NULL, expires REAL NOT NULL,
                UNIQUE(client, report_id)
            );
            CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, next_attempt);
            CREATE INDEX IF NOT EXISTS requests_client ON requests(client, instance);
        """)
        # Additive upgrade from the permission/report-only database.
        with self._conn:
            self._conn.execute("""CREATE TABLE IF NOT EXISTS stalls (
                id TEXT PRIMARY KEY, client TEXT NOT NULL, instance TEXT NOT NULL,
                request_id TEXT NOT NULL, digest TEXT NOT NULL,
                status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
                UNIQUE(client, instance, request_id))""")
            self._conn.execute("CREATE INDEX IF NOT EXISTS stalls_client ON stalls(client, instance)")
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(outbox)")}
            if "stall_key" not in columns:
                self._conn.execute("ALTER TABLE outbox ADD COLUMN stall_key TEXT")
        self.cleanup()

    def close(self):
        with self.lock:
            self._conn.close()

    def _cleanup(self):
        now = self.clock()
        self._conn.execute(
            "UPDATE requests SET status='expired' WHERE expires<=? "
            "AND status IN ('pending','allowed','denied')", (now,))
        self._conn.execute(
            "UPDATE outbox SET status='cancelled', text='' WHERE status='queued' AND "
            "(expires<=? OR (request_key IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM requests r WHERE r.id=outbox.request_key AND r.status='pending')))", (now,))
        self._conn.execute(
            "UPDATE stalls SET status='expired' WHERE expires<=? "
            "AND status IN ('pending','wait','stop')", (now,))
        self._conn.execute(
            "UPDATE outbox SET status='cancelled',text='' WHERE status='queued' AND stall_key IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM stalls s WHERE s.id=outbox.stall_key AND s.status='pending')")
        for table in ("requests", "stalls", "outbox"):
            self._conn.execute("DELETE FROM " + table + " WHERE created<?", (now - RETENTION,))
        self._conn.execute(
            "DELETE FROM clients WHERE touched<? AND NOT EXISTS "
            "(SELECT 1 FROM requests WHERE client=clients.client) AND NOT EXISTS "
            "(SELECT 1 FROM outbox WHERE client=clients.client) AND NOT EXISTS "
            "(SELECT 1 FROM stalls WHERE client=clients.client)", (now - RETENTION,))

    def cleanup(self):
        with self.lock, self._conn:
            self._cleanup()

    def _capacity(self, table, maximum=None):
        maximum = MAX_ROWS if maximum is None else maximum
        if self._conn.execute("SELECT count(*) FROM " + table).fetchone()[0] >= maximum:
            raise BridgeError(503, "unavailable")

    def _epoch(self, client, instance):
        row = self._conn.execute("SELECT instance FROM clients WHERE client=?", (client,)).fetchone()
        if row is None or row[0] != instance:
            raise BridgeError(409, "stale instance")
        self._conn.execute("UPDATE clients SET touched=? WHERE client=?", (self.clock(), client))

    def register(self, client, instance):
        with self.lock, self._conn:
            self._cleanup()
            row = self._conn.execute("SELECT instance FROM clients WHERE client=?", (client,)).fetchone()
            if row is None:
                self._capacity("clients", MAX_CLIENTS)
            elif row[0] != instance:
                # Also invalidate recorded but not yet consumed allowed/denied decisions.
                self._conn.execute(
                    "UPDATE requests SET status='cancelled' WHERE client=? AND "
                    "status IN ('pending','allowed','denied')", (client,))
                self._conn.execute(
                    "UPDATE stalls SET status='cancelled' WHERE client=? AND "
                    "status IN ('pending','wait','stop')", (client,))
                self._conn.execute(
                    "UPDATE outbox SET status='cancelled', text='' WHERE client=? AND status='queued'", (client,))
            self._conn.execute(
                "INSERT INTO clients VALUES (?,?,?) ON CONFLICT(client) DO UPDATE SET "
                "instance=excluded.instance, touched=excluded.touched", (client, instance, self.clock()))
        return {"ok": True}

    @staticmethod
    def _binding(row):
        return {"id": row["id"], "request_id": row["request_id"],
                "status": row["status"], "expires_at": row["expires"]}

    def create_request(self, client, instance, request_id, text, *, stall=False):
        table = "stalls" if stall else "requests"
        with self.lock, self._conn:
            self._cleanup()
            self._epoch(client, instance)
            row = self._conn.execute(
                f"SELECT * FROM {table} WHERE client=? AND instance=? AND request_id=?",
                (client, instance, request_id)).fetchone()
            if row:
                if row["digest"] != _digest(text):
                    raise BridgeError(409, "conflict")
            else:
                self._capacity(table)
                self._capacity("outbox")
                key, now = secrets.token_hex(16), self.clock()
                self._conn.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,'pending',?,?)",
                                   (key, client, instance, request_id, _digest(text), now, now + TTL))
                self._enqueue(key, client, instance, None if stall else key, None, text, now)
                if stall:
                    self._conn.execute("UPDATE outbox SET stall_key=? WHERE id=?", (key, key))
                row = self._conn.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
            result = self._binding(row)
            result.pop("request_id")
            return {"ok": True, **result}

    def _enqueue(self, key, client, instance, request_key, report_id, text, now):
        self._conn.execute(
            "INSERT INTO outbox (id,client,instance,request_key,report_id,digest,text,random_id,created,expires) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", (key, client, instance, request_key, report_id,
                                           _digest(text), text, secrets.randbelow(2147483646) + 1, now, now + TTL))

    def report(self, client, instance, report_id, text):
        with self.lock, self._conn:
            self._cleanup()
            self._epoch(client, instance)
            row = self._conn.execute("SELECT digest FROM outbox WHERE client=? AND report_id=?",
                                     (client, report_id)).fetchone()
            if row:
                if row[0] != _digest(text):
                    raise BridgeError(409, "conflict")
            else:
                self._capacity("outbox")
                self._enqueue(secrets.token_hex(16), client, instance, None, report_id, text, self.clock())
        return {"ok": True}

    def decisions(self, client, instance, *, stall=False, ids=None):
        table = "stalls" if stall else "requests"
        with self.lock, self._conn:
            self._cleanup()
            self._epoch(client, instance)
            # Empty selection is not a request for the retained history. Check the
            # epoch first even when no IDs are selected.
            if ids is not None and not ids:
                return {"ok": True, "decisions": []}
            where, params = "client=? AND instance=?", [client, instance]
            if ids is not None:
                where += " AND id IN (" + ",".join("?" for _ in ids) + ")"
                params.extend(ids)
            rows = self._conn.execute(
                f"SELECT * FROM {table} WHERE {where} ORDER BY created,id", params).fetchall()
            return {"ok": True, "decisions": [self._binding(row) for row in rows]}

    def cancel(self, client, instance, key, *, stall=False):
        table, column = ("stalls", "stall_key") if stall else ("requests", "request_key")
        statuses = "'pending','wait','stop'" if stall else "'pending','allowed','denied'"
        with self.lock, self._conn:
            self._cleanup()
            self._epoch(client, instance)
            row = self._conn.execute(
                f"SELECT id FROM {table} WHERE id=? AND client=? AND instance=?", (key, client, instance)).fetchone()
            if not row:
                raise BridgeError(400)
            self._conn.execute(
                f"UPDATE {table} SET status='cancelled' WHERE id=? AND status IN ({statuses})", (key,))
            self._conn.execute(f"UPDATE outbox SET status='cancelled',text='' WHERE {column}=? AND status='queued'", (key,))
        return {"ok": True}

    def decide(self, key, decision, *, stall=False):
        table, column = ("stalls", "stall_key") if stall else ("requests", "request_key")
        if decision not in (("wait", "stop") if stall else ("allowed", "denied")):
            return False
        with self.lock, self._conn:
            self._cleanup()
            cur = self._conn.execute(
                f"UPDATE {table} SET status=? WHERE id=? AND status='pending' AND expires>? "
                f"AND EXISTS (SELECT 1 FROM clients c WHERE c.client={table}.client AND c.instance={table}.instance)",
                (decision, key, self.clock()))
            self._conn.execute(
                f"UPDATE outbox SET status='cancelled',text='' WHERE {column}=? AND status='queued' "
                f"AND EXISTS (SELECT 1 FROM {table} WHERE id=? AND status!='pending')", (key, key))
            return cur.rowcount == 1

    def deliver_once(self, api, user_id, stop):
        # Serialize actual dispatch with register/cancel/decide. Cancellation wins
        # before dispatch or waits for the already in-flight HTTP request to finish.
        with self.lock, self._conn:
            self._cleanup()
            if stop.is_set():
                return False
            row = self._conn.execute(
                "SELECT o.* FROM outbox o JOIN clients c ON c.client=o.client AND c.instance=o.instance "
                "WHERE o.status='queued' AND o.next_attempt<=? ORDER BY o.created,o.id LIMIT 1", (self.clock(),)).fetchone()
            if not row:
                return False
            params = {"peer_id": user_id, "random_id": row["random_id"], "message": row["text"]}
            if row["request_key"] or row["stall_key"]:
                buttons = []
                if row["stall_key"]:
                    payload_key, binding = "stall", row["stall_key"]
                    choices = (("Продолжить ждать", "wait", "positive"), ("Остановить задачу", "stop", "negative"))
                else:
                    payload_key, binding = "bridge", row["request_key"]
                    choices = (("Разрешить один раз", "once", "positive"), ("Отклонить", "reject", "negative"))
                for label, decision, color in choices:
                    buttons.append({"action": {"type": "callback", "label": label,
                                               "payload": json.dumps({payload_key: binding, "decision": decision})},
                                    "color": color})
                params["keyboard"] = json.dumps({"inline": True, "buttons": [buttons]}, ensure_ascii=False)
            # Recheck after claim/keyboard construction; queue time never extends TTL.
            if stop.is_set() or row["expires"] <= self.clock():
                self._cleanup()
                return False
            try:
                api.call("messages.send", _guard=lambda: not stop.is_set() and row["expires"] > self.clock(), **params)
            except Exception:
                attempts = row["attempts"] + 1
                status = "failed" if attempts >= MAX_ATTEMPTS else "queued"
                self._conn.execute(
                    "UPDATE outbox SET status=?,attempts=?,next_attempt=?,text=CASE WHEN ?='failed' THEN '' ELSE text END WHERE id=?",
                    (status, attempts, self.clock() + min(300, 5 * 2 ** attempts), status, row["id"]))
            else:
                self._conn.execute("UPDATE outbox SET status='sent',text='' WHERE id=?", (row["id"],))
            return True


class Bridge:
    def __init__(self, store, api, *, user_id, group_id, stop, logger=None):
        if any(type(value) is not int or value <= 0 for value in (user_id, group_id)):
            raise ValueError("bridge requires positive numeric VK identities")
        self.store, self.api = store, api
        self.user_id, self.group_id, self.stop = user_id, group_id, stop
        self.logger = logger or (lambda level, message: None)

    def route(self, method, path, query, data):
        if method == "GET" and path in ("/bridge/decisions", "/bridge/stall-decisions"):
            if (set(query) not in ({"client_id", "instance_id"}, {"client_id", "instance_id", "ids"})
                    or any(len(v) != 1 for v in query.values())):
                raise BridgeError(400)
            ids = None
            if "ids" in query:
                value = query["ids"][0]
                if not isinstance(value, str):
                    raise BridgeError(400)
                ids = value.split(",") if value else []
                if len(ids) > 50 or any(not _BINDING.fullmatch(key) for key in ids):
                    raise BridgeError(400)
            return self.store.decisions(_identifier(query["client_id"][0]), _identifier(query["instance_id"][0]),
                                        stall=path == "/bridge/stall-decisions", ids=ids)
        actions = {
            "/bridge/register": ("client_id instance_id", self.store.register),
            "/bridge/requests": ("client_id instance_id request_id text", self.store.create_request),
            "/bridge/cancel": ("client_id instance_id id", self.store.cancel),
            "/bridge/report": ("client_id instance_id report_id text", self.store.report),
            "/bridge/stalls": ("client_id instance_id request_id text", partial(self.store.create_request, stall=True)),
            "/bridge/stall-cancel": ("client_id instance_id id", partial(self.store.cancel, stall=True)),
        }
        if method != "POST" or path not in actions:
            raise BridgeError(400)
        fields, fn = actions[path]
        fields = fields.split()
        _schema(data, fields)
        if "text" in data:
            _text(data["text"], 3500 if path == "/bridge/report" else 3000)
        return fn(*(data[field] for field in fields))

    def handle_event(self, event):
        if not isinstance(event, dict) or event.get("type") != "message_event":
            return False
        if type(event.get("group_id")) is not int or event["group_id"] != self.group_id:
            return False
        obj = event.get("object")
        if not isinstance(obj, dict):
            return False
        for field in ("user_id", "peer_id"):
            if type(obj.get(field)) is not int or obj[field] != self.user_id:
                return False
        if not isinstance(obj.get("event_id"), str) or not 0 < len(obj["event_id"]) <= 200:
            return False
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            return False
        if set(payload) == {"stall", "decision"}:
            key, decision, stall = payload["stall"], payload["decision"], True
            choices = {"wait": "wait", "stop": "stop"}
        elif set(payload) == {"bridge", "decision"}:
            key, decision, stall = payload["bridge"], payload["decision"], False
            choices = {"once": "allowed", "reject": "denied"}
        else:
            return False
        if not isinstance(key, str) or not _BINDING.fullmatch(key):
            return False
        if not isinstance(decision, str) or decision not in choices:
            return False
        return self.store.decide(key, choices[decision], stall=stall)

    def deliver_once(self):
        return self.store.deliver_once(self.api, self.user_id, self.stop)

    def worker(self):
        while not self.stop.is_set():
            try:
                worked = self.deliver_once()
            except Exception:
                self.logger("warning", "Private bridge delivery temporarily unavailable")
                worked = False
            self.stop.wait(0.1 if worked else 1)

    @staticmethod
    def _server(server):
        if not isinstance(server, str):
            raise ValueError("invalid long poll server")
        url = urllib.parse.urlsplit(server)
        host = url.hostname or ""
        if (url.scheme != "https" or url.username or url.password or url.port not in (None, 443)
                or not (host.endswith(".vk.com") or host.endswith(".vk.ru"))):
            raise ValueError("invalid long poll server")
        return server

    def long_poll(self):
        state = None
        while not self.stop.is_set():
            try:
                if state is None:
                    state = self.api.call("groups.getLongPollServer", group_id=self.group_id)
                    if not isinstance(state, dict) or not isinstance(state.get("key"), str) or not state["key"]:
                        raise ValueError("invalid long poll state")
                    self._server(state["server"])
                    state = dict(state)
                if self.stop.is_set():
                    return
                # No redirects: do not disclose Long Poll keys to another host.
                deadline = time.monotonic() + 35
                with requests.get(state["server"], params={"act": "a_check", "key": state["key"],
                                  "ts": state["ts"], "wait": 25}, timeout=(5, 30),
                                  allow_redirects=False, stream=True) as response:
                    if response.status_code != 200:
                        raise ValueError("long poll unavailable")
                    body = bytearray()
                    # One-byte reads prevent a trickling peer from hiding STOP or
                    # the overall deadline inside a large buffered chunk. A quiet
                    # socket is bounded by the 30s inactivity timeout above.
                    for chunk in response.iter_content(1):
                        body.extend(chunk)
                        if (len(body) > 1024 * 1024 or self.stop.is_set()
                                or time.monotonic() >= deadline):
                            raise ValueError("invalid long poll response")
                    result = json.loads(body)
                if not isinstance(result, dict):
                    raise ValueError("invalid long poll response")
                failed = result.get("failed")
                if failed in (2, 3):
                    state = None
                    continue
                if failed is not None and failed != 1:
                    raise ValueError("invalid long poll response")
                ts = result.get("ts")
                if type(ts) not in (str, int) or not str(ts).isdigit() or len(str(ts)) > 100:
                    raise ValueError("invalid long poll timestamp")
                state["ts"] = ts
                if failed == 1:
                    continue
                updates = result.get("updates")
                if not isinstance(updates, list) or len(updates) > 10000:
                    raise ValueError("invalid long poll events")
                for event in updates:
                    if self.stop.is_set():
                        return
                    self.handle_event(event)
            except Exception:
                # Exceptions can contain VK keys, access tokens and private payloads.
                self.logger("warning", "Private bridge Long Poll temporarily unavailable")
                state = None
                self.stop.wait(5)


def _json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key")
        obj[key] = value
    return obj


def handle_http(handler, bridge, token):
    """Serve /bridge before the legacy API parses bodies or query-token auth."""
    try:
        given = handler.headers.get_all("X-Api-Token", [])
        if not token or len(given) != 1 or not hmac.compare_digest(given[0].encode(), token.encode()):
            raise BridgeError(401, "unauthorized")
        if bridge is None:
            raise BridgeError(503, "unavailable")
        url = urllib.parse.urlsplit(handler.path)
        query = urllib.parse.parse_qs(url.query, keep_blank_values=True, max_num_fields=10)
        data = None
        if handler.command == "POST":
            lengths = handler.headers.get_all("Content-Length", [])
            if handler.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
                raise BridgeError(400)
            if not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
                raise BridgeError(400)
            length = int(lengths[0])
            if length > MAX_BODY:
                raise BridgeError(413, "request too large")
            handler.connection.settimeout(5)
            raw = handler.rfile.read(length)
            if len(raw) != length:
                raise BridgeError(400)
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
        result = bridge.route(handler.command, url.path, query, data)
    except BridgeError as error:
        handler.close_connection = True
        handler._json(error.status, {"ok": False, "error": error.message})
    except (ValueError, UnicodeError, RecursionError, OSError):
        handler.close_connection = True
        handler._json(400, {"ok": False, "error": "invalid request"})
    except Exception:
        handler.close_connection = True
        handler._json(503, {"ok": False, "error": "unavailable"})
    else:
        handler._json(200, result)
