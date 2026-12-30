"""Safety net for a higher resolution on a small Pi.

A USB webcam at 720p once froze a whole Pi Zero 2 W and only the hardware watchdog restarted it. With the resolution
stored, it would freeze again after every start. So while a higher resolution is on trial there is a mark on the card:
when it's still there after a restart of the Pi, the capture didn't end properly and the camera goes back to 640x480.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from rpicore.core.files import write_atomic

SAFE = (640, 480)
TRIAL_S = 3600
LOW_MEMORY_MB = 30
SMALL_PI_MB = 1000
NOTE_S = 14 * 86400
_WHY = {
    "restart": "Pi se při vyšším rozlišení samo restartovalo, kamera je zpět na 640×480.",
    "memory": "Vyšší rozlišení zabíralo moc paměti, kamera je zpět na 640×480.",
}


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def memory_mb(what: str) -> int | None:
    """MemTotal or MemAvailable."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith(what + ":"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def small_pi() -> bool:
    return (memory_mb("MemTotal") or SMALL_PI_MB) < SMALL_PI_MB


class HighRes:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or Path.home() / ".local/share/rpicore/camera-resolution.json"
        self._until = self._next = 0.0
        self._low = 0

    def _read(self) -> dict:
        try:
            d = json.loads(self._path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, d: dict) -> None:
        write_atomic(self._path, json.dumps(d))

    def begin(self, size: tuple[int, int]) -> bool:
        """Before the capture starts. False = this size froze the Pi, use SAFE."""
        self._until = 0.0
        if size[0] * size[1] <= SAFE[0] * SAFE[1] or not small_pi():
            return True
        d, boot = self._read(), _boot_id()
        if d.get("trying") and d.get("boot") != boot:
            self._write({"why": "restart", "at": time.time()})
            return False
        self._write({"trying": list(size), "boot": boot})       # on the card before the camera is opened
        self._until, self._next, self._low = time.monotonic() + TRIAL_S, 0.0, 0
        return True

    def too_much(self) -> bool:
        """Call it with every frame. True = memory is running out, use SAFE."""
        now = time.monotonic()
        if not self._until or now < self._next:
            return False
        self._next = now + 5
        free = memory_mb("MemAvailable")
        self._low = self._low + 1 if free is not None and free < LOW_MEMORY_MB else 0
        if self._low >= 3:
            self._until = 0.0
            self._write({"why": "memory", "at": time.time()})
            return True
        if now > self._until:
            self.end()                                          # an hour without trouble
        return False

    def end(self) -> None:
        """The capture ended by itself, so the Pi didn't freeze."""
        if self._until:
            self._until = 0.0
            self._path.unlink(missing_ok=True)

    def note(self) -> str | None:
        """Why the camera went back to the lower resolution."""
        d = self._read()
        return _WHY.get(d.get("why", "")) if time.time() - d.get("at", 0) < NOTE_S else None
