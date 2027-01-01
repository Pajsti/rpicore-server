"""Code review of 2026-12-27, the rest: single modules. Run: python -m unittest discover tests"""
import contextlib, json, os, socket, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_review_core import NewHome, wait_for                # noqa: E402
from rpicore.core.eventbus import EventBus                          # noqa: E402
from rpicore.core import manager as MGR                             # noqa: E402
from rpicore.modules.base import ModuleStatus                       # noqa: E402
from rpicore.modules.camera import module as CAM                    # noqa: E402
from rpicore.modules.dev import module as DV                        # noqa: E402
from rpicore.modules.fishfeeder import module as FF                 # noqa: E402
from rpicore.modules.googlecast import module as GC                 # noqa: E402
from rpicore.modules.media import module as MM, soloist_ws          # noqa: E402
from rpicore.modules.network import module as NE                    # noqa: E402
from rpicore.modules.smarthome import module as SH                  # noqa: E402
from rpicore.modules.storage import module as ST                    # noqa: E402
from rpicore.modules.tailscale import module as TS                  # noqa: E402
from rpicore.modules.tunnel import module as TU                     # noqa: E402


def answer(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, stdout=out, stderr=err)


class Recorder(EventBus):
    """An event bus that remembers the names of the events."""
    def __init__(self):
        super().__init__()
        self.names = []
        self.tap(lambda e, d: self.names.append(e))


# ── storage ──────────────────────────────────────────────────

class StorageTest(NewHome):
    def module(self, **cfg):
        s = ST.StorageModule(cfg, Recorder()); s.log.disabled = True
        self.addCleanup(setattr, s.log, "disabled", False)
        return s

    LSBLK = {"blockdevices": [
        {"name": "sda", "size": "58G", "type": "disk", "rm": True, "vendor": "SanDisk ", "model": "Ultra", "children": [
            {"name": "sda1", "size": "58G", "type": "part", "fstype": "exfat", "label": "Fotky / 2026", "vendor": None, "model": None, "rm": True},
            {"name": "sda2", "size": "1G", "type": "part", "fstype": "ext4", "label": "..", "vendor": None, "model": None, "rm": True}]},
        {"name": "mmcblk0", "size": "29.7G", "type": "disk", "rm": False, "vendor": None, "model": None, "children": [
            {"name": "mmcblk0p2", "size": "29G", "type": "part", "fstype": "ext4", "label": None, "vendor": None, "model": None,
             "mountpoint": "/", "rm": False},
            {"name": "mmcblk0p3", "size": "1G", "type": "part", "fstype": "ext4", "label": None, "vendor": None, "model": None}]}]}

    def test_disks_without_a_maker(self):
        with mock.patch.object(ST.subprocess, "check_output", return_value=json.dumps(self.LSBLK)):
            found = self.module().scan_usb_drives()
        self.assertEqual([(d["device"], d["vendor"], d["model"], d["suggest_path"], d["removable"]) for d in found], [
            ("/dev/sda1", "SanDisk", "Ultra", "/mnt/rpicore/Fotky_2026", True),
            ("/dev/sda2", "SanDisk", "Ultra", "/mnt/rpicore/sda2", True),
            ("/dev/mmcblk0p3", "", "", "/mnt/rpicore/mmcblk0p3", False)])

    def test_failed_unmount_is_an_error(self):
        s = self.module()
        for err, message in (("umount: /mnt/a: target is busy.", "Disk se právě používá"), ("umount: /mnt/a: not mounted.", "už připojený není"),
                             ("umount: weird", "odpojit: umount: weird"), ("", "odpojit: 32")):
            with mock.patch.object(s, "_run", return_value=answer(32, err=err)) as run, self.assertRaisesRegex(RuntimeError, message):
                s.unmount("/mnt/a")
            self.assertEqual([c.args[0] for c in run.call_args_list], [["umount", "/mnt/a"]])       # nothing behind the owner's back
        self.assertEqual(s._bus.names, [])
        with mock.patch.object(s, "_run", return_value=answer()):
            s.unmount("/mnt/a")
        self.assertEqual(s._bus.names, ["storage.unmounted"])

    def test_disk_is_found_wherever_it_is(self):
        """After a restart the disk remembered as sda1 is sdb1, and another one is sda1."""
        ids, mounted = {"/dev/sda1": "AAAA", "/dev/sdb1": "BBBB"}, []

        def run(args, check=True):
            if args[0] == "blkid":
                return answer(out=ids.get(args[-1], "") + "\n")
            mounted.append(args[-2:])
            return answer()

        def new(cfg):
            s = self.module(**cfg)
            for p in (mock.patch.object(s, "_run", run), mock.patch.object(s, "list_mounts", return_value=[]),
                      mock.patch.object(s, "_detect_fstype", return_value="ext4")):
                p.start(); self.addCleanup(p.stop)
            return s
        a, b = str(self.dir / "a"), str(self.dir / "b")
        s = new({"default_mount_base": str(self.dir)})
        s.mount("/dev/sda1", a); s.mount("/dev/sdb1", b); s.mount("/dev/sda1", a)
        self.assertEqual([(m["device"], m["uuid"]) for m in s._config["mounts"]], [("/dev/sda1", "AAAA"), ("/dev/sdb1", "BBBB")])
        s.set_auto_mount("/dev/sda1", True)
        ids.update({"/dev/sda1": "BBBB", "/dev/sdb1": "AAAA"}); mounted.clear()
        where = {"AAAA": "/dev/sdb1", "BBBB": "/dev/sda1"}
        s2 = new({"default_mount_base": str(self.dir), "mounts": s._config["mounts"]})
        with mock.patch.object(ST.Path, "exists", lambda p: p.name in where or os.path.exists(p)), \
                mock.patch.object(ST.os.path, "realpath", lambda p: where[Path(p).name]):
            s2.start()
            self.assertEqual(mounted, [["/dev/sdb1", a]])
            self.assertEqual([(m["device"], m["uuid"], m["auto"]) for m in s2._config["mounts"]],
                             [("/dev/sdb1", "AAAA", True), ("/dev/sdb1", "BBBB", False)])
            s2.set_auto_mount("/dev/sda1", True)                                        # that's the other disk now
            self.assertEqual([m["auto"] for m in s2._config["mounts"]], [True, True])
            mounted.clear(); del where["AAAA"], where["BBBB"]
            s2.start()
            self.assertEqual(mounted, [])                                               # not connected, no other instead

    def test_disk_remembered_by_an_older_version(self):
        s = self.module(mounts=[{"device": "/dev/sda1", "path": "/mnt/a", "auto": True}])
        with mock.patch.object(s, "_run", lambda args, check=True: answer(out="AAAA\n" if args[0] == "blkid" else "")), \
                mock.patch.object(s, "list_mounts", return_value=[]), mock.patch.object(ST.Path, "mkdir"):
            s.start()
        self.assertEqual(s._config["mounts"], [{"device": "/dev/sda1", "path": "/mnt/a", "auto": True, "uuid": "AAAA"}])

    def test_foreign_smb_conf_is_kept(self):
        conf = self.dir / "smb.conf"
        s = self.module(smb={"enabled": True, "config_path": str(conf)})
        copies = lambda: [p.read_text() for p in sorted(self.dir.glob("smb.conf.before-*"))]
        s._write_smb_conf(); s._write_smb_conf(); self.assertEqual(copies(), [])                      # new, then our own
        self.assertIn("\n[global]\n   workgroup = RPICORE\n", conf.read_text())
        mine = conf.read_text() + "[mine]\n   path = /x\n"
        for foreign in ("#\n# Sample configuration file\n[global]\n", mine):
            for old in self.dir.glob("smb.conf.before-*"):
                old.unlink()
            conf.write_text(foreign); s._write_smb_conf(); s._write_smb_conf()
            self.assertEqual(copies(), [foreign])
        for old in self.dir.glob("smb.conf.before-*"):
            old.unlink()
        conf.write_text("[global]\n   workgroup = OLD\n"); s._write_smb_conf(); self.assertEqual(copies(), [])        # older RPIcore

    @unittest.skipIf(os.name == "nt", "Linux only")
    def test_space_in_a_mounted_path(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="/dev/sda1 /mnt/My\\040Disk ext4 rw 0 0\n")):
            self.assertEqual(self.module().list_mounts()[0]["path"], "/mnt/My Disk")


