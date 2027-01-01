"""Walk through every screen on 2026-12-28: what can't work is refused before it is stored, and the reason is
readable. Run: python -m unittest discover tests"""
import contextlib, errno, io, json, os, shutil, subprocess, sys, tempfile, threading, time, unittest, urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import test_webui_auth as AUTH                           # noqa: E402
from tests.test_review_core import NewHome, wait_for                # noqa: E402
from tests.test_review_fixes import FakeGpio                        # noqa: E402
from tests.test_review_modules import FakeProc, Recorder, answer    # noqa: E402
from rpicore.core import manager as MGR                             # noqa: E402
from rpicore.core.eventbus import EventBus                          # noqa: E402
from rpicore.core.files import system_dir                           # noqa: E402
from rpicore.modules.automation import module as A                  # noqa: E402
from rpicore.modules.base import ModuleStatus, why                  # noqa: E402
from rpicore.modules.camera import module as CAM                    # noqa: E402
from rpicore.modules.dev import module as DV                        # noqa: E402
from rpicore.modules.googlecast import module as GC                 # noqa: E402
from rpicore.modules.media import module as MM                      # noqa: E402
from rpicore.modules.network import module as NE                    # noqa: E402
from rpicore.modules.smarthome import module as SH                  # noqa: E402
from rpicore.modules.storage import module as ST                    # noqa: E402
from rpicore.modules.tunnel import module as TU                     # noqa: E402
from rpicore.modules.utility import module as U                     # noqa: E402
from rpicore.modules.webui import module as W                       # noqa: E402

I18N = Path(W.__file__).with_name("i18n")


def manager(**modules):
    """A manager with these settings stored; none of the modules is loaded."""
    cfg = mock.Mock()
    cfg.get_module_config = lambda name: json.loads(json.dumps(modules.get(name, {})))
    return MGR.ModuleManager(cfg, EventBus())


class Checks(NewHome):
    def refused(self, call, *cases, text="", error=ValueError):
        for args in cases:
            args = args if isinstance(args, tuple) else (args,)
            with self.subTest(args=args), self.assertRaisesRegex(error, text):
                call(*args)

    def make(self, cls, cfg=None, bus=None):
        m = cls(cfg or {}, bus or Recorder()); m.log = mock.Mock(); m._persist = mock.Mock()
        return m


class ReasonTest(unittest.TestCase):
    def test_errors_of_the_system_in_czech(self):
        for exc, text in ((PermissionError(errno.EPERM, "Operation not permitted"), "RPIcore na to nemá oprávnění"),
                          (FileNotFoundError(errno.ENOENT, "No such file or directory", "go2rtc"), "Chybí soubor nebo program: go2rtc"),
                          (OSError("own words"), "own words"), (ValueError("Zadej pin"), "Zadej pin"), (KeyError(), "KeyError"),
                          (OSError(errno.EXDEV, "Cross-device link"), str(OSError(errno.EXDEV, "Cross-device link")))):
            self.assertEqual(why(exc), text)


# ── settings ─────────────────────────────────────────────────

