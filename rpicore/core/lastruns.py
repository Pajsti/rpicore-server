"""When planned things last ran. Kept in a file, so a restart of RPIcore doesn't run them again."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from rpicore.core.files import write_atomic

log = logging.getLogger("rpicore.lastruns")

_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


class LastRuns:
    def __init__(self, name: str) -> None:
        self._path = Path.home() / ".local/share/rpicore" / name
        self._lock = threading.Lock()
        self._runs: dict[str, float] = {}
        self._boots: dict[str, str] = {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._runs = {str(k): float(v) for k, v in data["runs"].items()}
            self._boots = {str(k): str(v) for k, v in data["boots"].items()}
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("Could not read %s: %s", self._path, exc)

    def get(self, key: str) -> float:
        """Time of the last run, 0 = never (or in the future, when the clock was wrong)."""
        when = self._runs.get(key, 0.0)
        return when if when <= time.time() + 60 else 0.0

    def set(self, key: str, when: float) -> None:
        with self._lock:
            self._runs[key] = when
            self._save()

    def first_since_boot(self, key: str) -> bool:
        """True once per start of the Pi; remembers it."""
        try:
            boot = _BOOT_ID.read_text().strip()
        except OSError:
            boot = "?"
        with self._lock:
            if self._boots.get(key) == boot:
                return False
            self._boots[key] = boot
            self._save()
            return True

    def forget(self, key: str) -> None:
        with self._lock:
            known = key in self._runs or key in self._boots
            self._runs.pop(key, None); self._boots.pop(key, None)
            if known:
                self._save()

    def _save(self) -> None:
        try:
            write_atomic(self._path, json.dumps({"runs": self._runs, "boots": self._boots}), sync=False)
        except OSError as exc:
            log.warning("Could not save %s: %s", self._path, exc)