# ── music ────────────────────────────────────────────────────

class FakeServer:
    """A TCP server on a free port; *talk*(socket) runs for every connection, one after another."""
    def __init__(self, test, talk):
        self.sock = socket.create_server(("127.0.0.1", 0)); self.port = self.sock.getsockname()[1]
        self.count, self.talk = 0, talk
        test.addCleanup(self.sock.close)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        with contextlib.suppress(OSError):
            while True:
                s = self.sock.accept()[0]
                self.count += 1
                with s, contextlib.suppress(OSError):
                    self.talk(s)


class MediaTest(NewHome):
    def module(self, **cfg):
        m = MM.MediaModule(cfg, Recorder()); m.log.disabled = True
        self.addCleanup(setattr, m.log, "disabled", False)
        self.addCleanup(m._stop_event.set)
        self.saved = []
        m._persist = lambda key: self.saved.append((key, json.loads(json.dumps(m._config[key]))))
        return m

    # MPD

    def mpd(self, volumes):
        def talk(s):
            f = s.makefile("rwb")
            def say(text): f.write(text.encode()); f.flush()
            say("OK MPD 0.23.5\n")
            for line in f:
                cmd = line.decode().split()
                if cmd[0] == "setvol": volumes.append(int(cmd[1]))
                say({"status": "state: stop\n", "outputs": "outputid: 0\noutputenabled: 1\n"}.get(cmd[0], "") + "OK\n")
        return FakeServer(self, talk)

    def start(self, m):
        for name in ("_resolve_audio_output", "_ensure_mpd_conf", "_start_mpd_daemon", "_rx_start", "_rx_stop", "_restore_dac_volume_later"):
            p = mock.patch.object(m, name); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(MM.time, "sleep"); p.start(); self.addCleanup(p.stop)
        real = m._stop_event.wait
        p = mock.patch.object(m._stop_event, "wait", lambda s=None: real(min(s or 0, .05))); p.start(); self.addCleanup(p.stop)
        m.start(); self.addCleanup(m.stop)

    def test_mpd_that_starts_late(self):
        volumes, up, connect = [], threading.Event(), socket.create_connection
        srv = self.mpd(volumes)

        def when_up(*a, **kw):
            if not up.is_set():
                raise ConnectionRefusedError("refused")
            return connect(*a, **kw)
        p = mock.patch.object(MM.socket, "create_connection", when_up); p.start(); self.addCleanup(p.stop)
        m = self.module(volume=37, mpd={"host": "127.0.0.1", "port": srv.port}, bluetooth={"auto_connect": False})
        self.start(m)
        with self.assertRaisesRegex(RuntimeError, "MPD"):
            m.playback_status()
        up.set()
        self.assertTrue(wait_for(lambda: volumes)); self.assertEqual(volumes, [37])
        self.assertEqual(m.playback_status(), {"state": "stop"})

    def test_mpd_switched_off(self):
        m = self.module(mpd={"enabled": False}, bluetooth={"auto_connect": False})
        self.start(m)
        for call in (m.play, m.playback_status, m.next_track, m.list_playlists):
            with self.assertRaisesRegex(RuntimeError, "Přehrávač MPD je vypnutý"):
                call()
        m._autofill(); m._trim_after_autofill()

    # covers

    PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40

    def covers(self, answers):
        def talk(s):
            f = s.makefile("rwb"); f.write(b"OK MPD 0.23.5\n"); f.flush()
            a = answers.pop(0)
            for line in f:
                off = int(line.split()[-1])
                part = self.PNG[off:off + 4096]
                f.write(a if a != b"png" else b"size: %d\ntype: image/png\nbinary: %d\n%s\nOK\n" % (len(self.PNG), len(part), part)); f.flush()
                if a.endswith(b"!"):
                    return
        return FakeServer(self, talk)

    def test_cover_when_mpd_goes_away(self):
        """MPD restarted in the middle of a cover: the request ends and the next one works."""
        answers = [b"!", b"size: 9999\ntype: image/png\nbinary: 4096\nabc!", b"ACK [50@0] {readpicture} No such file\n", b"png", b"png"]
        srv = self.covers(answers)
        m = self.module(mpd={"host": "127.0.0.1", "port": srv.port})
        out = []
        t = threading.Thread(target=lambda: out.extend(m.get_cover("a.mp3") for _ in range(5)), daemon=True)
        t.start(); t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(out, [None] * 3 + [(self.PNG, "image/png")] * 2)
        self.assertEqual(srv.count, 4)                                       # the good one is remembered

    def test_song_without_a_cover_is_remembered(self):
        srv = self.covers([b"OK\n", b"png"])
        m = self.module(mpd={"host": "127.0.0.1", "port": srv.port})
        self.assertEqual([m.get_cover("a.mp3") for _ in range(3)], [None] * 3)
        self.assertEqual(srv.count, 1)

    # Bluetooth speaker

    A, B = "AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"

    def speakers(self, on, **cfg):
        """*on* = the speakers that are switched on."""
        m = self.module(bluetooth={"enabled": True, "mac": self.A, **cfg})
        m.linked, m.tried = set(), []

        def btctl(cmd, timeout=10):
            what, _, mac = cmd.partition(" ")
            if what == "connect":
                m.tried.append(mac)
                if mac in on:
                    m.linked.add(mac); return "Connection successful"
            elif what == "disconnect":
                m.linked.discard(mac)
            elif what == "info":
                return f"Device {mac}\nConnected: {'yes' if mac in m.linked else 'no'}"
            return ""
        m._btctl, m._wp_restart, m._apply_bt_volume = btctl, lambda: (True, ""), lambda: None
        m._config["bluetooth"]["backend"] = "bluealsa"
        real = m._stop_event.wait
        m._stop_event = SimpleNamespace(wait=lambda s=None: real(.01), is_set=real.__self__.is_set, set=real.__self__.set)
        p = mock.patch.object(MM.time, "sleep"); p.start(); self.addCleanup(p.stop)
        t = threading.Thread(target=m._bt_reconnect_loop, daemon=True); t.start()
        self.addCleanup(lambda: (real.__self__.set(), t.join(3)))
        return m

    def pause(self):
        threading.Event().wait(.15)

    def test_disconnected_speaker_stays_disconnected(self):
        m = self.speakers({self.A})
        self.assertTrue(wait_for(lambda: m.linked == {self.A}))
        m.bt_disconnect(); m.tried.clear(); self.pause()
        self.assertEqual((m.linked, m.tried), (set(), []))
        self.assertTrue(m.bt_connect()); m.linked.clear()                    # connected again, then lost
        self.assertTrue(wait_for(lambda: m.linked == {self.A}))

    def test_other_speaker(self):
        on = {self.A, self.B}
        m = self.speakers(on)
        self.assertTrue(m.bt_connect(self.B.lower())); m.linked.clear(); m.tried.clear(); self.pause()
        self.assertEqual((m.linked, set(m.tried)), ({self.B}, {self.B}))     # the old one doesn't come back
        self.assertEqual([(k, v["mac"], v["enabled"]) for k, v in self.saved], [("bluetooth", self.B, True)])

    def test_speaker_that_is_off_replaces_nothing(self):
        m = self.speakers({self.A})
        self.assertFalse(m.bt_connect(self.B))
        self.assertEqual((m._config["bluetooth"]["mac"], self.saved), (self.A, []))

    def test_disconnect_during_connecting(self):
        m = self.speakers(set(), mac=""); m.linked.add(self.A)
        m._btctl_real, started, go = m._btctl, threading.Event(), threading.Event()

        def slow(cmd, timeout=10):
            if cmd.startswith("connect"):
                started.set(); go.wait(3); m.linked.add(self.A); return "Connection successful"
            return m._btctl_real(cmd, timeout)
        m._btctl = slow; m.linked.clear(); m._config["bluetooth"]["mac"] = self.A
        self.assertTrue(started.wait(3)); m.bt_disconnect(); go.set()
        self.assertTrue(wait_for(lambda: m.linked == {self.A}, .3) or True); self.pause()
        self.assertEqual((m.linked, m._bt_connected), (set(), False))

    # receivers

    def test_cast_receiver_off_is_remembered(self):
        m = self.module()
        with mock.patch.object(m, "_start_cast_receiver"), mock.patch.object(m, "cast_receiver_status"):
            m.cast_receiver_start()
        m.cast_receiver_stop()
        self.assertEqual([(k, v["enabled"]) for k, v in self.saved], [("cast_receiver", True), ("cast_receiver", False)])

    def test_first_message_with_the_handshake(self):
        """Soloist sends its state right behind the answer to the handshake, often in the same packet."""
        def talk(s):
            while b"\r\n\r\n" not in s.recv(4096): pass
            one = lambda d: (lambda b: bytes([0x81, len(b)]) + b)(json.dumps(d).encode())
            s.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n" + one({"type": "auth_state", "logged_in": True})
                      + one({"type": "volume_changed", "volume": 5}) + bytes([0x88, 0]))
            s.recv(4096)
        srv = FakeServer(self, talk)
        self.assertEqual([e["type"] for e in soloist_ws.events("127.0.0.1", srv.port)], ["auth_state", "volume_changed"])


