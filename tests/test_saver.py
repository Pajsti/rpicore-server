"""Lower quality for mobile data (Linux with ffmpeg only). Run: python -m unittest discover tests"""
import json, os, shutil, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rpicore.modules.camera import module as C, saver  # noqa: E402
from rpicore.modules.webui import module as W  # noqa: E402

TOOLS = os.name == "posix" and shutil.which("ffmpeg") and shutil.which("nice")
SRC = ["-f", "lavfi", "-i", "testsrc2=size=640x480:rate=8"]
LOG = SimpleNamespace(warning=lambda *a: None)


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], capture_output=True, check=True).stdout


def split(raw):
    return [b"\xff\xd8" + p for p in raw.split(b"\xff\xd8")[1:]]


@unittest.skipUnless(TOOLS, "needs Linux with ffmpeg")
class SaverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(_HOME.name) / "recordings"
        cls.dir.mkdir()
        cls.clip = cls.dir / "clip_20261223_100000.mkv"
        ffmpeg(*SRC, "-f", "lavfi", "-i", "sine", "-t", 2, "-c:v", "mjpeg", "-q:v", 2, "-c:a", "libmp3lame", cls.clip)
        cls.jpegs = split(ffmpeg(*SRC, "-t", 1, "-c:v", "mjpeg", "-q:v", 2, "-f", "image2pipe", "-"))

    def frames(self, data):
        f = Path(_HOME.name) / "check.mkv"
        f.write_bytes(data)
        return split(ffmpeg("-i", f, "-an", "-c:v", "copy", "-fps_mode", "passthrough", "-f", "image2pipe", "-"))

    def test_clip_is_smaller_with_every_frame(self):
        low = b"".join(saver.low_clip(self.clip))
        self.assertTrue(low.endswith(saver.CLIP_END))
        self.assertLess(len(low), self.clip.stat().st_size * .75)
        self.assertEqual(len(self.frames(low)), len(self.frames(self.clip.read_bytes())))

    def test_clip_with_uneven_times(self):
        clip = self.dir / "uneven.mkv"                    # the 6th picture comes 5 ms after the 5th
        ffmpeg(*SRC, "-t", 2, "-vf", "setpts='if(eq(N,5),PTS-0.12/TB,PTS)'", "-fps_mode", "passthrough",
               "-enc_time_base", "1:1000", "-c:v", "mjpeg", "-q:v", 2, clip)
        low = b"".join(saver.low_clip(clip))
        self.assertTrue(low.endswith(saver.CLIP_END))
        self.assertEqual(len(self.frames(low)), len(self.frames(clip.read_bytes())))

    def test_one_clip_at_a_time_and_a_left_one_ends(self):
        a = saver.low_clip(self.clip)
        next(a)
        with self.assertRaises(TimeoutError):
            next(saver.low_clip(self.clip, wait=.1))
        a.close()
        self.assertTrue(next(saver.low_clip(self.clip, wait=.1)))

    def test_download(self):
        ui = W.WebuiModule({}, SimpleNamespace(on=lambda *a: None, tap=lambda *a: None, emit=lambda *a: None))
        ui.log.disabled = True
        ui._media_dirs = lambda: (self.dir, self.dir)
        W._acl._data = {"_meta": {"mode": "acl"}, "192.168.7.10": {"role": "admin", "perms": []}}
        srv = W._Server(("127.0.0.1", 0), type("H", (W._H,), {"webui": ui}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)

        def get(path, extra=""):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/files/download?path={path}{extra}",
                                         headers={"X-Forwarded-For": "192.168.7.10"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.headers, r.read()
        h, full = get(self.clip.as_posix())
        self.assertEqual((full, h["Content-Length"], h["Server"]), (self.clip.read_bytes(), str(len(full)), "rpicore"))
        h, low = get(self.clip.as_posix(), "&q=low")
        self.assertIsNone(h["Content-Length"])
        self.assertTrue(low.endswith(saver.CLIP_END))
        (self.dir / "snap.jpg").write_bytes(self.jpegs[0])
        self.assertEqual(get((self.dir / "snap.jpg").as_posix(), "&q=low")[1], self.jpegs[0])     # only clips are changed
        (self.dir / "bad.mkv").write_bytes(b"not a video")
        self.assertEqual(get((self.dir / "bad.mkv").as_posix(), "&q=low")[1], b"not a video")
        with self.assertRaises(urllib.error.HTTPError) as e:
            get("/etc/passwd", "&q=low")
        self.assertEqual(e.exception.code, 403)

    def test_live_stream(self):
        cam = SimpleNamespace(_stream_token="t", _mode="away", _config={"preview_fps": 15}, _stop_event=threading.Event(),
                              _new_frame=threading.Condition(), _frame_seq=0, _latest_jpeg=self.jpegs[0], _low=saver.LowStream(LOG), wait_picture=lambda t: True,
                              _last_frame_time=1.0, _stamped=lambda jpeg, taken, live: jpeg)
        srv = C._ThreadHTTP(("127.0.0.1", 0), type("H", (C._Handler,), {"cam": cam}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown); self.addCleanup(cam._stop_event.set)

        def camera():
            while not cam._stop_event.wait(1 / 8):
                with cam._new_frame:
                    cam._frame_seq += 1
                    cam._latest_jpeg = self.jpegs[cam._frame_seq % len(self.jpegs)]
                    cam._new_frame.notify_all()
                cam._low.feed(cam._latest_jpeg)
        threading.Thread(target=camera, daemon=True).start()
        self.assertFalse(cam._low._running)                # nobody watches, nothing runs
        got = {}
        for q in ("", "&q=low"):
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/stream?token=t{q}", timeout=10) as r:
                raw = b""
                while raw.count(b"--frame") < 9:
                    raw += r.read1(65536)
            got[q] = [p.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n") for p in raw.split(b"--frame\r\n")[1:-1]]
        self.assertTrue(all(f[:2] == b"\xff\xd8" and f[-2:] == b"\xff\xd9" for f in got["&q=low"]))
        self.assertGreater(len(set(got["&q=low"])), 5)     # moving picture
        self.assertLess(max(map(len, got["&q=low"])), min(map(len, got[""])) * .75)
        end = time.monotonic() + 6
        while cam._low._running and time.monotonic() < end:
            time.sleep(.05)
        self.assertFalse(cam._low._running)                # ends with the last viewer


if __name__ == "__main__":
    unittest.main()
