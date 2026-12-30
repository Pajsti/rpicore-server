"""
Central Module Manager — loads, starts, stops, and queries modules.

Modules are discovered by scanning rpicore/modules/<name>/module.py
and importing the class that subclasses BaseModule.
"""

from __future__ import annotations
import threading

import importlib
import inspect
import logging
import pkgutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from rpicore.modules.base import BaseModule, ModuleStatus, deep_merge

if TYPE_CHECKING:
    from rpicore.core.config import ConfigLoader
    from rpicore.core.eventbus import EventBus

log = logging.getLogger("rpicore.manager")

_MODULES_PKG = "rpicore.modules"
_MODULES_DIR = Path(__file__).resolve().parents[1] / "modules"


def _takes(method, args: list) -> bool:
    try:
        inspect.signature(method).bind(None, *args)         # None = self
        return True
    except TypeError:
        return False


def _discover_module_class(pkg_name: str) -> type[BaseModule] | None:
    """Import package and find the BaseModule subclass."""
    try:
        pkg = importlib.import_module(f"{_MODULES_PKG}.{pkg_name}.module")
    except ModuleNotFoundError:
        return None

    for attr in vars(pkg).values():
        if (
            isinstance(attr, type)
            and issubclass(attr, BaseModule)
            and attr is not BaseModule
        ):
            return attr
    return None