# ── camera, feeder ───────────────────────────────────────────

class CameraTest(NewHome):
    def test_clip_when_ffmpeg_does_not_start(self):
        c = CAM.CameraModule({"record_dir": str(self.dir)}, Recorder()); c.log.disabled = True
        self.addCleanup(setattr, c.log, "disabled", False)
        started = []

        def popen(cmd, **kw):
            started.append(cmd); raise OSError(12, "Cannot allocate memory")
        with mock.patch.object(CAM.subprocess, "Popen", popen):
            for i in range(3):
                c._ring_last = 0; c._clip_feed(b"frame"); c.save_clip()
                self.assertTrue(wait_for(lambda: len(started) == i + 1 and c._clip_q is None))
                for _ in range(50):
                    c._ring_last = 0; c._clip_feed(b"frame")
        self.assertIsNone(c._clip_q)
        self.assertFalse(c.clip_status()["active"])


class FeederPlanTest(NewHome):
    def module(self, **cfg):
        for p in (mock.patch.object(FF, "_STATE_FILE", self.dir / "fishfeeder.json"), mock.patch.object(FF, "_Relay"),      # no real pin
                  mock.patch.object(FF.FishfeederModule, "_scheduler_loop", lambda s: None)):
            p.start(); self.addCleanup(p.stop)
        f = FF.FishfeederModule(cfg, Recorder()); f.log.disabled = True
        self.addCleanup(setattr, f.log, "disabled", False)
        f.saved = {}
        f._persist = lambda *keys: f.saved.update({k: f._config[k] for k in keys})
        return f

    def test_wrong_plan_changes_nothing(self):
        f = self.module(feed_times=["07:15"], cycle_days=[["07:15"]])
        before = json.dumps(f._config)
        for args in ((["08:00", "25:00"],), (["08:00"], True, "weekly"), (["08:00"], False, "cycle", [["08:00"], ["8"]]),
                     (["08:00"], True, "cycle", [])):
            self.assertRaises(ValueError, f.set_schedule, *args)
        self.assertRaises(ValueError, f.set_params, 3, 1000, 15000, 999_999)
        self.assertEqual((json.dumps(f._config), f.saved), (before, {}))
        f.set_schedule(["8:00"], True, "cycle", [["8:00"], []]); f.set_params(3, 1000, 15000, 2000)
        self.assertEqual((f.times_for(FF.date.today()), f._config["cycles"]), (["08:00"], 3))

    def test_cycle_saved_while_the_module_was_stopped(self):
        plan = {"schedule_mode": "cycle", "cycle_days": [["07:00"], [], ["09:00"]], "cycle_start": ""}
        today = FF.date(2027, 1, 10)

        class Date(FF.date):
            @classmethod
            def today(cls): return today
        with mock.patch.object(FF, "date", Date):
            f = self.module(**plan); f.start()                                              # saved before the module was loaded
            self.assertEqual(f.saved["cycle_start"], "2027-01-10")
            self.assertEqual([f.times_for(today + FF.timedelta(days=d)) for d in range(4)], [["07:00"], [], ["09:00"], ["07:00"]])
            g = self.module(); g.configure(plan)                                            # or while it was only stopped
            self.assertEqual(g.saved["cycle_start"], "2027-01-10")
            today = FF.date(2027, 1, 11)
            self.assertEqual((f.cycle_index(), g.cycle_index()), (1, 1))
            h = self.module(**{**plan, "cycle_start": "2027-01-09"}); h.start()
            self.assertEqual((h.saved, h.cycle_index()), ({}, 2))


