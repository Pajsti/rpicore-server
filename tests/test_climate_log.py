"""History of the climate sensor and the safety net of a higher camera resolution. Run: python -m unittest discover tests"""
import json, math, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if "psutil" not in sys.modules:
    try: import psutil  # noqa: F401
    except ImportError: sys.modules["psutil"] = mock.MagicMock()
from rpicore.core.eventbus import EventBus  # noqa: E402
from rpicore.modules.camera import high_res as H, module as C  # noqa: E402
from rpicore.modules.utility import climate_log as L, module as U  # noqa: E402

T0 = 1_800_000_000


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); self.dir = Path(d.name)


class ClimateLogTest(Base):
    def setUp(self):
        super().setUp(); self.file = self.dir / "a" / "climate.csv"

    def log(self, now=T0 + 400 * 86400):
        x = L.ClimateLog(self.file); x.load(now); return x

    def test_survives_a_restart(self):
        a = self.log(); self.assertIsNone(a.first); self.assertTrue(a.due(T0))
        a.add(T0, 18.126, 40.26, 1001.04); a.add(T0 + 300, -3.5, None, None)
        self.assertFalse(a.due(T0 + 599)); self.assertTrue(a.due(T0 + 600))
        b = self.log()
        self.assertEqual(b.rows(0), [(T0, 18.13, 40.3, 1001.0), (T0 + 300, -3.5, None, None)])
        self.assertEqual(b.first, T0)

    def test_broken_lines(self):
        self.file.parent.mkdir()
        self.file.write_bytes(f"nonsense\n{T0},20,50,960\n\xff\n5,1,1,1\n{T0 + 9e9},20,50,960\n{T0 + 600},21,,\n{T0 + 300},22,50,960\n{T0 + 900},2".encode("latin-1"))
        a = self.log()
        self.assertEqual([r[:2] for r in a.rows(0)], [(T0, 20), (T0 + 300, 22), (T0 + 600, 21)])
        a.add(T0 + 1200, 23, 50, 960)                       # after a line cut off by a power cut
        self.assertEqual([r[1] for r in self.log().rows(0)], [20, 22, 21, 23])

    def test_view(self):
        a = self.log(); a.path = self.dir / "b.csv"
        for i in range(1000):
            if not 400 <= i < 500: a.add(T0 + i * 300, i, None if i < 100 else 50, 960)
        self.assertEqual(a.view(T0 + 300, T0 + 900, 300), (300, [[T0 + 300, 1, None, 960], [T0 + 600, 2, None, 960], [T0 + 900, 3, None, 960]]))
        step, rows = a.view(T0, T0 + 299_700, 100)
        self.assertEqual(step, 3600); self.assertLessEqual(len(rows), 101)
        self.assertAlmostEqual(rows[5][1], 65.5); self.assertIsNone(rows[5][2]); self.assertEqual(rows[-1][2], 50)
        gaps = [b[0] - x[0] for x, b in zip(rows, rows[1:])]
        self.assertEqual(sum(g > 3 * step for g in gaps), 1)        # the time without measurements stays empty
        self.assertEqual(a.view(T0 + 9000, T0 + 299_700, 100)[1][1:], rows[-len(a.view(T0 + 9000, T0 + 299_700, 100)[1]) + 1:])      # moving doesn't change the averages
        self.assertEqual(a.view(T0 - 9000, T0 - 1, 100), (300, []))

    def test_old_years_go(self):
        with mock.patch.object(L, "MAX_POINTS", 30):
            a = self.log()
            for i in range(31): a.add(T0 + i * 300, i, 50, 960)
            b = self.log()
            self.assertEqual((len(b), b.rows(0)[0][1], len(self.file.read_text().splitlines())), (20, 11, 20))

    def test_module(self):
        u = U.UtilityModule({"climate": {"altitude_m": 100}}, EventBus()); u.log.disabled = True
        u._climate_log = self.log()
        def at(t, temp):
            with mock.patch.object(U.time, "time", return_value=t):
                u._climate_store("BME280", {"temperature": temp, "humidity": 50.0, "pressure": 960.0}); return dict(u._climate)
        with mock.patch.object(U.time, "time", return_value=T0): self.assertEqual(u.climate_range()["points"], [])
        at(T0, 18); at(T0 + 100, 19); at(T0 + 86400 * 2, 20); d = at(T0 + 86400 * 2 + 3600, 22)
        self.assertEqual((d["trend"]["temperature"], d["temp_min"], d["temp_max"], d["span_h"]), (2, 20, 22, 1))
        with mock.patch.object(U.time, "time", return_value=T0 + 86400 * 2 + 3600):
            self.assertEqual([p[1] for p in u.get_climate_history()], [20, 22])
            r = u.climate_range()
            self.assertEqual((r["from"], r["to"], r["step"], [p[1] for p in r["points"]]), (T0, T0 + 86400 * 2 + 3600, 300, [18, 20, 22]))
            self.assertEqual(len(u.climate_range(T0 - 5, T0 + 5)["points"]), 1)
            for bad in (("x",), (math.nan,), (0, math.inf)): self.assertRaises(ValueError, u.climate_range, *bad)
        with mock.patch("builtins.open", side_effect=OSError("full")): self.assertEqual(at(T0 + 86400 * 3, 23)["temperature"], 23)
        u._climate_since = T0 + 86400 * 3 + 1                                       # another sensor
        self.assertNotIn("trend", at(T0 + 86400 * 3 + 3600, 5))


