"""
Config loader — merges layered YAML configs with env-var overrides.

Priority (highest wins):
  1. ENV vars  (RPICORE_NETWORK_PORT=5353)
  2. user config  ~/.config/rpicore/config.yaml
  3. profile  config/profiles/<lite|smooth>.yaml  (RPICORE_PROFILE or core.profile, default lite)
  4. module config  config/modules/<name>.yaml
  5. defaults  config/default.yaml
"""

from __future__ import annotations

import copy
import logging
import os
import threading
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("rpicore.config")

# Root of the rpicore installation
_BASE = Path(__file__).resolve().parents[2]
_DEFAULT_CFG = _BASE / "config" / "default.yaml"
_MODULES_DIR  = _BASE / "config" / "modules"
_PROFILES_DIR = _BASE / "config" / "profiles"
PROFILES      = ("lite", "smooth")
DEFAULT_PROFILE = "lite"
_USER_CFG     = Path.home() / ".config" / "rpicore" / "config.yaml"


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* into *base* (returns new dict)."""
    result = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception as exc:
        log.warning("Could not load %s: %s", path, exc)
        return {}


def _diff(cur: dict, base: dict) -> dict:
    """Keys of *cur* that differ from *base* (recursively; lists are compared whole)."""
    out: dict = {}
    for k, v in cur.items():
        b = base.get(k, _MISSING) if isinstance(base, dict) else _MISSING
        if isinstance(v, dict) and isinstance(b, dict):
            d = _diff(v, b)
            if d:
                out[k] = d
        elif b is _MISSING or v != b:
            out[k] = copy.deepcopy(v)
    return out


_MISSING = object()


def _apply_env(cfg: dict, prefix: str = "RPICORE") -> dict:
    """
    Map env vars like RPICORE_NETWORK_PORT=5353
    to cfg["network"]["port"] = 5353.
    """
    for key, val in os.environ.items():
        if not key.startswith(prefix + "_"):
            continue
        parts = key[len(prefix) + 1:].lower().split("_")
        node = cfg
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        # attempt type coercion
        try:
            node[parts[-1]] = yaml.safe_load(val)
        except Exception:
            node[parts[-1]] = val
    return cfg


class ConfigLoader:
    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}
        self._save_lock = threading.Lock()

    def load_all(self) -> dict[str, Any]:
        """Build the merged global config."""
        cfg: dict = {}
        cfg = _deep_merge(cfg, _load_yaml(_DEFAULT_CFG))
        self._base: dict = {}

        # per-module yamls
        if _MODULES_DIR.exists():
            for f in sorted(_MODULES_DIR.glob("*.yaml")):
                module_name = f.stem
                module_cfg = _load_yaml(f)
                cfg.setdefault("modules", {})[module_name] = module_cfg

        # hardware profile (lite = Pi Zero 2 W class, smooth = Pi 4/5): sits under the user
        # config, so anything the user set explicitly still wins
        user = _load_yaml(_USER_CFG)
        prof = (os.environ.get("RPICORE_PROFILE") or (user.get("core") or {}).get("profile")
                or DEFAULT_PROFILE).strip().lower()
        if prof not in PROFILES:
            log.warning("Unknown profile %r — using %s", prof, DEFAULT_PROFILE)
            prof = DEFAULT_PROFILE
        cfg = _deep_merge(cfg, _load_yaml(_PROFILES_DIR / f"{prof}.yaml"))
        # what save_user() compares against: everything below the user layer (+ env and the
        # chosen profile), so the user file keeps only real user choices and a later profile
        # switch still takes effect
        self._base = _apply_env(_deep_merge(cfg, {"core": {"profile": prof}}))

        # user overrides
        cfg = _deep_merge(cfg, user)
        cfg.setdefault("core", {})["profile"] = prof

        # env overrides
        cfg = _apply_env(cfg)

        self._cache = cfg
        return cfg

    def get(self, *keys: str, default: Any = None) -> Any:
        """Dot-path accessor:  get("modules", "network", "port")"""
        node = self._cache
        for k in keys:
            if not isinstance(node, dict):
                return default
            node = node.get(k, default)
        return node

    def set(self, *keys_and_value) -> None:
        """In-memory set — does NOT persist to disk (use save() for that)."""
        *keys, value = keys_and_value
        node = self._cache
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = value

    def save_user(self) -> None:
        """Persist current in-memory config to the user config file."""
        _USER_CFG.parent.mkdir(parents=True, exist_ok=True)
        with self._save_lock:
            # write to a temp file first so a crash never leaves a half-written config
            tmp = _USER_CFG.with_suffix(".yaml.tmp")
            data = _diff(self._cache, getattr(self, "_base", {}) or {})
            with open(tmp, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, default_flow_style=False, allow_unicode=True)
            os.replace(tmp, _USER_CFG)
        log.info("Config saved to %s", _USER_CFG)

    def get_module_config(self, name: str) -> dict[str, Any]:
        return self.get("modules", name) or {}