# ── modules that are off by default ──────────────────────────

class FakeProc:
    """A program that writes *lines* and then runs until it's stopped (or ends with *code*)."""
    def __init__(self, lines=(), code=None):
        self.r, self.w = os.pipe()
        self.stdout, self.returncode, self.pid = os.fdopen(self.r, encoding="utf-8"), None, 4242
        self.out = os.fdopen(self.w, "w", encoding="utf-8")
        self.out.write("".join(x + "\n" for x in lines)); self.out.flush()
        if code is not None:
            self.end(code)

    def end(self, code):
        if self.returncode is None:
            self.returncode = code
            with contextlib.suppress(OSError):
                self.out.close()

    def poll(self): return self.returncode
    def terminate(self): self.end(-15)
    kill = terminate

    def wait(self, timeout=None):
        if not wait_for(lambda: self.returncode is not None, 5 if timeout is None else min(timeout, .05)):
            raise subprocess.TimeoutExpired("x", timeout)
        return self.returncode


class TunnelTest(NewHome):
    URL = "|  https://happy-fish.trycloudflare.com  |"

    def module(self, **cfg):
        t = TU.TunnelModule({"auth": {"enabled": False}, **cfg}, Recorder()); t.log.disabled = True
        self.addCleanup(setattr, t.log, "disabled", False); self.addCleanup(t.stop)
        p = mock.patch.object(TU.shutil, "which", return_value="/bin/x"); p.start(); self.addCleanup(p.stop)
        return t

    def test_quick_tunnel_can_be_stopped(self):
        """Without an account the module itself can't start, so only the quick tunnel can make it run."""
        t, proc = self.module(), FakeProc(["starting", self.URL])
        with mock.patch.object(TU.subprocess, "Popen", return_value=proc):
            self.assertEqual(t.quick_tunnel(8888), "https://happy-fish.trycloudflare.com")
        self.assertEqual((t.status, proc.poll()), (ModuleStatus.RUNNING, None))         # so "Zastavit" is offered and works
        manager = MGR.ModuleManager(None, t._bus); manager._loaded["tunnel"] = t
        manager.stop("tunnel")
        self.assertEqual((t.status, proc.poll(), t._public_url), (ModuleStatus.STOPPED, -15, ""))

    def test_quick_tunnel_replaced_failed_and_ended(self):
        t, one, two = self.module(), FakeProc([self.URL]), FakeProc([self.URL])
        with mock.patch.object(TU.subprocess, "Popen", side_effect=[one, two, FakeProc(["no internet"], 1)]):
            t.quick_tunnel(1); t.quick_tunnel(2)
            self.assertEqual((one.poll(), t.status), (-15, ModuleStatus.RUNNING))
            two.end(1)                                                                  # the connection was lost for good
            self.assertTrue(wait_for(lambda: t.status == ModuleStatus.ERROR)); self.assertEqual(t._public_url, "")
            self.assertRaisesRegex(RuntimeError, "nepodařilo spustit", t.quick_tunnel, 3)

    def test_output_of_ngrok_is_read(self):
        """More than fits into a pipe: ngrok would hang on it."""
        proc = FakeProc()
        t = self.module(backend="ngrok")
        with mock.patch.object(TU.subprocess, "Popen", return_value=proc), mock.patch.object(t, "_watch_ngrok_url"):
            t.start(); t._set_status(ModuleStatus.RUNNING)
        done = threading.Event()

        def write():
            for _ in range(5000): proc.out.write("x" * 60 + "\n")
            proc.out.flush(); done.set()
        threading.Thread(target=write, daemon=True).start()
        self.assertTrue(done.wait(5))

    def test_cloudflare_settings_are_saved(self):
        t = self.module(); saved = []
        t._persist = lambda key: saved.append(json.loads(json.dumps(t._config[key])))
        with mock.patch.object(TU.subprocess, "run", return_value=answer(out="Created tunnel home with id abc-1\n")):
            t.cf_create("home"); t.cf_dns("home.example.com")
        self.assertEqual([(s["tunnel_id"], s["domain"]) for s in saved], [("abc-1", ""), ("abc-1", "home.example.com")])


