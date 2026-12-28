"""Code review of 2026-12-27, the rest: core, planned jobs, automation. Run: python -m unittest discover tests"""
import contextlib, json, logging, os, sys, tempfile, threading, time, types, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import psutil                                                   # noqa: F401
except ImportError:
    sys.modules["psutil"] = types.ModuleType("psutil")

from tests.test_review_fixes import FakeGpio, TempDir               # noqa: E402
from rpicore.core import lastruns as L, logger, manager as MGR      # noqa: E402
from rpicore.core.eventbus import EventBus                          # noqa: E402
from rpicore.modules.automation import module as A                  # noqa: E402
from rpicore.modules.base import BaseModule, ModuleInfo, ModuleStatus, num      # noqa: E402
from rpicore.modules.utility import module as U                     # noqa: E402

try:
    import yaml
    from rpicore.core import config as C
except ImportError:
    yaml = None


def wait_for(what, seconds=3.0):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(.01)
    return bool(what())


class NewHome(TempDir):
    """Everything saved under the home folder goes to a new one."""
    def setUp(self):
        super().setUp()
        p = mock.patch.object(Path, "home", return_value=self.dir); p.start(); self.addCleanup(p.stop)


# ── log ──────────────────────────────────────────────────────

class LogTest(TempDir):
    def test_colours_only_on_the_screen(self):
        root = logging.getLogger("rpicore"); old = root.handlers[:]; root.handlers[:] = []
        level = root.level
        try:
            with mock.patch.object(logger, "LOG_DIR", self.dir), mock.patch.object(logger, "LOG_FILE", self.dir / "a.log"), \
                    mock.patch("sys.stderr") as screen:
                logger.setup()
                logging.getLogger("rpicore.test").warning("careful")
            text = (self.dir / "a.log").read_text(encoding="utf-8")
            self.assertRegex(text, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d WARNING  rpicore\.test: careful\n$")
            self.assertIn("\x1b[33mWARNING", "".join(c.args[0] for c in screen.write.call_args_list))
        finally:
            for h in root.handlers:
                h.close()
            root.handlers[:] = old; root.setLevel(level)


# ── settings ─────────────────────────────────────────────────

@unittest.skipUnless(yaml, "needs PyYAML")
class ConfigTest(TempDir):
    def setUp(self):
        super().setUp()
        self.cfg = self.dir / "config.yaml"
        for name, path in (("_USER_CFG", self.cfg), ("_GOOD_CFG", self.dir / "config.yaml.good")):
            p = mock.patch.object(C, name, path); p.start(); self.addCleanup(p.stop)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("RPICORE_")}

    def load(self, **env):
        p = mock.patch.dict(os.environ, {**self.env, **env}, clear=True); p.start(); self.addCleanup(p.stop)
        c = C.ConfigLoader(); c.load_all()
        return c

    def saved(self, c):
        c.save_user()
        return yaml.safe_load(self.cfg.read_text()) or {}

    def test_own_profile_survives_a_save(self):
        self.cfg.write_text("core:\n  profile: smooth\n")
        c = self.load()
        self.assertEqual(c.get("core", "profile"), "smooth")
        self.assertEqual(self.saved(c), {"core": {"profile": "smooth"}})
        c = self.load(RPICORE_PROFILE="lite")               # the installer's choice wins, but isn't written over it
        self.assertEqual((c.get("core", "profile"), self.saved(c)), ("lite", {"core": {"profile": "smooth"}}))

    def test_profile_from_the_installer_is_not_saved(self):
        self.assertEqual(self.saved(self.load(RPICORE_PROFILE="smooth")), {})

    def test_nonsense_in_core_does_not_stop_the_start(self):
        self.cfg.write_text("core: smooth\n")
        self.assertEqual(self.load().get("core", "profile"), "lite")

    def test_environment(self):
        c = self.load(RPICORE_NETWORK_PORT="5353", RPICORE_MEDIA_USB_DAC_ENABLED="true", RPICORE_MEDIA_NEW_KEY="a b",
                      RPICORE_USER="pi", RPICORE_PASSWORD="secret", RPICORE_WEBUI_PORT="8889")
        self.assertEqual(c.get("modules", "network", "port"), 5353)
        self.assertIs(c.get("modules", "media", "usb_dac", "enabled"), True)
        self.assertEqual(c.get("modules", "media", "new_key"), "a b")
        self.assertEqual(c.get("modules", "webui", "port"), 8889)
        self.assertEqual([c.get(k) for k in ("user", "password", "network")], [None] * 3)
        c.set("modules", "media", "volume", 33)
        self.assertEqual(self.saved(c), {"modules": {"media": {"volume": 33}}})


