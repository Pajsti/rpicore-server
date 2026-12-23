"""
Motion detection, optionally limited by user-drawn zones.

One small ffmpeg decodes a few frames per second to a tiny grayscale picture (lowres JPEG
decoding, about 10 % of one Pi Zero core) and the pixels are compared here. It runs only while
motion detection is on. Motion is a picture that *keeps* changing: when a light goes on or the
automatic exposure jumps, two or three checks differ and then the picture is still again.

A zone: {"mode": "watch" | "ignore", "points": [[x, y], ...]} with x, y in 0..1 of the picture.
No "watch" zone = the whole picture is watched; "ignore" zones are always cut out.
"""
from __future__ import annotations

import collections
import subprocess
import threading
import time
from typing import Callable

GRID_W = 80
CHECK_FPS = 4
CHECKS, HITS = 6, 5        # motion = the picture changed in 5 of the last 6 checks (about a second)
MAX_ZONES = 20
MAX_POINTS = 100


def clean_zones(raw) -> list[dict]:
    """Valid zones only; coordinates clamped to the picture."""
    out = []
    for z in raw if isinstance(raw, list) else []:
        try:
            pts = [(min(1.0, max(0.0, float(p[0]))), min(1.0, max(0.0, float(p[1])))) for p in z["points"]]
        except (TypeError, KeyError, ValueError, IndexError):
            continue
        if 3 <= len(pts) <= MAX_POINTS:
            out.append({"mode": "ignore" if z.get("mode") == "ignore" else "watch", "points": pts})
    return out[:MAX_ZONES]


def _inside(x: float, y: float, pts: list) -> bool:
    hit = False
    x1, y1 = pts[-1]
    for x2, y2 in pts:
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
        x1, y1 = x2, y2
    return hit


def build_mask(zones: list[dict], w: int, h: int) -> list[int]:
    """Indexes of the grid cells (row by row) that are watched."""
    watch = [z["points"] for z in zones if z["mode"] == "watch"]
    ignore = [z["points"] for z in zones if z["mode"] == "ignore"]
    cells = []
    for r in range(h):
        y = (r + 0.5) / h
        for c in range(w):
            x = (c + 0.5) / w
            if (not watch or any(_inside(x, y, p) for p in watch)) and not any(_inside(x, y, p) for p in ignore):
                cells.append(r * w + c)
    return cells


def changed_cells(cur: bytes, ref: bytes, mask: list[int], sensitivity: float) -> tuple[int, int]:
    """(changed, needed) – the picture changed when changed >= needed."""
    s = max(1.0, min(100.0, float(sensitivity)))
    # brightness shift of the whole picture (auto exposure) is not motion
    shift = sorted(a - b for a, b in zip(cur[::7], ref[::7]))
    mid = shift[len(shift) // 2] if shift else 0
    limit = 6 + (100 - s) * 0.25
    # expected value of every brightness; overexposed / black spots can't shift any further
    want = [min(255, max(0, v + mid)) for v in range(256)]
    if mid < 0:
        want[250:] = [None] * 6            # was overexposed, may darken to anything
    changed = 0
    for i in mask:
        e = want[ref[i]]
        if e is not None and abs(cur[i] - e) > limit:
            changed += 1
    return changed, max(3, int(len(mask) * (100 - s) * 0.0003))


class MotionRule:
    """Judges pictures coming one after another, about CHECK_FPS a second."""

    def __init__(self) -> None:
        self._last: collections.deque = collections.deque(maxlen=2)
        self._hits: collections.deque = collections.deque(maxlen=CHECKS)

    def reset(self) -> None:
        self._hits.clear()

    def check(self, cur: bytes, mask: list[int], sensitivity: float) -> tuple[int, int] | None:
        """(changed, needed) when this picture confirms motion, otherwise None."""
        result = None
        # against the picture ~0.5 s ago, so slower movement shows too
        if mask and len(self._last) == 2:
            changed, needed = changed_cells(cur, self._last[0], mask, sensitivity)
            self._hits.append(changed >= needed)
            if self._hits[-1] and sum(self._hits) >= HITS:
                result = changed, needed
        self._last.append(cur)
        return result


class ZoneDetector:
    """Feeds camera JPEGs to ffmpeg and calls on_motion(changed, needed) from its own thread."""

    def __init__(self, on_motion: Callable[[int, int], None], settings: Callable[[], tuple], log) -> None:
        self._on_motion = on_motion
        self._settings = settings          # () -> (raw zones, sensitivity)
        self._log = log
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._next = 0.0
        self._stopped = False
        self._proc = None
        self._thread: threading.Thread | None = None

    def feed(self, jpeg: bytes, size: tuple[int, int]) -> None:
        """Called for every camera frame; never blocks (keeps only the newest one)."""
        now = time.monotonic()
        if now < self._next:
            return
        self._next = now + 0.9 / CHECK_FPS
        with self._cond:
            if self._stopped:
                return
            self._frame = jpeg
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, args=(size,), daemon=True, name="camera-zones")
                self._thread.start()
            self._cond.notify()

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify()
            proc = self._proc
        if proc:
            proc.kill()

    def _run(self, size: tuple[int, int]) -> None:
        w = GRID_W
        h = max(8, round(w * size[1] / max(1, size[0])))
        backoff = 5
        while not self._stopped:
            started = time.monotonic()
            try:
                self._session(w, h)
            except Exception as exc:
                self._log.warning("Zone detector: %s", exc)
            if self._stopped:
                return
            backoff = 5 if time.monotonic() - started > 60 else min(backoff * 2, 300)
            self._log.warning("Zone detector stopped — retrying in %d s", backoff)
            time.sleep(backoff)

    def _session(self, w: int, h: int) -> None:
        proc = subprocess.Popen(
            ["ffmpeg", "-loglevel", "quiet", "-threads", "1", "-probesize", "32", "-analyzeduration", "0",
             "-f", "mjpeg", "-lowres", "3", "-i", "pipe:0", "-filter_threads", "1",
             "-vf", f"scale={w}:{h}:flags=area,format=gray", "-fps_mode", "passthrough",
             "-f", "rawvideo", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with self._cond:
            self._proc = proc
        reader = threading.Thread(target=self._compare, args=(proc, w, h), daemon=True, name="camera-zones-cmp")
        reader.start()
        try:
            while not self._stopped and proc.poll() is None:
                with self._cond:
                    self._cond.wait_for(lambda: self._frame is not None or self._stopped, timeout=1)
                    frame, self._frame = self._frame, None
                if frame:
                    proc.stdin.write(frame)
                    proc.stdin.flush()
        except OSError:
            pass                           # ffmpeg ended; _run restarts it
        finally:
            proc.kill()
            proc.wait()
            reader.join(timeout=3)

    def _compare(self, proc, w: int, h: int) -> None:
        rule = MotionRule()
        key, mask = None, []
        while True:
            cur = proc.stdout.read(w * h)
            if len(cur) < w * h:
                return
            raw, sens = self._settings()
            if repr(raw) != key:
                key, mask = repr(raw), build_mask(clean_zones(raw), w, h)
                rule.reset()
            motion = rule.check(cur, mask, sens)
            if motion:
                try:
                    self._on_motion(*motion)
                except Exception as exc:
                    self._log.warning("Motion handler failed: %s", exc)
