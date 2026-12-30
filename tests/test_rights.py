"""Roles and what they may do. Run: python -m unittest discover tests"""
import ast, json, os, re, sys, tempfile, threading, unittest, urllib.error, urllib.request
from pathlib import Path
from types import SimpleNamespace

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import yaml
except ImportError:
    yaml = None
from rpicore.modules.automation.module import AutomationModule  # noqa: E402
from rpicore.modules.smarthome.module import SmartHomeModule  # noqa: E402
from rpicore.modules.webui import module as W, rights as R  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OWNER, GUEST = "192.168.7.10", "192.168.7.20"
PW = "correct horse battery"
W.PBKDF2_ROUNDS = 1000


class Bus:
    def on(self, *a): pass
    def off(self, *a): pass
    def tap(self, *a): pass
    def emit(self, *a): pass


class Manager:
    """Real rules, settings of the rest are just data."""
    def __init__(self):
        self._loaded = {"automation": AutomationModule({}, Bus()), "smarthome": SmartHomeModule({}, Bus()),
                        "camera": SimpleNamespace(_config={"record_dir": "~/recordings", "fps": 15, "timestamp": True},
                                                  _on_config_change=lambda c: None, status=SimpleNamespace(value="stopped"),
                                                  INFO=SimpleNamespace(version="1", description=""))}
        self.stored, self.done = {"media": {"volume": 30}, "network": {}}, []
        self._config = SimpleNamespace(get_module_config=lambda m: self.stored.get(m, {}), save_user=lambda: None,
                                       set=lambda *a: self.done.append(a), get=lambda *a, default=None: default)

    def available_modules(self):
        return ["automation", "camera", "fishfeeder", "media", "network", "smarthome", "storage", "tunnel", "utility", "webui"]
    def check_config(self, *a): pass
    def start(self, name): self.done.append(("start", name))


class Handler(W._H):
    def parse_request(self):
        ok = super().parse_request()
        if ok and self.headers.get("X-Test-Peer"):
            self.client_address = (self.headers["X-Test-Peer"], 1)
        return ok


class RolesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui = W.WebuiModule({"password_hash": W._hash_password(PW)}, Bus())
        cls.ui.log.disabled = True
        cls.srv = W._Server(("127.0.0.1", 0), type("H", (Handler,), {"webui": cls.ui}))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"
        cls.cookie = f"{W.COOKIE_NAME}={W._store.create(True)}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def setUp(self):
        self.ui._manager = self.mgr = Manager()
        W._acl._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": ["feeder"]},
                        OWNER: {"role": "admin", "perms": []}, GUEST: {"role": "default", "perms": []}}

    def ask(self, path, body=None, ip=GUEST):
        r = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(),
                                   {"X-Test-Peer": ip, "Cookie": self.cookie})
        try:
            with urllib.request.urlopen(r, timeout=10) as x:
                return x.status, json.loads(x.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def code(self, *a, **k):
        return self.ask(*a, **k)[0]

    def call(self, name, *args, **k):
        module, method = name.split(".")
        return self.code("/api/call", {"module": module, "method": method, "args": list(args)}, **k)

    def guest(self, role, *perms):
        self.assertTrue(W._acl.set_role(GUEST, role, list(perms))["ok"])

    def codes(self, *what):
        return [self.code(*w) if isinstance(w, tuple) else self.call(w) if "." in w else self.code(w) for w in what]

    LOOK = ("/api/config/media", "/api/config/automation", "automation.list_rules", "media.browse", "storage.list_mounts",
            "camera.get_status_info", "fishfeeder.get_history", "network.pihole_status", "/api/files", "/api/wol/devices")
    CONTROL = ("media.play", "automation.gpio_write", "fishfeeder.feed_now", "camera.set_mode", "camera.take_snapshot",
               "camera.save_clip", "googlecast.discover", "network.pihole_disable", ("/api/module", {"action": "start", "module": "media"}),
               ("/api/files/delete", {"path": "x"}), ("/api/shell", {"cmd": ""}), ("/api/system", {"action": "x"}),
               ("/api/server", {"action": "x"}), ("/api/wol", {}), ("/api/camera/record/start", {}))
    ADMIN = ("/api/acl", "/api/config/webui", ("/api/password", {}), ("/api/acl/set", {}), ("/api/acl/meta", {}), ("/api/acl/role", {}),
             ("/api/acl/label", {}), ("/api/acl/delete", {}), ("/api/config/webui", {"trusted_domains": ["evil.example"]}),
             ("/api/config/camera", {"timestamp_live": False}), ("/api/config/camera", {"timestamp": False}), "webui.get_status_info")

    def test_read_only_looks(self):
        self.guest("read")
        self.assertNotIn(403, self.codes(*self.LOOK))
        self.assertEqual(set(self.codes(*self.CONTROL, *self.ADMIN)), {403})
        self.assertEqual(self.codes("camera.speaker_test", ("/api/config/media", {"volume": 40}), ("/api/config/media", {}), "/api/logs"), [403] * 4)

    def test_editor_changes_settings_but_not_the_pi(self):
        self.guest("editor")
        self.assertNotIn(403, self.codes(*self.LOOK, "/api/logs"))
        self.assertEqual(set(self.codes(*self.CONTROL, *self.ADMIN)), {403})
        for module, change in {"media": {"volume": 40}, "camera": {"fps": 10, "motion.enabled": True, "motion.zones": []},
                               "fishfeeder": {"feed_times": ["8:00"]}, "network": {"pihole.upstream_dns": ["1.1.1.1"]},
                               "utility": {"throttle.costs.camera": 1}, "smarthome": {"mqtt.enabled": True}}.items():
            self.assertEqual(self.ask(f"/api/config/{module}", change), (200, {"ok": True}), module)
        self.assertIn(("modules", "media", "volume", 40), self.mgr.done)

    def test_settings_that_run_something_as_root(self):
        self.guest("editor"); self.mgr.done.clear()
        for module, change in (("camera", {"record_dir": "/etc"}), ("camera", {"audio.device": "file:x"}), ("camera", {"audio": {"gain": 5}}),
                               ("camera", {"fps": 10, "stream_host": "0.0.0.0"}), ("fishfeeder", {"relay_pin": 26}),
                               ("fishfeeder", {"relay_active_high": False}), ("media", {"spotify.binary": "/tmp/x"}),
                               ("media", {"usb_dac.mixer": 'x"'}), ("media", {"usb_dac._resolved_card": "x"}), ("media", {"mpd.conf_path": "/etc/x"}),
                               ("automation", {"rules": [{}]}), ("automation", {"gpio.outputs": [17]}), ("automation", {"pin_switches": [{}]}),
                               ("utility", {"jobs": [{}]}), ("smarthome", {"rules": [{}]}), ("network", {"vpn.enabled": True}),
                               ("network", {"hotspot.enabled": True}), ("storage", {"smb.enabled": True}), ("tunnel", {"backend": "bore"}),
                               ("media", {"brand_new": 1}), ("media", {"auto_start": True})):
            self.assertEqual(self.code(f"/api/config/{module}", change), 403, change)
        self.assertEqual(self.mgr.done, [])

    def test_a_form_may_send_what_stays_the_same(self):
        self.guest("read", "x")
        W._acl.set_role_perms("read", ["read", "config:camera"])
        self.assertEqual(self.ask("/api/config/camera", {"fps": 5, "record_dir": "~/recordings", "timestamp": True}), (200, {"ok": True}))
        self.assertEqual(self.code("/api/config/camera", {"fps": 5, "record_dir": "/"}), 403)
        self.assertEqual(self.code("/api/config/media", {"volume": 30}), 403)

    def test_secret_is_not_sent_elsewhere(self):
        self.guest("editor")
        cfg = self.mgr._loaded["smarthome"]._config
        cfg["ha"].update(url="http://home:8123", token="secret")
        self.assertEqual(self.code("/api/config/smarthome", {"ha.url": "http://evil:1", "ha.token": "•••"}), 403)
        self.assertEqual(self.code("/api/config/smarthome", {"ha.url": "http://evil:1"}), 403)
        self.assertEqual(self.code("/api/config/smarthome", {"ha.url": "http://home:8123", "ha.token": "•••", "ha.enabled": True}), 200)
        self.assertEqual(self.code("/api/config/smarthome", {"ha.url": "http://new:8123", "ha.token": "other"}), 200)
        self.assertEqual(self.code("/api/config/smarthome", {"mqtt.host": "broker"}), 200)        # no password there yet

    def test_one_module(self):
        self.guest("custom", "read:media", "config:camera", "modules:network")
        self.assertEqual(self.codes("/api/config/media", "/api/config/camera", "/api/config/network", "/api/config/utility"), [200, 200, 200, 403])
        self.assertEqual(self.codes(("/api/config/camera", {"fps": 9}), ("/api/config/media", {"volume": 9})), [200, 403])
        self.assertEqual(self.codes("media.browse", "media.play", "camera.set_controls", "network.pihole_disable", "network.pihole_status",
                                    ("/api/module", {"action": "start", "module": "network"}), ("/api/module", {"action": "start", "module": "media"})),
                         [200, 403, 200, 200, 200, 200, 403])
        said = self.ask("/api/config/media", {"volume": 9})[1]
        self.assertEqual((said["perm"], said["module"], said["error"]), ("config", "media", "Nemáš oprávnění: Měnit nastavení"))

    def test_a_rule_may_do_only_what_its_author_may(self):
        self.guest("editor")
        add = lambda *actions: self.call("automation.add_rule", "Test", "event:x", list(actions))
        for action in ("shell:reboot", "module:dev:run_shell:x", "gpio:set:18:HIGH", "camera:clip", "camera:away", "event:emit:x",
                       "module:fishfeeder:feed_now", "module:media:stop", "module:webui:set_password:x", "module:camera:take_snapshot:/etc/passwd",
                       "module:automation:add_rule:x", "something:new", ""):
            self.assertEqual(add(action), 403, action)
        W._acl.set_role_perms("editor", ["config:automation", "recording", "modules:media"])
        self.assertEqual([add("camera:clip"), add("camera:clip:60"), add("module:media:play"), add("module:media:restart")], [200] * 4)
        self.assertEqual([add("camera:clip", "shell:reboot"), add("camera:away"), add("module:camera:stop")], [403] * 3)
        self.assertEqual(self.code("/api/call", {"module": "automation", "method": "add_rule",
                                                 "kwargs": {"name": "T", "trigger": "event:x", "action": "shell:x"}}), 403)
        rules = self.mgr._loaded["automation"]
        self.assertEqual(len(rules.list_rules()), 4)

        mine, root = rules.list_rules()[0]["id"], rules.add_rule("Owner's", "event:x", "shell:true")["id"]
        self.assertEqual([self.call("automation.toggle_rule", i, on) for i, on in ((mine, False), (mine, True), (root, False), (root, True))],
                         [200, 200, 200, 403])
        self.assertEqual([self.call("automation.update_rule", root, "T", "event:x", "shell:true"),
                          self.call("automation.update_rule", mine, "T", "event:x", "camera:clip"), self.call("automation.remove_rule", root)], [403, 200, 200])
        self.assertEqual(self.call("smarthome.add_rule", "T", "s.x", ">", 1, "shell:x"), 403)

    def test_what_the_client_is_told(self):
        def told(role, *perms):
            self.guest(role, *perms)
            d = self.ask("/api/status")[1]
            return d["role"], d["is_admin"], set(d["perms"])
        self.assertEqual(told("admin"), ("admin", True, set(R.ALL_PERMS)))
        self.assertEqual(told("default"), ("default", False, {"feeder"}))
        self.assertEqual(told("editor"), ("editor", False, set(R.ROLES["editor"])))
        self.assertEqual(told("custom", "console", "config:media", "files")[2],
                         {"console", "logs", "system", "config:media", "read:media", "files", "files_view"})

    def test_roles_can_be_changed(self):
        self.guest("read")
        self.assertEqual(self.code("/api/acl/role", {"role": "read", "perms": ["admin"]}), 403)
        self.assertEqual(self.ask("/api/acl/role", {"role": "read", "perms": ["read", "config:camera", "nonsense", "talk:x", "config:../x", 5, "read"]}, OWNER),
                         (200, {"ok": True}))
        self.assertEqual(W._acl.get_perms(GUEST), ["read", "config:camera"])
        got = self.ask("/api/acl", ip=OWNER)[1]
        self.assertEqual({r: v["changed"] for r, v in got["roles"].items()}, {"admin": False, "editor": False, "read": True, "default": False})
        self.assertEqual(got["scopes"]["camera"], ["read", "config", "modules"]); self.assertEqual(got["scopes"]["storage"], ["read", "modules"])
        self.assertNotIn("webui", got["scopes"])
        self.ask("/api/acl/role", {"role": "read", "perms": None}, OWNER)
        self.assertEqual(W._acl.get_perms(GUEST), R.ROLES["read"])
        self.ask("/api/acl/role", {"role": "default", "perms": ["feeder", "cast"]}, OWNER); self.guest("default")
        self.assertEqual(W._acl.get_perms(GUEST), ["feeder", "cast"])
        self.assertFalse(self.ask("/api/acl/role", {"role": "custom", "perms": []}, OWNER)[1]["ok"])

    def test_admin_can_always_give_rights_back(self):
        self.ask("/api/acl/role", {"role": "admin", "perms": ["read"]}, OWNER)
        self.assertEqual(W._acl.get_perms(OWNER), ["read", "admin"])
        self.assertEqual([self.code("/api/shell", {"cmd": ""}, OWNER), self.code("/api/acl", ip=OWNER)], [403, 200])
        self.ask("/api/acl/role", {"role": "admin"}, OWNER)
        self.assertEqual(self.code("/api/shell", {"cmd": ""}, OWNER), 200)

    def test_last_admin_stays(self):
        for path, body in (("set", {"ip": OWNER, "role": "read"}), ("delete", {"ip": OWNER})):
            self.assertIn("poslední Admin", self.ask(f"/api/acl/{path}", body, OWNER)[1]["error"])
        self.guest("admin")
        self.assertTrue(self.ask("/api/acl/set", {"ip": OWNER, "role": "editor"}, OWNER)[1]["ok"])

    def test_events(self):
        most = {"fishfeeder.fed", "camera.motion", "media.radio", "system.alert.cpu", "module.started", "cast.x"}
        for perms, heard in ((["feeder"], {"fishfeeder.fed"}), (["view_stream"], {"camera.motion"}), (["read:media"], {"media.radio"}),
                             (["modules:utility"], {"system.alert.cpu"}), (["console"], {"dev.webhook"}), (["read"], most), (["modules"], most)):
            events = ("fishfeeder.fed", "camera.motion", "media.radio", "system.alert.cpu", "module.started", "dev.webhook", "cast.x")
            self.assertEqual({e for e in events if R.allows(perms, *R.event_needs(e))}, heard, perms)

    def test_file_from_an_older_version(self):
        W._acl._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": ["feeder"]},
                        OWNER: {"role": "admin", "perms": []}, GUEST: {"role": "custom", "perms": ["modules", "config", "files"]}}
        self.assertEqual(self.codes("media.play", ("/api/config/media", {"volume": 1}), ("/api/files/delete", {"path": "x"}), "/api/files", "/api/acl"),
                         [200, 200, 200, 200, 403])


