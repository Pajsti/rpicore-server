"""Shutdown and camera watchdog. Needs Linux (signals, select on pipes)."""
import logging, os, signal, subprocess, sys, tempfile, textwrap, threading, time, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Bus:
    def on(self, *a): pass
    def tap(self, *a): pass
    def emit(self, *a): pass


@unittest.skipIf(os.name == "nt", "Linux only")
class ShutdownTest(unittest.TestCase):
    def run_service(self, body, deadline):
        code = textwrap.dedent(f"""
            import sys, time, logging
            sys.path.insert(0, {str(ROOT)!r})
            logging.basicConfig(level=20, stream=sys.stdout)
            from rpicore.main import install_shutdown
            class M:
                def stop_all(self):
                    print("STOP", flush=True)
                    {body}
                    print("DONE", flush=True)
            install_shutdown(M(), {deadline})
            print("READY", flush=True)
            while True: time.sleep(1)
        """)
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.assertEqual(p.stdout.readline().strip(), "READY")
        t = time.time()
        p.send_signal(signal.SIGTERM); time.sleep(0.3); p.send_signal(signal.SIGTERM)
        out = p.communicate(timeout=20)[0]
        return out, time.time() - t, p.returncode

    def test_second_signal_does_not_stop_twice(self):
        out, _, rc = self.run_service("time.sleep(1)", 10)
        self.assertEqual((out.count("STOP"), out.count("DONE"), rc), (1, 1, 0), out)

    def test_hung_module_does_not_block_exit(self):
        out, took, _ = self.run_service("time.sleep(60)", 2)
        self.assertLess(took, 8)
        self.assertIn("Shutdown is stuck", out)
        self.assertIn("in stop_all", out)


@unittest.skipIf(os.name == "nt", "Linux only")
class CameraWatchdogTest(unittest.TestCase):
    def test_silent_ffmpeg_is_restarted(self):
        from rpicore.modules.camera import module as C
        with tempfile.TemporaryDirectory() as d:
            # 1st run: spins without a picture and ignores SIGTERM; 2nd run: sends pictures
            fake = Path(d, "fake.py")
            fake.write_text(textwrap.dedent(f"""
                import os, signal, sys, time
                n = {str(Path(d, 'ran'))!r}
                if not os.path.exists(n):
                    open(n, "w").close(); signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    while True: time.sleep(0.1)
                while True:
                    os.write(1, b"\\xff\\xd8" + b"x" * 500 + b"\\xff\\xd9"); time.sleep(0.02)
            """))
            cam = C.CameraModule({"stall_timeout": 1, "motion": {"enabled": False}, "clip": {"enabled": False}}, Bus())
            seen = []
            with mock.patch.object(cam, "_build_cmd", lambda: ([sys.executable, str(fake)], None)), \
                    mock.patch.object(cam, "apply_controls", lambda *a: {}), \
                    mock.patch.object(C.Path, "exists", lambda self: True):
                t = threading.Thread(target=cam._capture_loop, daemon=True); t.start()
                end = time.time() + 40
                while time.time() < end and cam._frame_seq < 40:
                    time.sleep(0.1)
                seen = [cam._frame_seq, cam._stall_count, cam._stalls]
                cam._stop_event.set(); t.join(5)
            self.assertGreaterEqual(seen[0], 40)
            self.assertEqual(seen[1:], [1, 0])
            self.assertFalse(t.is_alive())


@unittest.skipIf(os.name == "nt", "Linux only")
class BtReceiverStopTest(unittest.TestCase):
    def test_stop_when_lock_is_held(self):
        from rpicore.modules.media.bt_receiver import BtReceiverMixin
        class M(BtReceiverMixin):
            _config, log = {"bluetooth": {}}, logging.getLogger("t")
            _stop_event, _btctl = threading.Event(), lambda self, *a, **k: ""
        m = M(); m._rx_init(); m.log.disabled = True
        m._rx_agent = (subprocess.Popen(["sleep", "60"]), -1); proc = m._rx_agent[0]
        held, free = threading.Event(), threading.Event()
        def hold():
            with m._rx_lock:
                held.set(); free.wait(20)
        threading.Thread(target=hold, daemon=True).start(); held.wait()
        t = time.time(); m._stop_event.set(); m._rx_stop(); took = time.time() - t; free.set()
        self.assertLess(took, 8); self.assertIsNotNone(proc.poll())
        m._rx_start_agent(); self.assertIsNone(m._rx_agent)      # no new agent while stopping


class ConnectionCapTest(unittest.TestCase):
    """A flood of slow clients must not run the Pi out of threads / memory (cross-platform)."""
    def setUp(self):
        from rpicore.modules.webui import module as W
        self.gate = gate = threading.Event()

        class H(W._H):
            webui = None
            def do_GET(self):
                if self.path == "/slow":
                    gate.wait(10)
                self._send(200, "text/plain", b"ok")
            def log_message(self, *a):
                pass

        class Srv(W._Server):
            peers: list = []                         # addresses to pretend for the next connections
            def get_request(self):
                s, a = super().get_request()
                return s, ((self.peers.pop(0), a[1]) if self.peers else a)
            def handle_error(self, *a):
                pass

        self.srv = Srv(("127.0.0.1", 0), H)
        self.srv.max_connections, self.srv.max_tunnelled = 4, 2
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.held = []

    def tearDown(self):
        self.gate.set()
        for c in self.held:
            c.close()
        self.srv.shutdown(); self.srv.server_close()

    def get(self, path="/", peer=None, wait=True):
        import socket as sk
        if peer:
            self.srv.peers = [peer]
        c = sk.create_connection(("127.0.0.1", self.srv.server_port), timeout=5)
        self.held.append(c)
        try:
            c.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            return c.recv(128) if wait else time.sleep(0.2)
        except OSError:
            return b""

    def test_flood_is_capped_and_recovers(self):
        for i in range(4):
            self.get("/slow", peer=f"192.168.7.{i + 1}", wait=False)
        self.assertEqual(self.get(peer="192.168.7.9"), b"", "over the cap: dropped, not served")
        self.gate.set()
        for c in self.held[:4]:
            self.assertIn(b"200", c.recv(128))
        self.assertIn(b"200", self.get(peer="192.168.7.9"))

    def test_flood_through_a_tunnel_leaves_room_for_home(self):
        for _ in range(2):
            self.get("/slow", wait=False)            # Funnel and other tunnels connect from loopback
        self.assertEqual(self.get(), b"", "tunnelled clients have only their share")
        self.assertIn(b"200", self.get(peer="192.168.7.9"), "LAN / Tailscale must still get in")

    def test_survives_when_no_thread_can_start(self):
        import socketserver
        from unittest import mock
        with mock.patch.object(socketserver.ThreadingMixIn, "process_request",
                               side_effect=RuntimeError("can't start new thread")):
            for _ in range(6):
                self.assertEqual(self.get(), b"")
        self.assertIn(b"200", self.get(), "the server loop must survive and no slot may leak")


if __name__ == "__main__":
    unittest.main()
