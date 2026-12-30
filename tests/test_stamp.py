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
ROWS, FIRST, LAST = range(55, 58), 4, 64            # where the label is: rows, and blocks 4 to 63 of them (15 groups of 4)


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


def huffman():
    """The codes from HEAD: {(is it a coefficient, table): {code: symbol}}. Written apart from the tested code."""
    out, at = {}, 2
    while HEAD[at + 1] != 0xDA:
        end = at + 2 + int.from_bytes(HEAD[at + 2:at + 4], "big")
        if HEAD[at + 1] == 0xC4:
            k = at + 4
            while k < end:
                kind, counts, code = HEAD[k], HEAD[k + 1:k + 17], 0
                k += 17
                for length, count in enumerate(counts, 1):
                    for _ in range(count):
                        out.setdefault((kind >> 4, kind & 15), {})[f"{code:0{length}b}"] = HEAD[k]
                        k, code = k + 1, code + 1
                    code *= 2
        at = end
    return out


CODES = huffman()
SYMBOLS = {k: {v: c for c, v in t.items()} for k, t in CODES.items()}
TABLE = (0, 0, 1, 1)                                # the tables of the four blocks in a group: two of brightness, two colours
PART = (0, 0, 1, 2)


def write(blocks):
    """Blocks [(brightness, 63 coefficients)] of a row as picture data."""
    bits, last = [], [0, 0, 0]
    number = lambda v: f"{v if v > 0 else v + (1 << abs(v).bit_length()) - 1:0{abs(v).bit_length()}b}" if v else ""
    for n, (dc, ac) in enumerate(blocks):
        t, part = TABLE[n % 4], PART[n % 4]
        diff, last[part] = dc - last[part], dc
        bits.append(SYMBOLS[0, t][abs(diff).bit_length()] + number(diff))
        zeros = 0
        for v in ac:
            if not v:
                zeros += 1; continue
            while zeros > 15:
                bits.append(SYMBOLS[1, t][0xF0]); zeros -= 16
            bits.append(SYMBOLS[1, t][zeros << 4 | abs(v).bit_length()] + number(v)); zeros = 0
        if zeros: bits.append(SYMBOLS[1, t][0])
    bits = "".join(bits); bits += "1" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big").replace(b"\xff", b"\xff\0")


def read(data, count=160, more=8):
    """Picture data of a row → its blocks. Bit by bit, checks that nothing is missing or left (only less than *more* ones)."""
    bits, at, last, out = bin(int.from_bytes(b"\1" + data.replace(b"\xff\0", b"\xff"), "big"))[3:], 0, [0, 0, 0], []
    def symbol(table):
        nonlocal at
        end = at + 1
        while bits[at:end] not in table: end += 1; assert end - at < 18
        at, code = end, bits[at:end]
        return table[code]
    def number(size):
        nonlocal at
        at += size; v = bits[at - size:at]; assert len(v) == size
        return (int(v, 2) - (0 if v[0] == "1" else (1 << size) - 1)) if size else 0
    for n in range(count):
        t, part, ac = TABLE[n % 4], PART[n % 4], []
        last[part] += number(symbol(CODES[0, t]))
        while len(ac) < 63:
            s = symbol(CODES[1, t])
            if not s: ac += [0] * (63 - len(ac))
            else: ac += [0] * (s >> 4) + [number(s & 15)]
        assert len(ac) == 63
        out.append((last[part], ac))
    assert len(bits) - at < more and "0" not in bits[at:], (at, bits[at:])
    return out


def busy(seed):
    """A frame with everything that can be in one, in the rows with the label."""
    rnd, src = random.Random(seed), rows(frame(seed))
    big = lambda: rnd.choice((1, -1)) * rnd.randrange(1, 1 << rnd.randrange(1, 11))
    def block():
        kind = rnd.randrange(7)
        ac = [0] * 63
        if kind == 1: ac[62] = big()                                                         # only the last one
        if kind == 2: ac = [big() for _ in ac]                                               # all of them
        if kind == 3: ac[rnd.randrange(63)] = big()
        if kind > 3: ac = [big() if rnd.random() < .1 * kind - .3 else 0 for _ in ac]
        return rnd.choice((0, 3, rnd.randrange(-1023, 1024))), ac
    for r in ROWS: src[r] = write([block() for _ in range(160)])
    return HEAD + b"".join(d + (bytes((255, 0xD0 | r & 7)) if r < 59 else b"\xff\xd9") for r, d in enumerate(src))


