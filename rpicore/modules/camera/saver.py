"""
Smaller pictures for phones on mobile data: the same camera JPEGs compressed harder (about a quarter
of the data, hard to tell on a phone). ffmpeg runs only while somebody watches or downloads.

And continuous recording of pictures that went through RPIcore first.
"""
from __future__ import annotations

import contextlib
import queue
import subprocess
import threading
import time
from typing import Iterator

QUALITY = ["-c:v", "mjpeg", "-threads", "1", "-pix_fmt", "yuvj420p", "-q:v", "6"]
# The camera doesn't keep an even pace. Counted in frames instead of milliseconds, two pictures close
# to each other get the same number and ffmpeg gives up in the middle of the clip.
CLIP_TIMES = ["-fps_mode", "vfr", "-enc_time_base", "1:1000"]
LIVE_FPS = 8
# The length of a clip compressed on the fly isn't known ahead, so a cut download would look complete.
# This harmless EBML "Void" element at the very end says that everything arrived.
CLIP_END = b"\xec\x8brpicore-end"
_clip_slot = threading.BoundedSemaphore(1)      # one ffmpeg takes ~60 MB


def low_clip(path, wait: float = 12) -> Iterator[bytes]:
    """The recording (MKV) in lower quality, piece by piece; sound is copied. TimeoutError = busy."""
    if not _clip_slot.acquire(timeout=wait):
        raise TimeoutError("another clip is being prepared")
    proc = None
    try:
        proc = subprocess.Popen(
            ["nice", "-n", "15", "ffmpeg", "-loglevel", "quiet", "-threads", "1", "-i", str(path),
             *QUALITY, *CLIP_TIMES, "-c:a", "copy", "-f", "matroska", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        sent = False
        while True:
            chunk = proc.stdout.read1(64 * 1024)
            if not chunk:
                break
            sent = True
            yield chunk
        if proc.wait(timeout=10) == 0 and sent:
            yield CLIP_END
    finally:
        if proc:
            proc.kill()
            proc.stdout.close()
            proc.wait()
        _clip_slot.release()


class Segments:
    """Continuous recording of pictures with the date and time in them. The ffmpeg that reads the camera
    can't write them, so there is a second one; it encodes nothing, it only puts them into files."""

    def __init__(self, log, pattern: str, seconds: int, finish=lambda jpeg, taken: jpeg) -> None:
        self._log, self._finish = log, finish                   # *finish* puts the date and time in a picture
        self._cmd = ["ffmpeg", "-loglevel", "error", "-f", "mjpeg", "-use_wallclock_as_timestamps", "1", "-i", "pipe:0",
                     "-c", "copy", "-f", "segment", "-segment_time", str(seconds), "-reset_timestamps", "1",
                     "-strftime", "1", pattern]
        self._todo: queue.Queue = queue.Queue(maxsize=100)      # a slow SD card must not hold the camera up
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="camera-segments")
        self._thread.start()

    def feed(self, jpeg: bytes) -> None:
        with contextlib.suppress(queue.Full):
            self._todo.put_nowait((jpeg, time.monotonic()))

    def close(self) -> None:
        self._closed.set()
        with contextlib.suppress(queue.Full):
            self._todo.put_nowait(None)                         # wakes the thread up

    def _run(self) -> None:
        while not self._closed.is_set():
            try:
                self._session()
            except OSError as exc:
                self._log.warning("Recording: %s", exc)
            self._closed.wait(10)                               # full disk: don't try all the time

    def _session(self) -> None:
        proc = subprocess.Popen(self._cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            while picture := self._todo.get():
                proc.stdin.write(self._finish(*picture))
                proc.stdin.flush()                              # its time in the file is the time it arrives
        except OSError:
            pass                                                # ffmpeg gave up, it says why
        try:
            said = proc.communicate(timeout=10)[1].decode(errors="replace").strip()
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            proc.kill()
            proc.wait()
            said = str(exc)
        if said:
            self._log.warning("Recording: %s", said[-300:])


class LowStream:
    """The live picture in lower quality; one ffmpeg for everybody who watches it.
    Offers the same three attributes as the camera, so the stream handler can read from either."""

    def __init__(self, log, finish=lambda jpeg: jpeg) -> None:
        self._log, self._finish = log, finish
        self._new_frame = threading.Condition()
        self._latest_jpeg: bytes | None = None
        self._frame_seq = 0
        self._viewers = 0
        self._todo: bytes | None = None
        self._next = 0.0
        self._running = False

    def feed(self, jpeg: bytes) -> None:
        """Called for every camera frame; never blocks (keeps only the newest one)."""
        if not self._viewers:
            return
        now = time.monotonic()
        if now < self._next:
            return
        self._next = now + 0.9 / LIVE_FPS
        with self._new_frame:
            self._todo = jpeg
            self._new_frame.notify_all()

    @contextlib.contextmanager
    def watch(self):
        with self._new_frame:
            self._viewers += 1
            if not self._running:
                self._running = True
                self._latest_jpeg = self._todo = None        # pictures from the last time
                threading.Thread(target=self._run, daemon=True, name="camera-low").start()
        try:
            yield self
        finally:
            with self._new_frame:
                self._viewers -= 1
                self._new_frame.notify_all()

    def _run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                self._session()
            except Exception as exc:
                self._log.warning("Low quality stream: %s", exc)
            with self._new_frame:
                if not self._viewers:
                    self._running = False
                    return
            if time.monotonic() - started < 2:   # ffmpeg can't run, don't try all the time
                time.sleep(2)

    def _session(self) -> None:
        proc = subprocess.Popen(
            ["nice", "-n", "5", "ffmpeg", "-loglevel", "quiet", "-threads", "1", "-probesize", "32",
             "-analyzeduration", "0", "-f", "mjpeg", "-i", "pipe:0", *QUALITY,
             "-fps_mode", "passthrough", "-f", "mjpeg", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        reader = threading.Thread(target=self._read, args=(proc,), daemon=True, name="camera-low-read")
        reader.start()
        try:
            while proc.poll() is None:
                with self._new_frame:
                    self._new_frame.wait_for(lambda: self._todo is not None or not self._viewers, timeout=1)
                    if not self._viewers:
                        return
                    frame, self._todo = self._todo, None
                if frame:
                    proc.stdin.write(self._finish(frame))
                    proc.stdin.flush()
        except OSError:
            pass                                 # ffmpeg ended; _run starts it again
        finally:
            proc.kill()
            proc.wait()
            reader.join(timeout=3)
            with contextlib.suppress(OSError):
                proc.stdin.close()
            proc.stdout.close()

    def _read(self, proc) -> None:
        buf = b""
        while True:
            chunk = proc.stdout.read1(64 * 1024)
            if not chunk:
                return
            buf += chunk
            while (e := buf.find(b"\xff\xd9")) >= 0:
                s, frame, buf = buf.find(b"\xff\xd8"), buf[:e + 2], buf[e + 2:]
                if 0 <= s < e:
                    with self._new_frame:
                        self._latest_jpeg = frame[s:]
                        self._frame_seq += 1
                        self._new_frame.notify_all()
