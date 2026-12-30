"""
Camera Module v1.1.0
====================
MJPEG stream + recording + motion detection + snapshots

Features:
  - Live MJPEG stream + HTTP server
  - Auto-recording (vcodec copy → .mkv)
  - Manual recording start/stop
  - Snapshot (save current frame as JPEG)
  - Motion detection (frame diff, no OpenCV needed)
  - Home/away mode

Config (config.yaml):
  device:          0
  resolution:      [1280, 720]
  fps:             30
  preview_fps:     15
  preview_scale:   [640, 360]
  stream_port:     8080
  record:          true        # auto-record on start
  record_dir:      ~/recordings
  snapshot_dir:    ~/snapshots
  motion:
    enabled:       false
    sensitivity:   25          # 1–100, higher = more sensitive
    cooldown:      5           # seconds between alerts
    zones:         []          # drawn areas to watch / ignore, see zones.py
"""
from __future__ import annotations

import collections
import contextlib
import hmac
import json
import os
import queue
import re
import select
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from rpicore.core.http_server import BoundedServer
from rpicore.modules.base import BaseModule, ModuleInfo, ModuleStatus, deep_merge, num
from rpicore.modules.camera.intercom import Intercom, check_device
from rpicore.modules.camera.high_res import SAFE, HighRes, small_pi
from rpicore.modules.camera.saver import LowStream, Segments
from rpicore.modules.camera.stamp import Stamp
from rpicore.modules.camera.zones import ZoneDetector, clean_zones

DEFAULTS: dict[str, Any] = {
    "device":        0,
    # 640x480: on a Pi Zero 2 W a USB webcam at 720p froze the whole Pi
    # within ~30 s (hardware watchdog reset); 640x480 runs stable. See high_res.py.
    "resolution":    [640, 480],
    "fps":           30,
    "preview_fps":   15,
    "preview_scale": [640, 360],
    "stall_timeout": 10,       # s without a picture → restart ffmpeg (0 = never)
    # False = pass the camera's own JPEG frames through (no decode/re-encode).
    # Re-encoding 720p on a Pi Zero 2 W pegs the CPU and runs it out of RAM.
    "preview_transcode": False,
    "stream_port":   8080,
    "stream_host":   "0.0.0.0",
    "record":        True,
    "segment_minutes": 10,     # auto-recording is split into N-minute files
    "retention_days":  7,      # delete recordings/snapshots older than this (0 = keep)
    "record_dir":    "~/recordings",
    "snapshot_dir":  "~/snapshots",
    "mode":          "away",
    "motion": {
        "enabled":     False,
        "sensitivity": 25,
        "cooldown":    5,
        "record":      False,   # save a video clip (with pre-buffer) on motion
        "zones":       [],      # [{"mode": "watch"|"ignore", "points": [[x, y], ...]}], x/y 0..1
    },
    # Video clips: the last pre_seconds of frames are always kept in RAM, so a
    # clip starts *before* the trigger. Frames are muxed as-is (no re-encode).
    "clips": {
        "pre_seconds":  15,
        "post_seconds": 15,
        "max_seconds":  120,    # a clip extended by repeated triggers stops here
        "fps":          30,     # frames kept per second (RAM: ~fps*pre*40 kB); the camera may deliver fewer
    },
    # Image controls (V4L2). Applied whenever capture starts and live after saving
    # (apply_controls). Controls the camera does not have are skipped.
    "controls": {
        "focus_auto":    True,    # continuous autofocus
        "focus":         0,       # manual focus position (focus_absolute) when focus_auto is off
        "exposure_auto": True,    # auto exposure (aperture priority)
        "exposure":      156,     # manual exposure time in 100 µs units when exposure_auto is off
        "brightness":    0,
        "contrast":      128,
        "power_line":    50,      # mains frequency against flicker: 50 / 60 / 0 = off
    },
    # Microphone (e.g. the webcam's). One ffmpeg captures it and encodes MP3;
    # the stream is shared by live listening, clips and manual recordings
    # (an ALSA capture device can only be opened by one program).
    "audio": {
        "enabled": False,
        "device":  "",        # "" = auto (first USB capture card), e.g. plughw:CARD=Webcam
        "rate":    22050,     # Hz — plenty for voice, ~30 % of one Pi Zero core
        "bitrate": 48,        # kbit/s MP3
        "gain":    70,        # mic capture level in % (100 % = +60 dB → clipping)
    },
    # Talking through the camera: the speaker for it, chosen apart from the one for music
    "intercom": {
        "device": "",         # "" = auto (Bluetooth, USB, jack, HDMI), otherwise the id from speakers()
    },
    # date and time in the picture itself
    "timestamp":      False,  # in snapshots, clips and recordings
    "timestamp_live": None,   # in the live picture, None = the same as above until it's changed
}

_MAX_BUF = 8 * 1024 * 1024
_MAX_RING = 24 * 1024 * 1024    # what a small Pi may keep of the seconds before a clip
STREAM_BUF = 96 * 1024      # socket buffer of the live stream (one or two frames)
STALE_S = 10                # a picture older than this is from before the camera was unplugged
_NO_PICTURE = "Kamera teď nemá obraz (režim Doma nebo nepřipojená)"


class _ThreadHTTP(BoundedServer):
    # The dashboard and the app watch through RPIcore, i.e. from loopback. Direct connections have
    # their own small share, so a flood from the network can't take the picture away from them.
    max_direct = 12


