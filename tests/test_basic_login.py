"""The browser's login in front of the dev web server and of what a tunnel publishes.
Run: python -m unittest discover tests"""
import base64
import http.client
import importlib.util
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rpicore.core import basic_auth as BA            # noqa: E402
from rpicore.modules.base import ModuleStatus        # noqa: E402
from rpicore.modules.dev import module as DV         # noqa: E402
from rpicore.modules.tunnel import module as TU      # noqa: E402

NAME, PW = "Zoë", "dlouhé heslo: 1"


def setUpModule():
    global _slow
    _slow = BA.ROUNDS, BA.WRONG_DELAY
    BA.ROUNDS, BA.WRONG_DELAY = 1000, 0.01


def tearDownModule():
    BA.ROUNDS, BA.WRONG_DELAY = _slow


def basic(name=NAME, pw=PW) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{pw}".encode()).decode()}


def ask(port, path="/", method="GET", body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(method, path, body, headers or {})
        r = c.getresponse()
        return r.status, r.read(), r.headers
    finally:
        c.close()


class Bus:
    """Like the real one where the modules need it: settings of the panel."""
    def __init__(self): self.events = []

    def emit(self, name, data=None):
        self.events.append((name, data))
        if name == "_core.get_setting" and data["module"] == "webui":
            data["value"] = 8888 if data["key"] == "port" else data["default"]

    def on(self, *a): pass


class Login(unittest.TestCase):
    def test_who_gets_in(self):
        users = [BA.new_login(f" {NAME} ", PW)]
        a = BA.BasicAuth(lambda: users)
        good = basic()["Authorization"]
        self.assertTrue(a.ok(good)); self.assertTrue(a.ok(good.replace("Basic", "basic")))
        for bad in (None, "", "Basic", "Basic ???", "Bearer x", "Basic " + base64.b64encode(b"\xff:x").decode(), "Basic " + base64.b64encode(b"nocolon").decode(),
                    basic(pw="")["Authorization"], basic(pw=PW + "x")["Authorization"], basic("other")["Authorization"], basic("")["Authorization"]):
            self.assertFalse(a.ok(bad), bad)
        with mock.patch.object(BA, "verify_password", side_effect=AssertionError("the slow check only once")):
            self.assertTrue(a.ok(good))
        users[:] = [BA.new_login(NAME, "another password")]
        self.assertFalse(a.ok(good), "the old password ends at once")
        users.clear(); self.assertFalse(a.ok(good))
        for bad in (("", PW), ("a:b", PW), ("a\nb", PW), (NAME, "short"), (NAME, None)):
            self.assertRaises(ValueError, BA.new_login, *bad)


class Dev(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "index.html").write_text("<img src=pic.png>"); (self.dir / "pic.png").write_bytes(b"PNG" * 50000)
        self.bus = Bus()

    def dev(self, **cfg):
        d = DV.DevModule({"http": {"host": "127.0.0.1", "port": 0, "root_dir": str(self.dir), **cfg.pop("http", {})}, "scripts_dir": str(self.dir), **cfg}, self.bus)
        d.log.disabled = True; self.addCleanup(setattr, d.log, "disabled", False)
        d.start(); self.addCleanup(d.stop)
        return d, d._http_server.server_address[1]

    def test_browser_is_asked(self):
        d, port = self.dev()
        code, text, h = ask(port)
        self.assertEqual((code, h["WWW-Authenticate"]), (403, None)); self.assertIn("nemá jméno a heslo", text.decode())
        d.set_login(NAME, PW)
        self.assertEqual(self.bus.events[-1][0], "_core.module_config_changed"); self.assertNotIn(PW, str(self.bus.events))
        for path in ("/", "/pic.png", "/_kv", "/_procs", "/nothing", "/../x"):
            code, _, h = ask(port, path)
            self.assertEqual((code, h["WWW-Authenticate"]), (401, 'Basic realm="RPIcore", charset="UTF-8"'), path)
        self.assertEqual(ask(port, "/x", "POST", b"a")[0], 401)
        # with the login everything is as without it
        self.assertEqual(ask(port, headers=basic())[:2], (200, b"<img src=pic.png>"))
        self.assertEqual(ask(port, "/pic.png", headers=basic())[1], b"PNG" * 50000)
        self.assertEqual([ask(port, p, headers=basic())[0] for p in ("/_kv", "/_procs", "/nothing")], [200, 200, 404])
        d._config["http"]["auth"]["enabled"] = False
        self.assertEqual(ask(port)[0], 200)
        d.set_login(NAME, PW); self.assertEqual(ask(port)[0], 200, "a new password doesn't turn the login on")

    def test_webhook(self):
        d, port = self.dev(webhook={"enabled": True})
        d.set_login(NAME, PW)
        self.assertEqual(ask(port, "/webhook", "POST", b"{}")[0], 401)
        self.assertEqual(ask(port, "/webhook", "POST", b"{}", basic())[0], 200)
        d._config["webhook"]["secret"] = "s"                     # GitHub signs it and can't answer a question
        self.assertEqual(ask(port, "/webhook", "POST", b"{}")[0], 403)
        import hashlib, hmac
        sig = {"X-Hub-Signature-256": "sha256=" + hmac.new(b"s", b"{}", hashlib.sha256).hexdigest()}
        self.assertEqual(ask(port, "/webhook", "POST", b"{}", sig)[0], 200)


class Service(BaseHTTPRequestHandler):
    """What is behind the tunnel: says what it got."""
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass

    def do_GET(self):
        self.server.seen.append(self.headers)
        if self.headers.get("Upgrade"):
            self.connection.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            self.connection.sendall(self.connection.recv(100).upper()); self.close_connection = True
            return
        if self.path == "/stream":
            self.send_response(200); self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            self.wfile.write(b"3\r\none\r\n"); self.server.go.wait(5); self.wfile.write(b"3\r\ntwo\r\n0\r\n\r\n")
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"hello"
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.send_header("Set-Cookie", "a=1"); self.send_header("Set-Cookie", "b=2")
        self.end_headers(); self.wfile.write(body)
    do_POST = do_PROPFIND = do_GET


class Tunnel(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Service); self.srv.seen, self.srv.go = [], threading.Event()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close); self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]

    def tunnel(self, **cfg):
        t = TU.TunnelModule(cfg, Bus()); t.log = mock.Mock(); self.addCleanup(t.stop)
        return t

    def test_login_of_the_tunnel(self):
        t = self.tunnel()
        self.assertRaisesRegex(RuntimeError, "Nastav pro tunel jméno a heslo", t._way_to, self.port)
        self.assertEqual((t._way_to(8888), t._doors), (8888, {}), "the panel has its own")
        t.set_login(NAME, PW); door = t._way_to(self.port)
        self.assertEqual(t._way_to(self.port), door)
        code, _, h = ask(door); self.assertEqual((code, h["WWW-Authenticate"][:5]), (401, "Basic")); self.assertEqual(self.srv.seen, [])
        code, body, h = ask(door, headers={**basic(), "X-Forwarded-For": "203.0.113.9", "Host": "x.example", "Cookie": "c=1"})
        self.assertEqual((code, body, h.get_all("Set-Cookie")), (200, b"hello", ["a=1", "b=2"]))
        got = self.srv.seen[-1]
        self.assertEqual((got["Authorization"], got["X-Forwarded-For"], got["Host"], got["Cookie"]), (None, "203.0.113.9", "x.example", "c=1"))
        big = bytes(range(256)) * 8000
        self.assertEqual(ask(door, "/up", "POST", big, basic())[1], big)
        self.assertEqual(ask(door, "/", "PROPFIND", headers=basic())[0], 200)
        t._config["auth"]["enabled"] = False                                                     # holds at once
        self.assertEqual(ask(door, headers={"Authorization": "Bearer mine"})[0], 200); self.assertEqual(self.srv.seen[-1]["Authorization"], "Bearer mine")
        self.srv.shutdown(); self.srv.server_close()
        self.assertEqual(ask(door)[0], 502)
        t.stop(); self.assertRaises(OSError, ask, door)

    def raw(self, port, text: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), 5) as s:
            s.sendall(text); out = b""
            while data := s.recv(65536): out += data
        return out

    def test_nothing_slips_past_the_login(self):
        t = self.tunnel(); t.set_login(NAME, PW); door = t._way_to(self.port)
        key = f"Authorization: {basic()['Authorization']}\r\n".encode()
        for head in (b"Transfer-Encoding: chunked\r\n", b"Content-Length: 1\r\nContent-Length: 2\r\n", b"Content-Length: -1\r\n", b"Content-Length: +1\r\n", b"X: a\r\n b\r\n"):
            self.assertRegex(self.raw(door, b"POST / HTTP/1.1\r\n" + key + head + b"\r\n"), rb"^HTTP/1.0 4(00|11) ", head)
        self.assertEqual(self.srv.seen, [])
        two = b"GET / HTTP/1.1\r\nHost: a\r\n"
        self.assertEqual(self.raw(door, two + key + b"\r\n" + two + b"\r\n").count(b"HTTP/1."), 1)
        self.assertEqual(len(self.srv.seen), 1, "the second request in the same connection never gets there")

    def test_streams_and_websockets(self):
        t = self.tunnel(); t.set_login(NAME, PW); door = t._way_to(self.port)
        c = http.client.HTTPConnection("127.0.0.1", door, timeout=5); self.addCleanup(c.close)
        c.request("GET", "/stream", headers=basic()); r = c.getresponse()
        self.assertEqual(r.read(3), b"one"); self.srv.go.set(); self.assertEqual(r.read(), b"two")
        up = b"GET /ws HTTP/1.1\r\nHost: a\r\nConnection: keep-alive, Upgrade\r\nUpgrade: websocket\r\n"
        self.assertIn(b" 401 ", self.raw(door, up + b"\r\n"))
        with socket.create_connection(("127.0.0.1", door), 5) as s:
            s.sendall(up + f"Authorization: {basic()['Authorization']}\r\n\r\n".encode()); self.assertIn(b" 101 ", s.recv(1000))
            s.sendall(b"ping"); self.assertEqual(s.recv(100), b"PING")

    def test_visitor_of_bore_is_never_at_home(self):
        t = self.tunnel(backend="bore")
        door = t._way_to(8888, anonymous=True); self.assertNotEqual(door, 8888); self.assertFalse(t._asks(8888))
        t._doors[8888].RequestHandlerClass.port = self.port
        self.assertEqual(ask(door, headers={"X-Forwarded-For": "192.168.1.5", "X-Forwarded-Host": "a", "X-Real-IP": "10.0.0.1", "X-RPIcore-CLI": "t", "Forwarded": "for=10.0.0.1"})[0], 200)
        got = self.srv.seen[-1]
        self.assertEqual(got.get_all("X-Forwarded-For"), ["192.0.2.1"])
        self.assertEqual([got[k] for k in ("X-Forwarded-Host", "X-Real-IP", "X-RPIcore-CLI", "Forwarded")], [None] * 4)

    def test_every_kind_of_tunnel_leads_to_the_login(self):
        ran, over = [], threading.Event(); self.addCleanup(over.set)
        def output():
            yield "https://a.trycloudflare.com\n"
            over.wait(20)
        def popen(args, **k):
            ran.append(args); return mock.Mock(stdout=output(), poll=lambda: None, wait=lambda *a, **k: 0)
        home = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, home, True)
        with mock.patch.object(TU.subprocess, "Popen", popen), mock.patch.object(TU.shutil, "which", return_value="/x"), \
                mock.patch.object(TU.TunnelModule, "_watch_ngrok_url"):
            for cfg in ({"backend": "ngrok", "ngrok": {"port": self.port}}, {"backend": "bore", "bore": {"port": self.port}},
                        {"cloudflare": {"tunnel_id": "1", "config_path": str(home / "c.yml")}}):
                self.assertRaisesRegex(RuntimeError, "jméno a heslo", self.tunnel(**cfg).start)
            self.assertRaisesRegex(RuntimeError, "jméno a heslo", self.tunnel().quick_tunnel, self.port)
            self.assertEqual(ran, [])
            for backend, at in (("ngrok", 2), ("bore", 2)):
                t = self.tunnel(backend=backend, **{backend: {"port": self.port}}); t.set_login(NAME, PW); t.start()
                self.assertEqual(ran[-1][at], str(t._doors[self.port].port))
            t = self.tunnel(); t.set_login(NAME, PW); t.quick_tunnel(self.port)
            self.assertEqual(ran[-1][-1], f"http://localhost:{t._doors[self.port].port}")
            t.quick_tunnel(8888); self.assertEqual((ran[-1][-1], t._doors), ("http://localhost:8888", {}))

    @unittest.skipIf(importlib.util.find_spec("yaml") is None, "needs PyYAML")
    def test_rules_for_cloudflared(self):
        import yaml
        home = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, home, True)
        cf = {"tunnel_id": "1", "domain": "a.example", "config_path": str(home / "c.yml"), "routes": [{"service": "p", "path": "/", "port": 8888}, {"service": "w", "path": "/w", "port": self.port}],
              "extra_ingress": [{"service": f"http://127.0.0.1:{self.port}"}, {"hostname": "s.example", "service": "ssh://localhost:22"}]}
        t = self.tunnel(cloudflare=cf); t.set_login(NAME, PW)
        read = lambda: (t._write_cf_config(), [r["service"] for r in yaml.safe_load((home / "c.yml").read_text())["ingress"]])[1]
        got = read(); door = f"http://localhost:{t._doors[self.port].port}"
        self.assertEqual(got, [door, "ssh://localhost:22", "http://localhost:8888", door, "http_status:404"])
        self.assertIn("ssh://localhost:22", str(t.log.warning.call_args)); self.assertEqual(cf["extra_ingress"][0]["service"], f"http://127.0.0.1:{self.port}")
        t._config["cloudflare"]["access"] = {"enabled": True, "team": ""}; self.assertEqual(read()[3], door, "without a team Access does nothing")
        t._config["cloudflare"]["access"]["team"] = "x"; self.assertEqual(read(), [door, "ssh://localhost:22", "http://localhost:8888", f"http://localhost:{self.port}", "http_status:404"])
        t._config["auth"]["users"] = []; t._config["cloudflare"]["access"]["enabled"] = False; t._status = ModuleStatus.RUNNING
        self.assertRaisesRegex(RuntimeError, "jméno a heslo", t.add_route, "new", "/new", self.port)
        self.assertEqual(len(t.list_routes()), 2, "a route that would stop the tunnel isn't stored"); t._status = ModuleStatus.STOPPED

    def test_dev_server_asks_only_once(self):
        d = DV.DevModule({"http": {"host": "127.0.0.1", "port": 0, "root_dir": tempfile.mkdtemp()}, "scripts_dir": tempfile.mkdtemp()}, Bus()); d.log.disabled = True
        self.addCleanup(setattr, d.log, "disabled", False); d.start(); self.addCleanup(d.stop)
        port = d._http_server.server_address[1]; d.set_login("dev", "password of dev")
        t = self.tunnel(); door = t._way_to(port)                        # no login of the tunnel is needed
        self.assertEqual([ask(door)[0], ask(door, headers=basic())[0], ask(door, headers=basic("dev", "password of dev"))[0]], [401, 401, 200])
        t.set_login(NAME, PW); d._config["http"]["auth"]["enabled"] = False             # now the tunnel has to ask
        self.assertEqual([ask(door)[0], ask(door, headers=basic())[0]], [401, 200])
        d.stop(); self.assertNotIn(port, BA.OWN_LOGIN); self.assertTrue(t._asks(port), "something else may listen there now")


if __name__ == "__main__":
    unittest.main()