# ── module manager ───────────────────────────────────────────────

class Box(BaseModule):
    INFO = ModuleInfo(name="box", version="1", description="")
    calls, broken = [], None

    def start(self):
        self.calls.append("start")
        if self.broken:
            raise RuntimeError(self.broken)

    def stop(self): self.calls.append("stop")


class ManagerTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {}
        store = SimpleNamespace(get_module_config=lambda n: dict(self.cfg.get(n, {})), save_user=lambda: None,
                                set=lambda _, n, k, v: self.cfg.setdefault(n, {}).__setitem__(k, v))
        self.classes = {n: type(n, (Box,), {"INFO": ModuleInfo(name=n, version="1", description=""), "calls": []})
                        for n in ("box", "camera", "media", "webui", "utility")}
        p = mock.patch.object(MGR, "_discover_module_class", self.classes.get); p.start(); self.addCleanup(p.stop)
        self.m = MGR.ModuleManager(store, EventBus())
        MGR.log.disabled = True; self.addCleanup(setattr, MGR.log, "disabled", False)

    def test_only_running_modules_are_offered_to_be_stopped(self):
        for n in ("camera", "media", "box"):
            self.m.load(n)
        self.m.start("media")
        u = U.UtilityModule({}, self.m._bus)
        self.assertEqual([c["module"] for c in u._throttle_candidates()], ["media"])

    def test_module_in_error_can_be_stopped(self):
        box = self.classes["box"]; box.broken = "no device"
        self.m.load("box")
        self.assertRaises(RuntimeError, self.m.start, "box")
        self.assertEqual(self.m.get("box").status, ModuleStatus.ERROR)
        self.m.stop("box")
        self.assertEqual((self.m.get("box").status, box.calls), (ModuleStatus.STOPPED, ["start", "stop"]))

    def test_start_after_an_error_cleans_up_first(self):
        box = self.classes["box"]; box.broken = "no device"
        self.m.load("box")
        self.assertRaises(RuntimeError, self.m.start, "box")
        box.broken = None; box.calls.clear()
        with mock.patch.object(box, "stop", side_effect=RuntimeError("nothing to stop")) as stop:
            self.m.restart("box")
            self.assertEqual((stop.call_count, box.calls, self.m.get("box").status), (1, ["start"], ModuleStatus.RUNNING))
        box.broken = "again"; self.m.stop("box"); box.calls.clear()
        self.assertRaises(RuntimeError, self.m.start, "box")
        self.m.disable("box")
        self.assertEqual((box.calls, "box" in self.m._loaded), (["start", "stop"], False))

    def test_autostart_stays_on(self):
        self.cfg["box"] = {"auto_start": False}
        self.m.enable("box")
        box = self.m.get("box")
        self.assertIs(box.get_config()["auto_start"], True)
        box._config["auto_start"] = False; box._persist()       # an old copy inside the module
        self.assertIs(self.cfg["box"]["auto_start"], True)
        self.m.disable("box")
        self.assertIs(self.cfg["box"]["auto_start"], False)

    def test_start_without_the_web(self):
        with mock.patch.object(self.m, "available_modules", return_value=["box", "webui"]):
            self.cfg.update(box={"auto_start": True}, webui={"auto_start": True})
            self.m.autostart(skip=("webui",))
        self.assertEqual(list(self.m._loaded), ["box"])


# ── monitoring and planned jobs ──────────────────────────────────