class SettingsTest(Checks):
    def test_numbers(self):
        """Also of a module that isn't running, and also inside a bigger piece of the settings."""
        m = manager()
        for name, key, good, bad in (
                ("camera", "fps", 15, (0, 61, "abc", None, True, float("nan"), [])), ("camera", "clips.pre_seconds", 0, (61, -1)),
                ("media", "volume", "0", (-1, 101, "")), ("media", "mpd.port", 6600, (0, 70000)),
                ("utility", "alert_temp", 80, (29, 200)), ("utility", "climate.interval", 5, (4,)),
                ("tunnel", "ngrok.port", 8000, (0, "x")), ("dev", "http.port", 8000, (0, 65536)),
                ("network", "vpn.port", 51820, (0,)), ("smarthome", "mqtt.port", 1883, (0,)), ("fishfeeder", "relay_pin", 17, (28, -1))):
            m.check_config(name, {key: good})
            top, _, rest = key.partition(".")
            for value in bad:
                self.refused(m.check_config, (name, {key: value}), *([(name, {top: {rest: value}})] if rest else []), text="zadej číslo")

    def test_broken_stored_settings_can_be_repaired(self):
        m = manager(camera={"clips": "nonsense", "motion": 5})
        m.check_config("camera", {"fps": 10}); m.check_config("no_such_module", {"a": 1})
        self.refused(m.check_config, ("camera", {"fps": 0}))

    def test_port_of_the_panel(self):
        m = manager(webui={"auto_start": True, "port": 8888})
        for name, key in (("camera", "stream_port"), ("dev", "http.port"), ("media", "mpd.port")):
            m.check_config(name, {key: 8889})
            self.refused(m.check_config, (name, {key: 8888}), (name, {key: "8888"}), text="už používá panel")

    def test_relay_of_the_feeder(self):
        """Another module on the pin of the relay would keep it open without a limit."""
        m = manager(fishfeeder={"auto_start": True, "relay_pin": 5},
                    automation={"auto_start": True, "gpio": {"outputs": [18], "inputs": [22]}, "pin_switches": [{"id": "s", "name": "s", "pin": 26}]})
        self.refused(m.check_config, *(("fishfeeder", {"relay_pin": p}) for p in (18, 22, "26")), text="používá Automatizace")
        m.check_config("fishfeeder", {"relay_pin": 6})
        self.refused(m.check_config, ("automation", {"gpio.outputs": [18, 5]}), ("automation", {"gpio": {"inputs": ["5"]}}), text="relé krmítka")
        m.check_config("automation", {"gpio.outputs": [18, 17], "gpio.inputs": None})
        manager(automation={"gpio": {"outputs": [18]}}).check_config("fishfeeder", {"relay_pin": 18})        # not in use

    def test_other_values(self):
        m = manager()
        for name, good, bad in (
                ("media", {"bluetooth.mac": "aa:BB:cc:DD:ee:FF"}, {"bluetooth.mac": "aa:bb"}), ("media", {"mpd.music_dir": str(self.dir)}, {"mpd.music_dir": str(self.dir / "x")}),
                ("dev", {"http.root_dir": str(self.dir)}, {"http.root_dir": "/"}), ("dev", {"http.enabled": True}, {"http.root_dir": " "}),
                ("smarthome", {"ha.url": "http://192.168.1.5:8123"}, {"ha.url": "192.168.1.5:8123"}),
                ("storage", {"smb.workgroup": "DOMA-1"}, {"smb.workgroup": "a b"}), ("storage", {"smb.server_string": "Pi"}, {"smb.server_string": "a\nb"}),
                ("tunnel", {"backend": "bore"}, {"backend": "x"}), ("tunnel", {"cloudflare.routes": None}, {"cloudflare.routes": [{"service": "a", "path": "b", "port": 1}]}),
                ("utility", {"climate.address": "0x77"}, {"climate.address": "77"}),
                ("network", {"pihole.upstream_dns": ["1.1.1.1", "8.8.8.8#5353", "::1"]}, {"pihole.upstream_dns": ["dns.google"]}),
                ("network", {"vpn.subnet": "10.9.0.0/24", "vpn.server_ip": "10.9.0.1"}, {"vpn.subnet": "10.9.0.0/24"}),
                ("network", {"vpn.endpoint": "home.example.net"}, {"vpn.endpoint": "https://home.example.net"}), ("network", {"vpn.interface": "wg1"}, {"vpn.interface": "../x"}),
                ("network", {"hotspot.ssid": "Doma"}, {"hotspot.ssid": ""}), ("network", {"hotspot.password": ""}, {"hotspot.password": "short"}),
                ("network", {"hotspot.ip": "192.168.50.1"}, {"hotspot.ip": "192.168.50"})):
            with self.subTest(good=good):
                m.check_config(name, good)
            self.refused(m.check_config, (name, bad))

    def test_nothing_is_stored_when_one_value_is_wrong(self):
        u = W.WebuiModule({}, AUTH.Bus()); u._manager = m = manager()
        r = u._api_set_config("camera", {"fps": 10, "clips.pre_seconds": 999})
        self.assertEqual((r["ok"], r["error"]), (False, "Klip — sekund před: zadej číslo od 0 do 60"))
        self.assertFalse(u._api_set_config("nothing", {"a": 1})["ok"])
        m._config.set.assert_not_called(); m._config.save_user.assert_not_called()
        self.assertTrue(u._api_set_config("camera", {"fps": 10, "stream_token": "•••"})["ok"])
        m._config.set.assert_called_once_with("modules", "camera", "fps", 10)


# ── automation ───────────────────────────────────────────────

class AutomationTest(Checks):
    def setUp(self):
        super().setUp()
        self.gpio = FakeGpio()
        for p in (mock.patch.object(A, "GPIO", self.gpio, create=True), mock.patch.object(A, "HAS_GPIO", True)):
            p.start(); self.addCleanup(p.stop)
        self.mgr = manager(fishfeeder={"auto_start": True, "relay_pin": 17})
        self.m = self.make(A.AutomationModule, {"gpio": {"outputs": [18], "inputs": [22]}, "poll_interval": .02,
                                                "pin_switches": [{"id": "s", "name": "Dveře", "pin": 26, "on_hold": "shell:true"}]}, self.mgr._bus)
        self.m._status = ModuleStatus.RUNNING; self.m.load(); self.m.start(); self.addCleanup(self.m.stop)

    def test_a_low_output_looks_like_a_press(self):
        self.refused(self.m.gpio_write, (26, False), ("26", True), text="je tlačítko „Dveře“")
        self.refused(self.m.gpio_write, (17, True), text="relé krmítka")
        self.refused(self.m.gpio_read, 28, -1, "x", None, True)
        self.refused(self.m.check_config, {"gpio.outputs": [26]}, text="tlačítko")
        self.assertEqual(self.gpio.drive, {})
        self.m.gpio_write("18", True); self.assertEqual(self.gpio.drive, {18: True})
        self.assertEqual((self.m.gpio_read(26), self.m.gpio_read(22)), (1, 0))                # reading is always fine
        self.refused(self.m.gpio_read, 17)

    def test_new_button(self):
        add = lambda pin, action="camera:toggle", **kw: self.m.add_switch(name="b", pin=pin, on_single=action, **kw)
        self.refused(lambda pull: add(26, pull=pull), "down", text="tlačítko „Dveře“ s jiným zapojením")     # would look like a press of the first one
        self.refused(add, 18, text="výstup"); self.refused(add, 17, text="relé")
        self.assertEqual([add(26)["pin"], add(26, pull="?")["pull"]], [26, "up"])                            # two actions for one press are fine
        self.refused(add, (5, " "), text="aspoň jednu akci")
        self.refused(lambda ms: add(5, hold_time_ms=ms), 0, 99, "x", 60001, text="Podržení")
        add("5", " camera:clip:10 ", hold_time_ms="800")
        s = self.m._config["pin_switches"][-1]
        self.assertEqual((s["pin"], s["on_single"], s["hold_time_ms"]), (5, "camera:clip:10", 800))

    def test_actions(self):
        for good in ("gpio:set:18:HIGH", "gpio:set:5:0", "module:fishfeeder:feed_now", "module:camera:restart", "camera:away", "camera:clip", "camera:clip:60",
                     "event:emit:x.y", "shell:echo a:b"):
            self.m._check_action(good)
        self.refused(self.m._check_action, "", "camera", "gpio:18:HIGH", "gpio:set:18", "gpio:set:18:ON", "gpio:set:26:LOW", "gpio:set:17:HIGH", "gpio:set:99:LOW",
                     "module:camera", "module:nothing:start", "module:camera:nothing", "module:camera:_persist", "camera:off", "camera:home:5", "camera:clip:x",
                     "event:x", "event:emit:", "shell:", "shell: ", "feed")
        self.refused(self.m.add_rule, ("a", "time:7:00", "feed"), ("", "time:7:00", "camera:away"))


