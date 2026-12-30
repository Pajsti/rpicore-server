"""Fixes from the security audit of 2026-12-24. Run: python -m unittest discover tests"""
import contextlib, http.client, json, queue, socket, socketserver, sys, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_webui_auth as A                                    # noqa: E402  (sets a temporary HOME first)
from rpicore.modules.camera import module as C                 # noqa: E402
from rpicore.modules.media import module as M                  # noqa: E402
from rpicore.modules.webui import module as W                  # noqa: E402

JPEG, PNG = b"\xff\xd8\xff\xe0" + b"j" * 5000, b"\x89PNG\r\n\x1a\n" + b"p" * 500


def serve(test, srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    test.addCleanup(srv.server_close); test.addCleanup(srv.shutdown)
    return srv.server_address[1]


class FakeMpd(socketserver.StreamRequestHandler):
    """Every line is a command, as in MPD; the answer to readpicture comes from *picture*."""
    commands, picture = [], (JPEG, "image/jpeg")

    def handle(self):
        self.wfile.write(b"OK MPD 0.23.5\n")
        in_list = False
        for line in self.rfile:
            self.commands.append(line.decode().rstrip("\n"))
            in_list = line == b"command_list_begin\n" or in_list and line != b"command_list_end\n"
            if in_list:
                continue                                  # one answer for the whole list
            if line.startswith(b"readpicture"):
                data, kind = self.picture
                part = data[int(line.split()[-1]):][:2000]
                self.wfile.write(f"size: {len(data)}\ntype: {kind}\nbinary: {len(part)}\n".encode() + part + b"\n")
            self.wfile.write(b"OK\n")


class CoverTest(unittest.TestCase):
    def setUp(self):
        class Srv(socketserver.ThreadingTCPServer):
            daemon_threads = True
            def handle_error(self, *a): pass              # a client that hung up
        FakeMpd.commands.clear(); FakeMpd.picture = (JPEG, "image/jpeg")
        self.port = serve(self, Srv(("127.0.0.1", 0), FakeMpd))
        self.media = M.MediaModule({"mpd": {"host": "127.0.0.1", "port": self.port}}, A.Bus())
        self.media.log.disabled = True

    def test_new_line_is_not_a_command(self):
        for bad in ('x\nclear\n', 'x"\nclear', "x\r\nclear", "x\0"):
            self.assertIsNone(self.media.get_cover(bad))
            self.assertIsNone(self.media._embedded_picture(bad))
        c = M._MPDClient("127.0.0.1", self.port)
        self.addCleanup(c.disconnect)
        for call in (lambda: c.add("a\nclear"), lambda: c.load("a\nclear"), lambda: c.lsinfo("a\nclear"), lambda: c.seek("1\nclear"),
                     lambda: c.play("1\nclear"), lambda: c.add_many(["ok.mp3", "a\nclear"])):
            self.assertRaises(ValueError, call)
        self.assertNotIn("clear", FakeMpd.commands)
        c.add_many(['a "b".mp3', "tab\there.mp3"]); c.add("č\\d.mp3"); c.seek(12.5); c.status()
        self.assertEqual(FakeMpd.commands, ["command_list_begin", 'add "a \\"b\\".mp3"', 'add "tab\there.mp3"', "command_list_end",
                                            'add "č\\\\d.mp3"', "seekcur 12.5", "status"])

    def test_type_comes_from_the_data(self):
        for n, (data, tag, want) in enumerate([(JPEG, "text/html", "image/jpeg"), (PNG, "image/png", "image/png"),
                                               (b"<script>alert(1)</script>", "text/html", None), (b"<svg onload=x>", "image/jpeg", None),
                                               (b"RIFF1234WAVEfmt", "image/webp", None), (b"RIFF1234WEBPVP8 ", "x", "image/webp"),
                                               (b"", "image/png", None)]):
            FakeMpd.picture = (data, tag)
            self.assertEqual(self.media.get_cover(f"{n}.mp3"), (data, want) if want else None, (data[:12], tag))


class CastReceiverTest(unittest.TestCase):
    def test_nothing_is_open_to_the_network(self):
        m = M.MediaModule({"cast_receiver": {"enabled": True}}, A.Bus()); m.log.disabled = True
        root = SimpleNamespace(getpwnam=lambda n: SimpleNamespace(pw_uid=65534, pw_gid=65533))
        with mock.patch.object(M.subprocess, "Popen") as popen, mock.patch("os.path.exists", return_value=True), \
                mock.patch("os.geteuid", create=True, return_value=0), mock.patch.dict(sys.modules, pwd=root):
            m._start_cast_receiver()
        (cmd,), kw = popen.call_args
        conf = json.loads(cmd[2])
        self.assertEqual(conf.pop("app"), {"modules": ["api"]})
        self.assertEqual(conf, {"api": {"listen": "127.0.0.1:8097"}, "rtsp": {"listen": ""}, "webrtc": {"listen": ""}, "srtp": {"listen": ""}})
        self.assertEqual((kw["user"], kw["group"], kw["extra_groups"]), (65534, 65533, []))


class FakeCamera:
    _stream_token, _mode, _frame_seq, _latest_jpeg, _last_frame_time = "tok", "away", 0, JPEG, 1.0
    _stamped = staticmethod(lambda jpeg, taken, live: jpeg)
    _picture = staticmethod(lambda live: JPEG)
    _config = {"preview_fps": 30, "stream_port": 0}
    status = SimpleNamespace(value="running")

    def __init__(self):
        self._stop_event, self._lock = threading.Event(), threading.Lock()
        self._new_frame, self.q = threading.Condition(self._lock), queue.Queue()
        threading.Thread(target=self._film, daemon=True).start()

    def _film(self):
        while not self._stop_event.wait(.05):
            with self._new_frame:
                self._frame_seq += 1; self._new_frame.notify_all()
            self.q.put(b"mp3")

    def wait_picture(self, timeout=0): return True
    def audio_subscribe(self): return self.q
    def audio_unsubscribe(self, q): pass


class CameraServerTest(unittest.TestCase):
    def setUp(self):
        self.cam = FakeCamera(); self.addCleanup(self.cam._stop_event.set)
        test = self

        class Srv(C._ThreadHTTP):
            peer = "192.168.7.50"
            def get_request(self):
                s, a = super().get_request()
                return s, (self.peer, a[1])
        self.srv = Srv(("127.0.0.1", 0), type("H", (C._Handler,), {"cam": self.cam, "timeout": 3}))
        self.port = serve(self, self.srv)

    def ask(self, path="/snapshot?token=tok"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.request("GET", path)
            return c.getresponse().status
        except (OSError, http.client.HTTPException):
            return None
        finally:
            c.close()

    def test_silent_clients(self):
        self.assertLessEqual(C._Handler.timeout, 15)
        held = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(30)]
        self.addCleanup(lambda: [s.close() for s in held])
        time.sleep(.4)
        self.assertLessEqual(len(self.srv._conns), self.srv.max_direct)
        self.assertIsNone(self.ask())                        # the network's share is used up …
        self.srv.peer = "127.0.0.1"
        self.assertEqual(self.ask(), 200)                    # … the dashboard and the app still get the picture
        self.srv.peer = "192.168.7.50"
        end = time.monotonic() + 10
        while self.ask() != 200 and time.monotonic() < end:  # silent ones are dropped
            time.sleep(.2)
        self.assertEqual(self.ask(), 200)
        self.assertEqual(self.ask("/snapshot?token=x"), 401)

    def test_stream_outlives_the_request_timeout(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5); self.addCleanup(c.close)
        c.request("GET", "/stream?token=tok")
        r, end = c.getresponse(), time.monotonic() + 4
        while time.monotonic() < end:
            self.assertEqual(len(r.read(4000)), 4000)


class StreamsEndTest(unittest.TestCase):
    """What was opened before a logout must not go on after it."""
    PATHS = ("/api/events/stream", "/api/logs/stream", "/rpicore/videostream/mjpeg", "/rpicore/audio")
    NET, HOME = "203.0.113.60", "192.168.7.10"

    def setUp(self):
        self.cam = FakeCamera(); self.addCleanup(self.cam._stop_event.set)
        self.cam._config = {**FakeCamera._config, "stream_port": serve(
            self, C._ThreadHTTP(("127.0.0.1", 0), type("H", (C._Handler,), {"cam": self.cam})))}
        self.ui = W.WebuiModule({"password_hash": W._hash_password(A.PW)}, A.Bus()); self.ui.log.disabled = True
        self.ui._manager = SimpleNamespace(_loaded={"camera": self.cam})
        self.port = serve(self, W._Server(("127.0.0.1", 0), type("H", (W._H,), {"webui": self.ui})))
        W._store.revoke_all()
        W._acl._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": []},
                        self.HOME: {"role": "admin", "perms": []},
                        self.NET: {"role": "custom", "perms": ["view_stream", "console", "modules"]}}
        self.log = Path(W.LOG_FILE); self.log.parent.mkdir(parents=True, exist_ok=True); self.log.touch()
        stop = threading.Event(); self.addCleanup(stop.set)

        def talk():
            while not stop.wait(.1):
                self.ui._on_event("camera.motion", {"n": 1})
                with open(self.log, "a") as f: f.write("line\n")
        threading.Thread(target=talk, daemon=True).start()

    def open(self, path, ip, token=""):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=6); self.addCleanup(c.close)
        c.request("GET", path, headers={"X-Forwarded-For": ip, "Host": "pi.ts.net", "Cookie": f"{W.COOKIE_NAME}={token}"})
        r = c.getresponse(); self.assertEqual(r.status, 200, path)
        self.assertTrue(r.read(20), path)
        return r

    def ends(self, r, within=3.5):
        """True when the server closes the stream; keeps reading, as a player does."""
        end = time.monotonic() + within
        with contextlib.suppress(OSError):
            while time.monotonic() < end:
                if not r.read1(65536):
                    return True
        return False

    def all_end(self, act, paths=PATHS):
        mine, other = W._store.create(False), W._store.create(False)
        gone = {p: self.open(p, self.NET, mine) for p in paths}
        stay = {p: self.open(p, self.NET, other) for p in paths} if act == "logout" else {}
        admin = {p: self.open(p, self.HOME) for p in paths}
        {"logout": lambda: W._store.revoke(mine), "password": lambda: self.ui.set_password(A.PW),
         "role": lambda: W._acl.set_role(self.NET, "custom", ["feeder"])}[act]()
        res, jobs = {}, []
        for name, group in (("gone", gone), ("stay", stay), ("admin", admin)):
            for p, r in group.items():
                jobs.append(threading.Thread(target=lambda k=(name, p), r=r: res.update({k: self.ends(r)})))
        [t.start() for t in jobs]; [t.join() for t in jobs]
        self.assertEqual(res, {k: k[0] == "gone" for k in res})

    def test_logout(self):          self.all_end("logout")
    def test_new_password(self):    self.all_end("password")

    def test_permission_removed(self):
        # the event stream stays open, but without the events that are no longer allowed
        self.all_end("role", self.PATHS[1:])
        W._acl.set_role(self.NET, "custom", ["view_stream"])
        r = self.open(self.PATHS[0], self.NET, W._store.create(False))
        r.fp.raw._sock.settimeout(.6)
        W._acl.set_role(self.NET, "custom", ["feeder"]); time.sleep(.2)
        with contextlib.suppress(OSError):
            r.read1(65536)
        with self.assertRaises(OSError):
            r.fp.raw._sock.recv(1)


if __name__ == "__main__":
    unittest.main()