class JobsTest(NewHome):
    def setUp(self):
        super().setUp()
        self.ran, self.boot = [], self.dir / "boot_id"
        self.boot.write_text("1\n")
        for p in (mock.patch.object(L, "_BOOT_ID", self.boot),
                  mock.patch.object(U.UtilityModule, "_climate_loop", lambda s: None),
                  mock.patch.object(U.subprocess, "run", side_effect=lambda cmd, **kw: self.ran.append(cmd))):
            p.start(); self.addCleanup(p.stop)

    def module(self, *jobs, **cfg):
        u = U.UtilityModule({"jobs": [{"id": c, "name": c, "cron": c, "command": c} for c in jobs], **cfg}, EventBus())
        u.log.disabled = True
        return u

    def tick(self, u, at):
        """Runs what is due at this time (HH:MM[:SS])."""
        when = time.mktime(time.strptime(f"2027-01-10 {at:0<8}".replace(" 0", " 0"), "%Y-%m-%d %H:%M:%S"))
        with mock.patch.object(U.time, "time", return_value=when), mock.patch.object(L.time, "time", return_value=when):
            u._tick_jobs()
        time.sleep(.02)
        ran, self.ran[:] = list(self.ran), []
        return ran

    def start(self, u, at):
        when = time.mktime(time.strptime(f"2027-01-10 {at}", "%Y-%m-%d %H:%M:%S"))
        with mock.patch.object(U.UtilityModule, "_loop", lambda s: None), mock.patch.object(L.time, "time", return_value=when), \
                mock.patch.object(U.time, "time", return_value=when):
            u.start()
        time.sleep(.02)
        ran, self.ran[:] = list(self.ran), []
        return ran

    def test_restart_runs_nothing_again(self):
        jobs = ("07:15", "*/3600", "boot")
        self.assertEqual(self.start(self.module(*jobs), "07:00:00"), ["boot"])
        u = self.module(*jobs); self.assertEqual(self.start(u, "07:10:00"), [])
        self.assertEqual([self.tick(u, t) for t in ("07:14:59", "07:15:05", "07:15:40")], [[], ["07:15"], []])
        u = self.module(*jobs); self.start(u, "07:15:45")
        self.assertEqual([self.tick(u, t) for t in ("07:15:50", "08:15:40", "08:15:45")], [[], [], ["*/3600"]])
        u = self.module(*jobs); self.start(u, "08:20:00")                       # goes on where it was
        self.assertEqual([self.tick(u, t) for t in ("08:20:01", "09:15:40", "09:15:46")], [[], [], ["*/3600"]])
        self.boot.write_text("2\n")
        self.assertEqual(self.start(self.module(*jobs), "09:20:00"), ["boot"])

    def test_new_job_waits_for_its_time(self):
        u = self.module(); self.start(u, "07:00:00")
        with mock.patch.object(u, "_persist"):
            u.add_job("a", "*/3600", "a"); u.add_job("b", "boot", "b")
            u._tick_jobs(); time.sleep(.02)
            self.assertEqual(self.ran, [])
            saved = u._config["jobs"]
        again = U.UtilityModule({"jobs": saved}, EventBus())
        self.assertEqual(self.start(again, "07:10:00"), [])

    def test_plan(self):
        for given, want in (("7:00", "07:00"), (" 07:05 ", "07:05"), ("23:59", "23:59"), ("*/30", "*/30"), ("boot", "boot")):
            self.assertEqual(U.UtilityModule._parse_cron(given), want)
        for bad in ("99:99", "24:00", "7:60", "7", "*/0", "*/", "* * * * *", ""):
            self.assertRaises(ValueError, U.UtilityModule._parse_cron, bad)
        u = self.module("7:00"); self.start(u, "06:59:00")
        self.assertEqual(self.tick(u, "07:00:10"), ["7:00"])

    def test_long_and_wrong_measuring_interval(self):
        """Jobs are checked every 10 s at the latest, and a zero doesn't keep the processor busy."""
        for interval, longest, samples in ((600, 10, 1), (0, 1, 60), ("abc", 10, 7), (None, 10, 7), ("5", 5, 13)):
            with self.subTest(interval=interval):
                u, now, waits, count = self.module(monitor_interval=interval), [0.0], [], []

                def wait(s):
                    waits.append(s); now[0] += s
                    if now[0] >= 60:
                        u._stop.set()
                with mock.patch.object(U.time, "monotonic", lambda: now[0]), mock.patch.object(u._stop, "wait", wait), \
                        mock.patch.object(u, "_sample", lambda: count.append(1)) as s, mock.patch.object(u, "_tick_jobs", lambda: None):
                    s.__name__ = "s"; u._loop()
                self.assertLessEqual(max(waits), longest)
                self.assertAlmostEqual(len(count), samples, delta=1)

    def test_text_in_the_limits(self):
        u = self.module(alert_cpu="85", alert_temp="hot", throttle={"cpu_threshold": "90 %", "ram_threshold": None})
        s, seen = {"cpu_percent": 95.0, "ram_percent": 50, "cpu_temp": 80}, []
        u._bus.on("system.alert.*", lambda d: seen.append((d["value"], d["threshold"])))
        u._latest = s; u._check_alerts(s); u._check_throttle(s)
        self.assertEqual(seen, [(95.0, 85.0), (80, 75.0)])
        self.assertEqual(u.get_throttle_advice()["issues"], ["high CPU"])

    def test_one_failure_does_not_end_the_monitoring(self):
        u = self.module(); u.log = mock.Mock()
        steps = mock.Mock(side_effect=OSError("sensor")); steps.__name__ = "x"
        for _ in range(5):
            u._guarded(steps)
        self.assertEqual((steps.call_count, u.log.error.call_count), (5, 1))

    def test_num(self):
        self.assertEqual([num(x, 7) for x in ("5", 5, None, "x", "nan", "inf", [], "1e3")], [5, 5, 7, 7, 7, 7, 7, 1000])
        self.assertEqual((num(0, 7, lo=1), num(99, 7, hi=50)), (1, 50))