class HighResTest(Base):
    HD = (1280, 720)

    def setUp(self):
        super().setUp(); self.boot, self.free, self.now = "a", 200, 1000.0
        for p in (mock.patch.object(H, "_boot_id", lambda: self.boot), mock.patch.object(H, "small_pi", lambda: True),
                  mock.patch.object(H, "memory_mb", lambda what: self.free), mock.patch.object(H.time, "monotonic", lambda: self.now)):
            p.start(); self.addCleanup(p.stop)
        self.file = self.dir / "r.json"

    def test_freeze(self):
        self.assertTrue(H.HighRes(self.file).begin(self.HD)); self.assertTrue(self.file.exists())
        self.assertTrue(H.HighRes(self.file).begin(self.HD))        # only RPIcore was killed, the Pi ran on
        self.boot = "b"; h = H.HighRes(self.file)
        self.assertFalse(h.begin(self.HD)); self.assertIn("restartovalo", h.note())
        self.assertTrue(h.begin(H.SAFE)); self.assertIn("restartovalo", h.note())
        self.assertTrue(h.begin(self.HD)); self.assertIsNone(h.note())      # chosen again on purpose

    def test_clean_end_and_an_hour(self):
        h = H.HighRes(self.file); h.begin(self.HD); h.end(); self.assertFalse(self.file.exists())
        h.begin(self.HD); self.now += 3500; self.assertFalse(h.too_much()); self.assertTrue(self.file.exists())
        self.now += 200; self.assertFalse(h.too_much()); self.assertFalse(self.file.exists())

    def test_memory(self):
        h = H.HighRes(self.file); h.begin(self.HD); self.free = 10; seen = []
        for _ in range(40): self.now += .5; seen.append(h.too_much())
        self.assertEqual(seen.count(True), 1); h.end(); self.assertIn("paměti", h.note())

    def test_usual_resolution_writes_nothing(self):
        h = H.HighRes(self.file); self.assertTrue(h.begin(H.SAFE)); self.assertFalse(h.too_much()); h.end()
        self.assertFalse(self.file.exists())

    def test_clip_buffer_has_a_limit(self):
        cam = C.CameraModule({"clips": {"pre_seconds": 60, "fps": 60}}, EventBus()); cam._ring_max = 1000
        for i in range(50): cam._ring_last = 0; cam._clip_feed(bytes(300))
        self.assertEqual((len(cam._ring), cam._ring_bytes), (3, 900))
        cam._drop_picture(); self.assertEqual(cam._ring_bytes, 0)

    def test_camera_goes_back(self):
        cam = C.CameraModule({"resolution": [1280, 720]}, EventBus()); cam.log.disabled = True; saved = []
        cam._bus.on("_core.module_config_changed", saved.append)
        cam._lower_resolution("x"); time.sleep(.1)
        self.assertEqual((cam._config["resolution"], [s["config"] for s in saved]), ([640, 480], [{"resolution": [640, 480]}]))

    def test_after_a_freeze_the_camera_starts_with_640x480(self):
        H.HighRes(self.file).begin(self.HD); self.boot = "b"
        cam = C.CameraModule({"resolution": [1280, 720], "record": False}, EventBus()); cam.log.disabled = True
        cam._high_res = H.HighRes(self.file); cmds = []
        def popen(cmd, **kw): cmds.append(cmd); raise RuntimeError("stop")
        with mock.patch.object(C.Path, "exists", lambda p: True), mock.patch.object(cam, "apply_controls"), \
                mock.patch.object(C.subprocess, "Popen", popen):
            self.assertRaises(RuntimeError, cam._run_ffmpeg)
        self.assertIn("640x480", cmds[0]); self.assertEqual(cam.get_status_info()["resolution"], "640x480")
        self.assertIn("restartovalo", cam.get_status_info()["resolution_note"])


if __name__ == "__main__":
    unittest.main()
