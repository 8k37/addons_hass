#!/usr/bin/env python3
"""Ingress-реверс-прокси для веб-панели agentgateway.

Home Assistant Ingress проксирует /api/hassio_ingress/<token>/... на этот порт,
предварительно отрезав префикс, и передаёт исходный префикс в заголовке
X-Ingress-Path. Панель agentgateway при этом строит абсолютные пути от
<base href="/ui/">, поэтому без рерайта ассеты не загружаются.

Прокси перенаправляет запросы на шлюз (127.0.0.1:<upstream>) и:
- переписывает <base href="..."> в HTML, добавляя ingress-префикс;
- переписывает Location у редиректов;
- стримит остальные ответы как есть (включая SSE /api/logs/tail).

Без заголовка X-Ingress-Path (прямой доступ к порту) работает как
прозрачный прокси — ничего не переписывает.
"""

import http.client
import os
import re
import socket
import sys
import threading

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("INGRESS_UPSTREAM_HOST", "127.0.0.1")
UPSTREAM_PORT = int(os.environ.get("INGRESS_UPSTREAM_PORT", "4000"))
LISTEN_HOST = os.environ.get("INGRESS_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("INGRESS_LISTEN_PORT", "4010"))
CHUNK = 65536

# Заголовки, которые нельзя передавать насквозь (hop-by-hop / пересчитываем сами)
DROP_REQUEST_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "te",
    "upgrade",
    "accept-encoding",  # просим identity, чтобы уметь переписывать HTML
}
DROP_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "content-encoding",  # upstream всегда отвечает identity (см. выше)
}


def log(msg: str) -> None:
    print(f"[ingress-proxy] {msg}", file=sys.stderr, flush=True)


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "agentgateway-ingress/1.0"

    def log_message(self, fmt, *args):  # шум в логи аддона не пишем
        pass

    # ------------------------------------------------------------------ utils

    def _ingress_prefix(self) -> str:
        prefix = self.headers.get("X-Ingress-Path") or self.headers.get(
            "X-Forwarded-Prefix"
        ) or ""
        prefix = prefix.strip()
        if prefix and not prefix.startswith("/"):
            prefix = "/" + prefix
        return prefix.rstrip("/")  # без хвостового слэша

    def _upstream_headers(self) -> dict:
        headers = {}
        for name, value in self.headers.items():
            if name.lower() in DROP_REQUEST_HEADERS:
                continue
            headers[name] = value
        headers["Accept-Encoding"] = "identity"
        headers["Connection"] = "close"
        return headers

    def _read_body(self):
        length = self.headers.get("Content-Length")
        if length:
            try:
                return self.rfile.read(int(length))
            except (ValueError, OSError):
                return None
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            # на практике ingress шлёт Content-Length; на всякий случай — читаем чанки
            body = b""
            while True:
                line = self.rfile.readline(65536).strip()
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline(65536)
                    break
                body += self.rfile.read(size)
                self.rfile.readline(65536)
            return body
        return b""

    # --------------------------------------------------------------- handlers

    def _proxy(self):
        prefix = self._ingress_prefix()
        body = self._read_body()
        if body is None:
            self.send_error(400, "Bad request body")
            return

        is_ws = (
            "upgrade" in (self.headers.get("Connection") or "").lower()
            and (self.headers.get("Upgrade") or "").lower() == "websocket"
        )
        if is_ws:
            self._proxy_websocket()
            return

        try:
            conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=None)
            conn.request(self.command, self.path, body=body, headers=self._upstream_headers())
            resp = conn.getresponse()
        except OSError as err:
            log(f"upstream error: {err}")
            self.send_error(502, "agentgateway is not reachable")
            return

        resp_headers = resp.getheaders()
        resp_headers_l = {k.lower(): v for k, v in resp_headers}
        ctype = resp_headers_l.get("content-type", "")
        status = resp.status

        out_headers = []
        location = None
        for name, value in resp_headers:
            ln = name.lower()
            if ln in DROP_RESPONSE_HEADERS or ln == "content-length":
                continue
            if ln == "location" and prefix and value.startswith("/") and not value.startswith(prefix):
                value = prefix + value
                location = value
            out_headers.append((name, value))

        # HTML — буферизуем и переписываем <base href>
        if prefix and "text/html" in ctype and self.command != "HEAD":
            raw = resp.read()
            conn.close()
            text = raw.decode("utf-8", "replace")
            text = re.sub(
                r'(<base\s+href=")(/[^"]*)(")',
                lambda m: f"{m.group(1)}{prefix}{m.group(2)}{m.group(3)}",
                text,
                count=1,
            )
            data = text.encode("utf-8")
            self._send_headers(status, out_headers + [("Content-Length", str(len(data)))])
            if self.command != "HEAD":
                self.wfile.write(data)
            return

        # Всё остальное — стримим
        clen = resp_headers_l.get("content-length")
        if clen is not None:
            self._send_headers(status, out_headers + [("Content-Length", clen)])
        else:
            # длина неизвестна (SSE/чанки) — закрываем соединение в конце
            self._send_headers(status, out_headers + [("Connection", "close")])
            self.close_connection = True
        try:
            if self.command != "HEAD":
                while True:
                    # read1: не ждём заполнения буфера — важно для SSE-стримов
                    chunk = resp.read1(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
        finally:
            conn.close()

    def _send_headers(self, status, headers):
        try:
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # WebSocket: туннелируем сырые сокеты в обе стороны (панель WS не использует,
    # но пусть работает на всякий случай)
    def _proxy_websocket(self):
        prefix = self._ingress_prefix()
        try:
            up = socket.create_connection((UPSTREAM_HOST, UPSTREAM_PORT), timeout=10)
        except OSError:
            self.send_error(502, "agentgateway is not reachable")
            return
        try:
            lines = [f"{self.command} {self.path} HTTP/1.1"]
            for name, value in self.headers.items():
                if name.lower() in ("host",):
                    continue
                lines.append(f"{name}: {value}")
            lines.append(f"Host: {UPSTREAM_HOST}:{UPSTREAM_PORT}")
            raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
            up.sendall(raw)
            # снять заголовки ответа 101
            buf = b""
            while b"\r\n\r\n" not in buf:
                part = up.recv(CHUNK)
                if not part:
                    return
                buf += part
            head, rest = buf.split(b"\r\n\r\n", 1)
            self.connection.sendall(head + b"\r\n\r\n" + rest)

            down = self.connection

            def pump(src, dst):
                try:
                    while True:
                        data = src.recv(CHUNK)
                        if not data:
                            break
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t1 = threading.Thread(target=pump, args=(down, up), daemon=True)
            t2 = threading.Thread(target=pump, args=(up, down), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        finally:
            try:
                up.close()
            except OSError:
                pass
            self.close_connection = True

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy
    do_OPTIONS = _proxy
    do_HEAD = _proxy


def main() -> None:
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ProxyHandler)
    server.daemon_threads = True
    log(f"listening on {LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM_HOST}:{UPSTREAM_PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
