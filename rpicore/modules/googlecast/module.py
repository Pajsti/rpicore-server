"""
Google Cast Module v0.2.1
=========================
Controls Google devices on your local network:
  - Chromecast / Chromecast Ultra
  - Google TV / Android TV
  - Google Home / Nest speakers
  - Google Home Mini / Nest Mini

Uses pychromecast for device discovery and control.
No Google account or cloud needed — works fully local.

Install:
  pip install pychromecast

FIXES v0.2.1:
  - Discovery: supports both old API (get_chromecasts) and new CastBrowser API
    (pychromecast ≥10 deprecated the old get_chromecasts(timeout=...) signature)
  - Manual connect: new pychromecast requires CastInfo, not bare host/port
  - Old browser now stopped before each re-scan (socket leak fix)
  - cast_url: removed block_until_active() — unreliable/removed in newer versions,
    replaced with a simple wait-with-timeout loop
  - cast_camera_stream: MJPEG not natively supported by Chromecast default receiver;
    now falls back to Motion JPEG via custom receiver hint or logs a clear warning
  - requires_packages updated to include pychromecast pip dep
"""

from __future__ import annotations

import threading
import time
from typing import Any

from rpicore.modules.base import BaseModule, ModuleInfo, num

DEFAULTS: dict[str, Any] = {
    "auto_discover":     True,
    "discovery_timeout": 10,
    "devices":           [],
    "cast_stream": {
        "enabled":     False,
        "device_name": "",
        "stream_url":  "",
    },
}