class _Handler(BaseHTTPRequestHandler):
    cam: "CameraModule" = None
    timeout = 10                 # for the request; without it a silent client holds a thread forever

    def log_message(self, *a): pass
    def version_string(self): return "rpicore"

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        p = parsed.path
        qs = parse_qs(parsed.query)

        # token auth
        tok = self.cam._stream_token
        if not hmac.compare_digest(qs.get("token", [""])[0].encode(), tok.encode()):
            self.send_response(401)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"401 Unauthorized - missing or invalid token")
            return

        self.connection.settimeout(60)       # a viewer that stopped reading
        if p in ("/stream", "/"):
            if self.cam._mode == "home" or not self.cam.wait_picture(8):
                self.send_error(503, "No picture")
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            low = qs.get("q", [""])[0] == "low"          # phones on mobile data
            delay = 1 / max(self.cam._config.get("preview_fps", 5), 1)
            # Small send buffer: on a slow line old frames must not pile up in it (that showed
            # as seconds of lag, e.g. after changing the exposure). Frames are skipped instead.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, STREAM_BUF // 4 if low else STREAM_BUF)
            seq, due = -1, 0.0
            try:
                with self.cam._low.watch() if low else contextlib.nullcontext(self.cam) as src:
                    while self.cam._mode != "home" and not self.cam._stop_event.is_set():
                        wait = due - time.monotonic()
                        if wait > 0:
                            time.sleep(wait)
                        # only new frames – the camera is often slower than preview_fps;
                        # after 5 s without one the last frame is repeated as a keep-alive
                        with src._new_frame:
                            src._new_frame.wait_for(lambda: src._frame_seq != seq, timeout=5)
                            frame, seq, taken = src._latest_jpeg, src._frame_seq, self.cam._last_frame_time
                        if frame and not low:
                            frame = self.cam._stamped(frame, taken, live=True)
                        # a bit under the period, so a camera running at exactly preview_fps isn't halved
                        due = time.monotonic() + delay * 0.8
                        if frame:
                            self.wfile.write(
                                b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
                                + frame + b"\r\n"
                            )
                            self.wfile.flush()
            except OSError:                  # gone, or not reading for too long
                pass

        elif p == "/snapshot":
            data = self.cam._picture(live=True)
            if data and self.cam.wait_picture(0):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(503, "No frame yet")

        elif p == "/status":
            body = json.dumps(self.cam.get_status_info()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_error(404)


class CameraModule(BaseModule):
    INFO = ModuleInfo(
        name="camera",
        version="1.1.0",
        description="MJPEG stream + recording + motion detection",
        requires_packages=["ffmpeg"],
    )
    LIMITS = {
        "device":             ("Zařízení (/dev/videoX)", 0, 63),
        "stream_port":        ("Port streamu", 1, 65535),
        "fps":                ("FPS záznamu", 1, 60),
        "preview_fps":        ("FPS náhledu", 1, 60),
        "segment_minutes":    ("Délka segmentu (min)", 1, 1440),
        "retention_days":     ("Mazat po (dnech)", 0, 3650),
        "motion.sensitivity": ("Citlivost", 1, 100),
        "motion.cooldown":    ("Prodleva mezi upozorněními (s)", 1, 86400),
        "clips.pre_seconds":  ("Klip — sekund před", 0, 60),        # kept in RAM
        "clips.post_seconds": ("Klip — sekund po", 1, 120),
        "clips.max_seconds":  ("Nejdelší klip (s)", 1, 3600),
        "clips.fps":          ("FPS klipu", 1, 60),
        "audio.gain":         ("Citlivost mikrofonu", 0, 100),
    }

    def check_config(self, changed: dict) -> None:
        self._check_port(changed.get("stream_port"))
        check_device(changed.get("intercom.device", ""))

    def __init__(self, config: dict, event_bus) -> None:
        merged = deep_merge(DEFAULTS, config)
        if merged["timestamp_live"] is None:
            merged["timestamp_live"] = bool(merged["timestamp"])
        super().__init__(merged, event_bus)
        self._server                        = None
        self._stop_event                    = threading.Event()
        self._lock                          = threading.Lock()
        self._new_frame                     = threading.Condition(self._lock)
        self._frame_seq: int                = 0
        self._proc_lock                     = threading.Lock()
        self._latest_jpeg: bytes | None     = None
        self._stamp                         = Stamp()
        self._stamp_lock                    = threading.Lock()
        self._stamp_last: tuple             = (None, b"")           # the last frame and the same one with the time
        self._last_frame_time: float | None = None
        self._waiting_since: float          = time.monotonic()      # for the first picture
        self._ffmpeg_proc                   = None
        self._stalls: int                   = 0      # restarts in a row because of no picture
        self._stall_count: int              = 0      # the same since the start (status)
        self._manual_rec_proc               = None
        self._manual_rec_lock               = threading.Lock()
        self._manual_rec_path: str | None   = None
        self._manual_rec_stop               = threading.Event()
        self._threads: list[threading.Thread] = []
        self._mode: str                     = merged.get("mode", "away")
        self._current_rec: str | None       = None
        self._motion_last_alert: float      = 0.0
        self._motion_count: int             = 0
        self._motion_mute_until: float      = 0.0    # after changing the image controls
        self._zones: ZoneDetector | None    = None
        self._low                           = LowStream(self.log, lambda jpeg: self._stamped(jpeg, live=True))
        self._ctl_lock                      = threading.Lock()
        self._ctl_ranges: dict              = {}     # controls the camera has (name -> min/max)
        self._ring: collections.deque       = collections.deque()   # (t, jpeg)
        self._ring_bytes                    = 0
        self._ring_max                      = _MAX_RING if small_pi() else float("inf")
        self._high_res                      = HighRes()
        self._ring_last: float              = 0.0
        self._clip_lock                     = threading.Lock()
        self._clip_q: queue.Queue | None    = None
        self._clip_until: float             = 0.0
        self._clip_started: float           = 0.0
        self._clip_path: str | None         = None
        self._clip_audio: list | None       = None   # MP3 chunks for the running clip
        self._audio_lock                    = threading.Lock()
        self._audio_proc                    = None
        self._aring: collections.deque      = collections.deque()   # (t, mp3 chunk)
        self._audio_subs: set               = set()
        self._audio_error: str              = ""
        self._audio_dev: str                = ""
        self._manual_audio_f                = None   # open file while recording manually
        self._manual_audio_path: str | None = None
        self._intercom                      = Intercom(self.log, self._speaker_id)
        # stream auth token — persistent across restarts.
        # First run: generated and saved to config.yaml via bus event.
        # Subsequent runs: loaded from merged config.
        import secrets as _sec
        self._stream_token: str = (
            config.get("stream_token") or _sec.token_urlsafe(24)
        )
        self._config["stream_token"] = self._stream_token

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def load(self) -> None:
        self._bus.on("camera.set_mode",    lambda d: self.set_mode(d.get("mode", "away")))
        self._bus.on("camera.toggle_mode", lambda _: self.toggle_mode())
        self._bus.on("camera.save_clip",   self._on_clip_event)
        self._bus.on("_core.camera_stream", self._on_stream_asked)
        # Persist generated token to config.yaml so it survives restarts
        self._bus.emit("_core.module_config_changed", {
            "module": "camera",
            "config": {"stream_token": self._stream_token},
        })

    def _on_stream_asked(self, data: dict) -> None:
        if self._status == ModuleStatus.RUNNING:
            data["stream"] = (int(self._config.get("stream_port", 8080)), self._stream_token)

    def start(self) -> None:
        self._stop_event.clear()
        self._mode = self._config.get("mode", "away")
        self._waiting_since = time.monotonic()
        self._start_http_server()

        t = threading.Thread(target=self._capture_loop, daemon=True, name="camera-capture")
        t.start()
        self._threads.append(t)

        t = threading.Thread(target=self._retention_loop, daemon=True, name="camera-retention")
        t.start()
        self._threads.append(t)

        t = threading.Thread(target=self._audio_loop, daemon=True, name="camera-audio")
        t.start()
        self._threads.append(t)

        w, h = self._config.get("resolution", [1280, 720])
        fps = self._config.get("fps", 15)
        dev = self._config.get("device", 0)
        self.log.info("Camera started — /dev/video%s  %dx%d@%dfps  mode=%s", dev, w, h, fps, self._mode)

    def stop(self) -> None:
        self._stop_event.set()
        self._kill_ffmpeg()
        self._kill_audio()
        self._intercom.stop()
        self.stop_recording()
        if self._server:
            self._server.shutdown()
            self._server.server_close()   # release the port so restart can rebind
            self._server = None
        for t in self._threads:
            t.join(timeout=3)
        self._threads.clear()
        self._drop_picture()              # after a restart it would still count as a fresh one
        self.log.info("Camera stopped")

    def _drop_picture(self) -> None:
        """The camera is off: forget the last picture and sound."""
        with self._lock:
            self._latest_jpeg = None
            self._last_frame_time = None
            self._frame_seq += 1
            self._new_frame.notify_all()     # ends running streams
        with self._stamp_lock:
            self._stamp_last = None, b""
        self._ring.clear()
        self._ring_bytes = 0
        self._aring.clear()

    # ── HTTP server ────────────────────────────────────────────────────────────

    def _start_http_server(self) -> None:
        handler = type("H", (_Handler,), {"cam": self})
        host = self._config.get("stream_host", "0.0.0.0")
        port = int(num(self._config.get("stream_port"), 8080))
        try:
            self._server = _ThreadHTTP((host, port), handler)
            t = threading.Thread(target=self._server.serve_forever, daemon=True, name="camera-http")
            t.start()
            self._threads.append(t)
            self.log.info("Camera HTTP → http://%s:%s/stream", host, port)
        except OSError as exc:
            self.log.error("Camera HTTP bind failed %s:%s — %s", host, port, exc)

    # ── capture loop ───────────────────────────────────────────────────────────

    def _capture_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._mode == "home":
                self._stop_event.wait(1.0)
                continue
            try:
                self._run_ffmpeg()
            except Exception as exc:
                self.log.error("Capture loop error: %s", exc)
            if not self._stop_event.is_set():
                # a camera that stays dead: 3, 6, 12 … 60 s, so that it isn't reopened all the time
                self._stop_event.wait(min(60.0, 3.0 * 2 ** max(0, min(self._stalls, 6) - 1)))

    def _build_cmd(self) -> tuple[list[str], str | None]:
        dev = self._config.get("device", 0)
        w, h = self._config.get("resolution", [1280, 720])
        fps = self._config.get("fps", 15)
        pfps = self._config.get("preview_fps", 5)
        pscale = self._config.get("preview_scale", [640, 360])
        devp = f"/dev/video{dev}"

        cmd = [
            "ffmpeg", "-loglevel", "error", "-threads", "1",
            "-f", "v4l2", "-input_format", "mjpeg",
            "-video_size", f"{w}x{h}", "-framerate", str(fps),
            "-i", devp,
        ]

        rec_path = None
        if self._config.get("record", True):
            rec_dir = Path(self._config.get("record_dir", "~/recordings")).expanduser()
            rec_dir.mkdir(parents=True, exist_ok=True)
            # strftime pattern → one file per segment instead of one ever-growing file
            rec_path = str(rec_dir / "rec_%Y%m%d_%H%M%S.mkv")
            if not self._records_stamped():
                cmd += ["-map", "0:v", "-vcodec", "copy",
                        "-f", "segment", "-segment_time", str(self._segment_s()),
                        "-reset_timestamps", "1", "-strftime", "1", rec_path]

        if self._config.get("preview_transcode", False):
            vf = f"scale={pscale[0]}:{pscale[1]},fps={pfps}" if pscale else f"fps={pfps}"
            # working in slices puts a marker after every row of the picture, the date and time need them
            slices = ["-threads", "2", "-thread_type", "slice", "-huffman", "default"]
            cmd += ["-map", "0:v", *(slices if self._config.get("timestamp") else ["-threads", "1"]),
                    "-vf", vf, "-c:v", "mjpeg", "-q:v", "8", "-f", "mjpeg", "-flush_packets", "1", "pipe:1"]
        else:
            # camera JPEGs as-is; mjpeg2jpeg adds the Huffman tables some
            # webcams omit so browsers can show the frames. The stream
            # handler already limits what is sent to preview_fps.
            cmd += ["-map", "0:v", "-c:v", "copy", "-bsf:v", "mjpeg2jpeg",
                    "-f", "mjpeg", "-flush_packets", "1", "pipe:1"]
        return cmd, rec_path

    def _segment_s(self) -> int:
        return max(1, int(self._config.get("segment_minutes", 10))) * 60

    # ── date and time in the picture ───────────────────────────────────────────

    def _records_stamped(self) -> bool:
        """Continuous recording takes the frames from here, not straight from the camera. A small preview
        made by preview_transcode isn't worth recording, so then it stays without the date and time."""
        return bool(self._config.get("timestamp") and not self._config.get("preview_transcode"))

    def _stamped(self, frame: bytes, taken: float | None = None, live: bool = False) -> bytes:
        """The frame with the date and time when it was *taken* (monotonic, None = now), if that's switched on
        for what is saved, or for the *live* picture.
        It takes a few ms on a Pi Zero, so only frames that somebody watches or that are saved go through here."""
        if not self._config.get("timestamp_live" if live else "timestamp"):
            return frame
        with self._stamp_lock:
            if self._stamp_last[0] is not frame:        # more people can watch the same one
                at = datetime.now() - timedelta(seconds=time.monotonic() - taken if taken else 0)
                self._stamp_last = frame, self._stamp.apply(frame, f"{at:%d.%m.%Y %H:%M:%S}")
            return self._stamp_last[1]

    def _picture(self, live: bool = False) -> bytes | None:
        """The last frame the way it's saved, or the way people see it *live*."""
        with self._lock:
            frame, taken = self._latest_jpeg, self._last_frame_time
        return self._stamped(frame, taken, live) if frame else None

    def _on_config_change(self, changed: dict) -> None:
        if "intercom" in changed:
            self._intercom.stop("Reproduktor se změnil, zkus to znovu")
        if "timestamp" in changed:
            if "timestamp_live" not in changed:
                self._persist("timestamp_live")     # it may only have been a copy of the old value
            if self._config.get("record", True) or self._config.get("preview_transcode"):
                self._kill_ffmpeg()     # the capture starts again with another command
            else:
                self._picture()         # says at once if this camera's frames can have it
        elif "timestamp_live" in changed:
            self._picture(live=True)

    # ── image controls (V4L2) ──────────────────────────────────────────────────

    def _ctl_cfg(self) -> dict:
        return {**DEFAULTS["controls"], **(self._config.get("controls") or {})}

    def _v4l2(self, *args: str, timeout: float = 5) -> str:
        dev = f"/dev/video{self._config.get('device', 0)}"
        r = subprocess.run(["v4l2-ctl", "-d", dev, *args], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:200] or "v4l2-ctl selhal")
        return r.stdout

    def camera_controls(self) -> dict:
        """Ovládací prvky kamery (rozsahy + aktuální hodnoty) a uložená nastavení."""
        ctrls = {}
        try:
            for line in self._v4l2("--list-ctrls").splitlines():
                m = re.match(r"\s*(\w+)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:(.*)", line)
                if not m:
                    continue
                d = {"type": m.group(2)}
                for k, v in re.findall(r"(\w+)=(-?\d+)", m.group(3)):
                    d[k] = int(v)
                d["inactive"] = "inactive" in m.group(3)
                ctrls[m.group(1)] = d
            err = None
        except Exception as e:
            err = str(e)
        return {"controls": ctrls, "config": self._ctl_cfg(), "error": err}

    def apply_controls(self, only=None) -> dict:
        """Nastaví ostření, expozici, jas… podle konfigurace (i za běhu). Vrací chyby jednotlivých prvků.
        *only* = jen tyto klíče z controls (rychlé, pro tažení posuvníku)."""
        c = self._ctl_cfg()
        with self._ctl_lock:
            if only is None or not self._ctl_ranges:
                self._ctl_ranges = self.camera_controls()["controls"]
            have = self._ctl_ranges
            want: list[tuple[str, int]] = []
            def add(key, name, value):
                if (only is None or key in only) and name in have and value is not None:
                    lo, hi = have[name].get("min"), have[name].get("max")
                    v = int(value)
                    if lo is not None and hi is not None:
                        v = max(lo, min(hi, v))
                    want.append((name, v))
            add("power_line", "power_line_frequency", {50: 1, 60: 2, 0: 0}.get(int(c.get("power_line") or 0), 1))
            add("brightness", "brightness", c.get("brightness"))
            add("contrast", "contrast", c.get("contrast"))
            # Auto režimy nejdřív – ruční hodnota jde nastavit až po jejich vypnutí.
            add("focus_auto", "focus_automatic_continuous", 1 if c.get("focus_auto") else 0)
            if not c.get("focus_auto"):
                add("focus", "focus_absolute", c.get("focus"))
            add("exposure_auto", "auto_exposure", 3 if c.get("exposure_auto") else 1)
            if not c.get("exposure_auto"):
                add("exposure", "exposure_time_absolute", c.get("exposure"))
            # the picture is about to change on purpose – that is not motion
            self._motion_mute_until = time.monotonic() + 3
            errors = {}
            for name, v in want:
                try:
                    self._v4l2("-c", f"{name}={v}")
                except Exception as e:
                    errors[name] = str(e)
        if errors:
            self.log.warning("Camera controls: %s", errors)
        return {"ok": not errors, "applied": dict(want), "errors": errors}

    def set_controls(self, values: dict, save: bool = True) -> dict:
        """Změní prvky obrazu ({"exposure": 200}) hned v kameře a teprve pak je uloží.
        save=False = jen vyzkoušet (tažení posuvníku), na disk se nic nezapíše."""
        known = DEFAULTS["controls"]
        clean = {k: (bool(v) if isinstance(known[k], bool) else int(v)) for k, v in dict(values).items() if k in known}
        if not clean:
            raise ValueError("Neznámé nastavení obrazu")
        self._config["controls"] = {**self._ctl_cfg(), **clean}
        only = set(clean)
        # turning an automatic mode off brings back the stored manual value
        if "exposure_auto" in only: only.add("exposure")
        if "focus_auto" in only: only.add("focus")
        r = self.apply_controls(only)
        if save:
            self._persist("controls")
        return r

    def _run_ffmpeg(self) -> None:
        dev = self._config.get("device", 0)
        devp = f"/dev/video{dev}"
        if not Path(devp).exists():
            self.log.error("Camera device %s not found.", devp)
            self._stop_event.wait(10.0)
            return
        try:
            self.apply_controls()
        except Exception as e:
            self.log.warning("Camera controls not applied: %s", e)

        if not self._high_res.begin(tuple(self._config.get("resolution", SAFE))):
            self._lower_resolution("the Pi restarted by itself")
        cmd, rec_path = self._build_cmd()
        self._current_rec = rec_path
        segments = None
        if rec_path:
            self.log.info("Recording → %s", rec_path)
            if self._records_stamped():
                segments = Segments(self.log, rec_path, self._segment_s(), self._stamped)

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with self._proc_lock:
            self._ffmpeg_proc = proc

        def _log_stderr():
            try:
                for raw in proc.stderr:
                    line = raw.decode(errors="replace").strip()
                    if line:
                        self.log.warning("ffmpeg: %s", line)
            except Exception:
                pass

        stderr_t = threading.Thread(target=_log_stderr, daemon=True, name="camera-stderr")
        stderr_t.start()
        self._threads.append(stderr_t)

        buf = b""
        seen = 0                           # this much of buf has no end of a frame
        frames = 0
        before = None                      # the frame before this one
        # After an unclean restart the webcam may accept ffmpeg but send nothing usable: ffmpeg then
        # runs forever without output. Opening the device again helps.
        limit = float(self._config.get("stall_timeout", 10) or 0)
        stalls = self._stalls
        last = time.monotonic() + 10       # the first picture may take longer
        fd = proc.stdout.fileno()

        while not self._stop_event.is_set() and self._mode != "home":
            if proc.poll() is not None:
                self.log.warning("ffmpeg exited (rc=%s)", proc.returncode)
                break
            if limit and time.monotonic() - last > limit:
                self._stalls += 1
                self._stall_count += 1
                self.log.warning("No picture from the camera for %d s, restarting ffmpeg (%d. time in a row)",
                                 limit if frames else limit + 10, self._stalls)
                break
            try:
                if not select.select([fd], [], [], 1.0)[0]:
                    continue
                chunk = os.read(fd, 65536)         # don't wait for a full buffer (delayed the picture)
            except Exception:
                break
            if not chunk:
                break
            buf += chunk
            if len(buf) > _MAX_BUF:
                buf, seen = b"", 0
                continue
            if self._high_res.too_much():
                self._lower_resolution("memory is running out")
                break
            while True:
                s = buf.find(b"\xff\xd8")
                e = buf.find(b"\xff\xd9", max(s + 2, seen)) if s != -1 else -1
                if s == -1 or e == -1:
                    seen = max(0, len(buf) - 1)
                    break
                frame = buf[s:e+2]
                buf, seen = buf[e+2:], 0
                with self._lock:
                    self._latest_jpeg = frame
                    self._last_frame_time = time.monotonic()
                    self._frame_seq += 1
                    self._new_frame.notify_all()
                frames += 1
                if frames == 30:
                    self._stalls = 0               # really running again
                if frames == 1:
                    # auto exposure settles in the first seconds – not motion
                    self._motion_mute_until = time.monotonic() + 3
                    self.log.info("First frame ✓ (%d bytes)", len(frame))
                    # says if this camera's frames can have the date and time
                    self._stamped(frame, live=not self._config.get("timestamp"))
                self._clip_feed(frame)
                self._low.feed(frame)
                if segments:
                    segments.feed(frame)
                self._check_motion(frame, before)
                before = frame
                last = time.monotonic()

        if not frames and self._stalls == stalls and self._mode != "home":
            self._stalls += 1              # ffmpeg gave up at once (camera busy or broken): try it less and less often
        self._stop_zones()
        self._kill_ffmpeg()
        self._high_res.end()
        if segments:
            segments.close()
        self._current_rec = None

    def _lower_resolution(self, why: str) -> None:
        self.log.error("%sx%s was too much (%s), going back to %dx%d", *self._config["resolution"], why, *SAFE)
        self._config["resolution"] = list(SAFE)
        self._persist("resolution")

    def _kill_ffmpeg(self) -> None:
        with self._proc_lock:
            proc = self._ffmpeg_proc
            self._ffmpeg_proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    # ── motion detection ───────────────────────────────────────────────────────

    def _stop_zones(self) -> None:
        det, self._zones = self._zones, None
        if det:
            det.stop()

    def _zone_motion(self, changed: int, needed: int) -> None:
        mot = self._config.get("motion", {})
        now = time.monotonic()
        if (mot.get("enabled") and now >= self._motion_mute_until
                and now - self._motion_last_alert >= mot.get("cooldown", 5)):
            self._motion_alert(f"{changed}/{needed} cells in zones")

    def _check_motion(self, frame: bytes, prev: bytes | None) -> None:
        mot = self._config.get("motion", {})
        enabled = mot.get("enabled", False)
        if enabled and mot.get("zones"):
            if self._zones is None:
                self._zones = ZoneDetector(self._zone_motion, lambda: (
                    self._config.get("motion", {}).get("zones"),
                    self._config.get("motion", {}).get("sensitivity", 25)), self.log)
            self._zones.feed(frame, tuple(self._config.get("resolution", [640, 480])))
            return
        self._stop_zones()
        if not enabled:
            return
        if prev is None or prev == frame:
            return

        now = time.monotonic()
        cooldown = mot.get("cooldown", 5)
        if now - self._motion_last_alert < cooldown or now < self._motion_mute_until:
            return

        # Simple frame diff using raw JPEG byte comparison
        # Not pixel-perfect but very fast, no OpenCV needed
        # Compares JPEG size difference as proxy for scene change
        sensitivity = mot.get("sensitivity", 25)
        size_diff = abs(len(frame) - len(prev))
        threshold = max(500, int(len(prev) * (1 - sensitivity / 100) * 0.05))

        if size_diff > threshold:
            self._motion_alert(f"diff={size_diff} bytes")

    def _motion_alert(self, why: str) -> None:
        mot = self._config.get("motion", {})
        self._motion_last_alert = time.monotonic()
        self._motion_count += 1
        self.log.info("Motion detected! (%s)", why)
        # auto-snapshot on motion – before the event, so push clients get the picture
        snap = None
        try:
            snap = self.take_snapshot()
        except Exception as e:
            self.log.warning("Motion snapshot failed: %s", e)
        self._bus.emit("camera.motion", {
            "timestamp": datetime.now().isoformat(),
            "count":     self._motion_count,
            "snapshot":  snap,
            "mode":      self._mode,
        })
        if mot.get("record"):
            try:
                self.save_clip(reason="pohyb")
            except Exception as e:
                self.log.warning("Motion clip failed: %s", e)

    # ── clips (pre-buffered video) ─────────────────────────────────────────────

    def _clip_cfg(self) -> dict:
        """The clip settings, within the limits even when config.yaml says otherwise."""
        given, out = self._config.get("clips") or {}, {}
        for k, default in DEFAULTS["clips"].items():
            v = num(given.get(k, default), default, *self.LIMITS[f"clips.{k}"][1:])
            out[k] = int(v) if v == int(v) else v
        return out

    def _clip_feed(self, frame: bytes) -> None:
        c = self._clip_cfg()
        now = time.monotonic()
        if now - self._ring_last < 0.95 / max(1, int(c["fps"])):
            return                      # sample down to clips.fps
        self._ring_last = now
        self._ring.append((now, frame))
        self._ring_bytes += len(frame)
        pre = float(c["pre_seconds"])
        # A higher resolution makes the frames bigger: rather fewer seconds before a clip than no memory left.
        while self._ring and (now - self._ring[0][0] > pre or self._ring_bytes > self._ring_max):
            self._ring_bytes -= len(self._ring.popleft()[1])
        q = self._clip_q
        if q is not None:
            q.put((now, frame))

    def _on_clip_event(self, data: dict) -> None:
        try:
            self.save_clip(data.get("seconds"), data.get("reason") or "automatizace")
        except Exception as exc:
            self.log.warning("Clip (event) failed: %s", exc)

    def save_clip(self, post_seconds=None, reason: str = "ručně") -> str:
        """Save a clip: the buffered last pre_seconds + post_seconds from now.
        Calling it while a clip is being recorded extends that clip."""
        c = self._clip_cfg()
        post = float(post_seconds if post_seconds not in (None, "") else c["post_seconds"])
        post = max(1.0, min(post, float(c["max_seconds"])))
        now = time.monotonic()
        with self._clip_lock:
            if self._clip_q is not None:
                limit = self._clip_started + float(c["max_seconds"])
                self._clip_until = min(limit, max(self._clip_until, now + post))
                return self._clip_path
            ring = list(self._ring)
            if not ring or now - ring[-1][0] > STALE_S:
                raise RuntimeError(_NO_PICTURE)
            rec_dir = Path(self._config.get("record_dir", "~/recordings")).expanduser()
            rec_dir.mkdir(parents=True, exist_ok=True)
            # Named after the moment it was triggered, the picture starts before that. The app counts
            # with the usual 15 s, anything else is in the name.
            before = round(now - ring[0][0])
            tail = "" if before == DEFAULTS["clips"]["pre_seconds"] else f"_pre{before}"
            path = rec_dir / f"clip_{datetime.now():%Y%m%d_%H%M%S}{tail}.mkv"
            self._clip_q = queue.Queue()
            # real rate of the kept frames (a webcam often delivers fewer fps
            # than configured) — muxing at the nominal rate would play too fast
            span = ring[-1][0] - ring[0][0]
            fps = (len(ring) - 1) / span if len(ring) > 1 and span > 0 else float(c["fps"])
            fps = round(max(0.5, min(fps, float(c["fps"]))), 2)
            self._clip_started = ring[0][0]
            self._clip_until = now + post
            self._clip_path = str(path)
            self._clip_audio = ([ch for t, ch in list(self._aring) if t >= ring[0][0]]
                                if self._audio_running() else None)
        threading.Thread(target=self._clip_worker, args=(ring, path, fps, reason),
                         daemon=True, name="camera-clip").start()
        self.log.info("Clip started (%s) → %s", reason, path)
        return str(path)

    def _clip_worker(self, ring: list, path: Path, fps: float, reason: str) -> None:
        tmp = path.with_name("." + path.name)          # hidden until finished
        try:
            proc = subprocess.Popen(
                ["ffmpeg", "-loglevel", "error", "-y", "-f", "mjpeg", "-framerate", str(fps),
                 "-i", "pipe:0", "-c:v", "copy", "-f", "matroska", str(tmp)],
                stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:                         # not installed, or no memory for it at the moment
            with self._clip_lock:                      # or the frames would pile up and no other clip start
                self._clip_q = self._clip_path = self._clip_audio = None
            self.log.error("Clip failed, ffmpeg didn't start: %s", exc)
            return
        frames = 0
        t_first = self._clip_started            # capture time of the first (pre-buffered) frame
        t_last = t_first
        try:
            for t, f in ring:
                proc.stdin.write(self._stamped(f, t)); frames += 1
            # Frames carry their capture time: writing the pre-buffer to the SD
            # card can lag seconds behind, so the end is decided per frame, not
            # by the wall clock — otherwise the queued "after" part would be lost.
            q = self._clip_q
            while not self._stop_event.is_set():
                try:
                    t, f = q.get(timeout=0.5)
                except queue.Empty:
                    with self._clip_lock:
                        if time.monotonic() >= self._clip_until:
                            break
                    continue
                with self._clip_lock:
                    until = self._clip_until
                if t > until:
                    break
                proc.stdin.write(self._stamped(f, t)); frames += 1; t_last = t
        except (BrokenPipeError, OSError) as exc:
            self.log.warning("Clip writer: %s", exc)
        finally:
            with self._clip_lock:
                self._clip_q = None
                self._clip_path = None
                audio, self._clip_audio = self._clip_audio, None
            try:
                # communicate() closes stdin itself (closing it first makes it
                # raise on Linux) and drains stderr
                err = proc.communicate(timeout=30)[1].decode(errors="replace").strip()
            except subprocess.TimeoutExpired:
                proc.kill(); err = "timeout"
            except (BrokenPipeError, OSError, ValueError) as exc:
                proc.wait(timeout=10); err = str(exc)
        if proc.returncode == 0 and tmp.exists():
            # After motion the camera often delivers a different rate than the pre-buffer was
            # measured at → rescale video timestamps to the real capture span (stream copy).
            real_span = t_last - t_first
            if frames > 1 and real_span > 1:
                real_fps = (frames - 1) / real_span
                if abs(real_fps / fps - 1) > 0.05:
                    self._rescale_video(tmp, fps / real_fps)
                    fps = real_fps
            if audio:
                self._mux_audio(tmp, b"".join(audio))
            if t_last > t_first:                       # the app takes the end of the clip from it
                end = time.time() - (time.monotonic() - t_last)
                with contextlib.suppress(OSError):
                    os.utime(tmp, (end, end))
            tmp.rename(path)
            secs = round(frames / fps, 1)
            self.log.info("Clip saved (%s, %s s) → %s", reason, secs, path)
            self._bus.emit("camera.clip_saved", {"path": str(path), "reason": reason, "seconds": secs})
        else:
            tmp.unlink(missing_ok=True)
            self.log.error("Clip failed (rc=%s): %s", proc.returncode, err[:200])

    # ── audio (microphone) ─────────────────────────────────────────────────────

    def _audio_cfg(self) -> dict:
        return {**DEFAULTS["audio"], **(self._config.get("audio") or {})}

    def _audio_wanted(self) -> bool:
        return (bool(self._audio_cfg()["enabled"]) and self._mode != "home"
                and not self._stop_event.is_set())

    def _audio_running(self) -> bool:
        with self._audio_lock:
            return self._audio_proc is not None and self._audio_proc.poll() is None

    @staticmethod
    def _find_capture_card() -> str:
        """ALSA id of the first USB card that can record (e.g. 'Webcam')."""
        import re
        try:
            cards = Path("/proc/asound/cards").read_text()
        except OSError:
            return ""
        found = ""
        for num, cid, kind in re.findall(r"^\s*(\d+)\s+\[(\S+)\s*\]:\s*(\S+)", cards, re.M):
            if Path(f"/proc/asound/card{num}/pcm0c").exists():
                if "USB" in kind:
                    return cid
                found = found or cid
        return found

    def _audio_gain(self, card: str, gain: int) -> None:
        for ctl in ("Mic", "Capture"):
            r = subprocess.run(["amixer", "-q", "-c", card, "sset", ctl, f"{int(gain)}%"],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return

    @staticmethod
    def _card_present(card: str) -> bool:
        """True when ALSA knows a card with this id (/proc/asound/<id> exists)."""
        return not card or os.path.exists(f"/proc/asound/{card}")

    def _audio_loop(self) -> None:
        backoff = 5
        while not self._stop_event.is_set():
            if not self._audio_wanted():
                self._audio_error = ""
                self._stop_event.wait(1)
                continue
            c = self._audio_cfg()
            dev = c.get("device") or ""
            card = dev.split("CARD=")[-1].split(",")[0] if "CARD=" in dev else ""
            if not dev:
                card = self._find_capture_card()
                dev = f"plughw:CARD={card}" if card else ""
            if not dev or not self._card_present(card):
                # webcam unplugged: don't spawn ffmpeg every few seconds (CPU/RAM bursts made
                # Spotify stutter on a Pi Zero) – just look for the card again later
                self._audio_error = "Mikrofon nenalezen"
                self._stop_event.wait(30)
                continue
            self._audio_dev = dev
            gain = int(c["gain"])
            if card:
                self._audio_gain(card, gain)
            proc = subprocess.Popen(
                ["ffmpeg", "-loglevel", "error", "-f", "alsa", "-ac", "1", "-ar", str(int(c["rate"])),
                 "-i", dev, "-c:a", "libmp3lame", "-b:a", f"{int(c['bitrate'])}k", "-f", "mp3", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with self._audio_lock:
                self._audio_proc = proc

            def _err(pr=proc):
                for raw in pr.stderr:
                    line = raw.decode(errors="replace").strip()
                    if line:
                        self._audio_error = line[:200]
                        self.log.warning("audio ffmpeg: %s", line)
            threading.Thread(target=_err, daemon=True, name="camera-audio-err").start()
            self.log.info("Microphone on (%s, %s Hz, %s kbit/s)", dev, c["rate"], c["bitrate"])
            self._audio_error = ""
            started = time.monotonic()
            try:
                while self._audio_wanted():
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    self._audio_push(chunk)
                    g = int(self._audio_cfg()["gain"])
                    if g != gain and card:
                        gain = g
                        self._audio_gain(card, gain)
            except OSError:
                pass
            finally:
                self._kill_audio()
            if self._audio_wanted():
                # ran fine for a while → quick retry; failing right away → back off up to 5 min
                backoff = 5 if time.monotonic() - started > 60 else min(backoff * 2, 300)
                self.log.warning("Microphone stopped — retrying in %d s", backoff)
                self._stop_event.wait(backoff)

    def _kill_audio(self) -> None:
        with self._audio_lock:
            proc, self._audio_proc = self._audio_proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

    def _audio_push(self, chunk: bytes) -> None:
        now = time.monotonic()
        keep = float(self._clip_cfg()["pre_seconds"]) + 1
        self._aring.append((now, chunk))
        while self._aring and now - self._aring[0][0] > keep:
            self._aring.popleft()
        for q in list(self._audio_subs):
            try:
                q.put_nowait(chunk)
            except queue.Full:
                pass                    # slow listener: drop, don't block capture
        with self._clip_lock:
            if self._clip_audio is not None and now <= self._clip_until:
                self._clip_audio.append(chunk)
        with self._audio_lock:
            if self._manual_audio_f:
                try:
                    self._manual_audio_f.write(chunk)
                except OSError:
                    pass

    def audio_subscribe(self) -> queue.Queue:
        """Queue of live MP3 chunks for one listener (webui /rpicore/audio)."""
        if not self._audio_running():
            raise RuntimeError(self._audio_error or "Zvuk neběží (vypnutý v nastavení nebo režim Doma)")
        q: queue.Queue = queue.Queue(maxsize=200)
        self._audio_subs.add(q)
        return q

    def audio_unsubscribe(self, q) -> None:
        self._audio_subs.discard(q)

    def audio_status(self) -> dict:
        return {"enabled": bool(self._audio_cfg()["enabled"]), "running": self._audio_running(),
                "device": self._audio_dev, "error": self._audio_error,
                "listeners": len(self._audio_subs), "gain": int(self._audio_cfg()["gain"])}

    # ── intercom (a voice on the speaker) ──────────────────────────────────────

    def _speaker_id(self) -> str:
        return str((self._config.get("intercom") or {}).get("device") or "")

    def talk(self, who: str, sound: bytes, end: bool = False) -> dict:
        """The next piece of a voice from the phone or the browser (webui /api/camera/talk)."""
        return self._intercom.talk(who, sound, end)

    def speakers(self) -> dict:
        """Speakers for the intercom: {"device": chosen id, "automatic": name, "speakers": [...]}."""
        return self._intercom.speakers()

    def speaker_test(self) -> str:
        """Plays a chime on the speaker for the intercom and returns its name."""
        return self._intercom.test()

    def _rescale_video(self, video: Path, factor: float) -> bool:
        """Multiply video timestamps by *factor* in place (ffmpeg -itsscale, no re-encode)."""
        out = video.with_name(video.stem + ".ts.mkv")
        try:
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-itsscale", f"{factor:.5f}", "-i", str(video),
                                "-c", "copy", "-f", "matroska", str(out)], capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and out.exists():
                os.replace(out, video)
                return True
            self.log.warning("Clip rescale failed: %s", r.stderr.strip()[:200])
        except Exception as exc:
            self.log.warning("Clip rescale failed: %s", exc)
        finally:
            out.unlink(missing_ok=True)
        return False

    def _mux_audio(self, video: Path, mp3: bytes) -> bool:
        """Add an MP3 track to a video-only MKV in place (stream copy, no re-encode)."""
        apath = video.with_name(video.stem + ".tmp.mp3")
        out = video.with_name(video.stem + ".av.mkv")
        try:
            apath.write_bytes(mp3)
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(video), "-i", str(apath),
                                "-map", "0:v", "-map", "1:a", "-c", "copy", "-f", "matroska", str(out)],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and out.exists():
                os.replace(out, video)
                return True
            self.log.warning("Audio mux failed: %s", r.stderr.strip()[:200])
        except Exception as exc:
            self.log.warning("Audio mux failed: %s", exc)
        finally:
            apath.unlink(missing_ok=True)
            out.unlink(missing_ok=True)
        return False

    def clip_status(self) -> dict:
        with self._clip_lock:
            active = self._clip_q is not None
            left = max(0.0, self._clip_until - time.monotonic()) if active else 0.0
            return {"active": active, "path": self._clip_path, "remaining_s": round(left, 1),
                    "buffered_s": round(self._ring[-1][0] - self._ring[0][0], 1) if len(self._ring) > 1 else 0.0}

    # ── retention ──────────────────────────────────────────────────────────────

    def _retention_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.cleanup_old_files()
            except Exception as exc:
                self.log.warning("Retention cleanup failed: %s", exc)
            self._stop_event.wait(3600)

    def cleanup_old_files(self) -> int:
        """Delete recordings/snapshots older than retention_days. Returns count."""
        days = float(self._config.get("retention_days", 7) or 0)
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400
        removed = 0
        for key, default in (("record_dir", "~/recordings"), ("snapshot_dir", "~/snapshots")):
            d = Path(self._config.get(key, default)).expanduser()
            if not d.is_dir():
                continue
            for f in d.iterdir():
                if (f.is_file() and f.suffix.lower() in (".mkv", ".mp4", ".jpg", ".jpeg")
                        and f.stat().st_mtime < cutoff and str(f) != self._manual_rec_path):
                    f.unlink(missing_ok=True)
                    removed += 1
        if removed:
            self.log.info("Retention: removed %d old file(s)", removed)
        return removed

    # ── manual recording ───────────────────────────────────────────────────────
    # The capture ffmpeg already owns /dev/videoN (V4L2 devices are exclusive),
    # so manual recording muxes the frames we already decode instead of opening
    # the camera a second time.

    def start_recording(self, filename: str | None = None) -> str:
        """Start a manual recording from the live preview frames."""
        with self._manual_rec_lock:
            if self._manual_rec_proc and self._manual_rec_proc.poll() is None:
                raise RuntimeError("Nahrávání už běží")
            if not self.wait_picture():
                raise RuntimeError(_NO_PICTURE)

            pfps = max(int(self._config.get("preview_fps", 5)), 1)
            rec_dir = Path(self._config.get("record_dir", "~/recordings")).expanduser()
            rec_dir.mkdir(parents=True, exist_ok=True)
            path = filename or str(rec_dir / f"manual_{datetime.now():%Y%m%d_%H%M%S}.mkv")

            proc = subprocess.Popen([
                "ffmpeg", "-loglevel", "error", "-y",
                "-f", "mjpeg", "-framerate", str(pfps), "-i", "pipe:0",
                "-vcodec", "copy", path,
            ], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)

            self._manual_rec_proc = proc
            self._manual_rec_path = path
            self._manual_rec_stop.clear()
            if self._audio_running():
                apath = str(Path(path).with_name("." + Path(path).stem + ".mp3"))
                with self._audio_lock:
                    self._manual_audio_f = open(apath, "wb")
                    self._manual_audio_path = apath
            threading.Thread(target=self._manual_rec_feed, args=(proc, pfps),
                             daemon=True, name="camera-manual-rec").start()
            self.log.info("Manual recording started → %s", path)
            return path

    def _manual_rec_feed(self, proc, fps: int) -> None:
        delay = 1 / fps
        try:
            while not self._manual_rec_stop.is_set() and proc.poll() is None:
                frame = self._picture()
                if frame:
                    proc.stdin.write(frame)
                self._manual_rec_stop.wait(delay)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()   # EOF → ffmpeg finalises the file
            except Exception:
                pass

    def stop_recording(self) -> str | None:
        """Stop manual recording and return the file path."""
        with self._manual_rec_lock:
            proc = self._manual_rec_proc
            path = self._manual_rec_path
            self._manual_rec_proc = None
            self._manual_rec_path = None
        if proc is None:
            return None
        self._manual_rec_stop.set()
        with self._audio_lock:
            af, apath = self._manual_audio_f, self._manual_audio_path
            self._manual_audio_f = self._manual_audio_path = None
        if af:
            af.close()
        try:
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if apath:
            try:
                data = Path(apath).read_bytes()
                if data and Path(path).exists():
                    self._mux_audio(Path(path), data)
            finally:
                Path(apath).unlink(missing_ok=True)
        self.log.info("Manual recording stopped → %s", path)
        return path

    def is_recording(self) -> bool:
        with self._manual_rec_lock:
            return self._manual_rec_proc is not None and self._manual_rec_proc.poll() is None

    # ── snapshot ───────────────────────────────────────────────────────────────

    def wait_picture(self, timeout: float = 0) -> bool:
        """Does the camera deliver a picture now (or within *timeout* s)? The last one from before it was
        unplugged doesn't count."""
        with self._new_frame:
            return self._new_frame.wait_for(lambda: self._latest_jpeg is not None and self._last_frame_time is not None
                                            and time.monotonic() - self._last_frame_time < STALE_S, timeout)

    def take_snapshot(self, path: str | None = None) -> str:
        """Save current frame as JPEG to snapshot_dir."""
        data = self._picture()
        if not data or not self.wait_picture():
            raise RuntimeError(_NO_PICTURE)
        snap_dir = Path(self._config.get("snapshot_dir", "~/snapshots")).expanduser()
        snap_dir.mkdir(parents=True, exist_ok=True)
        fname = path or str(snap_dir / f"snap_{datetime.now():%Y%m%d_%H%M%S}.jpg")
        Path(fname).write_bytes(data)
        self.log.info("Snapshot saved → %s", fname)
        return fname

    # ── home/away mode ─────────────────────────────────────────────────────────

    def set_mode(self, mode: str) -> None:
        if mode not in ("home", "away"):
            raise ValueError(f"Invalid mode: {mode!r}")
        if mode != self._mode:
            self._waiting_since = time.monotonic()
        old, self._mode = self._mode, mode
        self._config["mode"] = mode
        self._persist("mode")
        self.log.info("Camera mode: %s → %s", old, mode)
        self._bus.emit("camera.mode_changed", {"mode": mode})
        if mode == "home":
            self._kill_ffmpeg()
            self._kill_audio()          # the microphone goes off with the picture
            self._drop_picture()

    def get_mode(self) -> str:
        return self._mode

    def toggle_mode(self) -> str:
        new = "away" if self._mode == "home" else "home"
        self.set_mode(new)
        return new

    # ── status ─────────────────────────────────────────────────────────────────

    def live_state(self) -> dict:
        """What the overview needs; cheap, it is asked for every few seconds."""
        last = self._last_frame_time
        return {"mode": self._mode, "is_recording": self.is_recording(),
                "frame_age_s": round(time.monotonic() - last, 1) if last is not None else None,
                "problem": self._picture_problem()}

    def _picture_problem(self) -> str | None:
        """Why there is no picture although there should be one, for the user."""
        if self._mode == "home":
            return None
        last = self._last_frame_time
        quiet = time.monotonic() - (self._waiting_since if last is None else last)
        dev = f"/dev/video{self._config.get('device', 0)}"
        if quiet > 3 and not Path(dev).exists():
            return f"Kamera {dev} není připojená"
        # the first picture after a start may take longer
        return "Kamera teď neposílá obraz" if quiet > (20 if last is None else 10) else None

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        w, h = self._config.get("resolution", [1280, 720])
        base.update({
            "mode":           self._mode,
            "resolution":     f"{w}x{h}",
            "resolution_note": self._high_res.note(),
            "fps":            self._config.get("fps", 15),
            "preview_fps":    self._config.get("preview_fps", 5),
            "stream_port":    self._config.get("stream_port", 8080),
            "auto_recording": self._current_rec,
            "manual_recording": self._manual_rec_path,
            "is_recording":   self.is_recording(),
            "clip":           self.clip_status(),
            "audio":          self.audio_status(),
            "intercom":       self._intercom.status(),
            # supported: None = off, or no picture has come yet
            "timestamp":      {"on": bool(self._config.get("timestamp")), "live": bool(self._config.get("timestamp_live")),
                               "supported": self._stamp.supported
                               if self._config.get("timestamp") or self._config.get("timestamp_live") else None},
            "retention_days": self._config.get("retention_days", 7),
            "motion_enabled": self._config.get("motion", {}).get("enabled", False),
            "motion_count":   self._motion_count,
            "motion_zones":   len(clean_zones(self._config.get("motion", {}).get("zones"))),
            "stream_token":   self._stream_token,
            "stall_restarts": self._stall_count,
            "has_frame":      self._latest_jpeg is not None,
            "frame_age_s":    round(time.monotonic() - self._last_frame_time, 1)
                              if self._last_frame_time is not None else None,
        })
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "mode home":       "Disable camera",
            "mode away":       "Enable camera",
            "mode toggle":     "Toggle home/away",
            "start_recording": "Start manual recording",
            "stop_recording":  "Stop manual recording",
            "take_snapshot":   "Save snapshot",
            "save_clip":       "Save clip (pre-buffer + N s)",
            "speakers":        "Speakers for the intercom",
            "speaker_test":    "Play a chime on the speaker for the intercom",
        }
