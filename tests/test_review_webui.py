"""Code review of 2026-12-27, the rest: web server. Run: python -m unittest discover tests"""
import contextlib, json, logging.handlers, os, socket, sys, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import test_webui_auth as A                              # noqa: E402
from tests.test_review_core import NewHome                          # noqa: E402
from rpicore.modules.webui import module as W                       # noqa: E402


def ui(**cfg):
    u = W.WebuiModule({"password_hash": W._hash_password(A.PW), **cfg}, A.Bus())
    u.log.disabled = True
    return u


class SessionsTest(NewHome):
    """ "Zapamatovat zařízení (30 dní)" has to survive a restart of RPIcore, and nothing else."""
    def start(self, u):
        for name in ("_store", "_gate_store"):
            p = mock.patch.object(W, name, W._SessionStore()); p.start(); self.addCleanup(p.stop)
        u._open_sessions()
        return W._store, W._gate_store

    def setUp(self):
        super().setUp()
        self.ui = ui(); self.cfg = self.ui._config
        self.store, self.gate = self.start(self.ui)

    def after_restart(self, *tokens, **cfg):
        store, gate = self.start(ui(**{**self.cfg, **cfg}))
        return [(store.valid(t), gate.valid(t)) for t in tokens]

    def test_only_the_remembered_ones(self):
        kept, short, gate = self.store.create(True), self.store.create(False), self.gate.create(True)
        for _ in range(2):
            self.assertEqual(self.after_restart(kept, short, gate, ""), [(True, False), (False, False), (False, True), (False, False)])
        files = sorted((self.dir / ".local/share/rpicore").glob("sessions*"))
        self.assertEqual([f.name for f in files], ["sessions-gateway.json", "sessions.json"])
        text = "".join(f.read_text() for f in files)
        self.assertNotIn(kept, text); self.assertNotIn(gate, text)                          # can't be used from there
        if os.name != "nt":
            self.assertEqual([f.stat().st_mode & 0o777 for f in files], [0o600] * 2)

    def test_logout(self):
        a, b = self.store.create(True), self.store.create(True)
        self.store.revoke(a)
        self.assertEqual(self.after_restart(a, b), [(False, False), (True, False)])

    def test_expired(self):
        a = self.store.create(True)
        with mock.patch.object(W.time, "time", return_value=time.time() + W.SESSION_LONG + 1):
            self.assertEqual(self.after_restart(a), [(False, False)])

    def test_new_password(self):
        a, b, g = self.store.create(True), self.store.create(True), self.gate.create(True)
        self.ui.set_password("another long password", keep_session=a)
        self.assertEqual(self.after_restart(a, b, g), [(True, False), (False, False), (False, False)])

    def test_password_changed_in_the_config(self):
        a, g = self.store.create(True), self.gate.create(True)
        self.assertEqual(self.after_restart(a, g, password_hash=W._hash_password("x" * 12)), [(False, False)] * 2)
        self.assertEqual(self.after_restart(a, g, gateway_password_hash=W._hash_password("y" * 12)), [(True, False), (False, False)])

    def test_default_password_has_a_new_hash_every_time(self):
        store, _ = self.start(W.WebuiModule({}, A.Bus()))
        a = store.create(True)
        for config, valid in (({}, True), ({"password": "rpicore"}, True), ({"password": "changed by hand"}, False)):
            store, _ = self.start(W.WebuiModule(config, A.Bus()))
            self.assertEqual(store.valid(a), valid)

    def test_damaged_file(self):
        a, file = self.store.create(True), self.dir / ".local/share/rpicore/sessions.json"
        mine = json.loads(file.read_text())["for"]
        for bad in ("", "[]", '{"for": 1}', '{"for": "%s"}' % mine, '{"for": "%s", "sessions": []}' % mine, "\0" * 50):
            file.write_text(bad)
            with mock.patch.object(W._log, "warning"):
                self.assertEqual(self.after_restart(a), [(False, False)])


class LogTest(NewHome):
    def follow(self, path, change):
        got, end = [], threading.Event()

        def read():
            for line in W._follow_log(path, lambda: not end.is_set(), poll=.01):
                got.append(line)
        t = threading.Thread(target=read); t.start()
        try:
            time.sleep(.1); change(); time.sleep(.3)
        finally:
            end.set(); t.join(3)
        return [x for x in got if x is not None]

    def test_colours_of_older_versions(self):
        log = self.dir / "a.log"
        log.write_text("2026-12-27 10:00:00,1 \x1b[31mERROR\x1b[0m   rpicore.x: bad\n", encoding="utf-8")
        with mock.patch.object(W, "LOG_FILE", log):
            self.assertEqual(ui()._api_logs(5, ""), {"lines": ["2026-12-27 10:00:00,1 ERROR   rpicore.x: bad"]})

        def change():
            with open(log, "a", encoding="utf-8") as f:
                f.write("\x1b[33mWARNING\x1b[0m žluťoučký\n")
        self.assertEqual(self.follow(log, change), ["WARNING žluťoučký"])

    def test_log_started_anew(self):
        log = self.dir / "a.log"; log.write_text("old line\n" * 5)
        self.assertEqual(self.follow(log, lambda: log.write_text("new\n")), ["new"])

    @unittest.skipIf(os.name == "nt", "an open file can't be renamed on Windows")
    def test_rotation_loses_nothing(self):
        h = logging.handlers.RotatingFileHandler(self.dir / "a.log", maxBytes=400, backupCount=2)
        self.addCleanup(h.close)

        def change():
            for i in range(200):
                h.emit(logging.LogRecord("x", 20, "", 0, f"line {i}", (), None)); time.sleep(.001)
        self.assertEqual(self.follow(self.dir / "a.log", change), [f"line {i}" for i in range(200)])


