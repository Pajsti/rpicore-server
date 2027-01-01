"""
What a tunnel leads to instead of the service itself: a small proxy on loopback that asks for a name and password.

  browser → Cloudflare / ngrok / bore → program of the tunnel on the Pi → Door → 127.0.0.1:<port of the service>

The answer goes through byte by byte, so a page behind it works as without it: streams, downloads, websockets.
"""
from __future__ import annotations

import re
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import Callable

from rpicore.core.basic_auth import BasicAuth, let_in, read_short_body, say
from rpicore.core.http_server import BoundedServer

OUTSIDE = "192.0.2.1"        # "somebody on the internet" for a tunnel that doesn't say who it is
_HOP = {"connection", "keep-alive", "proxy-authorization", "proxy-connection", "expect"}
_WHO = ("x-forwarded-", "x-rpicore-")


class _Handler(BaseHTTPRequestHandler):
    port = 0                                       # of the service
    auth: BasicAuth = None
    asks: Callable[[], bool] = None
    anonymous = False                              # raw TCP: everything about the visitor is made up by the visitor
    timeout = 60

    def log_message(self, *a): pass

    def version_string(self): return "rpicore"

    def __getattr__(self, name: str):
        if name.startswith("do_"):                 # any method, the service decides
            return self._handle
        raise AttributeError(name)

    def _handle(self):
        sizes = self.headers.get_all("Content-Length", [])
        if (self.request_version == "HTTP/0.9" or len(sizes) > 1 or not all(s.isascii() and s.isdigit() for s in sizes)
                or not re.fullmatch(r"[\x21-\x7e]+", self.path)):
            return say(self, 400, "Bad request")
        if self.headers.get("Transfer-Encoding"):
            return say(self, 411, "Content-Length")
        asked = self.asks()
        if asked and not let_in(self, self.auth):
            return
        ws = "websocket" in self.headers.get("Upgrade", "").lower()
        named = {x.strip().lower() for x in ",".join(self.headers.get_all("Connection", [])).split(",")}
        drop = _HOP | (named - {"upgrade"} if ws else named | {"upgrade"}) | ({"authorization"} if asked else set())
        lines = [f"{self.command} {self.path} {self.request_version}"]
        for k, v in self.headers.items():
            low = k.lower()
            if low in drop - {"content-length", "host"} or self.anonymous and (low.startswith(_WHO) or low in ("forwarded", "x-real-ip")):
                continue
            if re.search(r"[\r\n\0]", k + v):
                return say(self, 400, "Bad request")
            lines.append(f"{k}: {v}")
        if self.anonymous:
            lines.append(f"X-Forwarded-For: {OUTSIDE}")
        lines.append("Connection: " + ("Upgrade" if ws else "close"))
        self.close_connection = True
        try:
            up = socket.create_connection(("127.0.0.1", self.port), 8)
        except OSError:
            read_short_body(self)
            return say(self, 502, "Služba na RPi neběží. / The service on the Pi isn't running.")
        with up:
            try:
                up.settimeout(300)
                up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
                left = int(sizes[0]) if sizes else 0
                while left > 0:
                    data = self.rfile.read1(min(left, 65536))
                    if not data:
                        return                     # the visitor went away in the middle of an upload
                    up.sendall(data)
                    left -= len(data)
                data = up.recv(65536)
                both = ws and re.match(rb"HTTP/1\.1 101\b", data)
                while data:
                    self.wfile.write(data)
                    if both:
                        return self._both_ways(up)
                    data = up.recv(65536)
            except (OSError, ValueError):
                pass                               # one side has hung up

    def _both_ways(self, up: socket.socket):
        self.wfile.flush()
        pair, last = {up: self.connection, self.connection: up}, time.monotonic()
        while time.monotonic() - last < 3600 and not self.server.closing.is_set():
            for s in select.select(list(pair), [], [], 15)[0]:
                data = s.recv(65536)
                if not data:
                    return
                pair[s].sendall(data)
                last = time.monotonic()


class Door(BoundedServer):
    """*asks* says for every request whether the login is wanted now."""
    max_connections = max_tunnelled = 32

    def __init__(self, port: int, auth: BasicAuth, asks: Callable[[], bool], anonymous: bool = False):
        self.closing = threading.Event()
        super().__init__(("127.0.0.1", 0), type("Handler", (_Handler,), {
            "port": port, "auth": auth, "asks": staticmethod(asks), "anonymous": anonymous}))
        threading.Thread(target=self.serve_forever, daemon=True, name=f"tunnel-door-{port}").start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def close(self) -> None:
        self.closing.set()
        self.shutdown()
        self.server_close()
