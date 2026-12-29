"""Date and time in the camera's picture. Run: python -m unittest discover tests"""
import base64, os, random, re, shutil, subprocess, sys, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_webui_auth as A                                    # noqa: E402  (sets a temporary HOME first)
from rpicore.modules.camera import module as C, saver, stamp as S  # noqa: E402

FFMPEG = os.name == "posix" and shutil.which("ffmpeg")
# What is in front of the picture data in a 640x480 frame, two brightness blocks for one of each colour,
# a restart marker after every row: the same as from the user's webcam.
HEAD = base64.b85decode(
    "|JeWF01!$>Nk#wx0RR9200961|JwjV00jdC1Ox*G1Ox;H1qB8N3<w7Y2L}%e3keJn4-yg)4-pX)791B76dDx~5f~vD8XX-UA0HDJA|xUnBpe<e9{<|_L"
    "jeT^1qTKP4hRSi9uyH29v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v&VZ9v=U|01*fQ-~xaH0U-ba5di}c0sq7R9{>OW1p"
    "xs80RaI300000000010s{mE1_uZU3Jd?l0JRVR0s#X90t5pE1q1{D00Dgg0s{a95d{(<F+m0sQDFxnaTGFvk)a49Lb1UWQqk}vGh%Xr2?`b$7#SKRCMP"
    "H<Dl|1VH#j*uLqtVJM@UIZQ&d$}S6EqEV`OD!XJ~0^b98lfcX)YvgM@{Khlq)al9QB`mY0~BnxdnmrKYE-sj9NGw6(UkxVgH*!^FkL$H>Xb($mz{*4Nn"
    "C+Tr5k<mKk)=;`Y5^7Hid_V@Vt`v1fL9{~UZ0RaI40RaI40RR91000010s{mE1_uZU3Jd?l0JRYS0s#U91Oo&I1q1{D0Rndb0RjUN1O*{61`<J02Vrp&"
    "A~Jyp6he`qvB3!=Gg9ysVsg<679=#`CGi&+85$-hC@Cs6Ha9pqIzvQ7Mn_0VN>fx-R##YAT4Q8oW@l(=YIAgTc6WGrdV+(5g@%WSiHeewl$Dm3n3<ZQq"
    "ok##r>Lo_va__cwzs&sy28W6#m2|T$;#5x)YaD4*xB0R<K*S$=jiF`^7Hid_V@Vt`v2Vk1OO=i+5ij#0RRFK0}%i}00")
TEXT = "29.12.2026 17:53:07"


def frame(seed=0, head=HEAD, rows=60, cols=40):
    """A grey picture, every row in another shade. The codes are from the usual Huffman tables."""
    rnd, out = random.Random(seed), bytearray(head)
    for r in range(rows):
        bits = f"100{rnd.randrange(4, 8):03b}1010" + "001010" + "0000" * 2                   # brightness +4 to +7
        bits += ("001010" * 2 + "0000" * 2) * (cols - 1)
        bits += "1" * (-len(bits) % 8)
        out += int(bits, 2).to_bytes(len(bits) // 8, "big").replace(b"\xff", b"\xff\0")
        out += bytes((255, 0xD0 | r & 7)) if r < rows - 1 else b"\xff\xd9"
    return bytes(out)


def rows(jpeg):
    return re.split(rb"\xff[\xd0-\xd7]", jpeg[len(HEAD):-2])


def pixels(jpegs, crop="iw:ih:0:0"):
    return subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-f", "mjpeg", "-i", "pipe:0", "-vf", f"crop={crop},format=gray", "-f", "rawvideo",
                           "pipe:1"], input=b"".join(jpegs), capture_output=True, check=True).stdout