class WebTest(NewHome):
    def test_hanging_module_does_not_keep_the_dashboard_half_stopped(self):
        u, end = ui(), threading.Event()
        self.addCleanup(end.set)
        u._manager = SimpleNamespace(stop_all=lambda: end.wait(20))
        t = time.monotonic(); u._stop_modules(limit=.2)
        self.assertLess(time.monotonic() - t, 2)

    def test_time_zone_of_the_server(self):
        self.assertEqual(ui()._host_info()["utc_offset"], time.localtime().tm_gmtoff)
        with mock.patch.dict(W.os.environ), mock.patch.object(W.os.path, "realpath", return_value="/usr/share/zoneinfo/Europe/Prague"):
            W.os.environ.pop("TZ", None)
            self.assertEqual(W.WebuiModule._timezone()["tz"], "Europe/Prague")
        with mock.patch.object(W.os.path, "realpath", return_value="/etc/localtime"):
            self.assertNotIn("tz", W.WebuiModule._timezone())

    def test_wake_up_port(self):
        sent = []
        sock = SimpleNamespace(setsockopt=lambda *a: None, sendto=lambda data, to: sent.append(to))
        with mock.patch.object(W.socket, "socket", return_value=contextlib.nullcontext(sock)):
            for port in ("abc", 0, 70000, -1, 9.5, [], "nan"):
                self.assertEqual(ui()._api_wol({"mac": "aa:bb:cc:dd:ee:ff", "port": port})["ok"], False, port)
            self.assertEqual(sent, [])
            for extra in ({}, {"port": None}, {"port": ""}, {"port": "7"}, {"port": 40000}):
                self.assertTrue(ui()._api_wol({"mac": "aa:bb:cc:dd:ee:ff", **extra})["ok"])
        self.assertEqual([p for _, p in sent], [9, 9, 9, 7, 40000])

    def test_power_cut_while_saving_a_device(self):
        u = ui(); u._WOL_FILE = self.dir / "wol.json"
        u._api_wol_devices_save({"mac": "aa:bb:cc:dd:ee:01", "name": "PC"})
        with mock.patch("rpicore.core.files.os.replace", side_effect=OSError("power")):
            self.assertFalse(u._api_wol_devices_save({"mac": "aa:bb:cc:dd:ee:02"})["ok"])
        self.assertEqual([d["name"] for d in u._api_wol_devices()["devices"]], ["PC"])

    def test_file_deleted_while_listing(self):
        u = ui()
        for i, name in enumerate(("old.mkv", "new.mkv", ".hidden.mkv")):
            (self.dir / name).write_bytes(b"x" * 10); os.utime(self.dir / name, (1000 + i, 1000 + i))
        (self.dir / "folder").mkdir()
        real = [*self.dir.iterdir(), self.dir / "gone.mkv"]
        with mock.patch.object(u, "_media_dirs", return_value=(self.dir, self.dir)), mock.patch.object(Path, "iterdir", lambda s: iter(real)):
            r = u._api_list_files("recordings")
        self.assertEqual(([f["name"] for f in r["files"]], r["count"], r.get("error")), (["new.mkv", "old.mkv"], 2, None))

    def test_head_has_no_body(self):
        from rpicore.modules.webui import gateway as G
        srv = W._Server(("127.0.0.1", 0), type("Gate", (G._Gate,), {"webui": ui()}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        for path in ("/gate/login", "/nothing"):
            with socket.create_connection(("127.0.0.1", srv.server_port), timeout=5) as s:
                s.sendall(f"HEAD {path} HTTP/1.0\r\nHost: x\r\nX-Forwarded-For: 203.0.113.9\r\n\r\n".encode())
                data = b"".join(iter(lambda: s.recv(4096), b""))
            head, _, body = data.partition(b"\r\n\r\n")
            self.assertEqual(body, b"", path); self.assertRegex(head, rb"Content-Length: [1-9]")


if __name__ == "__main__":
    unittest.main()