class SmartHomeTest(NewHome):
    def module(self, **cfg):
        h = SH.SmartHomeModule(cfg, Recorder()); h.log = mock.Mock()
        return h

    def test_bmp280_is_switched_on_and_closed(self):
        """The numbers of the example in the Bosch data sheet: 25.08 °C, once the sensor is told to measure."""
        calib = [0x70, 0x6B, 0x43, 0x67, 0x18, 0xFC] + [0] * 20
        opened = []

        class Bus:
            def __init__(self, n): self.n, self.on, self.closed = n, False, False; opened.append(self)
            def close(self): self.closed = True
            def read_byte_data(self, a, reg): return 0x58 if reg == 0xD0 else 0
            def write_byte_data(self, a, reg, v): self.on |= reg == 0xF4 and v & 3 == 1
            def read_i2c_block_data(self, a, reg, n):
                if reg == 0x88: return calib[:n]
                return ([0x65, 0x5A, 0xC0, 0x7E, 0xED, 0x00] if self.on else [0x80, 0, 0, 0x80, 0, 0]) + [0x80, 0]
        h = self.module(sensors={"bmp280": {"enabled": True}})
        with mock.patch.dict(sys.modules, smbus2=SimpleNamespace(SMBus=Bus)):
            for _ in range(3):
                h._read_local_sensors()
            self.assertEqual(h.get_latest(), {"sensor.bmp280_temp": 25.1})
            with mock.patch.object(Bus, "read_byte_data", side_effect=OSError(6, "No such device")):
                for _ in range(3):
                    h._read_local_sensors()
        self.assertEqual(([b.n for b in opened], all(b.closed for b in opened)), ([1] * 6, True))
        self.assertEqual(h.log.warning.call_count, 1)

    def test_one_broken_sensor_does_not_stop_the_others(self):
        h = self.module(sensors={"dht22": {"enabled": True}, "bmp280": {"enabled": True}, "poll_interval": "abc"})
        dht = SimpleNamespace(DHT22=22, read_retry=mock.Mock(side_effect=RuntimeError("Unknown platform")))
        with mock.patch.dict(sys.modules, Adafruit_DHT=dht), mock.patch.object(h, "_read_bmp280") as bmp:
            t = threading.Thread(target=h._sensor_poll_loop, daemon=True); t.start()
            self.assertTrue(wait_for(lambda: bmp.called)); self.assertTrue(t.is_alive())
            h._stop_event.set(); t.join(2)
        self.assertEqual(h.log.warning.call_args.args[1:], ("DHT22", "Unknown platform"))

    def test_mqtt_server_that_comes_later(self):
        try:
            import paho.mqtt.client                                                     # noqa: F401
        except ImportError:
            self.skipTest("needs paho-mqtt")
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        h = self.module(mqtt={"enabled": True, "host": "127.0.0.1", "port": port})
        h.start(); self.addCleanup(h.stop)
        self.assertRaisesRegex(RuntimeError, "není připojené", h.mqtt_publish, "a", "b")
        with socket.create_server(("127.0.0.1", port)) as s:
            s.settimeout(8); c = s.accept()[0]
            with c:
                self.assertEqual(c.recv(1), b"\x10")                                    # CONNECT
                c.sendall(b"\x20\x02\x00\x00"); self.assertTrue(wait_for(h._mqtt.is_connected))
                h.mqtt_publish("a", "b")