class ModuleManager:
    def __init__(self, config: "ConfigLoader", bus: "EventBus") -> None:
        self._config = config
        self._bus = bus
        self._loaded: dict[str, BaseModule] = {}
        self._start_lock = threading.Lock()

        # wire internal events used by throttle advisor
        self._bus.on("_core.stop_module",        self._on_stop_module)
        self._bus.on("_core.module_config_changed", self._on_module_config_changed)
        self._bus.on("_core.get_loaded_modules", self._on_get_loaded_modules)
        self._bus.on("_core.call_module",        self._on_call_module)
        self._bus.on("_core.check_call",         self._on_check_call)
        self._bus.on("_core.get_setting",        self._on_get_setting)
        self._bus.on("_core.get_loaded",         self._on_get_loaded)

    def _on_call_module(self, data: dict) -> None:
        """Handle `module:<name>:<method>` actions (automation rules, switches)."""
        name   = data.get("module", "")
        method = data.get("method", "")
        args   = data.get("args", []) or []
        try:
            if method in ("start", "stop", "restart", "enable", "disable"):
                if method in ("start", "restart") and name not in self._loaded:
                    self.load(name)
                getattr(self, method)(name)
            elif name in self._loaded and method and not method.startswith("_"):
                getattr(self._loaded[name], method)(*args)
            else:
                log.warning("call_module: '%s.%s' not available", name, method)
        except Exception as exc:
            log.error("call_module %s.%s failed: %s", name, method, exc)

    def _on_check_call(self, data: dict) -> None:
        """Could `module:<name>:<method>` ever work? data["ok"] says so, data["fits"] if it takes data["args"];
        used before a rule is saved."""
        name, method, args = data.get("module", ""), data.get("method", ""), data.get("args") or []
        inst = self._loaded.get(name)
        cls = type(inst) if inst else _discover_module_class(name) if name in self.available_modules() else None
        own = method in ("start", "stop", "restart", "enable", "disable")
        fn = getattr(cls, method, None) if cls and not own and not method.startswith("_") else None
        data["ok"] = cls is not None and (own or callable(fn))
        data["fits"] = not args if own else callable(fn) and _takes(fn, args)

    def _on_get_loaded(self, data: dict) -> None:
        data["loaded"] = set(self._loaded)

    def _on_get_setting(self, data: dict) -> None:
        name = data.get("module", "")
        inst = self._loaded.get(name)
        cfg = inst._config if inst else self._config.get_module_config(name)
        if inst or cfg.get("auto_start"):
            data["value"] = cfg.get(data.get("key"), data.get("default"))

    def _on_stop_module(self, data: dict) -> None:
        name   = data.get("module", "")
        reason = data.get("reason", "event")
        if name and name in self._loaded:
            log.warning("Auto-stopping module '%s' (reason: %s)", name, reason)
            try:
                self.stop(name)
            except Exception as exc:
                log.error("Failed to auto-stop '%s': %s", name, exc)

    def _on_module_config_changed(self, data: dict) -> None:
        """Persist a module's in-memory config back to disk when it changes itself."""
        name = data.get("module", "")
        cfg  = data.get("config", {})
        if not name or not cfg:
            return
        try:
            # Sync each top-level key (skip internal / non-serialisable values)
            import yaml as _yaml

            def _clean(v):
                # drop runtime-only keys like usb_dac._resolved_card
                if isinstance(v, dict):
                    return {k: _clean(x) for k, x in v.items() if not str(k).startswith("_")}
                if isinstance(v, list):
                    return [_clean(x) for x in v]
                return v

            for k, v in cfg.items():
                if str(k).startswith("_") or k == "auto_start":     # auto_start belongs to enable()/disable()
                    continue
                v = _clean(v)
                try:
                    _yaml.safe_dump({k: v})   # check serialisable
                    self._config.set("modules", name, k, v)
                except Exception:
                    pass
            self._config.save_user()
            log.debug("Config persisted for module '%s'", name)
        except Exception as exc:
            log.warning("Failed to persist config for '%s': %s", name, exc)

    def _on_get_loaded_modules(self, data: dict) -> None:
        """For the throttle advisor: only running modules use the CPU and can be stopped."""
        self._bus.emit("_core.loaded_modules_response", {
            "modules": [n for n, m in list(self._loaded.items()) if m.status == ModuleStatus.RUNNING]
        })

    # ── discovery ──────────────────────────────────────────────────────────────

    def available_modules(self) -> list[str]:
        """Return names of all discoverable module packages."""
        names = []
        for item in _MODULES_DIR.iterdir():
            if item.is_dir() and (item / "module.py").exists():
                names.append(item.name)
        return sorted(names)

    # ── load / unload ──────────────────────────────────────────────────────────

    def load(self, name: str) -> BaseModule:
        if name in self._loaded:
            return self._loaded[name]

        cls = _discover_module_class(name)
        if cls is None:
            raise ModuleNotFoundError(f"Module '{name}' not found.")

        cfg = self._config.get_module_config(name)
        instance = cls(config=cfg, event_bus=self._bus)

        # check hard deps
        for dep in instance.INFO.requires:
            if dep not in self._loaded:
                log.info("Auto-loading dependency '%s' for '%s'", dep, name)
                self.load(dep)

        instance.load()
        self._loaded[name] = instance
        log.info("Loaded module '%s' v%s", name, instance.INFO.version)
        self._bus.emit("module.loaded", {"module": name})
        return instance

    def unload(self, name: str) -> None:
        inst = self._require(name)
        if inst.status == ModuleStatus.RUNNING:
            inst.stop()
        elif inst.status == ModuleStatus.ERROR:
            self._clean_up(inst)
        inst.unload()
        del self._loaded[name]
        self._bus.emit("module.unloaded", {"module": name})
        log.info("Unloaded module '%s'", name)

    # ── start / stop ───────────────────────────────────────────────────────────

    def start(self, name: str) -> None:
        with self._start_lock:
            inst = self._require(name)
            if inst.status == ModuleStatus.RUNNING:
                log.warning("Module '%s' is already running", name)
                return
            failed = inst.status == ModuleStatus.ERROR
            inst._set_status(ModuleStatus.RUNNING)  # set before start() to block re-entry
        try:
            if failed:
                self._clean_up(inst)
            inst.start()
            log.info("Started module '%s'", name)
        except Exception as exc:
            inst._set_status(ModuleStatus.ERROR)
            log.error("Module '%s' failed to start: %s", name, exc, exc_info=True)
            raise

    def stop(self, name: str) -> None:
        inst = self._require(name)
        if inst.status not in (ModuleStatus.RUNNING, ModuleStatus.ERROR):
            return
        try:
            inst.stop()
            inst._set_status(ModuleStatus.STOPPED)
            log.info("Stopped module '%s'", name)
        except Exception as exc:
            inst._set_status(ModuleStatus.ERROR)
            log.error("Module '%s' failed to stop: %s", name, exc, exc_info=True)
            raise

    @staticmethod
    def _clean_up(inst: BaseModule) -> None:
        """A module that failed half way through start() may still have threads and programs running.
        A failure here must not stand in the way of a new start."""
        try:
            inst.stop()
        except Exception as exc:
            log.warning("Module '%s' in error state could not be stopped: %s", inst.INFO.name, exc)

    def restart(self, name: str) -> None:
        if self._require(name).status == ModuleStatus.RUNNING:
            self.stop(name)
        self.start(name)

    def enable(self, name: str) -> None:
        """Load + start and mark as auto-start in config."""
        self.load(name)
        self.start(name)
        self.set_autostart(name, True)

    def disable(self, name: str) -> None:
        """Stop + unload and remove auto-start."""
        if name in self._loaded:
            if self._loaded[name].status == ModuleStatus.RUNNING:
                self.stop(name)
            self.unload(name)
        self.set_autostart(name, False)

    def set_autostart(self, name: str, on: bool) -> None:
        self._config.set("modules", name, "auto_start", on)
        if name in self._loaded:                    # it has its own copy of the settings
            self._loaded[name]._config["auto_start"] = on
        self._config.save_user()

    # ── config ─────────────────────────────────────────────────────────────────

    def full_config(self, name: str) -> dict:
        """The settings of a module that isn't loaded, with its own defaults."""
        cfg = self._config.get_module_config(name) or {}
        cls = _discover_module_class(name)
        defaults = getattr(sys.modules.get(cls.__module__), "DEFAULTS", {}) if cls else {}
        return deep_merge(defaults, cfg)

    def check_config(self, name: str, changed: dict) -> None:
        """Raise ValueError when the module couldn't work with these settings ({"dotted.key": value})."""
        flat: dict = {}

        def add(prefix: str, values: dict) -> None:
            for k, v in values.items():
                flat[prefix + k] = v
                if isinstance(v, dict):
                    add(f"{prefix}{k}.", v)
        add("", changed)
        inst = self._loaded.get(name)
        cls = type(inst) if inst else _discover_module_class(name)
        if cls is None:
            return
        cls.check_limits(flat)
        if inst is None:
            try:                                        # never started, it only answers the question
                inst = cls(config=self._config.get_module_config(name), event_bus=self._bus)
            except Exception as exc:                    # broken stored settings: let them be repaired
                log.debug("Settings of '%s' can't be checked: %s", name, exc)
                return
        inst.check_config(flat)

    def configure(self, name: str, key: str, value) -> None:
        inst = self._require(name)
        self.check_config(name, {key: value})
        inst.configure({key: value})
        self._config.set("modules", name, key, value)
        self._config.save_user()

    # ── status ─────────────────────────────────────────────────────────────────

    def status(self, name: str | None = None) -> dict:
        if name:
            return self._require(name).get_status_info()
        return {n: m.get_status_info() for n, m in self._loaded.items()}

    def get(self, name: str) -> BaseModule:
        return self._require(name)

    # ── boot autostart ─────────────────────────────────────────────────────────

    def autostart(self, skip: tuple[str, ...] = ()) -> None:
        """Load and start all modules marked auto_start=true."""
        # notify webui and other modules that manager is ready
        self._bus.emit("_core.manager_ready", {"manager": self})
        for mod_name in self.available_modules():
            cfg = self._config.get_module_config(mod_name)
            if cfg.get("auto_start", False) and mod_name not in skip:
                try:
                    self.load(mod_name)
                    self.start(mod_name)
                except Exception as exc:
                    log.error("Autostart failed for '%s': %s", mod_name, exc)

    # ── internal ───────────────────────────────────────────────────────────────

    def _require(self, name: str) -> BaseModule:
        if name not in self._loaded:
            raise KeyError(f"Module '{name}' is not loaded.")
        return self._loaded[name]

    def stop_all(self) -> None:
        for name in list(self._loaded):
            try:
                self.stop(name)
            except Exception:
                pass
