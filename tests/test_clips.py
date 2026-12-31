"""The player of recordings in the dashboard (webui/clips.js). Needs Node and ffmpeg, the Pi doesn't have Node.
Run: python -m unittest discover tests"""
import base64
import json
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from rpicore.modules.camera import saver, zones  # noqa: E402
from rpicore.modules.webui.module import WebuiModule  # noqa: E402


class Page(unittest.TestCase):
    def test_the_dashboard_brings_the_script(self):
        ui = WebuiModule.__new__(WebuiModule)
        html = ui._build_html("/rpicore/camera")
        self.assertIn('<script id="clips-js">', html)
        self.assertIn("var RpiClips", html)
        self.assertNotIn("<!-- CLIPS -->", html)
        # it's put into the page and into a worker as it is
        self.assertNotIn("</script", (HERE.parent / "rpicore/modules/webui/clips.js").read_text(encoding="utf-8"))


@unittest.skipUnless(shutil.which("node") and shutil.which("ffmpeg"), "needs node and ffmpeg")
class Clips(unittest.TestCase):
    def test_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.files(d)
            (d / "motion.json").write_text(json.dumps(self.motion()))
            r = subprocess.run(["node", str(HERE / "clips_test.js"), tmp], capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)

    @staticmethod
    def files(d: Path):
        def make(name, *extra, out=None):
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x240:r=10:d=2", *extra,
                            "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-f", "matroska", str(d / name)], check=True, stdin=subprocess.DEVNULL)
        make("clip.mkv")
        make("clip_sound.mkv", "-f", "lavfi", "-i", "sine=d=2", "-c:a", "libmp3lame", "-b:a", "64k")
        # the same way as saver.low_clip, only without "nice", which Windows doesn't have
        low = subprocess.run(["ffmpeg", "-loglevel", "quiet", "-i", str(d / "clip_sound.mkv"), *saver.QUALITY, *saver.CLIP_TIMES,
                              "-c:a", "copy", "-f", "matroska", "pipe:1"], check=True, capture_output=True, stdin=subprocess.DEVNULL).stdout
        (d / "low.mkv").write_bytes(low + saver.CLIP_END)

    @staticmethod
    def motion() -> dict:
        """Pictures in the grid and what the detector on the Pi says about them."""
        rnd, w, h = random.Random(4), zones.GRID_W, 60
        ref = [rnd.randrange(60, 180) for _ in range(w * h)]
        for i in range(300, 340):
            ref[i] = 252                                      # overexposed
        frames = [ref]
        for shift in (0, -12, 25):
            for more in (0, 10, 14, 40):
                f = [min(255, max(0, v + shift + rnd.randrange(-2, 3))) for v in ref]
                for y in range(8, 20):
                    for x in range(24, 44):
                        f[y * w + x] = min(255, f[y * w + x] + more)
                frames.append(f)
        areas = [[], [{"mode": "watch", "points": [[.1, .1], [.6, .15], [.5, .7]]},
                      {"mode": "ignore", "points": [[.25, .25], [.5, .25], [.5, .6], [.2, .55]]}]]
        cases = []
        for k in range(1, len(frames)):
            for n, z in enumerate(areas):
                mask = zones.build_mask(zones.clean_zones(z), w, h)
                for s in (25, 75, 85, 100):
                    got, need = zones.changed_cells(bytes(frames[k]), bytes(ref), mask, s)
                    cases.append({"cur": k, "ref": 0, "zones": n, "sensitivity": s, "watched": len(mask), "changed": got if got >= need else -1})
        # a picture with the label in the place and brightness that camera/stamp.py gives it
        px = bytearray(b"\x5a\x5a\x5a\xff" * (640 * 480))
        for y in range(440, 464):
            for x in range(16, 256):
                digit = 446 <= y < 458 and x < 244 and (x - 24) % 12 < 8 and not 142 <= x < 154
                px[(y * 640 + x) * 4:(y * 640 + x) * 4 + 3] = b"\xf0\xf0\xf0" if digit else b"\x10\x10\x10"
        return {"h": h, "frames": frames, "zones": areas, "cases": cases, "stamped": base64.b64encode(bytes(px)).decode()}


if __name__ == "__main__":
    unittest.main()