class NetworkTest(NewHome):
    def setUp(self):
        super().setUp()
        self.ran, self.answers, self.procs = [], {}, []

        def run(args, **kw):
            self.ran.append(" ".join(args))
            return next((a for k, a in self.answers.items() if " ".join(args).startswith(k)), answer())

        def popen(args, **kw):
            self.ran.append(" ".join(args)); self.procs.append(FakeProc(*self.programs.get(args[0], ())))
            return self.procs[-1]
        self.programs, self.tools = {}, {"hostapd", "dnsmasq", "wg-quick", "wg", "nmcli", "pihole"}
        for p in (mock.patch.object(NE.subprocess, "run", run), mock.patch.object(NE.subprocess, "Popen", popen),
                  mock.patch.object(NE.shutil, "which", lambda t: t if t in self.tools else None),
                  mock.patch.object(NE.NetworkModule, "_RUN", self.dir), mock.patch.object(NE.NetworkModule, "_HOSTAPD_CONF", self.dir / "hostapd.conf"),
                  mock.patch.object(NE.NetworkModule, "_OLD_DNSMASQ_CONF", self.dir / "old.conf"),
                  mock.patch.object(NE.NetworkModule, "_pihole_v6", lambda s: True)):
            p.start(); self.addCleanup(p.stop)

    def module(self, **cfg):
        n = NE.NetworkModule(cfg, Recorder()); n.log = mock.Mock()
        n._persist = mock.Mock()
        self.addCleanup(n._stop_hotspot)
        return n

    def ran_now(self):
        ran, self.ran[:] = list(self.ran), []
        return ran

    def test_stop_leaves_foreign_services_alone(self):
        n = self.module(); n.start(); n.stop()
        self.assertEqual(self.ran, [])

    def vpn(self, **cfg):
        for name in ("wg0.key", "wg0.pub"):
            (self.dir / name).write_text("key")
        return self.module(vpn={"enabled": True, "config_dir": str(self.dir), **cfg})

    def test_own_vpn_is_stopped(self):
        self.answers["wg show"] = answer(1)
        n = self.vpn(); n.start(); n._config["vpn"].update(enabled=False, interface="wg7"); n.stop()        # changed in the panel meanwhile
        self.assertEqual([c for c in self.ran if c.startswith("wg-quick")], ["wg-quick up wg0", "wg-quick down wg0"])

    def test_vpn_left_over_from_a_crash(self):
        n = self.vpn(peers=[{"name": "a", "ip": "10.8.0.2", "public_key": "K"}]); n.start()
        self.assertNotIn("wg-quick up wg0", self.ran_now())
        n.remove_vpn_peer("a")
        self.assertTrue([c for c in self.ran if "wg syncconf" in c])                                        # locked out at once
        self.assertNotIn("PublicKey", (self.dir / "wg0.conf").read_text())
        n.stop(); self.assertIn("wg-quick down wg0", self.ran)

    def test_dns_of_pihole_is_written_only_after_a_change(self):
        writes = lambda: [c for c in self.ran_now() if "dns.upstreams" in c]
        n = self.module(pihole={"enabled": True}); n.start(); self.assertEqual(writes(), [])                # the default, never chosen
        n = self.module(pihole={"enabled": True, "upstream_dns": ["9.9.9.9"]}); n.start()                   # saved while it was stopped
        self.assertEqual(writes(), ['pihole-FTL --config dns.upstreams ["9.9.9.9"]'])
        n.start(); self.assertEqual(writes(), [])
        n.pihole_set_upstream(["1.1.1.1"]); self.assertEqual(len(writes()), 1)
        n.start(); self.assertEqual(writes(), [])
        n._config["pihole"]["upstream_dns"] = list(NE.DEFAULTS["pihole"]["upstream_dns"])                   # back to the default
        n.start(); self.assertEqual(len(writes()), 1)

    def test_lists_of_pihole(self):
        n = self.module()
        for f in (n.pihole_whitelist, n.pihole_blacklist):
            f("a.example.com"); f("a.example.com", "remove")
            for bad in ("-h", "", "a b", "a;b", "a\nb"):
                self.assertRaises(ValueError, f, bad)
            self.assertRaises(ValueError, f, "a.example.com", "delete")
        self.assertEqual(self.ran_now(), ["pihole allow a.example.com", "pihole allow -d a.example.com",
                                          "pihole deny a.example.com", "pihole deny -d a.example.com"])
        self.answers["pihole"] = answer(1, err="no database")
        self.assertRaisesRegex(RuntimeError, "no database", n.pihole_whitelist, "a.example.com")
        with mock.patch.object(NE.NetworkModule, "_pihole_v6", lambda s: False):
            self.answers.clear(); n.pihole_whitelist("a.example.com", "remove")
        self.assertEqual(self.ran[-1], "pihole -w -d a.example.com")

    # hotspot

    def hotspot(self, uplink="eth0", **cfg):
        self.answers.update({"ip -4 route": answer(out="".join(f"default via 1.2.3.4 dev {u} proto dhcp\n" for u in uplink.split())),
                             "iptables -t nat -C": answer(1), "systemctl is-active pihole-FTL": answer(out="active\n")})
        n = self.module(hotspot={"enabled": True, "password": "long enough", **cfg}); n.start()
        return n

    def test_hotspot(self):
        n = self.hotspot()
        n.log.error.assert_not_called()
        self.assertEqual([c.split()[0] for c in self.ran_now()][-2:], ["hostapd", "dnsmasq"])
        ap, dhcp = (self.dir / "hostapd.conf").read_text(), (self.dir / "hotspot-dnsmasq.conf").read_text()
        self.assertIn("\nwpa_passphrase=long enough\n", ap)
        for line in ("port=0", "dhcp-range=192.168.50.10,192.168.50.100,12h", "dhcp-option=6,192.168.50.1"):
            self.assertIn(line + "\n", dhcp)
        n.stop()
        self.assertEqual([p.poll() for p in self.procs], [-15, -15])
        self.assertEqual(self.ran, ["iptables -t nat -D POSTROUTING -o eth0 -j MASQUERADE", "ip addr flush dev wlan0",
                                    "nmcli device set wlan0 managed yes"])
        n.log.error.assert_not_called()

    def test_hotspot_must_not_cut_the_pi_off(self):
        n = self.hotspot(uplink="wlan0")
        self.assertIn("only connection", n.log.error.call_args.args[0])
        self.assertEqual((self.procs, [c for c in self.ran if not c.startswith("ip -4 route")]), ([], []))

    def test_hotspot_password(self):
        for pw in ("", "short", "x" * 64, "příliš žluťoučký", "abcdefgh\nwpa=0"):
            n = self.hotspot(password=pw)
            self.assertIn("8–63", str(n.log.error.call_args.args[-1]), pw)
        self.assertEqual(self.procs, [])

    def test_hotspot_that_does_not_start(self):
        self.programs["hostapd"] = (["Could not configure driver mode"], 1)
        n = self.hotspot()
        self.assertIn("Could not configure driver mode", str(n.log.error.call_args.args[-1]))
        self.assertIn("nmcli device set wlan0 managed yes", self.ran)                                       # the Wi-Fi works again
        self.assertEqual((n._hotspot, len(self.procs)), ([], 1))

    def test_range_follows_the_address(self):
        self.hotspot(ip="10.0.7.1")
        self.assertIn("dhcp-range=10.0.7.10,10.0.7.100,12h\n", (self.dir / "hotspot-dnsmasq.conf").read_text())


