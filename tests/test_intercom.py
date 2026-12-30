"""Intercom: a voice on a speaker (the player and Bluetooth are played by small scripts).
Run: python -m unittest discover tests"""
import http.client, json, os, stat, sys, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_webui_auth as A                                    # noqa: E402  (sets a temporary HOME first)
from test_audit_fixes import serve                             # noqa: E402
from rpicore.modules.camera import intercom as I, module as C  # noqa: E402
from rpicore.modules.webui import module as W                  # noqa: E402

LOG = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None)
BT, ASLEEP, PHONE = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02", "AA:BB:CC:DD:EE:03"
USB = "alsa_output.usb-C-Media_Electronics_Inc._USB_Audio_Device-00.analog-stereo"


def sink(name, text, **props):
    return {"id": 1, "type": "PipeWire:Interface:Node",
            "info": {"props": {"media.class": "Audio/Sink", "node.name": name, "node.description": text, **props}}}


NULL = sink("auto_null", "Dummy Output", **{"factory.name": "support.null-audio-sink"})
HDMI = sink("alsa_output.platform-3f902000.hdmi.hdmi-stereo", "Built-in Audio Digital Stereo (HDMI)")
DAC = sink(USB, "USB Audio Device Analog Stereo", **{"device.bus": "usb"})
JBL = sink(f"bluez_output.{BT.replace(':', '_')}.1", "JBL GO 3")
MIC = {"id": 2, "info": {"props": {"media.class": "Audio/Source", "node.name": "bluez_input.x"}}}

# One script for all the programs; its files are next to it.
PROGRAM = r'''#!%s
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__)); name = os.path.basename(sys.argv[0]); args = sys.argv[1:]
def read(f, other=""):
    try: return open(os.path.join(here, f), encoding="utf-8").read()
    except OSError: return other
if name == "pw-dump":
    print(read("sinks", "[]"))
elif name == "bluetoothctl":
    known, args = json.loads(read("bt", "{}")), args[1:]
    if args[0] == "devices":
        print("\n".join("Device %%s %%s" %% (m, d["name"]) for m, d in known.items()))
    elif args[0] == "info":
        print("Device x\n\tAlias: %%s\n\tUUID: %%s  (0000110b)" %% (known[args[1]]["name"], known[args[1]]["uuid"]))
    elif args[0] == "connect" and known[args[1]].get("awake"):
        open(os.path.join(here, "sinks"), "w").write(read("later")); print("Connection successful")
    else:
        print("Failed to connect: org.bluez.Error.Failed br-connection-page-timeout")
elif args == ["--help"]:
    print("  -a, --raw   RAW mode")
else:                                       # a player: as fast as the real one
    open(os.path.join(here, "args"), "w").write(json.dumps([name] + args))
    if read("busy"): sys.exit("audio open error: Device or resource busy")
    start, n = time.monotonic(), 0
    with open(os.path.join(here, "heard"), "ab") as out:
        while piece := os.read(0, 640):
            out.write(piece); out.flush(); n += len(piece)
            if read("unplug"): sys.exit("stream error")
            time.sleep(max(0, start + n / 32000 - time.monotonic()))
''' % sys.executable