# ── automation ───────────────────────────────────────────────

class AutomationTest(NewHome):
    def setUp(self):
        super().setUp()
        self.gpio, self.fired = FakeGpio(), []
        for p in (mock.patch.object(A, "GPIO", self.gpio, create=True), mock.patch.object(A, "HAS_GPIO", True)):
            p.start(); self.addCleanup(p.stop)

    def module(self, *rules, switches=(), start=True, **cfg):
        bus = EventBus()
        rules = [{"id": f"r{i}", "name": f"r{i}", "trigger": t, "action": a} for i, (t, a) in enumerate(rules)]
        m = A.AutomationModule({"rules": rules, "pin_switches": list(switches), "poll_interval": .02, **cfg}, bus)
        bus.tap(lambda e, d: self.fired.append(e) if not e.startswith(("automation.", "module.", "_core.")) else None)
        m.log = mock.Mock(); m._status = ModuleStatus.RUNNING
        m.load()
        if start:
            m.start(); self.addCleanup(m.stop)
        return m

    def pin(self, pin, value):
        self.gpio.drive[pin] = value; time.sleep(.15)
        fired, self.fired[:] = sorted(self.fired), []
        return fired

    def test_more_rules_on_one_pin(self):
        self.gpio.drive[22] = 0
        self.module(("gpio:22:HIGH", "event:emit:a"), ("gpio:22:HIGH", "event:emit:b"), ("gpio:22:LOW", "event:emit:c"))
        self.assertEqual([self.pin(22, v) for v in (0, 1, 1, 0, 1)], [[], ["a", "b"], [], ["c"], ["a", "b"]])

    def test_restart_is_not_a_change_of_the_pin(self):
        self.gpio.drive[22] = 1
        m = self.module(("gpio:22:HIGH", "event:emit:a"))
        self.assertEqual(self.pin(22, 1), [])
        m.stop(); m.start()
        self.assertEqual([self.pin(22, v) for v in (1, 0, 1)], [[], [], ["a"]])

    def test_rule_switched_on_again(self):
        self.gpio.drive[22] = 0
        m = self.module(("gpio:22:HIGH", "event:emit:a"))
        with mock.patch.object(m, "_persist"):
            m.toggle_rule("r0", False); self.assertEqual(self.pin(22, 1), [])
            m.toggle_rule("r0", True); self.assertEqual(self.pin(22, 1), [])
            self.assertEqual([self.pin(22, 0), self.pin(22, 1)], [[], ["a"]])

    def switches(self, *pulls):
        return [{"id": f"s{i}", "name": f"s{i}", "pin": 26, "pull": p, "multi_window_ms": 60, "debounce_ms": 5, "hold_time_ms": 5000,
                 "on_single": f"event:emit:s{i}"} for i, p in enumerate(pulls)]

    def press(self, pressed=0, idle=1):
        self.gpio.drive[26] = pressed; time.sleep(.15); self.gpio.drive[26] = idle; time.sleep(.3)
        fired, self.fired[:] = sorted(self.fired), []
        return fired

    def test_two_switches_on_one_pin(self):
        m = self.module(switches=self.switches("up", "up"))
        self.assertEqual(self.press(), ["s0", "s1"])
        with mock.patch.object(m, "_persist"):
            m.remove_switch("s0")
        self.assertEqual(self.press(), ["s1"])
        m.log.error.assert_not_called()

    def test_pin_keeps_the_resistor_of_the_switch_that_stays(self):
        m = self.module(switches=self.switches("up", "down"), start=False)
        self.assertEqual(self.gpio.pull[26], FakeGpio.PUD_DOWN)
        with mock.patch.object(m, "_persist"):
            m.remove_switch("s1")
        self.assertEqual(self.gpio.pull[26], FakeGpio.PUD_UP)

    def test_interval_counts_over_a_restart(self):
        clock = [1_800_000_000.0]
        with mock.patch.object(A.time, "time", lambda: clock[0]), mock.patch.object(L.time, "time", lambda: clock[0]):
            def run(m, seconds):
                clock[0] += seconds; time.sleep(.12)
                fired, self.fired[:] = list(self.fired), []
                return fired
            rules = (("interval:3600", "event:emit:hour"), ("interval:30", "event:emit:often"))
            m = self.module(*rules)
            self.assertEqual([run(m, s) for s in (0, 29, 1)], [[], [], ["often"]])
            self.assertEqual(run(m, 3570), ["hour", "often"])
            m.stop(); m = self.module(*rules)
            self.assertEqual([run(m, s) for s in (0, 29)], [[], []])
            m.stop(); clock[0] += 3500; m = self.module(*rules)
            self.assertEqual([run(m, s) for s in (0, 20, 60)], [[], [], ["hour", "often"]])
            clock[0] -= 86_400                                              # the clock went back
            self.assertEqual([run(m, s) for s in (0, 3599, 2)], [[], ["often"], ["hour"]])

    def test_time_rule_once_a_minute_even_after_a_restart(self):
        at = time.mktime(time.strptime("2027-01-10 07:10:05", "%Y-%m-%d %H:%M:%S"))
        with mock.patch.object(A.time, "time", lambda: at), mock.patch.object(L.time, "time", lambda: at):
            m = self.module(("time:7:10", "event:emit:a")); self.assertTrue(wait_for(lambda: self.fired))
            m.stop(); m = self.module(("time:7:10", "event:emit:a")); time.sleep(.15)
        self.assertEqual(self.fired, ["a"])

    def test_wrong_triggers(self):
        with self.assertLogs("rpicore.automation", "WARNING") as logged:
            m = self.module(("interval:abc", "event:emit:x"), ("interval:0", "event:emit:x"), ("gpio:x:HIGH", "event:emit:x"),
                            ("never", "event:emit:x"))
        self.assertEqual(len(logged.output), 4)
        time.sleep(.2)
        self.assertEqual((self.fired, m.log.error.call_count), ([], 0))
        with mock.patch.object(m, "_persist"):
            for bad in ("interval:abc", "interval:0", "interval:nan", "gpio:22", "gpio:22:ON", "time:25:00", "event:", "xyz"):
                self.assertRaises(ValueError, m.add_rule, "n", bad, "event:emit:x")
            for good in ("interval:60", "gpio:22:high", "gpio:22:0", "time:7.05", "event:camera.motion"):
                m.add_rule("n", good, "event:emit:x")
        self.assertEqual(len(m.list_rules()), 9)

    def test_lasting_error_is_logged_once(self):
        m = self.module(("gpio:22:HIGH", "event:emit:a"), switches=self.switches("up"))
        with mock.patch.object(m, "gpio_read", side_effect=RuntimeError("chip")):
            time.sleep(.3)
        time.sleep(.1)
        self.assertEqual(m.log.error.call_count, 2)                         # one for the rule, one for the switch

    def test_long_action_holds_up_nothing(self):
        hold, runs = threading.Event(), []
        self.addCleanup(hold.set)
        self.gpio.drive[22] = 0
        m = self.module(("gpio:22:HIGH", "module:media:slow"), ("gpio:22:LOW", "event:emit:quick"))
        m._bus.on("_core.call_module", lambda d: (runs.append(d["method"]), hold.wait(5)))
        self.assertEqual([self.pin(22, 1), self.pin(22, 0)], [[], ["quick"]])
        self.pin(22, 1)
        self.assertEqual(runs, ["slow"])                                    # and it doesn't pile up
        hold.set(); time.sleep(.05); self.pin(22, 0); self.pin(22, 1)
        self.assertEqual(runs, ["slow"] * 2)


if __name__ == "__main__":
    unittest.main()
