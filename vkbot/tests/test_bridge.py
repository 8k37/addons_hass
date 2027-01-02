"""Private bridge tests: no real VK calls, credentials, or production database."""
import concurrent.futures
import http.client
import importlib
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "rootfs/app"))
from bridge import Bridge, BridgeError, BridgeStore, MAX_ROWS, RETENTION, TTL


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 10000.0
        self.store = BridgeStore(self.tmp.name + "/private.db", clock=lambda: self.now)
        self.api = Mock()
        self.bridge = Bridge(self.store, self.api, user_id=123, group_id=456,
                             stop=threading.Event())
        self.call("register", client_id="client", instance_id="epoch")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def call(self, action, **data):
        return self.bridge.route("POST", "/bridge/" + action, {}, data)

    def request(self, request_id="permission", text="PRIVATE permission"):
        return self.call("requests", client_id="client", instance_id="epoch",
                         request_id=request_id, text=text)

    def decisions(self, instance="epoch"):
        return self.bridge.route("GET", "/bridge/decisions",
                                 {"client_id": ["client"], "instance_id": [instance]}, None)["decisions"]

    def event(self, request_id, decision="once", **changes):
        obj = {"user_id": 123, "peer_id": 123, "event_id": "event",
               "payload": {"bridge": request_id, "decision": decision}}
        obj.update(changes)
        return {"type": "message_event", "group_id": 456, "object": obj}

    def test_idempotency_and_no_description_truncation(self):
        first = self.request()
        self.assertEqual(first, self.request())
        with self.assertRaises(BridgeError) as error:
            self.request(text="x" * 3001)
        self.assertEqual(error.exception.status, 413)
        self.assertEqual(len(self.decisions()), 1)

    def test_changed_content_same_request_conflicts(self):
        self.request()
        with self.assertRaises(BridgeError) as error:
            self.request(text="different")
        self.assertEqual(error.exception.status, 409)

    def test_new_epoch_cancels_recorded_grants_and_queued_reports(self):
        old = self.request()
        self.assertTrue(self.bridge.handle_event(self.event(old["id"])))
        self.call("report", client_id="client", instance_id="epoch", report_id="run", text="PRIVATE report")
        self.call("register", client_id="client", instance_id="new")
        with self.assertRaises(BridgeError) as error:
            self.decisions()
        self.assertEqual(error.exception.status, 409)
        self.assertFalse(self.bridge.handle_event(self.event(old["id"])))
        self.assertFalse(self.bridge.deliver_once())
        # Reports remain deduplicated across epochs, even when invalidated.
        self.call("report", client_id="client", instance_id="new", report_id="run", text="PRIVATE report")
        self.assertFalse(self.bridge.deliver_once())

    def test_same_epoch_register_preserves_pending(self):
        self.request()
        self.call("register", client_id="client", instance_id="epoch")
        self.assertEqual(self.decisions()[0]["status"], "pending")

    def test_expiry_includes_already_allowed_and_suppresses_delivery(self):
        item = self.request()
        self.bridge.handle_event(self.event(item["id"]))
        self.now += TTL
        self.assertEqual(self.decisions()[0]["status"], "expired")
        self.assertFalse(self.bridge.deliver_once())
        self.api.call.assert_not_called()

    def test_cancel_allowed_denied_and_pending_idempotently(self):
        for i, decision in enumerate((None, "once", "reject")):
            item = self.request(str(i))
            if decision:
                self.bridge.handle_event(self.event(item["id"], decision))
            for _ in range(2):
                self.call("cancel", client_id="client", instance_id="epoch", id=item["id"])
            self.assertFalse(self.bridge.handle_event(self.event(item["id"])))
        self.assertEqual({d["status"] for d in self.decisions()}, {"cancelled"})
        self.assertFalse(self.bridge.deliver_once())

    def test_strict_callback_validation(self):
        item = self.request()
        for changes in ({"user_id": 124}, {"peer_id": 124}, {"user_id": "123"},
                        {"peer_id": True}, {"payload": "not JSON"},
                        {"payload": {"bridge": item["id"], "decision": "always"}},
                        {"payload": {"bridge": item["id"], "decision": "once", "extra": 1}},
                        {"payload": {"bridge": [item["id"]], "decision": "once"}}):
            self.assertFalse(self.bridge.handle_event(self.event(item["id"], **changes)))
        event = self.event(item["id"])
        event["group_id"] = 457
        self.assertFalse(self.bridge.handle_event(event))
        self.assertEqual(self.decisions()[0]["status"], "pending")
        self.assertTrue(self.bridge.handle_event(self.event(item["id"], "reject")))
        self.assertFalse(self.bridge.handle_event(self.event(item["id"])))
        self.assertEqual(self.decisions()[0]["status"], "denied")

    def test_atomic_one_time_callback(self):
        item = self.request()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(lambda _: self.bridge.handle_event(self.event(item["id"])), range(20)))
        self.assertEqual(sum(outcomes), 1)

    def test_private_delivery_keyboard_and_stable_retry_id(self):
        item = self.request()
        self.api.call.side_effect = RuntimeError("SECRET must not be stored/logged")
        self.assertTrue(self.bridge.deliver_once())
        first = self.api.call.call_args.kwargs
        self.assertEqual(first["peer_id"], 123)
        keyboard = json.loads(first["keyboard"])
        payload = json.loads(keyboard["buttons"][0][0]["action"]["payload"])
        self.assertEqual(payload, {"bridge": item["id"], "decision": "once"})
        self.now += 1000
        self.api.call.side_effect = None
        self.assertTrue(self.bridge.deliver_once())
        self.assertEqual(first["random_id"], self.api.call.call_args.kwargs["random_id"])
        self.assertFalse(self.bridge.deliver_once())
        self.assertNotIn("SECRET", str(self.store._conn.execute("SELECT * FROM outbox").fetchall()))

    def test_retry_bounded_and_retention(self):
        self.request()
        self.api.call.side_effect = RuntimeError("private")
        for _ in range(8):
            self.bridge.deliver_once()
            self.now += 400
        self.assertEqual(self.api.call.call_count, 5)
        self.now += RETENTION + TTL
        self.store.cleanup()
        for table in ("requests", "outbox", "clients"):
            self.assertEqual(self.store._conn.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_report_dedup_plain_text_and_expiry(self):
        data = dict(client_id="client", instance_id="epoch", report_id="run", text="PRIVATE final")
        self.call("report", **data)
        self.call("report", **data)
        self.assertTrue(self.bridge.deliver_once())
        self.assertNotIn("keyboard", self.api.call.call_args.kwargs)
        self.assertFalse(self.bridge.deliver_once())
        self.call("report", **dict(data, report_id="run2"))
        self.now += TTL
        self.assertFalse(self.bridge.deliver_once())

    def test_store_survives_restart_and_retries(self):
        item = self.request()
        path = self.tmp.name + "/private.db"
        self.store.close()
        self.store = BridgeStore(path, clock=lambda: self.now)
        self.bridge.store = self.store
        self.assertEqual(self.request(), item)
        self.assertTrue(self.bridge.deliver_once())

    def test_capacity_fails_closed_without_evicting_live_requests(self):
        with patch("bridge.MAX_ROWS", 2):
            self.request("a")
            self.request("b")
            with self.assertRaises(BridgeError) as error:
                self.request("c")
            self.assertEqual(error.exception.status, 503)
            self.assertEqual(len(self.decisions()), 2)
            self.assertEqual(self.request("a")["status"], "pending")

    def test_stop_prevents_delivery(self):
        self.request()
        self.bridge.stop.set()
        self.assertFalse(self.bridge.deliver_once())
        self.api.call.assert_not_called()

    def test_long_poll_validates_server_and_callback_and_stops(self):
        item = self.request()
        self.api.call.return_value = {"server": "https://lp.vk.com/wh", "key": "private-key", "ts": "1"}
        response = Mock()
        response.status_code = 200
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = [json.dumps({"ts": "2", "updates": [self.event(item["id"])]}).encode()]
        original_handle = self.bridge.handle_event
        def handle(event):
            result = original_handle(event)
            self.bridge.stop.set()
            return result
        with patch("bridge.requests.get", return_value=response) as get, patch.object(self.bridge, "handle_event", side_effect=handle):
            self.bridge.long_poll()
        self.assertEqual(self.decisions()[0]["status"], "allowed")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        for server in ("http://lp.vk.com/a", "https://vk.com.evil/a", "https://user:pw@lp.vk.com/a", "https://127.0.0.1/a"):
            with self.assertRaises(ValueError):
                self.bridge._server(server)

    def test_long_poll_stop_observed_on_next_stream_byte(self):
        self.api.call.return_value = {"server": "https://lp.vk.com/wh", "key": "private-key", "ts": "1"}
        response = Mock()
        response.status_code = 200
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        def chunks():
            self.bridge.stop.set()
            yield b"{"
            self.fail("stream consumed after STOP")
        response.iter_content.side_effect = lambda _: chunks()
        with patch("bridge.requests.get", return_value=response):
            self.bridge.long_poll()
        self.assertTrue(self.bridge.stop.is_set())
        response.__exit__.assert_called_once()
        self.api.call.assert_called_once()

    def test_long_poll_slow_stream_has_deadline_and_stop_checks(self):
        self.api.call.return_value = {"server": "https://lp.vk.com/wh", "key": "private-key", "ts": "1"}
        response = Mock()
        response.status_code = 200
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = iter([b"{"] * 100)
        # First byte arrives after the total deadline; fail without buffering more.
        with patch("bridge.requests.get", return_value=response), patch("bridge.time.monotonic", side_effect=(0, 36)), patch.object(self.bridge.stop, "wait", side_effect=lambda _: self.bridge.stop.set()):
            self.bridge.long_poll()
        response.iter_content.assert_called_once_with(1)
        self.assertTrue(self.bridge.stop.is_set())
        self.api.call.assert_called_once()

    def test_malformed_schema_and_unknown_client_fail_closed(self):
        for data in ([], None, {}, {"client_id": True, "instance_id": "x"},
                     {"client_id": "x", "instance_id": "x", "extra": 1}):
            with self.assertRaises(BridgeError):
                self.bridge.route("POST", "/bridge/register", {}, data)
        with self.assertRaises(BridgeError) as error:
            self.call("requests", client_id="unknown", instance_id="epoch", request_id="a", text="text")
        self.assertEqual(error.exception.status, 409)
        for user, group in ((0, 1), (1, 0), (-1, 1), (True, 1)):
            with self.assertRaises(ValueError):
                Bridge(self.store, self.api, user_id=user, group_id=group, stop=threading.Event())


class HTTPIntegrationTests(BridgeTests):
    def setUp(self):
        super().setUp()
        os.environ["VKBOT_DATA_DIR"] = self.tmp.name
        self.bot = importlib.import_module("vkbot")
        self.old_db, self.old_bridge, self.old_token = self.bot.DB, self.bot.BRIDGE, self.bot.API_TOKEN
        self.bot.DB = self.bot.QueueDB(self.tmp.name + "/public.db")
        self.bot.BRIDGE, self.bot.API_TOKEN = self.bridge, "test-header-token"
        self.server = self.bot.ThreadingHTTPServer(("127.0.0.1", 0), self.bot.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.bot.DB._conn.close()
        self.bot.DB, self.bot.BRIDGE, self.bot.API_TOKEN = self.old_db, self.old_bridge, self.old_token
        super().tearDown()

    def http(self, method, path, data=None, token=True, headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        h = {"X-Api-Token": "test-header-token"} if token else {}
        h.update(headers or {})
        conn.request(method, path, body=json.dumps(data) if data is not None else None, headers=h)
        resp = conn.getresponse()
        result = resp.status, resp.read().decode()
        conn.close()
        return result

    def test_header_auth_required_including_empty_config_and_query(self):
        for method, path in (("GET", "/bridge/decisions?client_id=client&instance_id=epoch"),
                             ("POST", "/bridge/register")):
            self.assertEqual(self.http(method, path, token=False)[0], 401)
            self.assertEqual(self.http(method, path + ("&" if "?" in path else "?") + "token=test-header-token", token=False)[0], 401)
        self.bot.API_TOKEN = ""
        self.assertEqual(self.http("POST", "/bridge/register")[0], 401)
        self.bot.API_TOKEN = "test-header-token"
        self.bot.BRIDGE = None
        self.assertEqual(self.http("POST", "/bridge/register")[0], 503)

    def test_malformed_json_errors_are_generic_and_duplicate_keys_rejected(self):
        for raw in (b'{"SECRET":', b'{"client_id":"client","client_id":"evil","instance_id":"epoch"}',
                    b'{"client_id":"client","instance_id":"epoch","text":"\\\\ud800"}'):
            conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
            conn.request("POST", "/bridge/register", body=raw, headers={"X-Api-Token": "test-header-token"})
            response = conn.getresponse()
            body = response.read().decode()
            self.assertEqual(response.status, 400)
            self.assertEqual(json.loads(body), {"ok": False, "error": "invalid request"})
            self.assertNotIn("SECRET", body)
            conn.close()

    def test_filtered_decisions_http_validation_and_auth(self):
        for route in ("decisions", "stall-decisions"):
            base = f"/bridge/{route}?client_id=client&instance_id=epoch"
            for suffix in ("&ids=bad", "&ids=" + "A" * 32, "&ids=" + "a" * 31,
                           "&ids=" + "a" * 32 + ",", "&ids=&ids=",
                           "&ids=" + ",".join(["a" * 32] * 51)):
                code, body = self.http("GET", base + suffix)
                self.assertEqual(code, 400)
                self.assertEqual(json.loads(body), {"ok": False, "error": "invalid request"})
            for suffix in ("&ids=", "&ids=" + "a" * 32):
                self.assertEqual(self.http("GET", base + suffix, token=False)[0], 401)
                self.assertEqual(self.http("GET", base + suffix + "&token=test-header-token", token=False)[0], 401)
                code, body = self.http("GET", base + suffix)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body), {"ok": True, "decisions": []})
            self.assertEqual(self.http("GET", base + "&ids=" + ",".join(["a" * 32] * 50))[0], 200)

    def test_filtered_decisions_retained_history_and_actionable_isolation(self):
        for stall in (False, True):
            table = "stalls" if stall else "requests"
            route = "/bridge/stall-decisions" if stall else "/bridge/decisions"
            statuses = ("wait", "stop") if stall else ("allowed", "denied")
            # Retained terminal history exceeds the plugin's real 64KiB budget.
            with self.store._conn:
                self.store._conn.executemany(
                    f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)",
                    [(f"{i:032x}", "client", "epoch", "history-" + str(i), "digest", "cancelled",
                      self.now - 4000, self.now - 400) for i in range(600)])
            active = []
            for index, status in enumerate(statuses):
                item = self.store.create_request("client", "epoch", "active-" + str(index), "PRIVATE", stall=stall)
                self.assertTrue(self.store.decide(item["id"], status, stall=stall))
                active.append(item["id"])
            self.store.register("other", "epoch")
            foreign = self.store.create_request("other", "epoch", "foreign", "PRIVATE", stall=stall)["id"]
            other_type = self.store.create_request("client", "epoch", "other-type", "PRIVATE", stall=not stall)["id"]
            query = {"client_id": ["client"], "instance_id": ["epoch"]}
            unfiltered = self.bridge.route("GET", route, query, None)
            self.assertGreater(len(json.dumps(unfiltered).encode()), 65536)
            filtered = self.bridge.route("GET", route, dict(query, ids=[",".join(active + [foreign, other_type])]), None)
            self.assertEqual({row["id"] for row in filtered["decisions"]}, set(active))
            self.assertEqual({row["status"] for row in filtered["decisions"]}, set(statuses))
            self.assertLess(len(json.dumps(filtered).encode()), 65536)
            self.assertEqual(self.bridge.route("GET", route, dict(query, ids=[""]), None)["decisions"], [])
            self.store.register("client", "next")
            with self.assertRaises(BridgeError) as error:
                self.bridge.route("GET", route, dict(query, ids=[active[0]]), None)
            self.assertEqual(error.exception.status, 409)
            # Reset only the test fixture epoch for the other typed route.
            self.store.register("client", "epoch")

    def test_stall_http_contract_auth_schema_and_privacy(self):
        data = {"client_id": "client", "instance_id": "epoch", "request_id": "stalled", "text": "PRIVATE stall"}
        for headers in ({"X-Api-Token": ""}, {"X-Api-Token": "wrong"}):
            self.assertEqual(self.http("POST", "/bridge/stalls?token=test-header-token", data, headers=headers)[0], 401)
        code, body = self.http("POST", "/bridge/stalls", data)
        self.assertEqual(code, 200)
        item = json.loads(body)
        self.assertEqual(set(item), {"ok", "id", "status", "expires_at"})
        self.assertEqual(item["status"], "pending")
        self.assertEqual(self.http("POST", "/bridge/stalls", dict(data, text="x" * 3001))[0], 413)
        self.assertEqual(self.http("POST", "/bridge/stalls", dict(data, extra="field"))[0], 400)
        self.assertEqual(self.http("GET", "/bridge/stall-decisions?client_id=client&client_id=evil&instance_id=epoch")[0], 400)
        path = "/bridge/stall-decisions?client_id=client&instance_id=epoch"
        code, body = self.http("GET", path)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["decisions"], [{"id": item["id"], "request_id": "stalled",
                                                      "status": "pending", "expires_at": item["expires_at"]}])
        with patch.object(self.bot.ha_client, "fire_event") as event:
            self.assertTrue(self.bridge.deliver_once())
            event.assert_not_called()
        for route in ("/queue", "/api/queue", "/api/stats", "/"):
            code, body = self.http("GET", route)
            self.assertEqual(code, 200)
            self.assertNotIn("PRIVATE", body)
            self.assertNotIn(item["id"], body)
        self.assertEqual(self.http("POST", "/bridge/stall-cancel", {
            "client_id": "client", "instance_id": "epoch", "id": item["id"]})[0], 200)
        self.assertEqual(json.loads(self.http("GET", path)[1])["decisions"][0]["status"], "cancelled")
        self.assertEqual(self.decisions(), [])

    def test_stall_expiry_during_shared_api_throttle_suppresses_http_send(self):
        self.call("stalls", client_id="client", instance_id="epoch", request_id="stall", text="PRIVATE stall")
        api = self.bot.VkApi("fake-token")
        api._last_call = self.bot.time.time()
        api._min_interval = 1
        self.bridge.api = api
        def delay(_):
            self.now += TTL
        with patch.object(self.bot.time, "sleep", side_effect=delay), patch.object(self.bot.requests, "post") as post:
            self.bridge.deliver_once()
        post.assert_not_called()

    def test_contract_errors_and_body_size_limit(self):
        data = {"client_id": "client", "instance_id": "epoch", "request_id": "wire", "text": "PRIVATE"}
        code, body = self.http("POST", "/bridge/requests", data)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "pending")
        self.assertEqual(self.http("POST", "/bridge/requests", dict(data, text="x" * 3001))[0], 413)
        self.assertEqual(self.http("POST", "/bridge/register", ["SECRET"])[0], 400)
        self.assertEqual(self.http("POST", "/bridge/register", headers={"Content-Length": "-1"})[0], 400)
        self.assertEqual(self.http("POST", "/bridge/register", headers={"Content-Length": "999999999"})[0], 413)
        self.assertEqual(self.http("GET", "/bridge/decisions?client_id=client&client_id=evil&instance_id=epoch")[0], 400)

    def test_normal_worker_preserves_ha_sent_event_and_public_counters(self):
        task_id = self.bot.DB.add("789", "normal public text", None, None)
        api = Mock()
        with patch.object(self.bot, "STOP") as stop, patch.object(self.bot.ha_client, "fire_event") as event:
            stop.is_set.side_effect = (False, True)
            self.bot.worker(api)
        api.call.assert_called_once()
        self.assertEqual(api.call.call_args.args, ("messages.send",))
        self.assertEqual(api.call.call_args.kwargs["message"], "normal public text")
        event.assert_called_once_with("vkbot_message_sent", {"peer": "789", "task_id": task_id, "text": "normal public text"})
        self.assertEqual(self.bot.DB.counters()["sent_total"], 1)
        self.assertEqual(self.bot.DB.tasks(), [])

    def test_queue_schema_and_recovery_unchanged(self):
        task_id = self.bot.DB.add("789", "normal public text", None, None)
        task = self.bot.DB.claim_task()[0]
        self.assertEqual(task["id"], task_id)
        old_random = task["random_id"]
        self.bot.DB._conn.close()
        self.bot.DB = self.bot.QueueDB(self.tmp.name + "/public.db")
        recovered = self.bot.DB.claim_task()[0]
        self.assertEqual(recovered["id"], task_id)
        self.assertEqual(recovered["random_id"], old_random)
        self.assertEqual(self.decisions(), [])

    def test_expiry_during_shared_api_throttle_suppresses_http_send(self):
        self.request()
        api = self.bot.VkApi("fake-token")
        api._last_call = self.bot.time.time()
        api._min_interval = 1
        self.bridge.api = api
        def delay(_):
            self.now += TTL
        with patch.object(self.bot.time, "sleep", side_effect=delay), patch.object(self.bot.requests, "post") as post:
            self.bridge.deliver_once()
        post.assert_not_called()

    def test_public_routes_and_ha_isolation_and_normal_send(self):
        self.request()
        self.call("report", client_id="client", instance_id="epoch", report_id="run", text="PRIVATE report")
        with patch.object(self.bot.ha_client, "fire_event") as event:
            self.bridge.deliver_once()
            self.bridge.deliver_once()
            event.assert_not_called()
        for route in ("/queue", "/api/queue", "/api/stats", "/"):
            code, body = self.http("GET", route)
            self.assertEqual(code, 200)
            self.assertNotIn("PRIVATE", body)
            self.assertNotIn("permission", body)
        # Exercise the actual SSE serializer without opening a long-lived socket.
        fake = Mock()
        fake.wfile = Mock()
        with patch.object(self.bot, "STOP") as stop:
            stop.is_set.side_effect = (False, True)
            self.bot.Handler._sse(fake)
        stream = fake.wfile.write.call_args.args[0].decode()
        self.assertNotIn("PRIVATE", stream)
        self.assertNotIn("permission", stream)
        # Existing public message handling still writes only the public queue.
        self.assertEqual(self.http("POST", "/send", {"peer": "789", "text": "public"})[0], 200)
        self.assertEqual(len(self.bot.DB.tasks()), 1)
        self.assertEqual(self.bot.DB.tasks()[0]["text"], "public")
        self.assertEqual(self.http("POST", "/flush")[0], 200)
        self.assertEqual(len(self.decisions()), 1)
        self.assertEqual(self.http("GET", "/api/queue")[0], 200)


if __name__ == "__main__":
    unittest.main()