class GooglecastModule(BaseModule):
    INFO = ModuleInfo(
        name="googlecast",
        version="0.2.1",
        description="Chromecast / Google TV / Google Home speaker control",
        # pychromecast is a pip package; zeroconf is pulled as its dependency
        requires_packages=["pychromecast", "zeroconf"],
    )

    def __init__(self, config, event_bus):
        super().__init__({**DEFAULTS, **config}, event_bus)
        self._cast_devices: dict[str, Any] = {}
        self._stop_event  = threading.Event()
        self._browser     = None
        self._zconf       = None
        self._discover_lock = threading.Lock()  # prevent concurrent scans

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        try:
            import pychromecast  # noqa: F401
        except ImportError:
            # raising marks the module as "error" so the dashboard offers the install button
            self.log.error("pychromecast not installed — ~/.rpicore-venv/bin/pip install pychromecast")
            raise RuntimeError("Chybí knihovna pychromecast, nainstaluješ ji v panelu na stránce Google Cast") from None

        self._stop_event.clear()

        if self._config["auto_discover"]:
            t = threading.Thread(
                target=self._discover_loop, daemon=True, name="cast-discover"
            )
            t.start()
        else:
            for d in self._config.get("devices", []):
                self._connect_manual(d)

        self.log.info("Google Cast module started")

    def stop(self) -> None:
        self._stop_event.set()
        for cc in self._cast_devices.values():
            try:
                cc.disconnect()
            except Exception:
                pass
        self._cast_devices.clear()
        self._stop_browser()
        self.log.info("Google Cast module stopped")

    def _stop_browser(self) -> None:
        """Cleanly stop the mDNS browser and zeroconf instance."""
        if self._browser:
            try:
                self._browser.stop_discovery()
            except Exception:
                pass
            self._browser = None
        if self._zconf:
            try:
                self._zconf.close()
            except Exception:
                pass
            self._zconf = None

    # ── discovery ──────────────────────────────────────────────────────────────

    def _discover_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._discover_once()
            except Exception as e:
                self.log.debug("Discovery error: %s", e)
            self._stop_event.wait(60)

    def _discover_once(self) -> None:
        """
        Scan for Cast devices.
        Supports both pychromecast ≥10 (CastBrowser) and older API.
        """
        if not self._discover_lock.acquire(blocking=False):
            with self._discover_lock:           # somebody is looking already, wait for what it finds
                return
        try:
            import pychromecast
            timeout = self._config.get("discovery_timeout", 10)
            self.log.info("Scanning for Cast devices (%ds)…", timeout)

            # Try new API first (pychromecast ≥ 10)
            if hasattr(pychromecast, "CastBrowser"):
                self._discover_new_api(pychromecast, timeout)
            else:
                self._discover_old_api(pychromecast, timeout)
        finally:
            self._discover_lock.release()

    def _discover_new_api(self, pychromecast, timeout: int) -> None:
        """Use CastBrowser (pychromecast ≥ 10). One browser runs until stop(): the connected devices look up
        their address through it, so it must not be closed by the next scan."""
        if self._browser is None:
            from zeroconf import Zeroconf

            class _Listener(pychromecast.discovery.AbstractCastListener):
                def add_cast(self, uuid, service): pass
                def update_cast(self, uuid, service): pass
                def remove_cast(self, uuid, service, cast_info): pass

            self._zconf = Zeroconf()
            self._browser = pychromecast.CastBrowser(_Listener(), self._zconf)
            self._browser.start_discovery()
        browser, zconf = self._browser, self._zconf
        if self._stop_event.wait(timeout):
            return

        for cast_info in list(browser.devices.values()):
            try:
                name = cast_info.friendly_name
                if name in self._cast_devices:
                    continue
                # pychromecast ≥13: get_chromecast_from_cast_info(cast_info, zconf)
                try:
                    cc = pychromecast.get_chromecast_from_cast_info(cast_info, zconf)
                except TypeError:
                    cc = pychromecast.get_chromecast_from_cast_info(
                        cast_info, zeroconf_instance=zconf
                    )
                cc.wait(timeout=5)
                if self._stop_event.is_set():
                    cc.disconnect()
                    return
                self._cast_devices[name] = cc
                self.log.info(
                    "Found: %s (%s) @ %s",
                    name, cast_info.cast_type, cast_info.host,
                )
                self._bus.emit("cast.device_found", {
                    "name": name,
                    "type": cast_info.cast_type,
                    "host": cast_info.host,
                })
            except Exception as e:
                self.log.warning("Could not connect to device: %s", e)

    def _discover_old_api(self, pychromecast, timeout: int) -> None:
        """Use get_chromecasts() (pychromecast < 10)."""
        try:
            # Old API: get_chromecasts(timeout=N) returns (list, browser)
            chromecasts, browser = pychromecast.get_chromecasts(timeout=timeout)
            if self._browser is None:
                self._browser = browser
            for cc in chromecasts:
                name = cc.cast_info.friendly_name
                if name in self._cast_devices:
                    continue
                cc.wait()
                self._cast_devices[name] = cc
                self.log.info(
                    "Found: %s (%s) @ %s",
                    name, cc.cast_info.cast_type, cc.cast_info.host,
                )
                self._bus.emit("cast.device_found", {
                    "name": name,
                    "type": cc.cast_info.cast_type,
                    "host": cc.cast_info.host,
                })
        except Exception as e:
            self.log.warning("Cast discovery (old API) failed: %s", e)

    def _connect_manual(self, device_cfg: dict) -> None:
        """
        Connect to a manually specified device.
        Supports both new pychromecast (CastInfo) and old (host/port).
        """
        import pychromecast
        host = device_cfg.get("host", "")
        port = device_cfg.get("port", 8009)
        name = device_cfg.get("name", host)

        if not host:
            self.log.warning("Manual device entry missing 'host': %s", device_cfg)
            return

        try:
            # New API: build CastInfo manually
            if hasattr(pychromecast, "CastInfo"):
                import uuid as _uuid
                cast_info = pychromecast.CastInfo(
                    services=set(),
                    uuid=_uuid.uuid4(),
                    model_name="Unknown",
                    friendly_name=name,
                    host=host,
                    port=port,
                    cast_type=pychromecast.CAST_TYPE_CHROMECAST,
                    manufacturer="",
                )
                cc = pychromecast.get_chromecast_from_host((host, port, None, None, name))
            else:
                # Old API fallback
                cc = pychromecast.Chromecast(host=host, port=port)

            cc.wait(timeout=5)
            actual_name = device_cfg.get("name") or cc.cast_info.friendly_name
            self._cast_devices[actual_name] = cc
            self.log.info("Connected manually: %s (%s:%s)", actual_name, host, port)
        except Exception as e:
            self.log.warning("Manual connect %s:%s failed: %s", host, port, e)

    # ── public API ─────────────────────────────────────────────────────────────

    def list_devices(self) -> list[dict]:
        result = []
        for name, cc in self._cast_devices.items():
            try:
                status = cc.status
                result.append({
                    "name":        name,
                    "type":        cc.cast_info.cast_type,
                    "host":        cc.cast_info.host,
                    "model":       cc.cast_info.model_name,
                    "is_idle":     cc.is_idle,
                    "volume":      round((status.volume_level or 0) * 100),
                    "muted":       status.volume_muted,
                    "app":         status.display_name or "—",
                    "status_text": status.status_text or "",
                })
            except Exception:
                result.append({
                    "name": name, "type": "unknown",
                    "host": getattr(getattr(cc, "cast_info", None), "host", "?"),
                })
        return result

    def _get(self, name: str):
        if name not in self._cast_devices:
            raise RuntimeError("Tohle zařízení teď v síti není, zkus Hledat")
        return self._cast_devices[name]

    def discover(self) -> list[dict]:
        """Trigger immediate discovery scan. Returns found devices."""
        self._discover_once()
        return self.list_devices()

    # ── playback ──────────────────────────────────────────────────────────────

    def _playing(self, device: str):
        cc = self._get(device)
        if cc.is_idle:                          # there is nobody to take the command
            raise RuntimeError("Na tomhle zařízení teď nic nehraje")
        return cc.media_controller

    def play(self, device: str) -> None:
        self._playing(device).play()

    def pause(self, device: str) -> None:
        self._playing(device).pause()

    def stop_playback(self, device: str) -> None:
        self._playing(device).stop()

    def set_volume(self, device: str, vol: int) -> None:
        self._get(device).set_volume(num(vol, 0, 0, 100) / 100)

    def mute(self, device: str, muted: bool = True) -> None:
        self._get(device).set_volume_muted(muted)

    def quit_app(self, device: str) -> None:
        self._get(device).quit_app()

    # ── cast content ──────────────────────────────────────────────────────────

    def cast_url(self, device: str, url: str,
                 content_type: str = "video/mp4",
                 title: str = "rpicore") -> None:
        """Cast any URL (video, audio) to a device."""
        if not str(url).startswith(("http://", "https://")):
            raise ValueError("Adresa musí začínat http:// nebo https://")
        cc = self._get(device)
        mc = cc.media_controller
        mc.play_media(url, content_type, title=title)

        # FIX: block_until_active() was removed/broken in newer pychromecast.
        # Use a simple poll loop instead.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            mc.update_status()
            state = getattr(mc.status, "player_state", None)
            if state and state not in ("UNKNOWN", "IDLE"):
                break
            time.sleep(0.5)

        self.log.info("Casting %s → %s", url.partition("?")[0], device)       # the rest can hold a token

    def cast_camera_stream(self, device: str,
                           stream_url: str | None = None) -> None:
        """
        Cast rpicore MJPEG camera stream to a Chromecast / Google TV.

        NOTE: Standard Chromecast media receiver does NOT support MJPEG
        (multipart/x-mixed-replace). This will only work if the device
        supports a custom receiver, or if you're casting to a browser tab.
        For best compatibility, use go2rtc to transcode MJPEG → HLS/WebRTC
        and cast the HLS URL instead.
        """
        if not stream_url:
            import socket
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
                s.close()
            except Exception:
                ip = "localhost"
            ask: dict = {"stream": None}
            self._bus.emit("_core.camera_stream", ask)             # a running camera fills it in
            if not (stream := ask.pop("stream")):
                raise RuntimeError("Kamera neběží")
            stream_url = f"http://{ip}:{stream[0]}/stream?token={stream[1]}"

        self.log.warning(
            "Casting MJPEG to Chromecast — native MJPEG is NOT supported by "
            "the default media receiver. Use go2rtc → HLS for best results."
        )
        # Use video/mp4 as fallback content type; device may reject MJPEG
        self.cast_url(device, stream_url,
                      content_type="video/mp4",
                      title="RPIcore Camera")
        self.log.info("Camera stream → %s", device)

    def cast_audio(self, device: str, url: str, title: str = "rpicore") -> None:
        """Cast audio stream to Google Home / Nest speaker."""
        self.cast_url(device, url, content_type="audio/mp3", title=title)

    def cast_radio(self, device: str, radio_url: str,
                   name: str = "Radio") -> None:
        """Cast internet radio to a Google Home speaker."""
        self.cast_audio(device, radio_url, title=name)

    def cast_youtube(self, device: str, video_id: str) -> None:
        """Launch YouTube app on a Cast device with a specific video."""
        import pychromecast.controllers.youtube as yt
        cc = self._get(device)
        ytc = yt.YouTubeController()
        cc.register_handler(ytc)
        ytc.play_video(video_id)
        self.log.info("YouTube %s → %s", video_id, device)

    def use_as_speaker(self, device: str, stream_url: str) -> None:
        """Use a Google Home / Nest speaker for rpicore audio output."""
        self.cast_audio(device, stream_url, title="RPIcore Audio")
        self.log.info("Audio → %s via Cast", device)

    # ── device info ───────────────────────────────────────────────────────────

    def get_device_info(self, name: str) -> dict:
        cc = self._get(name)
        try:
            status    = cc.status
            mc_status = cc.media_controller.status
            return {
                "name":        name,
                "model":       cc.cast_info.model_name,
                "host":        cc.cast_info.host,
                "type":        cc.cast_info.cast_type,
                "app":         status.display_name,
                "volume":      round((status.volume_level or 0) * 100),
                "muted":       status.volume_muted,
                "idle":        cc.is_idle,
                "media_title": getattr(mc_status, "title", None),
                "media_state": getattr(mc_status, "player_state", None),
            }
        except Exception as e:
            return {"name": name, "error": str(e)}

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["devices_found"] = len(self._cast_devices)
        base["devices"]       = [d["name"] for d in self.list_devices()]
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "discover":                        "Scan for Cast devices",
            "list":                            "List found devices",
            "play <device>":                   "Resume playback",
            "pause <device>":                  "Pause",
            "stop <device>":                   "Stop playback",
            "volume <device> <0-100>":         "Set volume",
            "cast-url <device> <url>":         "Cast URL to device",
            "cast-camera <device>":            "Cast camera stream to TV",
            "cast-radio <device> <url>":       "Cast radio to speaker",
            "cast-youtube <device> <videoID>": "Play YouTube video",
            "info <device>":                   "Show device info",
        }
