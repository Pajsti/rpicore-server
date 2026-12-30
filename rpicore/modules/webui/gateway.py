"""
Gateway for the internet: the start page, Pi-hole and WLED behind one login
==========================================================================
Tailscale Funnel publishes these two loopback ports (scripts/mytail):

  https://<name>:443    → 127.0.0.1:<gateway_port>      start page + Pi-hole (/admin, /api)
  https://<name>:10000  → 127.0.0.1:<gateway_port + 1>  WLED, forwarded over the home network

RPIcore itself stays on 8443 with its own login: a session made here is not valid there. WLED has a port
of its own because it expects to live at "/", and so that its page is a different origin than Pi-hole.
Devices at home (LAN, Tailscale) aren't asked; they normally use Pi-hole and WLED directly anyway.
"""
from __future__ import annotations
import html as _html, http.client, re, select, socket, threading, time
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote, urlparse

from rpicore.modules.webui import module as W

COOKIE   = "__Host-rpicore_gate"         # the prefix: https only, never set by another host
MAX_BODY = 32 * 1024 * 1024              # Pi-hole backup, WLED firmware
_PUBLIC_PORT = {"rpicore": 8443, "wled": 10000}
_OWN_COOKIES = (COOKIE, W.COOKIE_NAME)
# Not passed on: connection handling, who the visitor is, and our own credentials
_DROP_REQ = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
             "transfer-encoding", "upgrade", "host", "content-length", "cookie", "origin", "referer", "forwarded", "x-real-ip"}
_DROP_RES = {"connection", "keep-alive", "transfer-encoding", "upgrade", "trailer", "server", "date", "set-cookie"}
_WLED_SLOTS = threading.BoundedSemaphore(4)      # the ESP can serve only a few requests at once


class _GateServer(W._Server):
    max_connections = max_tunnelled = 24


