"""Who gets into the dashboard. Run: python -m unittest discover tests"""
import json, os, re, shutil, subprocess, sys, tempfile, threading, unittest, urllib.error, urllib.request
from pathlib import Path

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rpicore.modules.webui import module as W  # noqa: E402

ADMIN, PUBLIC, OTHER = "192.168.7.10", "203.0.113.9", "198.51.100.7"   # LAN admin, public admin IP, stranger
PW = "correct horse battery"
W.PBKDF2_ROUNDS = 1000


class Bus:
    def on(self, *a): pass
    def tap(self, *a): pass
    def emit(self, *a): pass


class Handler(W._H):
    """The peer address can be faked, so direct LAN connections are testable."""
    def setup(self):
        super().setup()

    def parse_request(self):
        ok = super().parse_request()
        if ok and self.headers.get("X-Test-Peer"):
            self.client_address = (self.headers["X-Test-Peer"], 1)
        return ok


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui = W.WebuiModule({"trusted_domains": ["home.example"], "password_hash": W._hash_password(PW)}, Bus())
        cls.ui.log.disabled = True
        cls.srv = W._Server(("127.0.0.1", 0), type("H", (Handler,), {"webui": cls.ui}))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def setUp(self):
        W._limiter._fails.clear(); W._store.revoke_all()
        self.ui._default_pw = False
        W._acl._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": []},
                        **{ip: {"role": "admin", "perms": []} for ip in (ADMIN, PUBLIC, "127.0.0.1", "100.70.1.2")}}

    def req(self, path="/api/acl", body=None, **h):
        r = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(),
                                   {k.replace("_", "-"): v for k, v in h.items()})
        try:
            with urllib.request.urlopen(r, timeout=10) as x:
                return x.status, x.headers
        except urllib.error.HTTPError as e:
            return e.code, e.headers

    def code(self, *a, **h):
        return self.req(*a, **h)[0]

    def login(self, pw=PW, **h):
        c, hd = self.req("/api/login", {"password": pw}, **h)
        return c, (hd.get("Set-Cookie") or "").split(";")[0]

    def test_home_admin_skips_login(self):
        self.assertEqual(self.code(X_Test_Peer=ADMIN), 200)
        self.assertEqual(self.code(X_Test_Peer="100.70.1.2", Host="pi.tail-net.ts.net:8888"), 200)
        self.assertEqual(self.code(X_Test_Peer=ADMIN, Host="pi.home.example:8888"), 200)
        self.assertEqual(self.code(X_Forwarded_For=ADMIN), 200)          # reverse proxy on the Pi
        self.assertEqual(self.code(X_Test_Peer="192.168.7.99"), 401)

    def test_internet_never_skips_login(self):
        for fwd in (PUBLIC, OTHER, f"{ADMIN}, {OTHER}", f"{ADMIN},{PUBLIC}", "127.0.0.1", "nonsense", f"{ADMIN}, x"):
            self.assertEqual(self.code(X_Forwarded_For=fwd), 401, fwd)
        self.assertEqual(self.code(), 401)                               # bare tunnel = loopback
        self.assertEqual(self.code(X_Test_Peer=PUBLIC), 401)             # port forwarding
        self.assertEqual(self.code(X_Test_Peer=OTHER, X_Forwarded_For=ADMIN), 401)
        self.assertEqual(self.code(X_Forwarded_For=ADMIN, Tailscale_Funnel_Request="?1"), 401)

    def test_open_mode_is_only_open_at_home(self):
        W._acl._data["_meta"]["mode"] = "open"
        self.assertEqual(self.code(X_Test_Peer="192.168.7.99"), 200)
        self.assertEqual(self.code(X_Forwarded_For=OTHER), 401)

    def test_dns_rebinding_needs_login(self):
        self.assertEqual(self.code(X_Test_Peer=ADMIN, Host="evil.example.com"), 401)
        self.assertEqual(self.code(X_Test_Peer=ADMIN, Host="nothome.example"), 401)

    def test_foreign_page_cannot_post(self):
        b = {"cmd": ""}
        self.assertEqual(self.code("/api/shell", b, X_Test_Peer=ADMIN, Host="pi", Origin="https://evil.example"), 403)
        self.assertEqual(self.code("/api/shell", b, X_Test_Peer=ADMIN, Host="pi", Origin="null"), 403)
        self.assertEqual(self.code("/api/shell", b, X_Test_Peer=ADMIN, Host="pi", Sec_Fetch_Site="cross-site"), 403)
        self.assertEqual(self.code("/api/shell", b, X_Test_Peer=ADMIN, Host="pi:8888", Origin="http://pi:8888"), 200)
        self.assertEqual(self.code("/api/shell", b, X_Test_Peer=ADMIN), 200)   # app / CLI: no Origin

    def test_login_from_internet(self):
        c, cookie = self.login(X_Forwarded_For=PUBLIC, X_Forwarded_Proto="https", Host="pi.ts.net:8443", Origin="https://pi.ts.net:8443")
        self.assertEqual(c, 200)
        self.assertEqual(self.code(X_Forwarded_For=PUBLIC, Cookie=cookie), 200)
        self.assertEqual(self.code(X_Forwarded_For=OTHER, Cookie=cookie), 403)   # logged in, but no rights
        self.assertNotIn("8.8.4.4", W._acl._data)
        self.code(X_Forwarded_For="8.8.4.4"); self.assertNotIn("8.8.4.4", W._acl._data)

    def test_default_password_not_from_internet(self):
        self.ui._default_pw = True
        self.assertEqual(self.login(X_Forwarded_For=OTHER)[0], 200)
        self.assertEqual(self.login(X_Forwarded_For=OTHER)[1], "")
        self.assertNotEqual(self.login(X_Test_Peer=ADMIN)[1], "")

    def test_guessing_is_limited(self):
        for i in range(W.LOGIN_MAX_FAILS):
            W._limiter.fail(f"2001:db8::{i + 1}")
        self.assertEqual(self.login(X_Forwarded_For="2001:db8::ffff")[0], 429)
        for i in range(W.PUBLIC_MAX_FAILS):
            W._limiter.fail(f"198.51.100.{i + 1}")
        self.assertEqual(self.login(X_Forwarded_For="203.0.113.77")[0], 429)
        self.assertEqual(self.login(X_Test_Peer=ADMIN)[0], 200)

    def test_password_change_logs_others_out(self):
        a, b = W._store.create(True), W._store.create(True)
        self.assertRaises(ValueError, self.ui.set_password, "short")
        self.ui.set_password(PW, a)
        self.assertTrue(W._store.valid(a)); self.assertFalse(W._store.valid(b))

    def as_role(self, *perms):
        """Log in from an unknown address whose role has just these rights; returns call(mod, method, *args)."""
        W._acl._data["_meta"]["default_perms"] = list(perms)
        c, cookie = self.login(X_Forwarded_For=OTHER)
        self.assertEqual(c, 200)
        return lambda mod, meth, *a: self.code("/api/call", {"module": mod, "method": meth, "args": list(a)},
                                               X_Forwarded_For=OTHER, Cookie=cookie)

    def test_modules_role_cannot_run_root_commands(self):
        # A custom role with "modules" but not "console" must not reach command execution, system
        # accounts, mounting, publishing a port or cutting off Tailscale through /api/call.
        call = self.as_role("modules")
        for name in ("dev.run_shell dev.run_script dev.start_process dev.set_http_root "
                     "automation.add_rule automation.update_rule automation.toggle_rule automation.add_switch automation.toggle_switch "
                     "smarthome.add_rule utility.add_job utility.remove_job utility.toggle_job "
                     "storage.add_smb_user storage.mount storage.apply_smb storage.add_share "
                     "tunnel.quick_tunnel tunnel.add_route tunnel.cf_create tailscale.disconnect "
                     "network.generate_vpn_peer network.pihole_set_upstream media.set_soloist_key "
                     "unknown.method utility.brand_new_method").split():
            self.assertEqual(call(*name.split(".")), 403, f"{name} must need more than modules")
        for name in ("utility.list_jobs automation.list_rules automation.rule_commands automation.gpio_write storage.list_mounts "
                     "smarthome.ha_toggle network.pihole_status tunnel.get_status_info media.play").split():
            self.assertNotEqual(call(*name.split(".")), 403, f"{name} should stay allowed for modules")
        for name in "media.browse automation.list_rules camera.get_status_info fishfeeder.get_state".split():
            self.assertEqual(self.as_role("modules:media")(*name.split(".")), 200 if name[:5] == "media" else 403, name)
        self.assertEqual(call(["dev"], {"a": 1}), 403)                   # wrong types fail closed too

    def test_low_roles_cannot_pick_a_file_to_overwrite(self):
        call = self.as_role("snapshot", "recording", "motion", "feeder")
        for meth in ("take_snapshot", "start_recording"):
            self.assertNotEqual(call("camera", meth), 403)
            self.assertEqual(call("camera", meth, "/etc/passwd"), 403)   # written as root
        self.assertEqual(call("camera", "get_config"), 403)              # holds the stream token
        self.assertEqual(call("fishfeeder", "get_config"), 403)
        self.assertNotEqual(call("camera", "set_mode", "home"), 403)

    def test_wol_list_needs_modules(self):
        # names and MAC addresses of home devices are not for a login that may only feed the fish
        for perms, want in ((("feeder",), 403), (("modules",), 200)):
            self.as_role(*perms)
            cookie = self.login(X_Forwarded_For=OTHER)[1]
            self.assertEqual(self.code("/api/wol/devices", X_Forwarded_For=OTHER, Cookie=cookie), want, perms)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_login_never_leaves_for_another_site(self):
        js = re.search(r"let dest=.*?(?=\n\s*location\.href=dest)", W._LOGIN_HTML, re.S).group(0)
        cases = {"": "/rpicore", "/rpicore/camera?a=1": "/rpicore/camera?a=1", "https:evil.example/x": "/evil.example/x"}
        cases.update(dict.fromkeys(("//evil.example", "/%09/evil.example", "/%0A/evil.example", "/%0D%5Cevil.example",
                                    "%09//evil.example", "/%5Cevil.example", "https://evil.example",
                                    "javascript:alert(1)", "data:text/html,x", "https://pi.example:8443@evil.example",
                                    "http://pi.example:8443/", "//["), "/rpicore"))
        script = ("const out=[];for(const q of " + json.dumps(list(cases)) + "){const location={origin:'https://pi.example:8443',"
                  "search:'?next='+q};" + js + "\nconst u=new URL(dest,location.origin);out.push(u.origin+u.pathname+u.search);}"
                  "console.log(JSON.stringify(out))")
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        for (q, want), got in zip(cases.items(), json.loads(r.stdout)):
            self.assertEqual(got, "https://pi.example:8443" + want, q)

    def test_call_table_lists_only_real_methods(self):
        import ast
        root = Path(W.__file__).resolve().parents[1]
        for mod, methods in W.rights._CALLS.items():
            real = {n.name for f in (root / mod).glob("*.py")
                    for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))) if isinstance(n, ast.FunctionDef)}
            self.assertLessEqual(set(methods), real, mod)
            for needs in methods.values():
                self.assertEqual(W.rights.clean(needs), list(needs), mod)
                self.assertTrue(all(n.partition(":")[2] in ("", mod) for n in needs), mod)


if __name__ == "__main__":
    unittest.main()