def points(block, quant):
    """8 x 8 points of a block."""
    waves = [0] * 64
    for place, q, v in zip(S._ZIGZAG, quant, (block[0], *block[1])): waves[place] = q * v
    half = [[sum(waves[8 * u + v] * S._DCT[u][y] for u in range(8)) for v in range(8)] for y in range(8)]
    return [[128 + sum(half[y][v] * S._DCT[v][x] for v in range(8)) for x in range(8)] for y in range(8)]


def pixels(jpegs, crop="iw:ih:0:0", fmt="gray"):
    return subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-f", "mjpeg", "-i", "pipe:0", "-vf", f"crop={crop},format={fmt}", "-f", "rawvideo",
                           "pipe:1"], input=b"".join(jpegs), capture_output=True, check=True).stdout


class StampTest(unittest.TestCase):
    def test_only_the_label_changes(self):
        s = S.Stamp()
        self.assertIsNone(s.supported)
        labels = []
        for n in range(6):
            src = busy(n); out = s.apply(src, TEXT)
            self.assertTrue(s.supported and out.startswith(HEAD) and out.endswith(b"\xff\xd9"))
            a, b = rows(src), rows(out)
            self.assertEqual([r for r in range(60) if a[r] != b[r]], list(ROWS))
            old, new = [read(a[r]) for r in ROWS], [read(b[r], more=16) for r in ROWS]       # a byte more is skipped by decoders
            for r in range(3):
                self.assertEqual(new[r][:FIRST] + new[r][LAST:], old[r][:FIRST] + old[r][LAST:])
            corners = {0, 2, 3, 57, 58, 59}                                                  # these show what is behind them
            labels.append([[x for i, x in enumerate(new[r][FIRST:LAST]) if r == 1 or i not in corners] for r in range(3)])
        self.assertTrue(all(x == labels[0] for x in labels))
        self.assertNotEqual(rows(s.apply(src, TEXT[:-1] + "8"))[56], b[56])
        for n in range(20):                                                                  # a usual picture: nothing more
            src = frame(n); a, b = rows(src), rows(s.apply(src, TEXT))
            for r in ROWS: self.assertEqual(read(a[r])[LAST:], read(b[r])[LAST:])

    def test_look_of_the_label(self):
        s, src = S.Stamp(), frame(3); new = [read(d) for d in rows(s.apply(src, TEXT))[55:58]]
        quant = s._known[s._kind]._parts[0][2]
        behind = read(rows(src)[55])[0][0] * quant[0] / 8 + 128
        look = [[], [], []]
        for r in range(3):
            blocks = [points(b, quant) for i, b in enumerate(new[r][FIRST:LAST]) if i % 4 < 2]
            look[r] = [[round(p) for b in blocks for p in b[y]] for y in range(8)]
        look = sum(look, [])
        self.assertEqual((len(look), len(look[0])), (24, 240))
        errors = [abs(look[y][6 + n * 12 + x] - v) for n, char in enumerate(TEXT) for y, row in enumerate(S._glyph(char, False), 4) for x, v in enumerate(row)]
        self.assertLess(max(errors), 60); self.assertLess(sum(errors) / len(errors), 8)
        for y, x in ((0, 0), (0, 239), (23, 0), (23, 239)): self.assertLess(abs(look[y][x] - behind), 25, (y, x))        # round corners
        for y, x in ((0, 9), (0, 230), (9, 0), (23, 9), (14, 239), (5, 5)): self.assertLess(look[y][x], 40, (y, x))

    @unittest.skipUnless(FFMPEG, "needs Linux with ffmpeg")
    def test_picture(self):
        """What a real decoder says. The colours are apart, so nothing leaks from the label into its surroundings."""
        s = S.Stamp(); src = [frame(1), frame(2), *map(busy, range(20))]; out = [s.apply(j, TEXT) for j in src]
        for crop in ("640:440:0:0", "640:16:0:464", "16:24:0:440", "384:24:256:440"):
            self.assertEqual(pixels(src, crop, "yuvj422p"), pixels(out, crop, "yuvj422p"), crop)
        label = pixels(out[:1], "240:24:16:440")
        for n, char in enumerate(TEXT):
            for y, row in enumerate(S._glyph(char, False)):
                got = label[(y + 4) * 240 + 6 + n * 12:][:12]
                self.assertLess(max(abs(p - v) for p, v in zip(got, row)), 60, (char, y))

    def test_other_cameras(self):
        small = HEAD.replace((640).to_bytes(2, "big"), (160).to_bytes(2, "big")).replace(b"\xff\xdd\0\4\0\x28", b"\xff\xdd\0\4\0\x0a")
        for what, head, cols in (("no markers", HEAD.replace(b"\xff\xdd\0\4\0\x28", b""), 40), ("every other row", HEAD.replace(b"\xff\xdd\0\4\0\x28", b"\xff\xdd\0\4\0\x50"), 40),
                                 ("progressive", HEAD.replace(b"\xff\xc0", b"\xff\xc2"), 40), ("too small", small, 10)):
            s, j = S.Stamp(), frame(head=head, cols=cols)
            self.assertNotEqual(head, HEAD)
            self.assertEqual((s.apply(j, TEXT), s.supported), (j, False), what)
            self.assertNotEqual(s.apply(frame(), TEXT), frame())                             # another camera was connected
            self.assertTrue(s.supported)

    def test_damaged_frames(self):
        s, good, rnd = S.Stamp(), busy(4), random.Random(5)
        label = good.index(rows(good)[55])
        for n in range(300):
            bad = bytearray(good)
            place = (len(HEAD), len(bad), len(bad) - label)[n % 3]
            for _ in range(rnd.randrange(1, 6)): bad[rnd.randrange(place) + (label if n % 3 == 2 else 0)] = rnd.randrange(256)
            s.apply(bytes(bad[:rnd.randrange(len(bad))] if n % 5 == 0 else bad), TEXT)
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
        cam._build_cmd = lambda: (["sh", "-c", f"cat '{f}'; sleep .7"], real()[1])           # what ends is read no more
        with mock.patch.object(C.Path, "exists", return_value=True): cam._run_ffmpeg()
        return seen

    def test_only_what_is_watched_or_saved_gets_the_time(self):
        raw = [frame(n) for n in range(6)]
        for on in (True, False):
            cam = self.cam(record=False, timestamp=on, clips={"fps": 60, "pre_seconds": 5}); done = []
            real = cam._stamp.apply; cam._stamp.apply = lambda jpeg, text: done.append(text) or real(jpeg, text)
            self.assertEqual(self.film(cam), list(zip(raw, [None, *raw])))                   # motion: changing digits aren't one
            self.assertEqual((cam._latest_jpeg, len(done)), (raw[-1], int(on)))              # only the first one, to know if it works
            self.assertEqual(cam.get_status_info()["timestamp"], {"on": on, "live": on, "supported": True if on else None})
            shown = [cam._picture(), cam._stamped(cam._latest_jpeg, cam._last_frame_time)]
            self.assertEqual((shown[0] != raw[-1], shown[1] is shown[0], len(done)), (on, True, 2 * on))
            self.assertEqual(Path(cam.take_snapshot(str(Path(A._HOME.name) / "s.jpg"))).read_bytes(), shown[0])
            cam._drop_picture(); self.assertEqual(cam._stamp_last, (None, b""))

    def test_a_saved_frame_has_the_time_it_was_taken(self):
        cam, texts = self.cam(timestamp=True), []
        cam._stamp.apply = lambda jpeg, text: texts.append(text) or jpeg
        now = time.time()
        for age in (0, 30, 75): cam._stamped(b"%d" % age, time.monotonic() - age)
        cam._stamped(b"now")
        for text, age in zip(texts, (0, 30, 75, 0)):
            self.assertAlmostEqual(time.mktime(time.strptime(text, "%d.%m.%Y %H:%M:%S")), now - age, delta=2)

    def test_switched_on_while_running(self):
        cam = self.cam(record=False); self.film(cam)
        cam._config["timestamp"] = True; cam._on_config_change({"timestamp": True})
        self.assertEqual(cam.get_status_info()["timestamp"], {"on": True, "live": False, "supported": True})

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
        st = S.Stamp(); s = saver.Segments(SimpleNamespace(warning=lambda *a: self.fail(a)), str(d / "rec_%Y%m%d_%H%M%S.mkv"), 600, lambda j, t: st.apply(j, TEXT))
        at = []
        for n in range(20): at.append(time.monotonic()); s.feed(frame(n)); time.sleep(.1)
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