# ── camera ───────────────────────────────────────────────────

class CameraTest(Checks):
    def setUp(self):
        super().setUp()
        self.cam = self.make(CAM.CameraModule, {"snapshot_dir": str(self.dir / "s"), "record_dir": str(self.dir / "r")})

    def picture(self, age=0.0):
        self.cam._latest_jpeg, self.cam._last_frame_time = b"\xff\xd8x\xff\xd9", time.monotonic() - age

    def test_unplugged_camera(self):
        """The last picture from before it was unplugged must not look like a new one."""
        cam = self.cam
        for age in (None, CAM.STALE_S + 1):
            if age: self.picture(age)
            self.assertFalse(cam.wait_picture())
            self.refused(cam.take_snapshot, (), text="nemá obraz", error=RuntimeError); self.refused(cam.start_recording, (), text="nemá obraz", error=RuntimeError)
        self.assertGreater(cam.live_state()["frame_age_s"], CAM.STALE_S)
        self.assertEqual(list(self.dir.glob("s/*")), [])
        self.picture()
        self.assertEqual(Path(cam.take_snapshot()).read_bytes(), b"\xff\xd8x\xff\xd9")

    def test_restarted_module_forgets_the_old_picture(self):
        self.picture(); self.cam._ring.append((1, b"x")); self.cam.stop()
        self.assertEqual((self.cam.wait_picture(), len(self.cam._ring)), (False, 0))
        self.assertEqual(self.cam.live_state(), {"mode": "away", "is_recording": False, "frame_age_s": None, "problem": None})

    def test_why_there_is_no_picture(self):
        cam, now = self.cam, time.monotonic()
        def why_after(waiting, age=None, there=True):
            cam._waiting_since, cam._last_frame_time = now - waiting, None if age is None else now - age
            with mock.patch.object(CAM.Path, "exists", return_value=there):
                return cam.live_state()["problem"]
        self.assertEqual([why_after(1), why_after(15), why_after(99, .1), why_after(1, there=False)], [None] * 4)
        for quiet in ((30,), (99, 12)):
            self.assertEqual((why_after(*quiet), why_after(*quiet, there=False)), ("Kamera teď neposílá obraz", "Kamera /dev/video0 není připojená"))
        cam.set_mode("home"); self.assertIsNone(why_after(30))
        cam.set_mode("away"); self.assertIsNone(cam.live_state()["problem"])            # it only begins to wait

    @unittest.skipIf(os.name == "nt", "needs select() on a pipe")
    def test_camera_that_fails_at_once(self):
        """It was opened again every 3 s for ever and filled the log."""
        cam = self.cam; cam.apply_controls = lambda: None
        cam._build_cmd = lambda: ([sys.executable, "-c", "import sys; sys.exit('Input/output error')"], None)
        with mock.patch.object(CAM.Path, "exists", return_value=True):
            for n in (1, 2, 3):
                cam._run_ffmpeg(); self.assertEqual((cam._stalls, cam._stall_count), (n, 0))

    def test_picture_that_is_on_its_way(self):
        def later():
            with self.cam._lock:
                self.picture(); self.cam._new_frame.notify_all()
        t = threading.Timer(.1, later); t.start(); self.addCleanup(t.join)
        self.assertTrue(self.cam.wait_picture(5))

    def test_clip_settings_written_by_hand(self):
        self.cam._config["clips"] = {"pre_seconds": 9999, "post_seconds": "x", "fps": 0}
        c = self.cam._clip_cfg()
        self.assertEqual((c["pre_seconds"], c["post_seconds"], c["fps"]), (60, CAM.DEFAULTS["clips"]["post_seconds"], 1))

    def test_name_of_a_clip_says_how_early_it_starts(self):
        with mock.patch.object(CAM.threading, "Thread"):
            for age, end in ((15.2, ""), (8, "_pre8"), (0, "_pre0")):
                now = time.monotonic(); self.cam._clip_q = None
                self.cam._ring.clear(); self.cam._ring.extend([(now - age, b"a"), (now, b"b")])
                self.assertRegex(self.cam.save_clip(1), rf"clip_\d{{8}}_\d{{6}}{end}\.mkv$")

    def test_time_of_a_clip_is_its_end(self):
        """The app takes the length from it, saving can take several seconds more."""
        proc = mock.Mock(returncode=0); proc.communicate.return_value = (b"", b""); self.cam._rescale_video = mock.Mock()

        def popen(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"x"); return proc
        with mock.patch.object(CAM.subprocess, "Popen", popen):
            now, wall = time.monotonic(), time.time()
            self.cam._ring.extend([(now - 15, b"a"), (now, b"b")]); path = Path(self.cam.save_clip(1))
            q = self.cam._clip_q; q.put((now - 5, b"c")); q.put((now + 99, b"d"))
            self.assertTrue(wait_for(path.exists))
        self.assertAlmostEqual(path.stat().st_mtime, wall - 5, delta=.5)


