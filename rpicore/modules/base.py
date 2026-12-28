"""
Base class for all rpicore modules.
Every module inherits from BaseModule.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
import copy
import errno
import logging
import math


def deep_merge(base: dict, override: dict) -> dict:
    """Return a new dict: *override* recursively merged into *base*.

    Module DEFAULTS are nested (e.g. ``smb.shares``); a shallow ``{**a, **b}``
    drops nested defaults as soon as the user config sets one sub-key.
    """
    result = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def num(value: Any, default: float, lo: float = -math.inf, hi: float = math.inf) -> float:
    """A number from the settings; text that isn't one (a typo in config.yaml) means the default."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = math.nan
    return min(max(v if math.isfinite(v) else float(default), lo), hi)


def check_num(value: Any, label: str, lo: float, hi: float) -> None:
    """Refuse a setting that isn't a number from *lo* to *hi* (ValueError with the text for the user)."""
    try:
        ok = not isinstance(value, bool) and lo <= float(value) <= hi       # NaN fails too
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise ValueError(f"{label}: zadej číslo od {lo} do {hi}")


_SYSTEM_ERRORS = {
    errno.EPERM: "RPIcore na to nemá oprávnění", errno.EACCES: "RPIcore na to nemá oprávnění",
    errno.ENOENT: "Chybí soubor nebo program", errno.EADDRINUSE: "Port už používá jiný program",
    errno.ENOSPC: "Na kartě není volné místo", errno.EROFS: "Je to jen pro čtení, zapisovat sem nejde",
    errno.EIO: "Disk nebo karta hlásí chybu čtení", errno.ENOMEM: "Došla paměť RAM",
    errno.ECONNREFUSED: "Spojení bylo odmítnuto", errno.ETIMEDOUT: "Zařízení neodpovídá",
    errno.EHOSTUNREACH: "Zařízení není v síti dostupné", errno.ENETUNREACH: "RPIcore není připojený k síti",
}


def why(exc: BaseException) -> str:
    """An error for the user: what the system says in English is put in Czech words."""
    known = _SYSTEM_ERRORS.get(getattr(exc, "errno", None)) if isinstance(exc, OSError) else None
    if known:
        return f"{known}: {exc.filename}" if exc.filename else known
    return str(exc) or type(exc).__name__


class ModuleStatus(str, Enum):
    STOPPED  = "stopped"
    RUNNING  = "running"
    ERROR    = "error"
    DISABLED = "disabled"


@dataclass
class ModuleInfo:
    name: str
    version: str
    description: str
    author: str = "rpicore"
    requires: list[str] = field(default_factory=list)   # other module names
    requires_packages: list[str] = field(default_factory=list)  # apt/pip packages


class BaseModule(ABC):
    """
    Abstract base for every rpicore plugin module.

    Lifecycle:
        load() → configure() → start() → [running] → stop() → unload()
    """

    # Subclasses MUST define this
    INFO: ModuleInfo

    # Numbers the settings may hold: {"dotted.key": (name for the error text, min, max)}
    LIMITS: dict[str, tuple[str, float, float]] = {}

    def __init__(self, config: dict[str, Any], event_bus):
        self._config: dict[str, Any] = config
        self._bus = event_bus
        self._status: ModuleStatus = ModuleStatus.STOPPED
        self.log: logging.Logger = logging.getLogger(f"rpicore.{self.INFO.name}")

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def load(self) -> None:
        """Called once when the module is loaded into the manager."""

    @abstractmethod
    def start(self) -> None:
        """Start the module (create threads, open sockets, etc.)."""

    @abstractmethod
    def stop(self) -> None:
        """Gracefully stop the module."""

    def restart(self) -> None:
        self.stop()
        self.start()

    def unload(self) -> None:
        """Called before the module is removed from the manager."""

    # ── config ─────────────────────────────────────────────────────────────────

    def configure(self, new_cfg: dict[str, Any]) -> None:
        """Merge new config values and apply them."""
        self._config.update(new_cfg)
        self._on_config_change(new_cfg)

    @classmethod
    def check_limits(cls, changed: dict[str, Any]) -> None:
        for key, limit in cls.LIMITS.items():
            if key in changed:
                check_num(changed[key], *limit)

    def check_config(self, changed: dict[str, Any]) -> None:
        """Called with new settings ({"dotted.key": value}) before they are stored.
        Override to refuse ones that can't work: raise ValueError with a text for the user."""

    def _setting_of(self, module: str, key: str, default: Any = None) -> Any:
        """A setting of another module, None when that module isn't in use."""
        ask = {"module": module, "key": key, "default": default, "value": None}
        self._bus.emit("_core.get_setting", ask)            # the manager fills it in
        return ask["value"]

    def _check_port(self, port: Any) -> None:
        """With the panel's port taken by something else the panel wouldn't come up after a restart."""
        if port is not None and int(float(port)) == self._setting_of("webui", "port", 8888):
            raise ValueError("Tenhle port už používá panel RPIcore")

    def _on_config_change(self, changed: dict[str, Any]) -> None:
        """Override to react to live config changes."""

    def get_config(self) -> dict[str, Any]:
        return dict(self._config)

    def _persist(self, *keys: str) -> None:
        """Ask the manager to save (selected keys of) this module's config to disk."""
        cfg = {k: self._config[k] for k in keys if k in self._config} if keys else self._config
        self._bus.emit("_core.module_config_changed",
                       {"module": self.INFO.name, "config": cfg})

    # ── status / info ──────────────────────────────────────────────────────────

    @property
    def status(self) -> ModuleStatus:
        return self._status

    def _set_status(self, s: ModuleStatus) -> None:
        old = self._status
        self._status = s
        self._bus.emit("module.status_changed", {
            "module": self.INFO.name,
            "old": old,
            "new": s,
        })

    def get_status_info(self) -> dict[str, Any]:
        """Return a human-readable status dict (extend in subclasses)."""
        return {
            "module":  self.INFO.name,
            "version": self.INFO.version,
            "status":  self._status.value,
            "config":  self._config,
        }

    # ── CLI help ───────────────────────────────────────────────────────────────

    def get_commands(self) -> dict[str, str]:
        """
        Return extra module-specific commands shown in `app help <module>`.
        Format: {"subcommand": "description"}
        """
        return {}