@unittest.skipUnless(os.name == "posix", "needs Linux")
class IntercomTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.dir, run = Path(d.name), Path(d.name) / "run"
        for name in ("pw-dump", "pw-cat", "aplay", "bluetoothctl"):
            f = self.dir / name; f.write_text(PROGRAM, encoding="utf-8"); f.chmod(f.stat().st_mode | stat.S_IXUSR)
        (run / str(os.getuid() or 1)).mkdir(parents=True); (self.dir / "hci0").mkdir(); (self.dir / "asound").mkdir()
        self.socket = run / str(os.getuid() or 1) / "pipewire-0"; self.socket.touch()
        plain = lambda uid: {"env": {"PATH": os.environ["PATH"]}}       # noqa: E731  (no other user in a test)
        for p in (mock.patch.dict(os.environ, PATH=f"{self.dir}:{os.environ['PATH']}"),
                  mock.patch.multiple(I, RUN_DIR=run, BT_DIR=self.dir, ALSA_DIR=self.dir / "asound", DRM_DIR=self.dir / "drm",
                                      _as_user=plain, LINGER_S=.3, SILENT_S=.6)):
            p.start(); self.addCleanup(p.stop)
        self.device = ""
        self.ic = I.Intercom(LOG, lambda: self.device)
        self.addCleanup(self.gone); self.addCleanup(self.ic.stop)

    def gone(self):
        if self.ic._last: self.ic._last.join(5); self.assertFalse(self.ic._last.is_alive())

    def put(self, name, what): (self.dir / name).write_text(what if isinstance(what, str) else json.dumps(what), encoding="utf-8")
    def heard(self): return (self.dir / "heard").read_bytes() if (self.dir / "heard").exists() else b""
    def args(self): return json.loads((self.dir / "args").read_text())

    def until(self, what, timeout=6):
        end = time.monotonic() + timeout
        while not (r := what()):
            self.assertLess(time.monotonic(), end, "timeout"); time.sleep(.02)
        return r

    def error(self, who, timeout=6):
        """Talk until it says why it doesn't work."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try: self.ic.talk(who, bytes(320))
            except RuntimeError as e: return str(e)
            time.sleep(.05)
        self.fail("no error")

    # ── which speakers there are ──
    def test_list(self):
        self.put("sinks", [NULL, HDMI, MIC, DAC, JBL])
        self.put("bt", {BT: {"name": "JBL GO 3", "uuid": "Audio Sink"}, ASLEEP: {"name": "Kuchyň", "uuid": "Audio Sink"},
                        PHONE: {"name": "Telefon", "uuid": "Audio Source"}})
        r = self.ic.speakers()
        self.assertEqual([(s["id"], s["name"], s["kind"], s["connected"]) for s in r["speakers"]], [
            ("bt:" + BT, "JBL GO 3", "bluetooth", True), (USB, "USB Audio Device", "usb", True),
            (HDMI["info"]["props"]["node.name"], "HDMI", "hdmi", True), ("bt:" + ASLEEP, "Kuchyň", "bluetooth", False)])
        self.assertEqual((r["device"], r["automatic"]), ("", "JBL GO 3"))

    def test_chosen_one_is_missing(self):
        self.put("sinks", [NULL, HDMI]); self.device = USB
        r = self.ic.speakers()
        self.assertEqual(r["speakers"][-1], {"id": USB, "name": "C-Media Electronics Inc. USB Audio Device", "kind": "usb", "connected": False})
        self.assertEqual(self.error("somebody1"), "Vybraný reproduktor není připojený")     # not another one instead
        self.assertFalse((self.dir / "args").exists())
        self.assertEqual(self.ic.status()["error"], "Vybraný reproduktor není připojený")

    def test_nothing_connected(self):
        self.put("sinks", [NULL])
        self.assertEqual(self.ic.speakers(), {"device": "", "automatic": "", "speakers": []})
        self.assertEqual(self.error("somebody1"), "Žádný reproduktor není připojený")
        self.assertRaisesRegex(RuntimeError, "Žádný reproduktor", self.ic.test)

    def test_without_pipewire(self):
        self.socket.unlink(); a = self.dir / "asound"
        (a / "cards").write_text(" 0 [vc4hdmi        ]: vc4-hdmi - vc4-hdmi\n                      vc4-hdmi\n"
                                 " 1 [Webcam         ]: USB-Audio - Trust Webcam\n                      Trust\n"
                                 " 2 [Device         ]: USB-Audio - USB Audio Device\n                      C-Media\n")
        (a / "pcm").write_text("00-00: MAI PCM i2s-hifi-0 : MAI PCM i2s-hifi-0 : playback 1\n01-00: USB Audio : USB Audio : capture 1\n"
                               "02-00: USB Audio : USB Audio : playback 1 : capture 1\n")
        port = self.dir / "drm" / "card0-HDMI-A-1"; port.mkdir(parents=True); (port / "status").write_text("disconnected\n")
        usb = {"id": "alsa:Device", "name": "USB Audio Device", "kind": "usb", "connected": True}
        self.assertEqual(self.ic.speakers()["speakers"], [usb])                              # the webcam only records
        (port / "status").write_text("connected\n")
        self.assertEqual([s["kind"] for s in self.ic.speakers()["speakers"]], ["usb", "hdmi"])
        self.assertEqual(self.ic.test(), "USB Audio Device")
        self.assertEqual(self.args()[:4], ["aplay", "-q", "-D", "plughw:CARD=Device,DEV=0"])

    # ── playing ──
    def test_voice_arrives_whole(self):
        self.put("sinks", [NULL, HDMI, DAC]); self.device = USB
        voice = b"".join(((2000 + n % 3001) * (1 if n % 2 else -1)).to_bytes(2, "little", signed=True) for n in range(16000))
        for n in range(0, len(voice), 3200):
            r = self.ic.talk("somebody1", voice[n:n + 3200], end=n + 3200 == len(voice))
        self.until(lambda: not self.ic.status()["talking"])
        self.until(lambda: self.ic._thread is None)
        self.assertIn(voice, self.heard())
        self.assertEqual(self.heard().replace(voice, b"").strip(b"\0"), b"")                 # and nothing else
        a = self.args()
        self.assertEqual((a[0], a[a.index("--target") + 1]), ("pw-cat", USB))
        self.assertEqual(self.ic.talk("somebody1", b"\1\1"), {"ready": False, "ended": True})     # a late piece starts nothing
        self.assertFalse(self.ic.status()["talking"])

    def test_one_at_a_time(self):
        self.put("sinks", [DAC])
        self.ic.talk("somebody1", bytes(3200))
        with self.assertRaisesRegex(RuntimeError, "někdo jiný"):
            self.ic.talk("somebody2", bytes(3200))
        self.until(lambda: self.ic.status()["ready"])
        self.assertEqual(self.ic.talk("somebody1", b"", end=True), {"ready": True, "speaker": "USB Audio Device"})
        player = self.ic._thread
        self.ic.talk("somebody2", bytes(3200))                                                # right after, the same player goes on
        self.assertIs(self.ic._thread, player)
        self.until(lambda: not self.ic.status()["talking"], 3)                                # silent for too long: free for others
        self.ic.talk("somebody1x", bytes(320))

    def test_delay_does_not_grow(self):
        self.put("sinks", [DAC])
        loud = b"\x00\x20\x00\xe0" * 800                                                      # 0.1 s
        for _ in range(100): self.ic.talk("somebody1", loud)                                 # 10 s at once
        self.assertLessEqual(len(self.ic._sound), (I.KEEP_S + .1) * I.SECOND)
        self.ic.stop()
        self.until(lambda: not self.ic.status()["talking"])
        self.assertRaisesRegex(RuntimeError, "vypnut", self.ic.talk, "somebody1", loud)
        self.ic.talk("somebody2", loud * 2 + bytes(16000) + loud * 2)                         # half a second of a pause
        self.until(lambda: self.ic.status()["ready"])
        began = time.monotonic(); self.until(lambda: not self.ic._sound)
        self.assertLess(time.monotonic() - began, .85)                                       # 0.9 s of sound in less: it caught up

    def test_bad_pieces(self):
        for who, sound in (("x", b""), ("a b c d e f", b""), ("somebody1", b"123"), ("somebody1", bytes(I.MAX_PIECE + 2))):
            self.assertRaises(ValueError, self.ic.talk, who, sound)
        self.assertIsNone(self.ic._thread)

    def test_sleeping_bluetooth_speaker(self):
        self.put("sinks", [NULL]); self.put("later", [NULL, JBL]); self.device = "bt:" + BT
        self.put("bt", {BT: {"name": "JBL GO 3", "uuid": "Audio Sink", "awake": True}, ASLEEP: {"name": "Kuchyň", "uuid": "Audio Sink"}})
        self.assertEqual(self.ic.test(), "JBL GO 3")
        self.until(lambda: self.ic._thread is None); self.assertIn(I._chime(), self.heard())
        self.device = "bt:" + ASLEEP
        self.assertRaisesRegex(RuntimeError, "Kuchyň se nepodařilo připojit", self.ic.test)

    def test_speaker_goes_away_or_is_busy(self):
        self.put("sinks", [DAC]); self.ic.talk("somebody1", bytes(3200)); self.until(self.heard)
        self.put("unplug", "x")
        self.assertIn("možná se odpojil", self.error("somebody1"))
        (self.dir / "unplug").unlink(); self.put("busy", "x")
        self.assertIn("třeba hudba", self.error("somebody2"))
        (self.dir / "busy").unlink()
        self.assertEqual(self.ic.test(), "USB Audio Device")

    def test_another_speaker_chosen(self):
        self.put("sinks", [DAC, HDMI]); cam = C.CameraModule({"record": False}, A.Bus()); cam.log.disabled = True
        self.addCleanup(lambda: cam._intercom._last.join(5)); self.addCleanup(cam._intercom.stop)
        cam.check_config({"intercom.device": USB}); self.assertRaises(ValueError, cam.check_config, {"intercom.device": "a\nb"})
        cam._config["intercom"]["device"] = USB
        self.until(lambda: cam.talk("somebody1", bytes(640))["ready"])        # on and on, like a real voice
        self.assertTrue(cam.get_status_info()["intercom"]["ready"])
        cam._config["intercom"]["device"] = hdmi = HDMI["info"]["props"]["node.name"]; cam._on_config_change({"intercom": hdmi})
        self.assertRaisesRegex(RuntimeError, "Reproduktor se změnil", cam.talk, "somebody1", bytes(3200))
        self.assertEqual(cam.speaker_test(), "HDMI")
        self.assertIn(hdmi, self.args())


class TalkRouteTest(unittest.TestCase):
    HOME, NET = "192.168.7.10", "192.168.7.20"

    def setUp(self):
        self.got, test = [], self
        self.cam = SimpleNamespace(status=SimpleNamespace(value="running"), talk=lambda *a: (test.got.append(a), {"ready": True, "speaker": "X"})[1])
        ui = W.WebuiModule({"password_hash": W._hash_password(A.PW)}, A.Bus()); ui.log.disabled = True
        ui._manager = self.manager = SimpleNamespace(_loaded={"camera": self.cam})

        class Srv(W._Server):
            peer = self.HOME
            def get_request(self):
                s, a = super().get_request(); return s, (self.peer, a[1])
        self.srv = Srv(("127.0.0.1", 0), type("H", (W._H,), {"webui": ui})); self.port = serve(self, self.srv)
        W._store.revoke_all()
        W._acl._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": []},
                        self.HOME: {"role": "admin", "perms": []}, self.NET: {"role": "custom", "perms": ["view_stream", "config"]}}

    def post(self, path="/api/camera/talk?s=somebody1", body=b"\1\0" * 1600, cookie="", **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5); self.addCleanup(c.close)
        c.request("POST", path, body, {"Content-Type": "application/octet-stream", "Cookie": cookie, **headers})
        r = c.getresponse(); return r.status, json.loads(r.read())

    def test_piece(self):
        self.assertEqual(self.post(), (200, {"ok": True, "ready": True, "speaker": "X"}))
        self.assertEqual(self.post("/api/camera/talk?s=somebody1&end=1", b"")[0], 200)
        self.assertEqual(self.got, [("somebody1", b"\1\0" * 1600, False), ("somebody1", b"", True)])

    def test_refused(self):
        self.assertEqual(self.post(Origin="https://example.com")[0], 403)
        # Only the header: the server refuses without reading, and sound left unread may cut the connection before the answer.
        self.assertEqual(self.post(body=b"", **{"Content-Length": "100001"})[0], 413)
        self.srv.peer = self.NET
        self.assertEqual(self.post()[0], 401)
        me = f"rpicore_sess={W._store.create(False)}"
        status, r = self.post(cookie=me)
        self.assertEqual((status, r["perm"], r["error"]), (403, "talk", "Nemáš oprávnění: Interkom"))
        self.assertEqual(self.got, [])
        W._acl._data[self.NET]["perms"].append("talk")
        self.assertEqual(self.post(cookie=me)[0], 200)

    def test_no_camera_and_errors(self):
        def fail(*a): raise RuntimeError("Žádný reproduktor není připojený")
        self.cam.talk = fail
        self.assertEqual(self.post(), (200, {"ok": False, "error": "Žádný reproduktor není připojený"}))
        self.cam.status.value = "stopped"; self.assertEqual(self.post()[0], 503)
        self.manager._loaded.clear(); self.assertEqual(self.post()[0], 503)

    def test_rights_of_the_methods(self):
        self.assertIn("talk", W.ALL_PERMS)
        self.assertEqual([W.rights.call_needs("camera", m) for m in ("speakers", "speaker_test", "talk")],
                         [("read:camera",), ("talk", "modules:camera"), ("console",)])


if __name__ == "__main__":
    unittest.main()