# ── media ────────────────────────────────────────────────────

class MediaTest(Checks):
    def module(self, **answers):
        """MPD answers a command with a text, or with an exception."""
        m, self.sent = self.make(MM.MediaModule), []; m._mpd = MM._MPDClient("127.0.0.1", 1)

        def cmd(fn, *args):
            self.sent.append((fn.__name__, *args)); a = answers.get(fn.__name__, "")
            if isinstance(a, Exception): raise a
            return a
        m._cmd = m._cmd_play = cmd
        return m

    def test_what_mpd_says(self):
        for raw, text in (("ACK [2@0] {play} Bad song index", "Tahle skladba už ve frontě není"), ("ACK [52@0] {play} All audio outputs are disabled", "Zvukový výstup teď"),
                          ("ACK [50@0] {add} No such directory", "Soubor v knihovně není"), ("ACK [5@0] {x} unknown", "MPD: ACK [5@0] {x} unknown")):
            e = MM.MPDError(raw)
            self.assertEqual((str(e).startswith(text), e.raw), (True, raw))
        m = self.make(MM.MediaModule); m._mpd = MM._MPDClient("127.0.0.1", 1)
        with mock.patch.object(MM.socket, "create_connection", side_effect=ConnectionRefusedError("[Errno 111]")):
            self.refused(m.next_track, (), text="^MPD neodpovídá$", error=RuntimeError)

    def test_play_with_an_empty_queue(self):
        m = self.module(status={"playlistlength": "0", "random": "0"})
        with mock.patch.object(m, "get_autoplay", return_value=False):
            self.refused(m.play, (), text="Fronta je prázdná", error=RuntimeError)
        with mock.patch.object(m, "get_autoplay", return_value=True), mock.patch.object(m, "_next_library_file", return_value="a.mp3"):
            m.play()
        self.assertIn(("add", "a.mp3"), self.sent); self.assertEqual(self.sent[-1][0], "play")

    def test_adding_to_the_queue_plays_nothing(self):
        for state in ("stop", "pause", "play"):
            m = self.module(status={"state": state}); m.queue_add("a.mp3"); self.assertEqual(self.sent, [("add", "a.mp3")])

    def test_stations(self):
        m = self.module(); m._config["radio_stations"] = [{"name": "Jazz", "url": "http://a/b"}]
        self.refused(m.play_radio, "Rock", text="v seznamu není"); self.assertEqual(self.sent, [])         # the queue is left alone
        self.refused(m.add_radio, ("jazz ", "http://c"), text="už v seznamu je"); self.refused(m.add_radio, (" ", "http://c"), ("X", "ftp://c"), ("X", ""))
        m.add_radio(" Rock ", " https://c/d ")
        self.assertEqual(m._config["radio_stations"][-1], {"name": "Rock", "url": "https://c/d"})


# ── network ──────────────────────────────────────────────────

