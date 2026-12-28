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
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from rpicore.core.files import write_atomic

log = logging.getLogger("rpicore.config")

# Root of the rpicore installation
_BASE = Path(__file__).resolve().parents[2]
_DEFAULT_CFG = _BASE / "config" / "default.yaml"
_MODULES_DIR  = _BASE / "config" / "modules"
_PROFILES_DIR = _BASE / "config" / "profiles"
_CODE_DIR     = _BASE / "rpicore" / "modules"
PROFILES      = ("lite", "smooth")
DEFAULT_PROFILE = "lite"
_USER_CFG     = Path.home() / ".config" / "rpicore" / "config.yaml"
_GOOD_CFG     = _USER_CFG.with_name("config.yaml.good")     # last version that could be read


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


def _parse_user(text: str) -> dict:
    """Settings of the user; raises when the text can't be what RPIcore or the user meant to save."""
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("it isn't a list of settings")
    return data


def _check_sections(user: dict, good: dict) -> None:
    """A wrong indent is still valid YAML, but it leaves a section with nothing under it: the module would
    get its defaults, webui even the default password."""
    if good and not user:
        raise ValueError("it is empty")
    had, have = good.get("modules") or {}, user.get("modules")
    if had and not (have and isinstance(have, dict)):
        raise ValueError("there is nothing under modules:")
    for name, cfg in had.items():
        if cfg and name in have and not isinstance(have[name], dict):
            raise ValueError(f"there is nothing under {name}:")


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


def _env_values(cfg: dict, prefix: str = "RPICORE") -> list[tuple[list[str], Any]]:
    """
    Env vars like RPICORE_NETWORK_PORT=5353 as [(["modules", "network", "port"], 5353)].
    Others (RPICORE_USER, RPICORE_PROFILE…) aren't settings of a module and mean something else.
    """
    names = set(cfg.get("modules") or {}) | {p.parent.name for p in _CODE_DIR.glob("*/module.py")}
    out: list[tuple[list[str], Any]] = []
    for key, val in os.environ.items():
        if not key.startswith(prefix + "_"):
            continue
        name, _, rest = key[len(prefix) + 1:].lower().partition("_")
        if name not in names or not rest:
            continue
        path, node = ["modules", name], (cfg.get("modules") or {}).get(name)
        # names of settings contain underscores too, so only an existing section is taken as one
        while isinstance(node, dict):
            inner = [k for k, v in node.items() if isinstance(v, dict) and rest.startswith(f"{k}_")]
            if not inner:
                break
            section = max(inner, key=len)
            path, node, rest = [*path, section], node[section], rest[len(section) + 1:]
        try:
            value = yaml.safe_load(val)
        except Exception:
            value = val
        out.append(([*path, rest], value))
    return out


def _put(cfg: dict, values: list[tuple[list[str], Any]]) -> dict:
    for path, value in values:
        node = cfg
        for part in path[:-1]:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[path[-1]] = copy.deepcopy(value)
    return cfg


class ConfigLoader:
    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}
        self._save_lock = threading.Lock()
        self.broken = ""        # name of the copy of a config.yaml that couldn't be read
        self._own_profile = ""  # core.profile written in config.yaml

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
        user = self._load_user()
        core = user.get("core")
        self._own_profile = str((core.get("profile") if isinstance(core, dict) else "") or "")
        prof = (os.environ.get("RPICORE_PROFILE") or self._own_profile or DEFAULT_PROFILE).strip().lower()
        if prof not in PROFILES:
            log.warning("Unknown profile %r — using %s", prof, DEFAULT_PROFILE)
            prof = DEFAULT_PROFILE
        cfg = _deep_merge(cfg, _load_yaml(_PROFILES_DIR / f"{prof}.yaml"))
        # what save_user() compares against: everything below the user layer (+ env and the
        # chosen profile), so the user file keeps only real user choices and a later profile
        # switch still takes effect
        merged = _deep_merge(cfg, user)
        env = _env_values(merged)
        self._base = _put(_deep_merge(cfg, {"core": {"profile": prof}}), env)

        # user overrides, then env overrides
        cfg = _put(merged, [*env, (["core", "profile"], prof)])

        self._cache = cfg
        return cfg

    def _load_user(self) -> dict:
        """The user's settings, or the last good ones when the file is damaged (a typo, a power cut).

        The damaged file is kept under another name. Going on with empty settings would lose everything:
        the next save writes config.yaml again from what RPIcore has in memory.
        """
        self.broken = ""
        if not _USER_CFG.exists():
            return {}                               # deleted on purpose = back to the defaults
        try:
            good_text = _GOOD_CFG.read_text(encoding="utf-8")
            good = _parse_user(good_text)
        except Exception:
            good_text, good = "", {}
        try:
            text = _USER_CFG.read_text(encoding="utf-8")
            user = _parse_user(text)
            _check_sections(user, good)
        except Exception as exc:
            log.error("config.yaml can't be read, RPIcore continues with %s: %s",
                      "the last good settings" if good else "the default settings", exc)
            aside = _USER_CFG.with_name(time.strftime("config.yaml.broken-%Y%m%d-%H%M%S"))
            try:
                shutil.copy2(_USER_CFG, aside)
                self.broken = aside.name
                log.error("Your version is saved as %s: fix it, copy it to config.yaml and restart RPIcore", aside)
                if good:
                    write_atomic(_USER_CFG, good_text)
            except OSError as err:                  # a full card must not stop RPIcore from starting
                log.error("The damaged config.yaml couldn't be put aside: %s", err)
            return good
        if text != good_text:
            try:
                write_atomic(_GOOD_CFG, text, mode=0o600)
            except OSError as err:
                log.warning("Could not save %s: %s", _GOOD_CFG, err)
        return user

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
        with self._save_lock:
            data = _diff(self._cache, getattr(self, "_base", {}) or {})
            if self._own_profile:
                data["core"] = {**(data.get("core") or {}), "profile": self._own_profile}
            text = yaml.safe_dump(data, default_flow_style=False, allow_unicode=True)
            write_atomic(_USER_CFG, text)
            write_atomic(_GOOD_CFG, text, mode=0o600, sync=False)
        log.info("Config saved to %s", _USER_CFG)

    def get_module_config(self, name: str) -> dict[str, Any]:
        return self.get("modules", name) or {}