class CastTest(NewHome):
    def test_devices_keep_their_connection(self):
        """The next scan must not close what the connected devices use to find their address."""
        browsers, zeros = [], []
        info = lambda n: SimpleNamespace(friendly_name=n, cast_type="cast", host="1.2.3.4")

        class Browser:
            def __init__(self, listener, zconf): self.devices, self.zconf, self.stopped = {1: info("TV")}, zconf, False; browsers.append(self)
            def start_discovery(self): pass
            def stop_discovery(self): self.stopped = True
        zero = lambda: zeros.append(SimpleNamespace(closed=False, close=lambda: setattr(zeros[0], "closed", True))) or zeros[-1]
        chrome = SimpleNamespace(CastBrowser=Browser, discovery=SimpleNamespace(AbstractCastListener=object),
                                 get_chromecast_from_cast_info=lambda i, z: mock.Mock())
        g = GC.GooglecastModule({"discovery_timeout": .01, "auto_discover": False}, Recorder()); g.log.disabled = True
        self.addCleanup(setattr, g.log, "disabled", False)
        with mock.patch.dict(sys.modules, pychromecast=chrome, zeroconf=SimpleNamespace(Zeroconf=zero)):
            g._discover_once(); browsers[0].devices[2] = info("Radio"); g._discover_once()
        self.assertEqual((sorted(g._cast_devices), len(browsers), browsers[0].stopped, zeros[0].closed), (["Radio", "TV"], 1, False, False))
        g.stop()
        self.assertEqual((browsers[0].stopped, zeros[0].closed), (True, True))

    def test_camera_on_a_tv_has_its_token(self):
        bus = EventBus()
        g = GC.GooglecastModule({}, bus); g.log.disabled = True; self.addCleanup(setattr, g.log, "disabled", False)
        g.cast_url = mock.Mock()
        self.assertRaisesRegex(RuntimeError, "Kamera neběží", g.cast_camera_stream, "TV")
        c = CAM.CameraModule({"stream_port": 8181, "stream_token": "tok"}, bus); c.load()
        self.assertRaisesRegex(RuntimeError, "Kamera neběží", g.cast_camera_stream, "TV")
        c._status = ModuleStatus.RUNNING; g.cast_camera_stream("TV")
        self.assertRegex(g.cast_url.call_args.args[1], r"^http://[\d.a-z]+:8181/stream\?token=tok$")


