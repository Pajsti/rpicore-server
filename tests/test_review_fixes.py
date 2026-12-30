"""Fixes from the code review of 2026-12-27. Run: python -m unittest discover tests"""
import contextlib, json, os, sys, tempfile, threading, time, types, unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeGpio(types.ModuleType):
    """A chip with pull resistors; a pressed button drives the pin. Also keeps the tests off real pins on a Pi."""
    BCM, OUT, IN, HIGH, LOW, PUD_UP, PUD_DOWN = 11, 0, 1, 1, 0, 22, 21

    def __init__(self):
        super().__init__("RPi.GPIO")
        self.pull, self.drive = {}, {}

    def setmode(self, *a): pass
    def setwarnings(self, *a): pass
    def setup(self, pin, mode, pull_up_down=None, initial=None): self.pull[pin] = pull_up_down
    def output(self, pin, v): self.drive[pin] = v

    def input(self, pin):
        if pin not in self.pull:
            raise RuntimeError("You must setup() the GPIO channel first")
        return self.drive.get(pin, 1 if self.pull[pin] == self.PUD_UP else 0)

    def cleanup(self, pins=()):
        for p in pins:
            self.pull.pop(p, None)


sys.modules["gpiozero"] = types.ModuleType("gpiozero")
sys.modules["RPi"] = types.ModuleType("RPi")
sys.modules["RPi"].GPIO = sys.modules["RPi.GPIO"] = FakeGpio()

from rpicore.core.eventbus import EventBus                          # noqa: E402
from rpicore.core.files import write_atomic                         # noqa: E402
from rpicore.modules.automation import module as A                  # noqa: E402
from rpicore.modules.base import ModuleStatus                       # noqa: E402
from rpicore.modules.fishfeeder import module as F                  # noqa: E402
from rpicore.modules.media import module as M                       # noqa: E402
from rpicore.modules.webui import module as W                       # noqa: E402

try:
    import yaml
    from rpicore.core import config as C
except ImportError:
    yaml = None


class TempDir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    @contextlib.contextmanager
    def power_cut(self):
        """Everything up to the last step of a write happens, then the power goes out."""
        with mock.patch("os.replace", side_effect=OSError("power cut")):
            yield


# ── settings ─────────────────────────────────────────────────────────────────