class _Gate(BaseHTTPRequestHandler):
    webui: "W.WebuiModule" = None
    target = "portal"                    # or "wled"
    _unread = True                       # the request body is still waiting
    protocol_version = "HTTP/1.0"
    timeout = 60

    version_string = W._H.version_string
    _client_ip     = W._H._client_ip
    _login_free    = W._H._login_free
    _same_origin   = W._H._same_origin
    _login         = W._H._login
    _read_json     = W._H._read_json
    _redirect      = W._H._redirect
    _json          = W._H._json
    _send          = W._H._send

    def log_message(self, *a): pass

    # ── who may in ────────────────────────────────────────────────────────────

    def _session(self) -> str:
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k.strip() == COOKIE:
                return v.strip()
        return ""

    def _allowed(self) -> bool:
        return self._login_free() or W._gate_store.valid(self._session())

    def _handle(self):
        if not re.fullmatch(r"/[\x21-\x7e]*", self.path):
            return self._refuse(400, "Bad request")
        path = urlparse(self.path).path if not self.path.startswith("//") else "/"
        if self.target == "wled" and not self._upstream():
            return self._refuse(404, "WLED")
        ws = "websocket" in self.headers.get("Upgrade", "").lower()
        if (self.command not in ("GET", "HEAD") or ws) and not self._same_origin():
            return self._refuse(403, "Požadavek z cizí stránky odmítnut")

        if path == "/gate/login":
            return self._do_login() if self.command == "POST" else self._login_page()
        if path == "/gate/logout" and self.command == "POST":
            W._gate_store.revoke(self._session())
            return self._cookie_answer("", 0)
        ok = self._allowed()
        if path in W._ICON_FILES and (self.target == "portal" or not ok):
            data = W._icon_bytes(path)
            return self._send(200, W._ICON_FILES[path][1], data, cache=True) if data else self._refuse(404, "Not found")
        if not ok:
            if self.command != "GET" or ws or "text/html" not in self.headers.get("Accept", ""):
                return self._refuse(401, "unauthorized")
            return self._redirect(f"/gate/login?next={quote(path)}")

        if self.target == "portal":
            if path == "/":
                return self._send(200, "text/html; charset=utf-8", self._portal().encode(), nocache=True)
            if path.startswith(f"/{W._PORTAL_ICON_DIR}/") and path.split("/", 2)[2] in W._PORTAL_ICONS:
                return self._send(200, "image/png", (W._ICON_DIR / path.split("/")[2]).read_bytes(), cache=True)
            if path.split("/")[1] not in ("admin", "api"):
                return self._refuse(404, "Not found")
        return self._tunnel_ws() if ws and self.target == "wled" else self._proxy()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _handle

    def _refuse(self, code: int, text: str):
        # read a short body first, or the client may see a reset instead of the answer
        size = self.headers.get("Content-Length", "")
        if self._unread and size.isascii() and size.isdigit() and int(size) <= 65536:
            self.rfile.read(int(size))
        self._json({"ok": False, "error": text}, code)

    # ── own pages ─────────────────────────────────────────────────────────────

    def _login_page(self):
        html = (W._LOGIN_HTML.replace("'/api/login'", "'/gate/login'").replace("let dest='/rpicore'", "let dest='/'")
                .replace("Zadej heslo k ovládacímu panelu.",
                         "Zadej heslo pro vstup na rozcestník, do Pi-hole a WLED." if self.webui.gateway_has_password()
                         else "Zadej heslo RPIcore pro vstup na rozcestník, do Pi-hole a WLED.")
                .replace("<!--ICON_LINKS-->", W._ICON_LINKS))
        html = (html.replace("<!--LANG_CSS-->", W._LANG_BTN_CSS).replace("<!--LANG_BTN-->", W._LANG_BTN)
                    .replace("<!--I18N-->", W._i18n_scripts(html)))
        self._send(200, "text/html; charset=utf-8", html.encode(), nocache=True)

    def _do_login(self):
        try:
            if int(self.headers.get("Content-Length", 0) or 0) > 4096:
                raise ValueError
            self._unread = False
            body = self._read_json()
        except (ValueError, RecursionError):
            return self._refuse(400, "invalid JSON")
        result = self._login(body, W._gate_store)
        if result:
            self._cookie_answer(result["token"], W.SESSION_LONG if result.get("remember") else -1)

    def _cookie_answer(self, token: str, max_age: int):
        age = f"Max-Age={max_age}; " if max_age >= 0 else ""
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", f"{COOKIE}={token}; {age}Secure; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        self.wfile.write(body)

    def _portal(self) -> str:
        host = W._hostname(self.headers.get("Host", ""))
        html = W._portal_html(host, f"https://{host}:{_PUBLIC_PORT['rpicore']}/rpicore",
                              "/admin/" if W._pihole_installed() else "",
                              f"https://{host}:{_PUBLIC_PORT['wled']}/" if self._wled() else "")
        out = ('  <p style="text-align:center;margin-top:24px"><button type="button" style="font:inherit;font-size:14px;color:var(--muted);'
               'background:none;border:var(--bw) solid var(--line);border-radius:10px;padding:8px 18px;cursor:pointer" '
               "onclick=\"fetch('/gate/logout',{method:'POST'}).then(()=>location.reload())\">Odhlásit</button></p>\n")
        end = '</div>\n<script src="/rpicore-portal.js"></script>'
        html = html.replace(end, ("" if self._login_free() else out) + "</div>")
        return html.replace("<!--I18N-->", W._i18n_scripts(html))

    # ── forwarding ────────────────────────────────────────────────────────────

    def _upstream(self) -> tuple[str, int] | None:
        if self.target == "portal":
            return "127.0.0.1", 80
        return self._wled()

    def _wled(self) -> tuple[str, int] | None:
        try:
            u = urlparse(self.webui.wled_url())
            return (u.hostname, u.port or 80) if u.scheme == "http" and u.hostname else None
        except ValueError:
            return None

    def _forward_headers(self) -> list[tuple[str, str]]:
        named = {x.strip().lower() for x in ",".join(self.headers.get_all("Connection", [])).split(",")}
        out = [(k, v) for k, v in self.headers.items()
               if k.lower() not in _DROP_REQ | named and not k.lower().startswith(("x-forwarded-", "tailscale-", "x-rpicore-"))]
        if self.target == "portal":          # Pi-hole's own session; WLED gets no cookie at all
            keep = [c.strip() for c in self.headers.get("Cookie", "").split(";")
                    if c.strip() and c.strip().partition("=")[0].strip() not in _OWN_COOKIES]
            if keep:
                out.append(("Cookie", "; ".join(keep)))
        return out

    def _down(self):
        name = "WLED" if self.target == "wled" else "Pi-hole"
        page = ("<!DOCTYPE html><html lang=\"cs\"><meta charset=\"UTF-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                f"<title>{name}</title><body style=\"font:16px system-ui;display:grid;place-items:center;height:90vh;text-align:center\">"
                f"<div><h2>{name} neodpovídá</h2><p>Je zapnutý a připojený k síti?</p></div></body></html>")
        self._send(502, "text/html; charset=utf-8", page.replace("<title>", W._i18n_scripts(page) + "<title>").encode(), nocache=True)

    def _proxy(self):
        try:
            size = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            size = -1
        if self.headers.get("Transfer-Encoding") or size < 0:
            return self._refuse(411, "Content-Length")
        if size > MAX_BODY:
            return self._refuse(413, "too large")
        slot = self.target == "wled"
        if slot and not _WLED_SLOTS.acquire(timeout=20):
            return self._down()
        host, port = self._upstream()
        conn = http.client.HTTPConnection(host, port, timeout=8)
        started = False
        try:
            conn.connect()
            conn.sock.settimeout(120)            # Pi-hole's gravity update writes its progress slowly
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", host if port == 80 else f"{host}:{port}")
            for k, v in self._forward_headers():
                conn.putheader(k, v)
            if size or self.command in ("POST", "PUT", "PATCH"):
                conn.putheader("Content-Length", str(size))
            conn.putheader("Connection", "close")
            conn.endheaders()
            self._unread = False
            while size > 0:
                chunk = self.rfile.read(min(size, 65536))
                if not chunk:
                    return                       # the visitor went away in the middle of an upload
                conn.send(chunk)
                size -= len(chunk)
            r = conn.getresponse()
            started = True
            self._answer(r)
        except ValueError:                       # a header that must not be passed on
            if not started:
                self._refuse(400, "Bad request")
        except (OSError, http.client.HTTPException):
            if not started:
                self._down()
        finally:
            conn.close()
            if slot:
                _WLED_SLOTS.release()

    def _answer(self, r: http.client.HTTPResponse):
        own = f"http://{self._upstream()[0]}"
        self.send_response(r.status, r.reason)
        for k, v in r.getheaders():
            low = k.lower()
            if low in _DROP_RES or low.startswith("access-control-"):    # WLED allows every page to read it
                continue
            if low == "location" and (v == own or v.startswith(own + "/")):
                v = v[len(own):] or "/"
            self.send_header(k, v)
        if self.target == "portal":
            for c in r.headers.get_all("Set-Cookie", []):
                if c.partition("=")[0].strip() not in _OWN_COOKIES:
                    self.send_header("Set-Cookie", c if "secure" in c.lower() else c.rstrip("; ") + "; Secure")
        self.end_headers()
        if self.command == "HEAD":
            return
        while chunk := r.read1(16384):
            self.wfile.write(chunk)

    def _tunnel_ws(self):
        """WLED's live updates: after the handshake just pass bytes both ways."""
        host, port = self._upstream()
        lines = [f"GET {self.path} HTTP/1.1", f"Host: {host}", "Connection: Upgrade", "Upgrade: websocket"]
        for k in ("Sec-WebSocket-Key", "Sec-WebSocket-Version", "Sec-WebSocket-Protocol", "Sec-WebSocket-Extensions"):
            v = self.headers.get(k)
            if v and re.fullmatch(r"[\x20-\x7e]*", v):
                lines.append(f"{k}: {v}")
        try:
            up = socket.create_connection((host, port), 8)
        except OSError:
            return self._down()
        try:
            up.settimeout(30)
            up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            self.close_connection = True
            pair, last = {up: self.connection, self.connection: up}, time.monotonic()
            while not self.webui._stopping.is_set() and self._allowed() and time.monotonic() - last < 3600:
                for s in select.select(list(pair), [], [], 15)[0]:
                    data = s.recv(16384)
                    if not data:
                        return
                    pair[s].sendall(data)
                    last = time.monotonic()
        except (OSError, ValueError):
            pass
        finally:
            up.close()


def start(webui: "W.WebuiModule") -> list[_GateServer]:
    """Both servers, running. They listen on loopback only, so nothing but Funnel leads here."""
    first, servers = int(webui._config.get("gateway_port") or 8890), []
    try:
        for i, target in enumerate(("portal", "wled")):
            srv = _GateServer(("127.0.0.1", first + i if first else 0), type("G", (_Gate,), {"webui": webui, "target": target}))
            servers.append(srv)
            threading.Thread(target=srv.serve_forever, daemon=True, name=f"webui-gate-{target}").start()
    except OSError:
        for srv in servers:
            srv.shutdown(); srv.server_close()
        raise
    return servers
