"""
Base class for all rpicore modules.
Every module inherits from BaseModule.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
import copy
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