@unittest.skipUnless(yaml, "needs PyYAML")
class ConfigTest(TempDir):
    GOOD = {"modules": {"webui": {"password_hash": "secret"}, "fishfeeder": {"feed_times": ["07:15"]}}}
    TYPO = "modules:\n  webui:\n    password_hash: secret\n   fishfeeder: [07:15\n"

    def setUp(self):
        super().setUp()
        self.cfg, self.good = self.dir / "config.yaml", self.dir / "config.yaml.good"
        for name, path in (("_USER_CFG", self.cfg), ("_GOOD_CFG", self.good)):
            p = mock.patch.object(C, name, path); p.start(); self.addCleanup(p.stop)
        C.log.disabled = True; self.addCleanup(setattr, C.log, "disabled", False)

    def start(self):
        c = C.ConfigLoader(); c.load_all()
        return c

    def broken(self):
        return sorted(p.name for p in self.dir.glob("config.yaml.broken-*"))

    def mine(self, c):
        return c.get("modules", "webui", "password_hash"), c.get("modules", "fishfeeder", "feed_times")

    def test_typo_keeps_the_last_good_settings(self):
        self.cfg.write_text(yaml.safe_dump(self.GOOD))
        self.assertEqual(self.start().broken, "")
        for damaged in (self.TYPO, "just text", "- a list", "", "# nothing\n", "a: \0\0\0",
                        "modules:\nwebui:\n  password_hash: secret\n",                      # wrong indents
                        "  webui:\n    password_hash: secret\n",
                        "modules:\n  webui:\n  password_hash: secret\n  fishfeeder:\n    feed_times: ['07:15']\n"):
            with self.subTest(damaged=damaged[:12]):
                self.cfg.write_text(damaged)
                c = self.start()
                self.assertEqual(self.mine(c), ("secret", ["07:15"]))
                self.assertEqual(self.broken(), [c.broken])
                self.assertEqual((self.dir / c.broken).read_text(), damaged)       # the owner's edit isn't lost
                self.assertEqual(self.mine(self.start()), ("secret", ["07:15"]))   # nor after another restart
                c.set("modules", "media", "volume", 55); c.save_user()
                again = self.start()
                self.assertEqual((again.broken, *self.mine(again)), ("", "secret", ["07:15"]))
                self.assertEqual(again.get("modules", "media", "volume"), 55)
                (self.dir / c.broken).unlink()

    def test_real_edits_are_accepted(self):
        default = self.mine(self.start())
        self.cfg.write_text(yaml.safe_dump(self.GOOD)); self.start()
        for text, want in (("modules:\n  webui:\n    password_hash: new\n  tailscale:\n", ("new", default[1])),      # a removed module
                           ("core:\n  profile: smooth\nmodules:\n  fishfeeder:\n    feed_times: []\n", (default[0], []))):
            self.cfg.write_text(text)
            c = self.start()
            self.assertEqual((c.broken, *self.mine(c)), ("", *want))

    def test_typo_without_a_copy(self):
        self.cfg.write_text(self.TYPO)
        c = self.start()
        c.set("modules", "media", "volume", 55); c.save_user()
        self.assertEqual((self.dir / c.broken).read_text(), self.TYPO)

    def test_deleting_the_file_means_defaults(self):
        self.cfg.write_text(yaml.safe_dump(self.GOOD)); self.start()
        self.cfg.unlink()
        c = self.start()
        self.assertEqual((c.broken, self.broken()), ("", []))
        self.assertNotEqual(self.mine(c)[0], "secret")

    def test_full_card_does_not_stop_the_start(self):
        self.cfg.write_text(yaml.safe_dump(self.GOOD)); self.start()
        self.cfg.write_text(self.TYPO)
        with mock.patch.object(C.shutil, "copy2", side_effect=OSError("No space left")):
            c = self.start()
        self.assertEqual(self.mine(c), ("secret", ["07:15"]))
        self.assertEqual(self.cfg.read_text(), self.TYPO)
        self.good.unlink(); self.cfg.write_text(yaml.safe_dump(self.GOOD))
        with mock.patch.object(C, "write_atomic", side_effect=OSError("No space left")):
            self.assertEqual(self.mine(self.start()), ("secret", ["07:15"]))

    def test_power_cut_during_a_save(self):
        self.cfg.write_text(yaml.safe_dump(self.GOOD))
        c = self.start(); c.set("modules", "media", "volume", 55)
        with self.power_cut(), self.assertRaises(OSError):
            c.save_user()
        self.assertEqual(self.mine(self.start()), ("secret", ["07:15"]))


# ── access list ──────────────────────────────────────────────────────────────

