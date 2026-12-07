#!/usr/bin/env python3
"""WISMO dashboard bridge — static shell + proxied backend data on 8091.

Listens on 127.0.0.1 by default. To expose it on another interface set
BI_BRIDGE_HOST and BI_BRIDGE_TOKEN; every request must then carry the token
(``Authorization: Bearer <token>``, or the cookie set by opening a page once
with ``?bridge_token=<token>``). Cross-origin reads are only allowed for the
origins listed in BI_BRIDGE_ALLOWED_ORIGINS (comma-separated).
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import socket
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
HOST = os.environ.get("BI_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BI_BRIDGE_PORT", "8091"))
BACKEND = "http://127.0.0.1:8081"
TOKEN = os.environ.get("BI_BRIDGE_TOKEN", "")
ALLOWED_ORIGINS = frozenset(
    o.strip() for o in os.environ.get("BI_BRIDGE_ALLOWED_ORIGINS", "").split(",") if o.strip()
)
TOKEN_COOKIE = "bi_bridge_token"
MAX_BODY_BYTES = 64 * 1024

PAGES = {
    "/": "index.html",
    "/dashboard": "index.html",
    "/bi": "bi.html",
    "/index.html": "index.html",
    "/bi.html": "bi.html",
    "/pilot-metrics.html": "pilot-metrics.html",
    "/portal.html": "portal.html",
    "/rider.html": "rider.html",
    "/background.html": "background.html",
    "/WISMO-Landing.html": "WISMO-Landing.html",
    "/WISMO-Rider.html": "WISMO-Rider.html",
    "/WISMO-Customer-Portal.html": "WISMO-Customer-Portal.html",
    "/WISMO-Background-Systems.html": "WISMO-Background-Systems.html",
    "/WISMO-Platform-Preview-v1.html": "WISMO-Platform-Preview-v1.html",
    "/SCENTS-WISMO-Investor-Showcase.html": "SCENTS-WISMO-Investor-Showcase.html",
}

# Read-only backend routes the dashboards use (backend path after /bi/ is stripped).
BACKEND_GET_ROUTES = frozenset({
    "/track",
    "/queue/status",
    "/queue/depth",
    "/healthz",
    "/api/status",
    "/api/track",
    "/api/orders",
    "/api/incidents",
})


def log(msg: str) -> None:
    print(f"[{datetime.utcnow().isoformat()}Z] {msg}", flush=True)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def backend_proxy(path: str, query: str = "") -> tuple[int, bytes]:
    url = f"{BACKEND}{path}"
    if query:
        url += "?" + query
    req = Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urlopen(req, timeout=10) as res:
            return res.status, res.read()
    except HTTPError as e:
        return e.code, e.read()


class Handler(BaseHTTPRequestHandler):
    server_version = "WISMOBridge"
    sys_version = ""

    def log_message(self, fmt, *args):
        log(fmt % args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "authorization, content-type")
            self.send_header("Vary", "Origin")
        super().end_headers()

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        if not TOKEN:
            return True
        candidates = []
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            candidates.append(auth[len("Bearer "):].strip())
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == TOKEN_COOKIE:
                candidates.append(value)
        candidates.extend(query.get("bridge_token", []))
        return any(hmac.compare_digest(c.encode(), TOKEN.encode()) for c in candidates)

    def _reject_body(self) -> bool:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return False
        try:
            length = int(raw)
        except ValueError:
            self._json(400, {"error": "invalid Content-Length"})
            return True
        if length < 0:
            self._json(400, {"error": "invalid Content-Length"})
            return True
        if length > MAX_BODY_BYTES:
            self._json(413, {"error": "request body too large"})
            return True
        if length:
            self.rfile.read(length)
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_file(self, name: str, set_cookie: bool = False):
        target = ROOT / name
        if not target.is_file():
            self._json(404, {"error": "not found"})
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if set_cookie:
            self.send_header("Set-Cookie", f"{TOKEN_COOKIE}={TOKEN}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def _map_path(path: str) -> str:
        if path.startswith("/bi/"):
            return path[len("/bi"):]
        return path

    def do_GET(self):
        if self._reject_body():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self._authorized(query):
            self._json(401, {"error": "unauthorized"})
            return
        path = parsed.path.rstrip("/") or "/"

        page = PAGES.get(path)
        if page:
            self._serve_file(page, set_cookie=bool(TOKEN) and "bridge_token" in query)
            return
        if path.startswith("/bi/") or path.startswith("/api/"):
            mapped = self._map_path(path)
            if mapped not in BACKEND_GET_ROUTES:
                self._json(404, {"error": "not found"})
                return
            backend_query = "&".join(
                p for p in parsed.query.split("&") if p and not p.startswith("bridge_token=")
            )
            try:
                status, body = backend_proxy(mapped, backend_query)
            except Exception as e:
                log(f"backend error for {mapped}: {e}")
                self._json(502, {"error": "backend unavailable"})
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        self.close_connection = True
        self._json(405, {"error": "method not allowed"})

    def _json(self, status: int, obj):
        data = json.dumps({"ok": status < 400, "data": obj}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


def main() -> None:
    if not _is_loopback(HOST) and not TOKEN:
        raise SystemExit(
            f"Refusing to listen on {HOST}: set BI_BRIDGE_TOKEN to expose the bridge beyond localhost"
        )
    server = _HTTPServer((HOST, PORT), Handler)
    log(f"WISMO dashboard bridge listening on {HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Shutting down")
        server.server_close()


if __name__ == "__main__":
    main()
