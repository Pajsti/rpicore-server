"""The door for the internet to the start page, Pi-hole and WLED. Run: python -m unittest discover tests"""
import http.client, json, re, socket, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_webui_auth as A                                    # noqa: E402  (sets a temporary HOME first)
from rpicore.modules.webui import gateway as G, module as W    # noqa: E402

NET, HOST = "203.0.113.50", "pi.tail-net.ts.net"
PUBLIC = {"X-Forwarded-For": NET, "X-Forwarded-Host": HOST, "Host": HOST, "Tailscale-Funnel-Request": "?1"}
HTML = {"Accept": "text/html"}


class Upstream(BaseHTTPRequestHandler):
    """Pi-hole and WLED in one: tells what it got."""
    seen = []
    def log_message(self, *a): pass
    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        type(self).seen.append((self.command, self.path, self.headers, body))
        if self.headers.get("Upgrade"):
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\nhello ")
            self.wfile.write(self.connection.recv(100).upper())
            return
        self.send_response(302 if self.path.endswith("/go") else 200)
        self.send_header("Set-Cookie", "sid=abc; Path=/; HttpOnly")
        self.send_header("Set-Cookie", "rpicore_sess=evil; Path=/")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Location", "http://127.0.0.1/admin/login" if self.path.endswith("/go") else "x")
        self.end_headers()
        self.wfile.write(b"upstream " * 5000)
    do_POST = do_PUT = do_DELETE = do_GET


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.ui = W.WebuiModule({"password_hash": W._hash_password(A.PW), "gateway_port": 0,
                                "wled_url": f"http://127.0.0.1:{cls.up.server_port}"}, A.Bus())
        cls.ui.log.disabled = True
        cls.config = dict(cls.ui._config)
        cls.orig = G._Gate._upstream
        pi = mock.patch.object(W, "_pihole_installed", lambda: True); pi.start(); cls.addClassCleanup(pi.stop)
        G._Gate._upstream = lambda s: ("127.0.0.1", cls.up.server_port) if s.target == "portal" else cls.orig(s)
        cls.ui._config["gateway_port"] = cls.free_pair()
        cls.gates = G.start(cls.ui)
        cls.portal, cls.wled = (g.server_port for g in cls.gates)

    @staticmethod
    def free_pair():
        for p in range(18890, 19900, 2):
            try:
                for q in (p, p + 1):
                    with socket.socket() as s: s.bind(("127.0.0.1", q))
                return p
            except OSError:
                pass

    @classmethod
    def tearDownClass(cls):
        G._Gate._upstream = cls.orig
        for s in cls.gates + [cls.up]:
            s.shutdown(); s.server_close()

    def setUp(self):
        W._limiter._fails.clear(); W._gate_limiter._fails.clear(); W._store.revoke_all(); W._gate_store.revoke_all(); Upstream.seen.clear()
        self.ui._default_pw = False; self.ui._config.update(self.config, gateway_port=self.ui._config["gateway_port"])
        W._acl._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": []},
                        "192.168.7.10": {"role": "admin", "perms": []}}

    def req(self, port, path, method="GET", body=None, base=PUBLIC, **h):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        for k, v in {**base, **{k.replace("_", "-"): v for k, v in h.items()}}.items():
            c.putheader(k, v)
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        if data is not None:
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse(); r.text = r.read().decode(); c.close()
        return r

    def login(self, port=None, pw=A.PW, **h):
        r = self.req(port or self.portal, "/gate/login", "POST", {"password": pw}, **h)
        return r, (r.headers.get("Set-Cookie") or "").split(";")[0]

    def test_nothing_without_login(self):
        for port in (self.portal, self.wled):
            for path in ("/", "/admin/", "/admin/login", "/api/auth", "/json/state", "/settings", "//admin/", "/gate/../admin/",
                         "/gate/login/../../admin", "/gate/login/", "/GATE/login", "/icon-192.png/../admin/", "/ws"):
                r = self.req(port, path, **HTML)
                self.assertIn(r.status, (302, 401, 404), path)
                if r.status == 302:
                    self.assertTrue(r.headers["Location"].startswith("/gate/login?next=/"), path)
                self.assertEqual(self.req(port, path).status, 401, path)
            for m in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
                self.assertEqual(self.req(port, "/api/auth", m, b"{}").status, 401, m)
            for path in ("http://127.0.0.1/admin/", "admin", "/a\x01b"):
                with self.assertRaises((AssertionError, http.client.HTTPException, ValueError)):
                    self.assertNotEqual(self.req(port, path).status, 400)
        self.assertEqual(Upstream.seen, [])

    def test_forged_home_address_or_session(self):
        for h in ({"Cookie": f"{G.COOKIE}="}, {"Cookie": f"{G.COOKIE}={'0' * 64}"},
                  {"X_Forwarded_For": f"192.168.7.10, {NET}"}, {"X_Forwarded_For": "192.168.7.10"}):
            self.assertEqual(self.req(self.portal, "/admin/", **h).status, 401, h)
        main = W._store.create(True)                         # RPIcore's session doesn't open the gateway …
        self.assertEqual(self.req(self.portal, "/admin/", Cookie=f"rpicore_sess={main}; {G.COOKIE}={main}").status, 401)
        gate = self.login()[1].partition("=")[2]             # … and the other way round
        self.assertFalse(W._store.valid(gate)); self.assertTrue(W._gate_store.valid(gate))

    def test_login_opens_both_ports(self):
        r, cookie = self.login()
        for part in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(part, r.headers["Set-Cookie"])
        page = self.req(self.portal, "/", Cookie=cookie)
        self.assertIn(f"https://{HOST}:8443/rpicore", page.text); self.assertIn(f"https://{HOST}:10000/", page.text)
        self.assertIn("/gate/logout", page.text); self.assertNotIn("rpicore-portal.js", page.text)
        self.assertIn('href="/admin/"', page.text); self.assertNotIn(":8888", page.text)
        self.assertEqual(self.req(self.portal, "/admin/", Cookie=cookie).text, "upstream " * 5000)
        self.assertEqual(self.req(self.wled, "/json/info", Cookie=cookie).status, 200)
        self.assertEqual(self.req(self.portal, "/rpicore-portal.js", Cookie=cookie).status, 404)
        self.assertEqual(self.req(self.portal, "/gate/logout", "POST", b"", Cookie=cookie).status, 200)
        self.assertEqual(self.req(self.wled, "/json/info", Cookie=cookie).status, 401)

    def test_start_page_pictures(self):
        cookie = self.login()[1]
        own = lambda html: {u for u in re.findall(r'(?:src|href)="(/[^"]+\.png)"', html)}
        pics = own(self.req(self.portal, "/", Cookie=cookie).text)
        self.assertIn("/rpicore-icons/wled.png", pics)
        for u in pics:                                          # from the internet RPIcore serves them itself
            c = http.client.HTTPConnection("127.0.0.1", self.portal, timeout=10)
            c.request("GET", u, headers={**PUBLIC, "Cookie": cookie}); r = c.getresponse()
            self.assertEqual((r.status, r.headers["Content-Type"], r.read()[:4]), (200, "image/png", b"\x89PNG"), u); c.close()
        for u in ("/rpicore-icons/../module.py", "/rpicore-icons/x.png", "/rpicore-icons/", "/rpicore-icons"):
            self.assertEqual(self.req(self.portal, u, Cookie=cookie).status, 404, u)
        self.assertEqual(self.req(self.portal, "/rpicore-icons/wled.png").status, 401)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(W, "_PORTAL_ROOT", Path(d)):
            old = Path(d, "admin/img/rpicore/icon-192.png"); old.parent.mkdir(parents=True); old.write_bytes(b"x")
            Path(d, "index.html").write_text("<!-- rpicore-portal v6 --> /admin/img/rpicore/icon-192.png")
            self.ui.create_portal_page(overwrite=False)         # what a start of RPIcore does
            page = Path(d, "index.html").read_text(encoding="utf-8")
            self.assertEqual(len(own(page)), 4)
            for u in own(page):                                 # at home Pi-hole's web server serves them …
                self.assertTrue(Path(d, u[1:]).is_file(), u); self.assertFalse(u.startswith("/admin/"), u)
            self.assertFalse(old.exists())                      # … but nothing of ours is in Pi-hole's own folder

    def test_only_what_exists_is_on_the_start_page(self):
        cookie = self.login()[1]
        tiles = lambda html: set(re.findall(r'class="card (\w+)"', html))
        gate = lambda: tiles(self.req(self.portal, "/", Cookie=cookie).text)
        self.assertEqual(gate(), {"rc", "ph", "wl"})
        cfg = self.ui._config; was = cfg["wled_url"]; self.addCleanup(cfg.update, wled_url=was)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(W, "_PORTAL_ROOT", Path(d)):
            page = Path(d, "index.html"); start = lambda: self.ui.create_portal_page(overwrite=False)
            home = lambda: tiles(page.read_text(encoding="utf-8"))
            self.assertIsNone(self.ui._own_portal()); start()
            self.assertEqual(home(), {"rc", "ph", "wl"}); self.assertIn(was, self.ui._own_portal())
            stamp = page.stat().st_mtime_ns; start()
            self.assertEqual(page.stat().st_mtime_ns, stamp)                       # nothing new = nothing written
            with mock.patch.object(W, "_pihole_installed", lambda: False):
                self.assertEqual(gate(), {"rc", "wl"}); start(); self.assertEqual(home(), {"rc", "wl"})
                cfg["wled_url"] = ""; self.ui._on_config_change({"wled_url": ""})
                self.assertEqual(home(), {"rc"}); self.assertEqual(gate(), {"rc"})
            with mock.patch.object(self.ui, "_get_hostname", lambda: "192.168.7.9"): start()
            with mock.patch.object(self.ui, "_get_hostname", lambda: "localhost"): start()          # started without a network
            self.assertIn("192.168.7.9", page.read_text(encoding="utf-8"))
            page.write_text("my own page"); start()
            self.assertEqual(page.read_text(), "my own page"); self.assertIsNone(self.ui._own_portal())

    def test_wled_address(self):
        for given, stored in (("", ""), (None, ""), (" 192.168.1.60/ ", "http://192.168.1.60"), ("wled.local", "http://wled.local"),
                              ("http://10.0.0.5:8080", "http://10.0.0.5:8080"), ("https://strip.lan/", "https://strip.lan")):
            self.assertEqual(W._wled_address(given), stored)
        for bad in ("ftp://1.2.3.4", "javascript:alert(1)", "http://", "http://a b", "http://x/path", "http://u:p@x", 'http://x"><b>',
                    "http://x:99999", "http://x?a=1"):
            self.assertRaises(ValueError, W._wled_address, bad)
        with mock.patch.dict(self.ui._config, wled_url="nonsense://x"): self.assertEqual(self.ui.wled_url(), "")

    def test_home_is_not_asked(self):
        home = {"X-Forwarded-For": "100.70.1.2", "Host": HOST}
        self.assertEqual(self.req(self.portal, "/admin/", base=home).status, 200)
        self.assertEqual(self.req(self.wled, "/", base=home).status, 200)
        self.assertEqual(self.req(self.wled, "/", base={**home, "Host": "evil.example.com"}).status, 401)    # DNS rebinding
        self.assertEqual(self.req(self.wled, "/", base={"Host": HOST}).status, 401)                          # bare loopback

    def test_foreign_page_cannot_act(self):
        cookie = self.login()[1]
        for origin in ("https://evil.example", "null", f"https://{HOST}:10000"):
            self.assertEqual(self.req(self.portal, "/api/x", "POST", b"{}", Cookie=cookie, Origin=origin).status, 403, origin)
        self.assertEqual(self.req(self.wled, "/ws", Cookie=cookie, Origin="https://evil.example", Upgrade="websocket").status, 403)
        self.assertEqual(self.req(self.portal, "/api/x", "POST", b"{}", Cookie=cookie, Origin=f"https://{HOST}").status, 200)

    def test_what_is_passed_on(self):
        cookie = self.login()[1]
        h = dict(Cookie=f"rpicore_sess=secret; {cookie}; sid=abc", X_RPIcore_CLI="t", X_FTL_CSRF="tok", Tailscale_User_Login="me",
                 Connection="X-Private, close", X_Private="1")
        r = self.req(self.portal, "/api/x?a=1", "POST", b"hello", **h)
        cmd, path, got, body = Upstream.seen[-1]
        self.assertEqual((cmd, path, body, got["Cookie"], got["X-FTL-CSRF"]), ("POST", "/api/x?a=1", b"hello", "sid=abc", "tok"))
        for k in ("X-Forwarded-For", "X-RPIcore-CLI", "Tailscale-User-Login", "Tailscale-Funnel-Request", "X-Private", "Origin"):
            self.assertIsNone(got[k], k)
        self.assertEqual(r.headers.get_all("Set-Cookie"), ["sid=abc; Path=/; HttpOnly; Secure"])
        self.assertIsNone(r.headers["Access-Control-Allow-Origin"])
        r = self.req(self.wled, "/json", **h)
        self.assertIsNone(Upstream.seen[-1][2]["Cookie"]); self.assertIsNone(r.headers["Set-Cookie"])
        self.assertEqual(self.req(self.portal, "/admin/go", Cookie=cookie).headers["Location"], "/admin/login")
        self.assertEqual(self.req(self.portal, "/api/x", "POST", None, Cookie=cookie, Transfer_Encoding="chunked").status, 411)
        self.assertEqual(self.req(self.portal, "/api/x", "POST", None, Cookie=cookie, Content_Length="99999999999").status, 413)

    def test_websocket(self):
        cookie = self.login()[1]
        with socket.create_connection(("127.0.0.1", self.wled), 10) as s:
            head = {**PUBLIC, "Cookie": cookie, "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Key": "k"}
            s.sendall(("GET /ws HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in head.items()) + "\r\n").encode())
            got = b""
            while b"hello " not in got: got += s.recv(1000)
            self.assertTrue(got.startswith(b"HTTP/1.1 101"))
            s.sendall(b"live")
            self.assertEqual(s.recv(100), b"LIVE")
        self.assertIsNone(Upstream.seen[-1][2]["Cookie"])

    def test_guessing_counts_with_the_main_login(self):
        for i in range(W.LOGIN_MAX_FAILS):
            W._limiter.fail(NET)
        self.assertEqual(self.login()[0].status, 429)
        W._limiter._fails.clear()
        self.assertEqual(self.login(pw="wrong")[1], ""); self.assertEqual(len(W._limiter._fails[NET]), 1)
        self.ui._default_pw = True
        self.assertEqual(self.login()[1], "")                # never the well-known password

    def test_password_change_closes_the_gateway(self):
        cookie = self.login()[1]
        self.ui.set_password(A.PW)
        self.assertEqual(self.req(self.portal, "/admin/", Cookie=cookie).status, 401)

    def test_own_password(self):
        own = "gateway only password"
        change = lambda **b: self.ui._api_change_password({"old": A.PW, "target": "gateway", **b})["ok"]
        before = self.login()[1]
        self.assertFalse(change(old="wrong", new=own)); self.assertFalse(change(new="short"))
        self.assertFalse(change(target="nonsense", new=own))
        self.assertTrue(W._verify_password(A.PW, self.ui._config["password_hash"]))        # and nothing else changed
        self.assertIn("Zadej heslo RPIcore pro", self.req(self.portal, "/gate/login").text)
        main = W._store.create(True)
        self.assertTrue(change(new=own))
        self.assertTrue(W._store.valid(main))                                              # RPIcore stays signed in
        self.assertEqual(self.req(self.portal, "/admin/", Cookie=before).status, 401)      # the gateway doesn't
        self.assertNotIn("Zadej heslo RPIcore pro", self.req(self.portal, "/gate/login").text.split("<form")[0].split("</script>")[-1])
        self.assertEqual(self.login()[1], "")                                              # each door only its own password
        self.assertFalse(self.ui._api_login({"password": own}, W._store)["ok"])
        self.assertTrue(self.ui._api_login({"password": A.PW}, W._store)["ok"])
        cookie = self.login(pw=own)[1]
        self.assertEqual(self.req(self.wled, "/json", Cookie=cookie).status, 200)
        self.ui.set_password(A.PW)                                                         # RPIcore's password is not its business
        self.assertEqual(self.req(self.portal, "/admin/", Cookie=cookie).status, 200)
        self.assertNotIn(own, json.dumps(W._redact(self.ui._config)))
        self.assertEqual(W._redact(self.ui._config)["gateway_password_hash"], "•••")
        self.assertTrue(change(new=""))                                                    # back to the common one
        self.assertEqual(self.req(self.portal, "/admin/", Cookie=cookie).status, 401)
        self.assertEqual(self.login(pw=own)[1], ""); self.assertNotEqual(self.login()[1], "")

    def test_gateway_login_does_not_reset_guesses_at_rpicore(self):
        own = "gateway only password"
        self.ui.set_gateway_password(own)
        for i in range(W.LOGIN_MAX_FAILS):
            W._limiter.fail(NET)
        self.assertNotEqual(self.login(pw=own)[1], "")
        self.assertTrue(W._limiter.locked(NET))
        self.login(pw="wrong"); self.assertEqual(len(W._gate_limiter._fails[NET]), 1)
        self.assertEqual(len(W._limiter._fails[NET]), W.LOGIN_MAX_FAILS)
        self.ui._default_pw = True                             # RPIcore still has the well-known password …
        self.assertNotEqual(self.login(pw=own)[1], ""); self.assertEqual(self.login(pw=A.PW)[1], "")
        self.ui.set_gateway_password("")
        W._limiter._fails.clear(); self.assertEqual(self.login()[1], "")     # … and it opens nothing from the internet

    def test_config_api_cannot_set_the_password(self):
        self.ui._manager = object(); self.addCleanup(setattr, self.ui, "_manager", None)
        for k in ("gateway_password_hash", "password_hash", "password", "gateway_password_hash.x"):
            self.assertFalse(self.ui._api_set_config("webui", {k: "x"})["ok"], k)

    def test_off_or_missing(self):
        cookie = self.login()[1]
        self.ui._config["wled_url"] = "http://127.0.0.1:9"
        r = self.req(self.wled, "/", Cookie=cookie)
        self.assertEqual(r.status, 502); self.assertIn("WLED neodpovídá", r.text)
        for url in ("", "ftp://x", "file:///etc/passwd", "http://"):
            self.ui._config["wled_url"] = url
            self.assertEqual(self.req(self.wled, "/gate/login").status, 404, url)      # mytail then doesn't publish it
        self.assertNotIn("WLED", self.req(self.portal, "/", Cookie=cookie).text.split("</style>")[1])


if __name__ == "__main__":
    unittest.main()