class StampTest(unittest.TestCase):
    def test_only_the_last_rows_change(self):
        s, a, b = S.Stamp(), frame(1), frame(2)
        self.assertIsNone(s.supported)
        x, y = s.apply(a, TEXT), s.apply(b, TEXT)
        self.assertTrue(s.supported)
        self.assertTrue(x.startswith(HEAD))
        self.assertEqual((rows(x)[:57], len(rows(x))), (rows(a)[:57], 60))
        self.assertEqual(rows(y)[:57], rows(b)[:57])
        self.assertEqual(rows(x)[57:], rows(y)[57:])                                         # the strip is made once
        self.assertNotEqual(rows(x)[57:], rows(s.apply(a, TEXT[:-1] + "8"))[57:])
        self.assertTrue(x.endswith(b"\xff\xd9"))

    @unittest.skipUnless(FFMPEG, "needs Linux with ffmpeg")
    def test_picture(self):
        s = S.Stamp(); src = [frame(n) for n in range(3)]; out = [s.apply(j, TEXT) for j in src]
        self.assertEqual(pixels(src, "640:456:0:0"), pixels(out, "640:456:0:0"))
        strip = pixels(out[:1], "640:24:0:456")
        for n, char in enumerate(TEXT):
            for y, row in enumerate(S._glyph(char, False)):
                got = strip[(y + 4) * 640 + 8 + n * 12:][:12]
                self.assertLess(max(abs(p - (v - 16) * 255 // 219) for p, v in zip(got, row)), 50, (char, y))
        self.assertLess(max(strip[y * 640 + x] for y in range(24) for x in range(250, 640)), 24)

    def test_other_cameras(self):
        for what, head in (("no markers", HEAD.replace(b"\xff\xdd\0\4\0\x28", b"")), ("every other row", HEAD.replace(b"\xff\xdd\0\4\0\x28", b"\xff\xdd\0\4\0\x50")),
                           ("progressive", HEAD.replace(b"\xff\xc0", b"\xff\xc2"))):
            s, j = S.Stamp(), frame(head=head)
            self.assertNotEqual(head, HEAD)
            self.assertEqual((s.apply(j, TEXT), s.supported), (j, False), what)
            self.assertNotEqual(s.apply(frame(), TEXT), frame())                             # another camera was connected
            self.assertTrue(s.supported)

    def test_damaged_frames(self):
        s, good, rnd = S.Stamp(), frame(), random.Random(5)
        for n in range(600):
            bad = bytearray(good)
            for _ in range(rnd.randrange(1, 6)): bad[rnd.randrange(len(HEAD) if n % 2 else len(bad))] = rnd.randrange(256)
            s.apply(bytes(bad[:rnd.randrange(len(bad))] if n % 3 == 0 else bad), TEXT)
            if n % 20 == 0: self.assertNotEqual(s.apply(good, TEXT), good, n)                 # one bad frame doesn't switch it off
        for tiny in (b"", b"\xff", b"\xff\xd8", b"\xff\xd8\xff\xd9", bytes(50)): self.assertEqual(s.apply(tiny, TEXT), tiny)
        self.assertNotEqual(s.apply(good, TEXT), good)


@unittest.skipUnless(os.name == "posix", "needs Linux")
class CaptureTest(unittest.TestCase):
    def cam(self, **cfg):
        cam = C.CameraModule({"device": 0, "record_dir": str(Path(A._HOME.name) / "rec"), **cfg}, A.Bus())
        cam.log = SimpleNamespace(**dict.fromkeys(("info", "warning", "error"), lambda *a: None)); cam.apply_controls = lambda *a: None
        return cam

    def film(self, cam, count=6):
        """The capture loop with a camera that sends *count* frames."""
        seen, f = [], Path(A._HOME.name) / "film"
        f.write_bytes(b"".join(frame(n) for n in range(count)))
        real, cam._check_motion = cam._build_cmd, lambda *a: seen.append(a)
        cam._build_cmd = lambda: (["cat", str(f)], real()[1])
        with mock.patch.object(C.Path, "exists", return_value=True): cam._run_ffmpeg()
        return seen

    def test_motion_gets_the_camera_s_own_frames(self):
        raw = [frame(n) for n in range(6)]
        for on in (True, False):
            cam = self.cam(record=False, timestamp=on, clips={"fps": 60, "pre_seconds": 5}); seen = self.film(cam)
            self.assertEqual(seen, list(zip(raw, [None, *raw])))
            self.assertEqual((cam._latest_jpeg != raw[-1], cam._ring[-1][1] in raw), (on, not on))
            self.assertEqual(cam.get_status_info()["timestamp"], {"on": on, "supported": True if on else None})

    def test_who_writes_the_recording(self):
        for cfg, direct in (({}, True), ({"timestamp": True}, False), ({"timestamp": True, "preview_transcode": True}, True)):
            cmd, path = self.cam(**cfg)._build_cmd()
            self.assertEqual(("segment" in cmd, "rec_%Y" in path), (direct, True), cfg)
        self.assertEqual(self.cam(record=False, timestamp=True)._build_cmd()[1], None)
        ends = []
        for cfg in ({"record": True}, {"record": False}, {"record": False, "preview_transcode": True}):
            cam = self.cam(**cfg); cam._kill_ffmpeg = lambda c=cfg: ends.append(len(c)); cam._on_config_change({"timestamp": True}); cam._on_config_change({"fps": 5})
        self.assertEqual(ends, [1, 2])                                                       # otherwise it's changed at once

    @unittest.skipUnless(FFMPEG, "needs Linux with ffmpeg")
    def test_recoded_preview(self):
        cmd, _ = self.cam(record=False, timestamp=True, preview_transcode=True)._build_cmd()
        k = cmd.index("-i")
        out = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=5", "-t", "1", *cmd[k + 2:]],
                             capture_output=True, check=True).stdout
        s, j = S.Stamp(), b"\xff\xd8" + out.split(b"\xff\xd8")[1]
        self.assertNotEqual(s.apply(j, TEXT), j); self.assertTrue(s.supported)               # any camera can have it this way

    @unittest.skipUnless(FFMPEG, "needs Linux with ffmpeg")
    def test_recording(self):
        d = Path(A._HOME.name) / "segments"; d.mkdir()
        s, st = saver.Segments(SimpleNamespace(warning=lambda *a: self.fail(a)), str(d / "rec_%Y%m%d_%H%M%S.mkv"), 600), S.Stamp()
        at = []
        for n in range(20): at.append(time.monotonic()); s.feed(st.apply(frame(n), TEXT)); time.sleep(.1)
        s.close(); s._thread.join(12); self.assertFalse(s._thread.is_alive())
        f, = d.iterdir()
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(f)],
                               capture_output=True, text=True, check=True).stdout.split()
        times = [float(t.strip(",")) for t in probe]
        self.assertGreaterEqual(len(times), 19)                                              # the first ones wait for ffmpeg
        self.assertAlmostEqual(times[-1] - times[-9], at[-1] - at[-9], delta=.15)            # as long as it took
        self.assertEqual(times, sorted(times))

    def test_recording_does_not_hold_the_camera_up(self):
        class Slow:
            stdin = SimpleNamespace(write=lambda j: time.sleep(5), close=lambda: None)
            def communicate(self, timeout): return b"", b""
            stdin.flush = lambda: None
        with mock.patch.object(saver.subprocess, "Popen", return_value=Slow()):
            s = saver.Segments(SimpleNamespace(warning=lambda *a: None), "x", 600); began = time.monotonic()
            for n in range(300): s.feed(b"x")
            self.assertLess(time.monotonic() - began, .5); self.assertLessEqual(s._todo.qsize(), 100); s.close()


if __name__ == "__main__":
    unittest.main()