@unittest.skipIf(os.name == "nt", "process groups")
class ProgramsTest(NewHome):
    def test_stop_ends_also_what_the_shell_started(self):
        d = DV.DevModule({"http": {"enabled": False}}, Recorder()); d.log.disabled = True
        self.addCleanup(setattr, d.log, "disabled", False)
        alive = lambda pid: subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] not in ("", "Z")
        for cmd in ("cd / ; sleep 60 & echo $! ; wait", "sleep 60 & echo $!"):          # also with the shell gone
            d.start_process("p", cmd)
            self.assertTrue(wait_for(lambda: d.get_process_output("p"))); pid = int(d.get_process_output("p")[0]); time.sleep(.2)
            self.assertTrue(d.list_processes()[0]["running"]); self.assertTrue(alive(pid))
            d.stop_process("p")
            self.assertTrue(wait_for(lambda: not alive(pid))); self.assertFalse(d.list_processes()[0]["running"])

    def test_stubborn_program(self):
        d = DV.DevModule({"http": {"enabled": False}}, Recorder()); d.log.disabled = True
        self.addCleanup(setattr, d.log, "disabled", False)
        d.start_process("p", "trap '' TERM; echo ready; while :; do sleep 0.1; done")
        self.assertTrue(wait_for(lambda: d.get_process_output("p"))); d.stop_process("p")
        self.assertTrue(wait_for(lambda: not d.list_processes()[0]["running"]))


class TailscaleTest(unittest.TestCase):
    def test_status_is_asked_for_once(self):
        t = TS.TailscaleModule({}, Recorder())
        status = {"BackendState": "Running", "TailscaleIPs": ["100.1.2.3"], "Self": {"HostName": "pi"}, "Peer": {"a": {}}}
        want = {"connected": True, "ip": "100.1.2.3", "hostname": "pi", "peers": 1}
        for out, code, expected in ((json.dumps(status), 0, want), ("", 1, {"connected": False, "ip": "", "hostname": "", "peers": 0}),
                                    (json.dumps({"BackendState": "NoState", "TailscaleIPs": None, "Self": None, "Peer": None}), 0,
                                     {"connected": False, "ip": "", "hostname": "", "peers": 0})):
            with mock.patch.object(TS.subprocess, "run", return_value=answer(code, out)) as run:
                info = t.get_status_info()
            self.assertEqual((run.call_count, {k: info[k] for k in want}), (1, expected))


if __name__ == "__main__":
    unittest.main()