class TablesTest(unittest.TestCase):
    @staticmethod
    def defaults(module):
        tree = ast.parse((ROOT / f"rpicore/modules/{module}/module.py").read_text(encoding="utf-8"))
        return [n.value for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if getattr(t, "id", "") == "DEFAULTS"]

    def test_secrets_are_hidden_from_those_who_may_look(self):
        found = []
        for path in ROOT.glob("rpicore/modules/*/module.py"):
            for d in self.defaults(path.parent.name):
                found += [k.value for n in ast.walk(d) if isinstance(n, ast.Dict) for k in n.keys
                          if re.search(r"password|token|secret|api_key|private", str(getattr(k, "value", "")))]
        self.assertGreater(len(found), 6)
        for key in found:
            self.assertEqual(W._redact({"a": [{key: "x"}]}), {"a": [{key: "•••"}]}, key)

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_every_setting_exists(self):
        """A typo would only make a setting impossible to change for an editor."""
        shipped = yaml.safe_load((ROOT / "config/default.yaml").read_text(encoding="utf-8"))["modules"]
        for module, keys in R._KEYS.items():
            known = set()

            def walk(node, prefix=""):
                for k, v in (zip([getattr(k, "value", None) for k in node.keys], node.values) if isinstance(node, ast.Dict) else
                             node.items() if isinstance(node, dict) else ()):
                    known.add(prefix + str(k)); walk(v, f"{prefix}{k}.")
            for v in [*self.defaults(module), shipped.get(module, {})]:
                walk(v)
            for key in keys + list(R._ADMIN_KEYS.get(module, ())) + [k for p in R._SENT_TO.get(module, {}).items() for k in p]:
                self.assertIn(key.removesuffix(".*"), known, module)

    def test_texts(self):
        words = json.loads((ROOT / "rpicore/modules/webui/i18n/en.json").read_text(encoding="utf-8"))
        for name in R.PERM_NAMES.values():
            self.assertIn(name, words)
        self.assertIn(W.IPACLManager._LAST_ADMIN["error"], words)


if __name__ == "__main__":
    unittest.main()
