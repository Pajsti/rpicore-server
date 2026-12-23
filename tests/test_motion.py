"""What counts as motion. The Android app repeats the same calculation (CameraMotionTest.kt).
Run: python -m unittest discover tests"""
import sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rpicore.modules.camera.zones import MotionRule, build_mask, clean_zones  # noqa: E402

W, H = 80, 60


def _lcg(x):
    out = []
    for _ in range(W * H):
        x = (x * 1103515245 + 12345) & 0x7fffffff
        out.append(x >> 16 & 0xff)
    return out


REF = [60 + v % 120 for v in _lcg(1)]
NOISE = [v % 5 - 2 for v in _lcg(2)]


def picture(k, shift=0, block=None, dv=40):
    """Still scene with noise; *shift* = brighter everywhere, *block* = left edge of a brighter 20 x 12 place."""
    out = []
    for i in range(W * H):
        v = min(255, max(0, REF[i] + shift + NOISE[(i + k * 97) % (W * H)]))
        if block is not None and block <= i % W < block + 20 and 8 <= i // W < 20:
            v = min(255, max(0, v + dv))
        out.append(v)
    return bytes(out)


# scene -> picture number k (0..59)
SCENES = {
    "still":        lambda k: picture(k),
    "lamp on":      lambda k: picture(k, block=24 if k >= 20 else None),
    "lamp blink":   lambda k: picture(k, block=24 if 20 <= k < 22 else None),
    "exposure":     lambda k: picture(k, shift=-12 if k >= 20 else 0),
    "exposure+lamp": lambda k: picture(k, shift=25 if k >= 21 else 0, block=24 if k >= 20 else None),
    "walk":         lambda k: picture(k, block=10 + 2 * min(max(k - 20, 0), 16)),
    "short walk":   lambda k: picture(k, block=10 + 8 * min(max(k - 20, 0), 2)),
}


def confirmed(scene, sensitivity, zones=()):
    rule, mask = MotionRule(), build_mask(clean_zones(list(zones)), W, H)
    return [k for k in range(60) if rule.check(SCENES[scene](k), mask, sensitivity)]


class MotionRuleTest(unittest.TestCase):
    def test_light_and_exposure_are_not_motion(self):
        for scene in ("still", "lamp on", "lamp blink", "exposure", "exposure+lamp"):
            for s in (25, 75, 85, 100):
                self.assertEqual(confirmed(scene, s), [], (scene, s))

    def test_movement_is_found_while_it_lasts(self):
        found = confirmed("walk", 75)
        self.assertLessEqual(found[0], 25)                 # about a second after it began
        self.assertEqual(found, list(range(found[0], 38)))  # stops with the last change
        self.assertEqual(confirmed("short walk", 75), [])

    def test_ignored_place(self):
        hide = {"mode": "ignore", "points": [[0, 0], [1, 0], [1, .5], [0, .5]]}
        self.assertEqual(confirmed("walk", 75, [hide]), [])
        self.assertTrue(confirmed("walk", 75, [{**hide, "mode": "watch"}]))


if __name__ == "__main__":
    if sys.argv[1:] == ["reference"]:          # numbers for CameraMotionTest.kt
        for name in SCENES:
            print(name, {s: confirmed(name, s) for s in (25, 75, 100)})
    else:
        unittest.main()