class AccessListTest(TempDir):
    ADMIN, CHILD, NEW = "192.168.7.10", "192.168.7.20", "192.168.7.30"

    def setUp(self):
        super().setUp()
        p = mock.patch.object(W.Path, "home", return_value=self.dir); p.start(); self.addCleanup(p.stop)
        W._log.disabled = True; self.addCleanup(setattr, W._log, "disabled", False)
        acl = W.IPACLManager()
        for ip in (self.ADMIN, self.CHILD):
            acl.touch(ip)
        acl.set_role(self.ADMIN, "admin"); acl.set_role(self.CHILD, "custom", ["feeder"])
        self.file, self.good = acl._path, acl._good

    def rights(self, acl=None):
        acl = acl or W.IPACLManager()
        return [len(acl.get_perms(ip)) for ip in (self.ADMIN, self.CHILD, self.NEW)]

    def test_damaged_list_gives_nobody_more_rights(self):
        full, everything = self.file.read_text(), len(W.ALL_PERMS)
        self.assertEqual(self.rights(), [everything, 1, 0])
        for damaged in (full[:len(full) // 2], "", "[]", '{"_meta": 1}', "\0" * 50):
            self.file.write_text(damaged)
            self.assertEqual(self.rights(), [everything, 1, 0], damaged[:12])

    def test_damaged_list_without_a_copy(self):
        self.good.unlink(); self.file.write_text('{"_meta": {"mo')
        acl = W.IPACLManager()
        self.assertEqual(self.rights(acl), [0, 0, 0])
        self.assertFalse(acl.is_admin(self.ADMIN))
        acl.touch(self.NEW)
        self.assertEqual(self.rights(), [0, 0, 0])               # nor after a restart, when the file is whole again
        acl.set_role(self.NEW, "admin")
        self.assertEqual(self.rights(), [0, 0, len(W.ALL_PERMS)])

    def test_copy_is_made_by_the_first_start(self):
        self.good.unlink(); W.IPACLManager()
        self.file.write_text("{")
        self.assertEqual(self.rights(), [len(W.ALL_PERMS), 1, 0])

    def test_unreadable_folder_does_not_lock_anybody_out(self):
        self.good.unlink()
        with mock.patch.object(W.rights, "write_atomic", side_effect=OSError("No space left")):
            self.assertEqual(self.rights(), [len(W.ALL_PERMS), 1, 0])

    def test_new_installation_still_lets_the_owner_in(self):
        self.file.unlink()
        self.assertEqual(self.rights(), [len(W.ALL_PERMS)] * 3)

    def test_power_cut_during_a_save(self):
        acl, before = W.IPACLManager(), self.file.read_text()
        with self.power_cut():
            acl.set_role(self.CHILD, "admin")
        self.assertEqual(self.file.read_text(), before)

    def test_counters_are_not_copied(self):
        acl, before = W.IPACLManager(), self.good.read_text()
        acl.touch(self.CHILD)
        self.assertEqual(json.loads(self.file.read_text())[self.CHILD]["count"], 2)
        self.assertEqual(self.good.read_text(), before)


class FilesTest(TempDir):
    def test_write(self):
        p = self.dir / "new" / "a.txt"
        write_atomic(p, "ěšč\n")
        write_atomic(p, "x\n", sync=False)
        self.assertEqual((p.read_text(encoding="utf-8"), [f.name for f in p.parent.iterdir()]), ("x\n", ["a.txt"]))

    @unittest.skipIf(os.name == "nt", "Linux only")
    def test_permissions(self):
        p = self.dir / "a.txt"
        write_atomic(p, "x", mode=0o600); self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        write_atomic(p, "y"); self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        write_atomic(p, "z", mode=0o640); self.assertEqual(p.stat().st_mode & 0o777, 0o640)


# ── the stop button ──────────────────────────────────────────────────────────

class StopButtonTest(unittest.TestCase):
    def test_systemd_starts_it_again(self):
        """Restart=on-failure only reacts to an exit code other than 0."""
        installer = (Path(__file__).resolve().parents[1] / "install.sh").read_text(encoding="utf-8")
        unit = installer.split('cat > "$SERVICE" << UNIT\n')[1].split("\nUNIT\n")[0]
        self.assertIn("\nRestart=on-failure\n", unit)
        ui, stopped = W.WebuiModule({}, EventBus()), []
        ui._manager = SimpleNamespace(stop_all=lambda: stopped.append(True))
        with mock.patch.object(W.os, "_exit") as leave, mock.patch.object(W.time, "sleep"):
            ui._do_shutdown()
        self.assertEqual(stopped, [True])
        self.assertNotIn(leave.call_args.args[0], (0, None))


# ── buttons on GPIO ──────────────────────────────────────────────────────────

class ButtonTest(unittest.TestCase):
    def setUp(self):
        self.gpio, self.fired = FakeGpio(), []
        for p in (mock.patch.object(A, "GPIO", self.gpio, create=True), mock.patch.object(A, "HAS_GPIO", True)):
            p.start(); self.addCleanup(p.stop)

    def module(self, pull="up"):
        bus = EventBus()
        m = A.AutomationModule({"pin_switches": [{"id": "a", "name": "button", "pin": 26, "pull": pull, "hold_time_ms": 200,
                                                  "multi_window_ms": 100, "debounce_ms": 10, "on_single": "event:emit:single",
                                                  "on_hold": "event:emit:hold"}]}, bus)
        for name in ("single", "hold"):
            bus.on(name, lambda d, n=name: self.fired.append(n))
        m.log.disabled = True; m._status = ModuleStatus.RUNNING
        m.load(); m.start()
        self.addCleanup(m._stop_event.set)
        return m

    def press(self, seconds, level=0):
        self.gpio.drive[26] = level; time.sleep(seconds); del self.gpio.drive[26]; time.sleep(.35)
        fired, self.fired[:] = list(self.fired), []
        return fired

    def test_restart_of_the_module_presses_nothing(self):
        for pull, down in (("up", 0), ("down", 1)):
            with self.subTest(pull=pull):
                m = self.module(pull)
                for _ in range(2):
                    m.stop(); self.assertEqual(self.gpio.pull, {})
                    m.start(); time.sleep(.6)
                    self.assertEqual(self.fired, [])
                    self.assertEqual(self.press(.1, down), ["single"])          # and the button still works
                    self.assertEqual(self.press(.5, down), ["hold"])
                m.stop()

    def test_button_held_from_the_start_waits_for_a_release(self):
        self.gpio.drive[26] = 0
        m = self.module(); time.sleep(.6)
        self.assertEqual(self.fired, [])
        del self.gpio.drive[26]; time.sleep(.3)
        self.assertEqual(self.fired, [])
        self.assertEqual(self.press(.5), ["hold"])
        m.stop()

    def test_reading_a_released_pin_keeps_its_resistor(self):
        m = self.module(); m.stop()
        self.assertEqual((m.gpio_read(26), self.gpio.pull[26]), (1, FakeGpio.PUD_UP))
        self.assertEqual((m.gpio_read(5), self.gpio.pull[5]), (0, FakeGpio.PUD_DOWN))


# ── feeding ──────────────────────────────────────────────────────────────────

class FakeRelay:
    backend, is_on = "test", False
    def __init__(self, *a): pass
    def on(self): self.is_on = True
    def off(self): self.is_on = False
    def close(self): pass


class FeederTest(TempDir):
    PLAN = {"feed_times": ["07:15", "18:00"], "cycles": 1, "pulse_on_ms": 1, "gap_ms": 0, "pause_ms": 0}

    def setUp(self):
        super().setUp()
        self.now, self.mono, self.events = datetime(2027, 1, 10, 7, 0), 0.0, []
        test = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return test.now
        fake_time = SimpleNamespace(monotonic=lambda: self.mono, time=time.time, sleep=time.sleep)
        for p in (mock.patch.object(F, "datetime", Clock), mock.patch.object(F, "time", fake_time),
                  mock.patch.object(F, "_Relay", FakeRelay), mock.patch.object(F, "_STATE_FILE", self.dir / "s" / "feeder.json")):
            p.start(); self.addCleanup(p.stop)

    def start(self, **cfg):
        """A new RPIcore. Only the clock moves, in run()."""
        bus = EventBus()
        bus.tap(lambda e, d: self.events.append((e.split(".")[1], d.get("result") or d.get("count") or d["source"])))
        f = F.FishfeederModule({**self.PLAN, **cfg}, bus)
        f.log.disabled = True; f.load()
        return f

    def finish(self):
        for t in threading.enumerate():
            if t.name == "fishfeeder-feed":
                t.join()

    def run_until(self, f, end, step=1.0, jump=None):
        """Runs the scheduler in this thread until this time and returns what happened.
        jump=(from, to): the clock is set to another time on the way."""
        end, jump = datetime.fromisoformat(f"2027-01-{end}"), [datetime.fromisoformat(f"2027-01-{j}") for j in jump or ()]

        def tick(_):
            self.finish()
            self.now += timedelta(seconds=step); self.mono += step
            if jump and self.now >= jump[0]:
                self.now = jump[1]; jump.clear()
            if self.now >= end:
                f._stop_event.set()
        f._stop_event.clear()
        with mock.patch.object(f._stop_event, "wait", tick):
            f._scheduler_loop()
        events, self.events[:] = list(self.events), []
        return events

    AUTO = [("started", "automatické"), ("fed", "ok")]

    def test_feeds_by_the_plan(self):
        self.assertEqual(self.run_until(self.start(), "12 00:00", 10), self.AUTO * 4)

    def test_restart_in_the_same_minute_does_not_feed_again(self):
        self.assertEqual(self.run_until(self.start(), "10 07:15:05"), self.AUTO)
        for _ in range(3):
            self.assertEqual(self.run_until(self.start(), f"10 07:15:{self.now.second + 10}"), [])
        self.assertEqual(self.run_until(self.start(), "10 18:01", 10), self.AUTO)

    def test_clock_behind_after_a_power_cut_does_not_feed_again(self):
        self.run_until(self.start(), "10 07:16")
        self.now = datetime(2027, 1, 10, 7, 14)
        self.assertEqual(self.run_until(self.start(), "10 09:00", 10), [])

    def test_missed_feeding_is_reported_once(self):
        self.run_until(self.start(), "10 07:14")
        self.now = datetime(2027, 1, 10, 7, 20)
        f = self.start()
        self.assertEqual(self.run_until(f, "10 07:21:50"), [])           # the web server isn't up yet
        self.assertEqual(self.run_until(self.start(), "10 07:40"), [("missed", 1)])
        f = self.start()
        self.assertEqual(self.run_until(f, "10 08:00"), [])
        self.assertEqual([(h["ts"], h["result"]) for h in f.get_history()], [("2027-01-10T07:15:00", "vynecháno")])
        self.assertIsNone(f.get_state()["last_feed"])                     # it isn't a feeding

    def test_long_outage(self):
        f = self.start(); self.run_until(f, "10 07:16"); f.feed_now(); self.finish()
        self.events.clear()
        self.now = datetime(2027, 1, 20, 12, 0)
        f = self.start()
        self.assertEqual(self.run_until(f, "20 12:10"), [("missed", 20)])
        h = f.get_history(50)
        self.assertEqual([x["result"] for x in h], ["vynecháno"] * 5 + ["ok"] * 2)
        self.assertEqual(f.get_state()["last_feed"], h[5])

    def setUpState(self):
        """RPIcore stopped at 07:05."""
        self.now = datetime(2027, 1, 10, 7, 5)
        F._STATE_FILE.write_text(json.dumps({"checked": "2027-01-10 07:04"}))

    def test_clock_jump_while_running(self):
        """No battery-backed clock: the Pi starts with an old time until it asks the internet."""
        self.run_until(self.start(), "10 07:05")
        for at in ("10 07:05:20", "10 07:09"):                            # soon after the start, or later
            self.setUpState()
            self.assertEqual(self.run_until(self.start(), "10 07:33", jump=(at, "10 07:30")), [("missed", 1)])
        self.now = datetime(2027, 1, 10, 17, 50)
        self.assertEqual(self.run_until(self.start(), "10 18:05", jump=("10 18:00:30", "10 17:59")), self.AUTO)     # back

    def test_clock_that_used_to_be_wrong(self):
        self.now = datetime(2027, 1, 30, 7, 0)
        self.run_until(self.start(), "30 07:16")
        self.now = datetime(2027, 1, 10, 7, 10)
        self.assertEqual(self.run_until(self.start(), "10 07:20"), self.AUTO)
        self.now = datetime(2027, 1, 10, 18, 30)
        self.assertEqual(self.run_until(self.start(), "10 18:35"), [("missed", 1)])

    def test_new_plan_does_not_look_back(self):
        f = self.start(); self.run_until(f, "10 07:16")
        self.now = datetime(2027, 1, 10, 10, 0)
        f.set_schedule(["06:00", "09:00", "11:00"])
        self.now = datetime(2027, 1, 10, 10, 30)
        self.assertEqual(self.run_until(self.start(feed_times=["06:00", "09:00", "11:00"]), "10 10:40"), [])
        self.now = datetime(2027, 1, 10, 11, 5)
        self.assertEqual(self.run_until(self.start(feed_times=["06:00", "09:00", "11:00"]), "10 11:10"), [("missed", 1)])

    def test_nothing_is_missed_while_the_plan_is_off(self):
        self.run_until(self.start(), "10 07:14")
        self.now = datetime(2027, 1, 10, 7, 30)
        self.assertEqual(self.run_until(self.start(schedule_enabled=False), "10 07:40"), [])

    def test_cut_off_feeding_is_reported(self):
        f = self.start(cycles=1, gap_ms=60_000)
        self.now = datetime(2027, 1, 10, 7, 15)
        with mock.patch.object(threading.Thread, "start"):               # the power goes out before the end
            f._slots = ["2027-01-10 07:15"]; f._feed_async("automatické")
        self.events.clear()
        f = self.start()
        self.assertEqual(self.run_until(f, "10 07:20"), [("fed", "přerušeno")])
        self.assertEqual(f.get_state()["last_feed"]["result"], "přerušeno")
        self.assertEqual(self.run_until(self.start(), "10 07:30"), [])

    def test_feeding_goes_on_whatever_is_in_the_file(self):
        F._STATE_FILE.parent.mkdir()
        for bad in ("{", "[]", '{"slots": 5}', '{"checked": "nonsense", "history": [1]}', '{"checked": "2027-01-10 07:00", "running": 3}'):
            with self.subTest(bad=bad):
                F._STATE_FILE.write_text(bad)
                self.now = datetime(2027, 1, 10, 7, 10)
                self.assertEqual(self.run_until(self.start(), "10 07:16")[-2:], self.AUTO)

    def test_old_file_keeps_its_history(self):
        F._STATE_FILE.parent.mkdir()
        old = {"ts": "2027-01-09T18:00:18", "source": "automatické", "result": "ok", "cycles": 1}
        F._STATE_FILE.write_text(json.dumps({"history": [old]}))
        f = self.start()
        self.assertEqual(self.run_until(f, "10 07:20"), self.AUTO)
        self.assertEqual(f.get_history()[1], old)


# ── "next" on the last song ──────────────────────────────────────────────────

class FakeQueue:
    """The part of MPD that matters for "next"; next on the last song stops, as in MPD."""
    LIBRARY = ["a.mp3", "b.mp3", "c.mp3"]

    def __init__(self, songs, pos=0, state="play", **flags):
        self.songs, self.pos, self.state, self.flags = list(songs), pos, state, flags

    def status(self):
        st = {"state": self.state, "playlistlength": str(len(self.songs)), "songid": str(self.pos), **self.flags}
        if self.state != "stop":
            st["song"] = str(self.pos)
        if self.pos + 1 < len(self.songs) or self.flags.get("repeat") == "1":
            st["nextsong"] = str((self.pos + 1) % len(self.songs))
        return st

    def currentsong(self): return {"file": self.songs[self.pos]} if self.state != "stop" else {}
    def listall(self): return list(self.LIBRARY)
    def add(self, f): self.songs.append(f)

    def next(self):
        if self.state == "stop":
            raise M.MPDError("ACK [55@0] {next} Not playing")
        n = self.status().get("nextsong")
        self.pos, self.state = (int(n), "play") if n else (0, "stop")

    def previous(self): self.pos = max(0, self.pos - 1)


class NextSongTest(unittest.TestCase):
    def press_next(self, queue, times=1, **cfg):
        m = M.MediaModule({"autoplay_library": False, **cfg}, EventBus())
        m.log.disabled = True; m._mpd = queue
        for _ in range(times):
            m.next_track()
        return queue.state, queue.songs[queue.pos]

    def test_song_from_the_library_goes_on(self):
        for autoplay in (False, True):
            self.assertEqual(self.press_next(FakeQueue(["a.mp3"]), autoplay_library=autoplay), ("play", "b.mp3"))
        self.assertEqual(self.press_next(FakeQueue(["a.mp3"]), times=3), ("play", "a.mp3"))     # round the library
        self.assertEqual(self.press_next(FakeQueue(["b.mp3"], state="pause")), ("play", "c.mp3"))

    def test_previous_goes_back(self):
        q = FakeQueue(["a.mp3"]); self.press_next(q, 2); q.previous()
        self.assertEqual(q.songs[q.pos], "b.mp3")

    def test_own_queue_comes_first(self):
        q = FakeQueue(["c.mp3", "a.mp3"])
        self.assertEqual((self.press_next(q), q.songs), (("play", "a.mp3"), ["c.mp3", "a.mp3"]))
        q = FakeQueue(["c.mp3", "a.mp3"], pos=1, repeat="1")
        self.assertEqual((self.press_next(q), len(q.songs)), (("play", "c.mp3"), 2))

    def test_shuffle_picks_another_song(self):
        for _ in range(10):
            self.assertIn(self.press_next(FakeQueue(["a.mp3"], random="1"))[1], ("b.mp3", "c.mp3"))

    def test_nowhere_to_go_keeps_playing(self):
        q = FakeQueue(["http://radio.example/stream"])
        self.assertEqual((self.press_next(q), len(q.songs)), (("play", "http://radio.example/stream"), 1))
        with mock.patch.object(FakeQueue, "LIBRARY", []):
            self.assertEqual(self.press_next(FakeQueue(["a.mp3"])), ("play", "a.mp3"))
        q = FakeQueue(["a.mp3"])
        with mock.patch.object(FakeQueue, "listall", side_effect=RuntimeError("busy")):
            self.assertRaises(RuntimeError, self.press_next, q)                         # the panel shows it
        self.assertEqual(q.state, "play")
        self.assertRaises(RuntimeError, self.press_next, FakeQueue(["a.mp3"], state="stop"))


if __name__ == "__main__":
    unittest.main()
