#!/usr/bin/env python3
"""VK-бот для Home Assistant с персистентной очередью сообщений.

Возможности:
- Отправка текста, фото и видео в VK
- Персистентная очередь на SQLite: сообщения переживают перезапуск аддона
- Ретраи с экспоненциальной задержкой
- HTTP API: POST /send, GET /queue, POST /flush
"""
import hmac
import json
import mimetypes
import os
import signal
import sqlite3
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ha_client
import requests
from bridge import Bridge, BridgeStore, handle_http

# --- Конфигурация из env (задаётся через options аддона) ---
VK_TOKEN = os.environ.get("VK_TOKEN", "")
API_TOKEN = os.environ.get("API_TOKEN", "")
API_PORT = int(os.environ.get("API_PORT", "8099"))
WORKERS = int(os.environ.get("WORKERS", "2"))
RETRY_LIMIT = int(os.environ.get("RETRY_LIMIT", "5"))
RETRY_BASE_DELAY = int(os.environ.get("RETRY_BASE_DELAY", "10"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info")

BRIDGE_ENABLED = os.environ.get("BRIDGE_ENABLED", "false").lower() == "true"
BRIDGE = None

DATA_DIR = os.environ.get("VKBOT_DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "queue.db")
API_BASE = "https://api.vk.com/method"
API_VERSION = "5.199"

_LOG_LOCK = threading.Lock()


def log(level: str, msg: str) -> None:
    order = {"trace": 0, "debug": 1, "info": 2, "warning": 3, "error": 4, "fatal": 5}
    if order.get(level, 2) >= order.get(LOG_LEVEL, 2):
        with _LOG_LOCK:
            print(f"[{level.upper()}] {msg}", flush=True)


# --------------------------------------------------------------------------
# База данных: персистентная очередь
# --------------------------------------------------------------------------

class QueueDB:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS queue (
                id TEXT PRIMARY KEY,
                peer TEXT NOT NULL,
                text TEXT,
                photo TEXT,
                video TEXT,
                random_id INTEGER,
                attempts INTEGER DEFAULT 0,
                next_attempt_at REAL DEFAULT 0,
                status TEXT DEFAULT 'pending',
                error TEXT,
                created_at REAL
            )
        """)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS stats ("
            " key TEXT PRIMARY KEY,"
            " value INTEGER NOT NULL DEFAULT 0"
            ")"
        )
        # Задачи, застрявшие в 'sending' после сбоя, возвращаем в очередь
        self._conn.execute("UPDATE queue SET status = 'pending' WHERE status = 'sending'")
        self._conn.commit()

    def add(self, peer: str, text, photo, video) -> str:
        task_id = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                "INSERT INTO queue (id, peer, text, photo, video, random_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, peer, text, photo, video, uuid.uuid4().int % 10**9, time.time()),
            )
            self._conn.commit()
        return task_id

    def claim_task(self, limit: int = 1) -> list:
        """Атомарно забрать ближайшие задачи из очереди (pending -> sending).

        Защищает от двойной отправки, когда работает несколько воркеров.
        """
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, peer, text, photo, video, random_id, attempts"
                " FROM queue WHERE status = 'pending' AND next_attempt_at <= ?"
                " ORDER BY created_at LIMIT ?",
                (now, limit),
            ).fetchall()
            tasks = [
                {"id": r[0], "peer": r[1], "text": r[2], "photo": r[3],
                 "video": r[4], "random_id": r[5], "attempts": r[6]}
                for r in rows
            ]
            for t in tasks:
                self._conn.execute(
                    "UPDATE queue SET status = 'sending' WHERE id = ?", (t["id"],)
                )
            self._conn.commit()
        return tasks

    def mark_sent(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM queue WHERE id = ?", (task_id,))
            self._conn.commit()

    def mark_retry(self, task_id: str, attempts: int, error: str) -> str:
        """Вернуть задачу в очередь или пометить failed; возвращает новый статус."""
        if attempts >= RETRY_LIMIT:
            with self._lock:
                self._conn.execute(
                    "UPDATE queue SET status = 'failed', error = ?, attempts = ? WHERE id = ?",
                    (error[:500], attempts, task_id),
                )
                self._conn.commit()
            log("error", f"Задача {task_id} провалилась после {attempts} попыток: {error}")
            return "failed"
        delay = RETRY_BASE_DELAY * (2 ** attempts)
        with self._lock:
            self._conn.execute(
                "UPDATE queue SET status = 'pending', attempts = ?, next_attempt_at = ?, error = ? WHERE id = ?",
                (attempts, time.time() + delay, error[:500], task_id),
            )
            self._conn.commit()
        return "pending"

    def bump_stat(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO stats (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = value + ?",
                (key, n, n),
            )
            self._conn.commit()

    def reset_stats(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM stats")
            self._conn.commit()

    def counters(self) -> dict:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM stats").fetchall()
        return {r[0]: r[1] for r in rows}

    def stats(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) FROM queue GROUP BY status"
            ).fetchall()
        return {r[0]: r[1] for r in rows}

    def flush(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM queue")
            self._conn.commit()
        return cur.rowcount

    def failed(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, peer, text, error FROM queue WHERE status = 'failed'"
            ).fetchall()
        return [{"id": r[0], "peer": r[1], "text": r[2], "error": r[3]} for r in rows]

    def tasks(self) -> list:
        """Все задачи очереди для веб-интерфейса."""
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, peer, text, photo, video, attempts, status, error,"
                " next_attempt_at, created_at FROM queue ORDER BY created_at"
            ).fetchall()
        return [
            {"id": r[0], "peer": r[1], "text": r[2], "photo": r[3], "video": r[4],
             "attempts": r[5], "status": r[6], "error": r[7],
             "next_attempt_in": max(0, int(r[8] - now)) if r[6] == "pending" else None,
             "created_at": int(r[9])}
            for r in rows
        ]

    def retry_task(self, task_id: str) -> bool:
        """Вернуть провалившуюся задачу в очередь с нулём попыток."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE queue SET status = 'pending', attempts = 0, next_attempt_at = 0,"
                " error = NULL WHERE id = ? AND status = 'failed'", (task_id,))
            self._conn.commit()
        return cur.rowcount > 0

    def delete_task(self, task_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM queue WHERE id = ?", (task_id,))
            self._conn.commit()
        return cur.rowcount > 0


# Initialize in main, not at import: tests and tooling never open production DBs.
DB = None

# --------------------------------------------------------------------------
# VK API
# --------------------------------------------------------------------------

class VkApi:
    def __init__(self, token: str):
        self.token = token
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._min_interval = 0.35  # ~3 запроса/сек на токен

    def call(self, method: str, _guard=None, **params) -> dict:
        # Private delivery may expire while waiting behind the shared limiter.
        # This internal guard is never included in the VK request parameters.
        # Троттлинг: не чаще 1 запроса в 0.35с
        with self._lock:
            wait = self._min_interval - (time.time() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.time()
        if _guard is not None and not _guard():
            raise RuntimeError("private delivery cancelled")
        params["access_token"] = self.token
        params["v"] = API_VERSION
        resp = requests.post(f"{API_BASE}/{method}", data=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise VkError(data["error"])
        return data["response"]


class VkError(Exception):
    def __init__(self, error: dict):
        self.code = error.get("error_code")
        super().__init__(f"{self.code}: {error.get('error_msg')}")


def vk_upload_photo(api: VkApi, peer_id: str, source: str) -> str:
    """Загрузка фото: возвращает attachment вида photo<owner>_<id>."""
    peer_num = peer_id.split("_")[-1] if "_" in peer_id else peer_id
    up = api.call("photos.getMessagesUploadServer", peer_id=int(peer_num))
    url = up["upload_url"]

    if source.startswith("http"):
        raw = requests.get(source, timeout=60).content
        fname = os.path.basename(source.split("?")[0]) or "photo.jpg"
    else:
        with open(source, "rb") as f:
            raw = f.read()
        fname = os.path.basename(source)

    ctype = mimetypes.guess_type(fname)[0] or "image/jpeg"
    r = requests.post(url, files={"photo": (fname, raw, ctype)}, timeout=120)
    r.raise_for_status()
    d = r.json()
    if not (d.get("photo") and d.get("server") and d.get("hash")):
        raise VkError({"error_code": -1, "error_msg": f"Плохой ответ upload-сервера: {d}"})
    saved = api.call("photos.saveMessagesPhoto", photo=d["photo"], server=d["server"], hash=d["hash"])
    item = saved[0]
    return f"photo{item['owner_id']}_{item['id']}"


def vk_upload_video(api: VkApi, source: str) -> str:
    """Загрузка видео: возвращает attachment вида video<owner>_<id>."""
    save = api.call("video.save")
    url = save["upload_url"]

    if source.startswith("http"):
        raw = requests.get(source, timeout=300).content
        fname = os.path.basename(source.split("?")[0]) or "video.mp4"
    else:
        with open(source, "rb") as f:
            raw = f.read()
        fname = os.path.basename(source)

    ctype = mimetypes.guess_type(fname)[0] or "video/mp4"
    r = requests.post(url, files={"video_file": (fname, raw, ctype)}, timeout=600)
    r.raise_for_status()
    d = r.json()
    return f"video{d['owner_id']}_{d['video_id']}"


# --------------------------------------------------------------------------
# Воркеры
# --------------------------------------------------------------------------

STOP = threading.Event()


def _handle_failure(task: dict, error: str) -> None:
    """Ретрай задачи и событие в HA при окончательном провале."""
    result = DB.mark_retry(task["id"], task["attempts"] + 1, error)
    DB.bump_stat("retry_count")
    if result == "failed":
        ha_client.fire_event(
            "vkbot_message_failed",
            {"peer": task["peer"], "task_id": task["id"], "error": error,
             "attempts": task["attempts"] + 1},
        )


def worker(api: VkApi) -> None:
    while not STOP.is_set():
        tasks = DB.claim_task(limit=1)
        if not tasks:
            STOP.wait(1.0)
            continue
        task = tasks[0]
        try:
            attachments = []
            if task["photo"]:
                attachments.append(vk_upload_photo(api, task["peer"], task["photo"]))
            if task["video"]:
                attachments.append(vk_upload_video(api, task["video"]))
            params = {"peer_id": task["peer"], "random_id": task["random_id"]}
            if task["text"]:
                params["message"] = task["text"]
            if attachments:
                params["attachment"] = ",".join(attachments)
            api.call("messages.send", **params)
            DB.mark_sent(task["id"])
            DB.bump_stat("sent_total")
            if task["text"]:
                DB.bump_stat("sent_text")
            if task["photo"]:
                DB.bump_stat("sent_photo")
            if task["video"]:
                DB.bump_stat("sent_video")
            ha_client.fire_event(
                "vkbot_message_sent",
                {"peer": task["peer"], "task_id": task["id"], "text": task["text"] or ""},
            )
            log("info", f"Отправлено в {task['peer']} (задача {task['id'][:8]})")
        except VkError as e:
            if e.code == 9:  # flood control
                log("warning", "Flood control, ждём 3с")
                time.sleep(3)
            _handle_failure(task, str(e))
        except Exception as e:
            log("error", f"Ошибка отправки: {e}")
            _handle_failure(task, str(e))


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------

PAGE_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VK Bot — очередь</title>
<style>
:root{--bg:#0f1115;--card:#1a1d24;--fg:#e6e8ee;--mut:#8b93a7;--acc:#4f8cff;--ok:#3fb96f;--err:#e05656;--pend:#d9a53f}
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg);padding:24px}
h1{font-size:20px;margin:0 0 4px}
.sub{color:var(--mut);font-size:13px;margin-bottom:20px}
.card{background:var(--card);border-radius:12px;padding:16px;margin-bottom:20px}
.stats{display:flex;gap:28px;flex-wrap:wrap}
.stat b{font-size:22px;display:block}
.stat span{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.05em}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #262a33;vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px}
.badge.pending{background:#3a2f12;color:var(--pend)}
.badge.failed{background:#3a1616;color:var(--err)}
.badge.sending{background:#16283a;color:#6aa9ff}
label{display:block;color:var(--mut);font-size:12px;margin:10px 0 4px}
input,textarea{width:100%;background:#12141a;border:1px solid #2a2f3a;border-radius:8px;color:var(--fg);padding:9px 11px;font:inherit}
textarea{min-height:70px;resize:vertical}
button{background:var(--acc);border:0;color:#fff;border-radius:8px;padding:10px 18px;font:inherit;font-weight:600;cursor:pointer;margin-top:14px}
button.ghost{background:transparent;border:1px solid #2a2f3a;color:var(--mut);font-weight:400;padding:4px 9px;margin:0;font-size:12px}
button:hover{filter:brightness(1.15)}
#msg{margin-top:10px;font-size:13px;min-height:18px}
.ok{color:var(--ok)}.err{color:var(--err)}
.mut{color:var(--mut)}
.errtext{color:var(--err);font-size:12px;max-width:320px;white-space:pre-wrap}
.empty{color:var(--mut);padding:12px 0}
</style>
</head>
<body>
<h1>VK Bot</h1>
<div class="sub">Очередь сообщений · SSE-стриминг</div>

<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
    <div class="stats" id="stats"></div>
    <button class="ghost" id="resetbtn" onclick="resetStats()">Сбросить статистику</button>
  </div>
</div>

<div class="card stats" id="qstats"></div>

<div class="card">
  <table id="tbl">
    <thead><tr><th>ID</th><th>Получатель</th><th>Текст</th><th>Медиа</th><th>Попытки</th><th>Статус</th><th></th></tr></thead>
    <tbody></tbody>
  </table>
  <div class="empty" id="empty" hidden>Очередь пуста</div>
</div>

<div class="card">
  <b>Тестовая отправка</b>
  <div class="mut" id="authnote" hidden>Отправка отключена: в настройках аддона задан api_token. Используйте сервис vkbot.send в Home Assistant.</div>
  <form id="send">
    <label>ID получателя (peer_id)</label>
    <input id="peer" placeholder="12345 или -200000000001" required>
    <label>Текст</label>
    <textarea id="text" placeholder="Сообщение"></textarea>
    <label>Фото (URL или путь в контейнере, напр. /media/photo.jpg)</label>
    <input id="photo">
    <label>Видео (URL или путь)</label>
    <input id="video">
    <button type="submit">Поставить в очередь</button>
    <div id="msg"></div>
  </form>
</div>

<script>
const $=s=>document.querySelector(s);
let AUTH=false;
function esc(s){return (s??'').toString().replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function short(s){return s&&s.length>8?s.slice(0,8)+'…':s}

function renderQueue(d){
  const st=d.stats||{};
  $('#qstats').innerHTML=
    '<div class="stat"><b>'+(st.pending??0)+'</b><span>в очереди</span></div>'+
    '<div class="stat"><b>'+(st.failed??0)+'</b><span>с ошибками</span></div>';
  const rows=d.tasks||[];
    const tb=$('#tbl tbody');tb.innerHTML='';
    rows.forEach(r=>{
      const tr=document.createElement('tr');
      const media=[r.photo?'📷 '+r.photo:null,r.video?'🎬 '+r.video:null].filter(Boolean).join('<br>');
      tr.innerHTML=
        '<td class="mut">'+esc(short(r.id))+'</td>'+
        '<td>'+esc(r.peer)+'</td>'+
        '<td>'+esc(r.text||'')+'</td>'+
        '<td class="mut">'+media+'</td>'+
        '<td>'+r.attempts+'</td>'+
        '<td><span class="badge '+esc(r.status)+'">'+esc(r.status)+
          (r.next_attempt_in!=null?' · '+r.next_attempt_in+'с':'')+'</span>'+
          (r.error?'<div class="errtext">'+esc(r.error)+'</div>':'')+'</td>'+
        '<td>'+(!AUTH&&r.status==='failed'?'<button class="ghost" data-act="retry" data-id="'+r.id+'">повтор</button> ':'')+
          (!AUTH?'<button class="ghost" data-act="del" data-id="'+r.id+'">✕</button>':'')+'</td>';
      tb.appendChild(tr);
    });
    $('#empty').hidden=rows.length>0;
}

function renderStats(c){
  $('#stats').innerHTML=
    '<div class="stat"><b>'+(c.sent_total??0)+'</b><span>отправлено</span></div>'+
    '<div class="stat"><b>'+(c.sent_text??0)+'</b><span>текстов</span></div>'+
    '<div class="stat"><b>'+(c.sent_photo??0)+'</b><span>фото</span></div>'+
    '<div class="stat"><b>'+(c.sent_video??0)+'</b><span>видео</span></div>'+
    '<div class="stat"><b>'+(c.retry_count??0)+'</b><span>ретраев</span></div>';
}

function applyState(d){
  AUTH=!!d.auth_required;
  renderQueue(d);
  if(d.counters)renderStats(d.counters);
  if(d.auth_required){
    const f=document.getElementById('send');
    if(f)f.hidden=true;
    const rb=document.getElementById('resetbtn');
    if(rb)rb.hidden=true;
    const n=document.getElementById('authnote');
    if(n)n.hidden=false;
  }
}

async function refresh(){
  try{applyState(await (await fetch('api/queue')).json());}catch(e){console.error(e)}
}
let pollTimer=null;
function startPolling(){
  if(pollTimer)return;
  pollTimer=setInterval(refresh,3000);
}
function startStream(){
  try{
    const es=new EventSource('api/events');
    es.onmessage=ev=>{try{applyState(JSON.parse(ev.data));}catch(e){}};
    es.onerror=()=>{es.close();startPolling();};
  }catch(e){startPolling();}
}

async function resetStats(){
  if(!confirm('Обнулить накопленную статистику?'))return;
  try{
    const r=await (await fetch('api/stats/reset',{method:'POST'})).json();
    if(r.ok){refresh();}
  }catch(e){console.error(e)}
}

async function retry(id){
  await fetch('api/retry',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})});
  refresh();
}
async function del(id){
  await fetch('api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})});
  refresh();
}

document.addEventListener('click',ev=>{
  const b=ev.target.closest('button[data-act]');
  if(!b)return;
  const act=b.dataset.act,id=b.dataset.id;
  if(act==='retry')retry(id);
  else if(act==='del')del(id);
});

$('#send').addEventListener('submit',async ev=>{
  ev.preventDefault();
  const body={peer:$('#peer').value.trim(),
              text:$('#text').value.trim()||null,
              photo:$('#photo').value.trim()||null,
              video:$('#video').value.trim()||null};
  const m=$('#msg');
  try{
    const r=await (await fetch('api/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
    if(r.ok){m.className='ok';m.textContent='Поставлено в очередь: '+short(r.task_id);$('#text').value='';$('#photo').value='';$('#video').value='';}
    else{m.className='err';m.textContent=r.error||'Ошибка';}
  }catch(e){m.className='err';m.textContent='Ошибка запроса: '+e;}
  refresh();
});

startStream();refresh();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_page(self) -> None:
        body = PAGE_HTML.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self) -> None:
        """Server-Sent Events: пушим состояние очереди при каждом изменении."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last = None
        try:
            while not STOP.is_set():
                payload = json.dumps(
                    {
                        "stats": DB.stats(),
                        "tasks": DB.tasks(),
                        "failed": DB.failed(),
                        "counters": DB.counters(),
                    },
                    ensure_ascii=False,
                )
                if payload != last:
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    self.wfile.flush()
                    last = payload
                STOP.wait(1.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # клиент отключился

    def _authorized(self) -> bool:
        """Проверка api_token (если задан): заголовок X-Api-Token или ?token=."""
        if not API_TOKEN:
            return True
        if hmac.compare_digest(self.headers.get("X-Api-Token", ""), API_TOKEN):
            return True
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        given = (qs.get("token") or [""])[0]
        return hmac.compare_digest(given, API_TOKEN)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/bridge"):
            handle_http(self, BRIDGE, API_TOKEN)
            return
        if path in ("/", "/ui"):
            self._serve_page()
        elif path == "/api/events":
            self._sse()
        elif path == "/queue":
            self._json(200, {"stats": DB.stats(), "failed": DB.failed()})
        elif path == "/api/queue":
            self._json(200, {"stats": DB.stats(), "tasks": DB.tasks(), "failed": DB.failed(),
                             "counters": DB.counters(), "auth_required": bool(API_TOKEN)})
        elif path == "/api/stats":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "unauthorized"})
                return
            self._json(200, {"counters": DB.counters(), "queue": DB.stats()})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def _handle_send(self, data: dict) -> None:
        peer = str(data.get("peer", "")).strip()
        if not peer:
            self._json(400, {"ok": False, "error": "peer is required"})
            return
        text = data.get("text")
        photo = data.get("photo")
        video = data.get("video")
        if not text and not photo and not video:
            self._json(400, {"ok": False, "error": "text, photo or video required"})
            return
        task_id = DB.add(peer, text, photo, video)
        self._json(200, {"ok": True, "task_id": task_id})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path.startswith("/bridge"):
            handle_http(self, BRIDGE, API_TOKEN)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except Exception as e:
            self._json(400, {"ok": False, "error": f"bad json: {e}"})
            return
        if path in ("/send", "/api/send", "/flush", "/api/retry", "/api/delete",
                    "/api/stats/reset") and not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        if path in ("/send", "/api/send"):
            self._handle_send(data)
        elif path == "/flush":
            n = DB.flush()
            self._json(200, {"ok": True, "deleted": n})
        elif path == "/api/retry":
            ok = DB.retry_task(str(data.get("id", "")))
            self._json(200, {"ok": ok} if ok else {"ok": False, "error": "task not found or not failed"})
        elif path == "/api/delete":
            ok = DB.delete_task(str(data.get("id", "")))
            self._json(200, {"ok": ok} if ok else {"ok": False, "error": "task not found"})
        elif path == "/api/stats/reset":
            DB.reset_stats()
            self._json(200, {"ok": True})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def log_message(self, fmt, *args):
        # Bridge URLs may contain identifiers or mistakenly supplied query tokens.
        if not self.path.split("?")[0].startswith("/bridge"):
            log("debug", f"HTTP {self.address_string()} {fmt % args}")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def _safe_startup_error(error):
    # Select a fixed known class, never an arbitrary subclass name or message.
    classes = (sqlite3.IntegrityError, sqlite3.OperationalError, sqlite3.ProgrammingError,
               sqlite3.DataError, sqlite3.InterfaceError, sqlite3.NotSupportedError,
               sqlite3.DatabaseError, sqlite3.Error, PermissionError, FileNotFoundError,
               IsADirectoryError, NotADirectoryError, OSError, ValueError, TypeError,
               RuntimeError, Exception)
    name = next(cls.__name__ for cls in classes if isinstance(error, cls))
    code = getattr(error, "sqlite_errorcode", None) if isinstance(error, sqlite3.Error) else None
    if type(code) is int and 0 <= code <= 0x7fffffff:
        name += f"; sqlite_errorcode={code}"
    return name


def main():
    global DB, BRIDGE
    if not VK_TOKEN:
        log("fatal", "VK_TOKEN не задан — укажите vk_token в настройках аддона")
        return 1

    api = VkApi(VK_TOKEN)
    bridge_threads = []
    bridge_enabled = BRIDGE_ENABLED
    if bridge_enabled:
        try:
            group_id = int(os.environ.get("BRIDGE_GROUP_ID", ""))
            if group_id < 0:
                raise ValueError
        except ValueError:
            log("fatal", "Private bridge BRIDGE_GROUP_ID must be a positive integer; startup refused")
            return 1
        if group_id == 0:
            bridge_enabled = False
            log("warning", "Private bridge disabled: BRIDGE_GROUP_ID is zero; "
                "no bridge messages will be sent")
    if bridge_enabled:
        if not API_TOKEN.strip():
            log("fatal", "Private bridge API_TOKEN is required; startup refused")
            return 1
        identities = {}
        for field in ("BRIDGE_USER_ID", "BRIDGE_GROUP_ID"):
            try:
                value = int(os.environ.get(field, "0"))
                if value <= 0:
                    raise ValueError
            except ValueError:
                log("fatal", f"Private bridge {field} must be a positive integer; startup refused")
                return 1
            identities[field] = value
        stage = "storage initialization"
        store = None
        try:
            store = BridgeStore(os.path.join(DATA_DIR, "bridge.db"))
            stage = "service initialization"
            BRIDGE = Bridge(store, api, user_id=identities["BRIDGE_USER_ID"],
                            group_id=identities["BRIDGE_GROUP_ID"], stop=STOP, logger=log)
        except Exception as error:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass  # Preserve the original safe diagnostic, not a close traceback.
            log("fatal", f"Private bridge {stage} failed ({_safe_startup_error(error)}); startup refused")
            return 1
    DB = QueueDB(DB_PATH)
    try:
        me = api.call("users.get")[0]
        log("info", f"VK-токен действителен, бот: {me.get('first_name')} {me.get('last_name')} (id {me.get('id')})")
    except Exception:
        log("error", "Проверка токена VK не удалась")

    if BRIDGE is not None:
        for name, target in (("bridge-delivery", BRIDGE.worker), ("bridge-long-poll", BRIDGE.long_poll)):
            thread = threading.Thread(target=target, daemon=True, name=name)
            bridge_threads.append(thread)
            thread.start()
    for i in range(WORKERS):
        threading.Thread(target=worker, args=(api,), daemon=True, name=f"worker-{i}").start()
    log("info", f"Запущено воркеров: {WORKERS}, порт API: {API_PORT}")

    server = ThreadingHTTPServer(("0.0.0.0", API_PORT), Handler)

    def _stop(signum, frame):
        log("info", f"Получен сигнал {signum} — останавливаемся")
        STOP.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        STOP.set()
    finally:
        STOP.set()
        server.server_close()
        for thread in bridge_threads:
            thread.join(timeout=35)
        if BRIDGE is not None and not any(thread.is_alive() for thread in bridge_threads):
            BRIDGE.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