class NetworkTest(Checks):
    def module(self, **cfg):
        n = self.make(NE.NetworkModule, cfg)
        for name, v in (("_pihole_installed", True), ("_pihole_v6", True)):
            p = mock.patch.object(NE.NetworkModule, name, lambda s, v=v: v); p.start(); self.addCleanup(p.stop)
        return n

    def pihole(self, n, password="right"):
        """Pi-hole 6: a session for the password, then the numbers."""
        def urlopen(req, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            if url.endswith("/api/auth"):
                if json.loads(req.data)["password"] != password: raise urllib.error.HTTPError(url, 401, "no", {}, None)
                return io.BytesIO(b'{"session": {"valid": true, "sid": "SID"}}')
            if req.get_header("Sid") != "SID": raise urllib.error.HTTPError(url, 401, "no", {}, None)
            return io.BytesIO(b'{"blocking": "disabled", "timer": 42.5}' if "blocking" in url else
                              b'{"queries": {"total": 10, "blocked": 4, "percent_blocked": 40.0}, "gravity": {"domains_being_blocked": 7}}')
        with mock.patch("urllib.request.urlopen", urlopen):
            return n._pihole_api_stats()

    def test_numbers_of_pihole(self):
        n = self.module(pihole={"web_password": "right"})
        s = self.pihole(n)
        self.assertEqual((s["status"], s["resumes_in"], s.get("error")), ("disabled", 42.5, None))
        n._config["pihole"]["web_password"] = "wrong"; n._on_config_change({"pihole": {}})                      # the old session must not be used any more
        self.assertEqual(self.pihole(n), {"error": "auth"})
        with mock.patch("urllib.request.urlopen", side_effect=ConnectionRefusedError()):
            self.assertEqual(n._pihole_api_stats(), {"error": "offline"})

    def test_pihole_that_refuses(self):
        n = self.module()
        with mock.patch.object(NE.subprocess, "run", return_value=answer(1, err="database is locked")):
            self.refused(n.pihole_enable, (), error=RuntimeError, text="odmítl"); self.refused(n.pihole_disable, 60, error=RuntimeError)
        with mock.patch.object(NE.subprocess, "run", return_value=answer()) as run:
            n.pihole_disable("60"); n.pihole_disable()
        self.assertEqual([c.args[0] for c in run.call_args_list], [["pihole", "disable", "60s"], ["pihole", "disable"]])

    def test_lists_that_fail(self):
        n = self.module()
        for code, text in ((1, "nepovedla: no space left"), (0, None)):
            proc = SimpleNamespace(communicate=lambda: ("  [i] downloading\r  \x1b[31mno space left\x1b[0m\n", None), returncode=code)
            with mock.patch.object(NE.subprocess, "Popen", return_value=proc):
                if text: self.refused(n.pihole_gravity_update, (), error=RuntimeError, text=text)
                else: self.assertEqual(n.pihole_gravity_update(), "no space left")

    def test_vpn_clients(self):
        n = self.module(vpn={"enabled": True, "config_dir": str(self.dir), "endpoint": ""}); keys = iter(range(100))
        with mock.patch.object(NE.subprocess, "check_output", lambda *a, **kw: f"key{next(keys)}\n" if kw.get("text") else b"key\n"), \
                mock.patch.object(n, "_write_wg_conf"), mock.patch.object(n, "_wg_sync"):
            r = n.generate_vpn_peer(" můj\nmobil ")
            self.assertEqual(r["name"], "můj mobil"); self.assertIn("Doplň veřejnou adresu", r["warning"])
            self.assertNotIn("<SERVER_PUBLIC_KEY>", r["config"])
            self.refused(n.generate_vpn_peer, "MŮJ mobil", text="už je"); self.refused(n.generate_vpn_peer, "", " ", None, text="Zadej název")
            n._config["vpn"]["endpoint"] = "home.example.net"
            self.assertIn("VPN server teď neběží", n.generate_vpn_peer("b")["warning"])
            n._vpn_up = "wg0"; self.assertEqual(n.generate_vpn_peer("c")["warning"], "")
        if os.name != "nt":
            self.assertEqual((self.dir / "wg0.key").stat().st_mode & 0o777, 0o600)


# ── storage ──────────────────────────────────────────────────

class StorageTest(Checks):
    def module(self, mounts=(), **cfg):
        s = self.make(ST.StorageModule, cfg); s.list_mounts = lambda: [{"device": d, "path": p} for d, p in mounts]
        s._run = mock.Mock(return_value=answer()); s._write_smb_conf = mock.Mock()
        return s

    def test_where_a_disk_may_go(self):
        self.assertTrue(system_dir("/")); self.assertFalse(system_dir(self.dir / "usb"))
        full, new = self.dir / "full", self.dir / "new"; full.mkdir(); (full / "photo.jpg").touch()
        s = self.module()
        self.refused(s.mount, ("", str(new)), ("-o", str(new)), text="Zadej zařízení"); self.refused(s.mount, ("/dev/sda1", "usb"), ("/dev/sda1", "/"), text="mimo systém")
        self.refused(s.mount, ("/dev/sda1", str(full)), text="není prázdná")
        if os.name != "nt":
            self.refused(s.mount, ("/dev/sda1", "/etc/x"), ("/dev/sda1", "/usr"), text="mimo systém")
        mounted = lambda s: [c.args[0][-2:] for c in s._run.call_args_list if c.args[0][0] == "mount"]
        self.assertEqual(mounted(s), [])
        s.mount("/dev/sda1", str(new)); self.assertEqual(mounted(s), [["/dev/sda1", str(new)]])
        s = self.module([("/dev/sda1", str(new)), ("/dev/sdb1", "/mnt/b")])
        s.mount("/dev/sda1", str(new)); self.assertEqual(mounted(s), [])                                          # it's there already
        self.refused(s.mount, ("/dev/sdb1", str(new)), text="připojený jinde", error=RuntimeError); self.refused(s.mount, ("/dev/sdc1", str(new)), text="jiný disk", error=RuntimeError)

    def test_why_it_was_not_mounted(self):
        for err, text in (("mount: unknown filesystem type 'ntfs'.", "ntfs-3g"), ("mount: only root can do that", "root"), ("Windows is hibernated, refused to mount.", "Windows"),
                          ("mount: /mnt/x: special device /dev/sdz does not exist.", "není připojený"), ("wrong fs type, bad superblock", "poškozený"), ("odd", "odd"), ("", "nepodařilo")):
            s = self.module(); s._run.return_value = answer(32, err=err)
            self.refused(s.mount, ("/dev/sda1", str(self.dir / "new")), text=text, error=RuntimeError)
            self.assertFalse((self.dir / "new").exists())                                                   # no empty folder is left behind

    def test_shares(self):
        s = self.module(smb={"shares": [{"name": "Hudba", "path": "/m"}]}); s._restart_smb = mock.Mock(return_value=answer())
        self.refused(s.add_share, ("hudba", str(self.dir)), ("global", str(self.dir)), ("a b", str(self.dir)), ("a", "relative"), ("a", "/"), ("", str(self.dir)))
        (self.dir / "file").write_text("x"); self.refused(s.add_share, ("new", str(self.dir / "file" / "sub")), text="nejde vytvořit")
        self.assertEqual(len(s._config["smb"]["shares"]), 1)

    @unittest.skipIf(os.name == "nt", "needs the accounts of the system")
    def test_the_last_user_of_a_share(self):
        """An empty list of users would let everybody in."""
        s = self.module(smb={"shares": [{"name": "a", "path": "/a", "valid_users": ["x"]}, {"name": "b", "path": "/b", "valid_users": ["x", "y"]}]})
        with mock.patch.object(ST.subprocess, "run", return_value=answer(out="x:4000:\n")), mock.patch.object(ST.shutil, "which", return_value="/x"):
            r = s.remove_smb_user("x")
        self.assertEqual(r["shares_closed"], ["a"])
        self.assertEqual([x["valid_users"] for x in s._config["smb"]["shares"]], [["x"], ["y"]])


# ── the other modules ────────────────────────────────────────

class OtherModulesTest(Checks):
    def test_paths_of_a_tunnel(self):
        t = self.make(TU.TunnelModule)
        self.refused(t.add_route, ("", "/a", 80), ("a", "a", 80), ("a", "/a b", 80), ("a", "/a", 0), ("a", "/a", "x"))
        t.add_route(" web ", "/x/", "8000"); t.add_route("root", "", 81)
        self.assertEqual(t._config["cloudflare"]["routes"][-2:], [{"service": "web", "path": "/x", "port": 8000}, {"service": "root", "path": "/", "port": 81}])
        self.refused(t.add_route, ("web", "/y", 80), text="už v seznamu je")

    def test_quick_tunnel_needs_no_settings(self):
        """The module can't be started without them, so the panel has to load it by itself."""
        u, t = W.WebuiModule({}, AUTH.Bus()), self.make(TU.TunnelModule); loaded = {}
        u._manager = SimpleNamespace(_loaded=loaded, load=lambda name: loaded.update({name: t}))
        t.quick_tunnel = lambda port: "https://x.trycloudflare.com"
        self.assertFalse(u._api_call({"module": "media", "method": "play"})["ok"]); self.assertEqual(loaded, {})
        self.assertEqual(u._api_call({"module": "tunnel", "method": "quick_tunnel", "args": [8888]})["result"], "https://x.trycloudflare.com")

    def test_tunnel_that_ends_says_why(self):
        t, proc = self.make(TU.TunnelModule, {"auth": {"enabled": False}}), FakeProc(["one", "bad token", "bye"], 1); self.addCleanup(t.stop)
        with mock.patch.object(TU.subprocess, "Popen", return_value=proc), mock.patch.object(TU.shutil, "which", return_value="/x"):
            self.assertRaises(RuntimeError, t.quick_tunnel, 1)
        self.assertIn("bad token", str(t.log.error.call_args))

    def test_planned_jobs(self):
        u = self.make(U.UtilityModule, {"jobs": []})
        self.assertEqual(u._next_job(), float("inf"))
        job = u.add_job(" záloha ", "*/3", " true "); self.assertEqual((job["name"], job["command"]), ("záloha", "true"))
        self.assertLess(u._next_job(), 3.1)                                                                 # not only every 10 s
        for call in ((u.remove_job, "x"), (u.toggle_job, ("x", True))):
            self.refused(*call, text="už neexistuje", error=RuntimeError)

    def test_start_is_not_an_overload(self):
        """RPIcore itself takes the whole CPU when it starts; that stopped modules and sent an alarm."""
        u = self.make(U.UtilityModule, {"throttle": {"enabled": True}}); u._collect_stats = lambda: {"cpu_percent": 100.0}
        seen = mock.Mock(); u._check_alerts, u._check_throttle = seen, seen
        with mock.patch.object(U.threading, "Thread"):
            u.start()
        u._sample(); self.assertEqual(seen.call_count, 0)
        u._quiet_until -= 61; u._sample(); self.assertEqual(seen.call_count, 2)

    def test_reason_of_a_silent_sensor(self):
        reason = U.UtilityModule._climate_reason
        self.assertIn("není zapnutá", reason(FileNotFoundError(errno.ENOENT, "x"))); self.assertIn("zapojení", reason(OSError(errno.EREMOTEIO if hasattr(errno, "EREMOTEIO") else 121, "x")))
        self.assertEqual((reason(RuntimeError("own text")), reason(RuntimeError())), ("own text", "RuntimeError"))

    def test_rules_of_the_smart_home(self):
        s = self.make(SH.SmartHomeModule, {"ha": {"enabled": True, "entities": ["sensor.a"]}})
        self.refused(s.add_rule, ("", "sensor.a", ">", "1", "event:x"), ("n", "sensor.a", ">", "", "event:x"), ("n", "sensor.a", ">", "abc", "event:x"),
                     ("n", "sensor.a", "==", "on", "ha:light"), ("n", "sensor.a", "==", "on", "feed"), ("n", "sensor.a", "==", "on", "event:"))
        r = s.add_rule(" n ", "sensor.a", ">", "21,5", "event:x"); self.assertEqual((r["name"], float(r["value"])), ("n", 21.5))
        s._latest.update({"sensor.a": 5, "sensor.gone": 6})
        self.assertEqual(list(s.get_overview()), ["sensor.a"])

    def test_rule_of_the_smart_home_runs_once(self):
        now = 1_800_000_000.0; clock = mock.patch.object(SH.time, "time", lambda: now); clock.start(); self.addCleanup(clock.stop)
        s = self.make(SH.SmartHomeModule); s.ha_call_service = mock.Mock(); fired = lambda: s._bus.names.count("smarthome.rule_fired")
        done = lambda: s.ha_call_service.call_count
        s.add_rule("fan", "sensor.t", ">", "28", "ha:switch/turn_on/switch.fan")
        for value, after, runs in ((27, 0, 0), (29, 0, 1), (29, 61, 1), (30, 3600, 1), ("unavailable", 60, 1), (30, 60, 1), (27, 60, 1), (29, 1, 2),
                                   (27, 10, 2), (29, 10, 2), (29, 60, 3)):       # the last three: it keeps crossing the limit, at most once a minute
            now += after; s._check_rules("sensor.t", value); self.assertEqual((done(), fired()), (runs, runs), (value, after))
        self.assertNotIn("state", s._config["rules"][0]); self.assertNotIn("last_fired", s._config["rules"][0])
        # a restart isn't a reason to run it again, the condition that ends and starts is
        s = self.make(SH.SmartHomeModule, {"rules": s._config["rules"]}); s.ha_call_service = mock.Mock()
        now += 600; s._check_rules("sensor.t", 29); self.assertEqual(done(), 0)
        s._check_rules("sensor.t", 20); s._check_rules("sensor.t", 29); self.assertEqual(done(), 1)
        s.remove_rule(s._config["rules"][0]["id"]); s = self.make(SH.SmartHomeModule); self.assertEqual(s._held._runs, {})

    def test_action_of_a_rule_that_fails_is_repeated(self):
        now = 1_800_000_000.0; clock = mock.patch.object(SH.time, "time", lambda: now); clock.start(); self.addCleanup(clock.stop)
        s = self.make(SH.SmartHomeModule); s.ha_call_service = mock.Mock(side_effect=RuntimeError("Home Assistant neodpovídá"))
        s.add_rule("light", "sensor.dark", "==", "on", "ha:light/turn_on/light.a")
        for after, tries in ((0, 1), (30, 1), (31, 2), (61, 3)):
            now += after; s._check_rules("sensor.dark", "on"); self.assertEqual((s.ha_call_service.call_count, s._bus.names.count("smarthome.rule_fired")), (tries, 1))
        s.ha_call_service.side_effect = None
        for after, tries in ((61, 4), (61, 4), (3600, 4)):
            now += after; s._check_rules("sensor.dark", "on"); self.assertEqual(s.ha_call_service.call_count, tries)
        s.add_rule("lost", "sensor.b", "==", "unavailable", "event:lost")
        s._check_rules("sensor.b", "unavailable"); self.assertIn("lost", s._bus.names)

    def test_what_home_assistant_says(self):
        s = self.make(SH.SmartHomeModule, {"ha": {"enabled": True, "url": "http://ha", "token": "t"}})
        for exc, text in ((urllib.error.HTTPError("u", 401, "x", {}, None), "nepřijal token"), (urllib.error.HTTPError("u", 404, "x", {}, None), "nezná"),
                          (urllib.error.HTTPError("u", 500, "x", {}, None), "chybou 500"), (urllib.error.URLError("refused"), "neodpovídá"), (TimeoutError(), "neodpovídá")):
            with mock.patch("urllib.request.urlopen", side_effect=exc):
                self.refused(s.ha_get_state, "sensor.a", text=text, error=RuntimeError)
        with mock.patch("urllib.request.urlopen", return_value=contextlib.nullcontext(io.BytesIO(b"<html>"))):
            self.refused(s.ha_get_state, "sensor.a", text="není Home Assistant", error=RuntimeError)

    def test_cast(self):
        g = self.make(GC.GooglecastModule); mc = mock.Mock()
        g._cast_devices["TV"] = SimpleNamespace(is_idle=True, media_controller=mc, set_volume=mock.Mock())
        self.refused(g.pause, "TV", text="nic nehraje", error=RuntimeError); self.refused(g.play, "Radio", text="zkus Hledat", error=RuntimeError)
        self.refused(g.cast_url, ("TV", "file:///etc/passwd"), ("TV", ""), text="musí začínat")
        g._cast_devices["TV"].is_idle = False; g.pause("TV"); mc.pause.assert_called_once()
        g.set_volume("TV", 250); g._cast_devices["TV"].set_volume.assert_called_once_with(1)

    def test_search_that_already_runs(self):
        """"Hledat" right after the start waited for nothing and found nothing."""
        g, done = self.make(GC.GooglecastModule), []
        g._discover_lock.acquire()
        t = threading.Thread(target=lambda: done.append(g.discover())); t.start()
        time.sleep(.1); self.assertEqual(done, [])
        g._cast_devices["TV"] = SimpleNamespace(); g.list_devices = lambda: list(g._cast_devices); g._discover_lock.release(); t.join(3)
        self.assertEqual(done, [["TV"]])

    def test_processes(self):
        d = self.make(DV.DevModule); self.addCleanup(d.stop)
        self.refused(d.start_process, ("", "x"), ("a", " "), text="Vyplň"); self.refused(d.stop_process, "x", error=RuntimeError, text="tu není")
        with socket_server() as port:
            d._config["http"] = {"enabled": True, "host": "127.0.0.1", "port": port, "root_dir": str(self.dir / "www")}
            self.refused(d.start, (), error=RuntimeError, text="jiný program")


@contextlib.contextmanager
def socket_server():
    import socket
    with socket.create_server(("127.0.0.1", 0)) as s:
        yield s.getsockname()[1]


# ── web server ───────────────────────────────────────────────

class WebTest(Checks):
    def setUp(self):
        super().setUp()
        self.ui = W.WebuiModule({}, AUTH.Bus()); self.ui.log = mock.Mock()

    @unittest.skipIf(os.name == "nt", "needs process groups")
    def test_command_that_does_not_end(self):
        sleep = f'"{sys.executable}" -c "import time; print(1, flush=True); time.sleep(30)"'
        t = time.monotonic(); r = self.ui._api_shell({"cmd": sleep, "timeout": 1.5})
        self.assertLess(time.monotonic() - t, 15)
        self.assertEqual((r["ok"], r["stdout"].strip()), (False, "1")); self.assertIn("příliš dlouho", r["error"])      # with what it wrote so far
        r = self.ui._api_shell({"cmd": "echo hi", "timeout": "nonsense"}); self.assertEqual((r["ok"], r["stdout"].strip(), r["exit_code"]), (True, "hi", 0))

    @unittest.skipIf(os.name == "nt", "needs process groups")
    def test_nothing_of_the_command_is_left(self):
        flag = self.dir / "still-running"
        self.ui._api_shell({"cmd": f"(sleep 3; touch '{flag}') & wait", "timeout": 1})
        time.sleep(3); self.assertFalse(flag.exists())

    def test_wake_up_address(self):
        self.assertFalse(self.ui._api_wol({"mac": "aa:bb:cc:dd:ee:ff", "broadcast": "192.168.1"})["ok"])
        self.ui._WOL_FILE = self.dir / "wol.json"
        self.assertFalse(self.ui._api_wol_devices_save({"mac": "aa:bb:cc:dd:ee:ff", "broadcast": "all"})["ok"])
        self.assertTrue(self.ui._api_wol_devices_save({"mac": "aa:bb:cc:dd:ee:ff"})["ok"])

    def test_lasting_overload(self):
        """It is measured every few seconds; in the app it pushed everything else out of the history."""
        for _ in range(5):
            for event in ("system.throttle_needed", "system.alert.cpu", "camera.motion"): self.ui._on_event(event, {})
        self.assertEqual(sorted(e for _, e, _ in self.ui._ev_ring), ["camera.motion"] * 5 + ["system.alert.cpu", "system.throttle_needed"])

    def test_page_shown_without_the_server(self):
        """It is stored in the browser, so nothing may be missing in it."""
        page = W._SW_JS.split("`")[1]
        self.assertNotIn("${", page); self.assertNotIn("src=", page); self.assertIn("setInterval", page)
        self.assertIn("/rpicore/videostream/mjpeg", W._CAMERA_HTML)


class RightsTest(AUTH.AuthTest):
    """The server of the login tests; only what is new is tested here."""
    def body(self, path, **h):
        r = urllib.request.Request(self.url + path, headers={k.replace("_", "-"): v for k, v in h.items()})
        try:
            with urllib.request.urlopen(r, timeout=10) as x: return json.loads(x.read())
        except urllib.error.HTTPError as e: return json.loads(e.read())

    def test_camera_in_the_overview(self):
        live = {"mode": "away", "is_recording": False, "frame_age_s": .1}
        cam = SimpleNamespace(status=ModuleStatus.RUNNING, live_state=lambda: live, INFO=CAM.CameraModule.INFO, _config={})
        m = SimpleNamespace(_loaded={"camera": cam}, available_modules=lambda: ["camera"],
                            _config=SimpleNamespace(get=lambda *a, default=None: default, get_module_config=lambda name: {}))
        with mock.patch.object(self.ui, "_manager", m):
            self.assertEqual(self.body("/api/status", X_Test_Peer=AUTH.ADMIN).get("camera"), live)
            W._acl._data["192.168.7.20"] = {"role": "custom", "perms": ["files"]}
            _, cookie = self.login(X_Test_Peer="192.168.7.20")
            self.assertNotIn("camera", self.body("/api/status", X_Test_Peer="192.168.7.20", Cookie=cookie))
            r = self.body("/api/logs", X_Test_Peer="192.168.7.20", Cookie=cookie)
            self.assertEqual((r["perm"], r["error"]), ("logs", "Nemáš oprávnění: Logy"))


for _name in [n for n in dir(AUTH.AuthTest) if n.startswith("test_")]:
    setattr(RightsTest, _name, None)            # they ran in their own file


# ── translation ──────────────────────────────────────────────

class TranslationTest(unittest.TestCase):
    def test_dictionary(self):
        text = (I18N / "en.json").read_text(encoding="utf-8"); d = json.loads(text)
        self.assertEqual(list(d), sorted(d)); self.assertEqual(text.rstrip("\n"), json.dumps(d, ensure_ascii=False, indent=0))
        self.assertEqual([k for k, v in d.items() if not v or k.count("{}") != v.count("{}")], [])

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_in_the_browser(self):
        script = """
const fs=require('fs'),vm=require('vm'),[,dir,texts]=process.argv,w={localStorage:{getItem:()=>'en'},navigator:{},location:{},MutationObserver:class{observe(){}}};
w.window=w;w.I18N_EN=JSON.parse(fs.readFileSync(dir+'/en.json','utf8'));w.document={documentElement:{},readyState:'loading',addEventListener(){},querySelectorAll:()=>[]};
vm.createContext(w);vm.runInContext(fs.readFileSync(dir+'/i18n.js','utf8'),w);
console.log(JSON.stringify(JSON.parse(texts).map(t=>w.tr(t.replace(/<(.*?)>/g,(m,n)=>w.trRaw(n))))));"""
        cases = {"Odebrat sdílení <Hudba>?": "Remove the share Hudba?",                          # a name stays, the message around it doesn't
                 "Hraje: <Rádio>": "Playing: Rádio", "Síť: restartováno": "Network: restarted", "Zvaž zastavení: Kamera, Média, Síť": "Consider stopping: Camera, Media, Network",
                 "den 1: 07:15 | den 2: —": "day 1: 07:15 | day 2: —", "1 skladba": "1 track", "5 skladeb": "5 tracks",
                 "CPU %: zadej číslo od 1 do 100": "CPU %: enter a number from 1 to 100", "Disk už je připojený jinde: /mnt/Hudba": "The disk is already mounted elsewhere: /mnt/Hudba"}
        out = subprocess.run(["node", "-e", script, str(I18N), json.dumps(list(cases))], capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), list(cases.values()))


if __name__ == "__main__":
    unittest.main()
