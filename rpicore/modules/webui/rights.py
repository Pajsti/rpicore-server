"""
Who may do what: in the panel, in the app and through the API.

A right is a name, or a name with a module: who has "config" may change the settings of every module, who has
"config:camera" only the camera's. A device has the rights of its role, or a list of its own (see IPACLManager).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from rpicore.core.files import write_atomic

_log = logging.getLogger("rpicore.webui")

PERM_NAMES = {
    # these three also exist for one module only, "read:camera"
    "read":        "Vidět stav a nastavení",
    "config":      "Měnit nastavení",
    "modules":     "Ovládat a spouštět",
    "view_stream": "Stream kamery",             # with the sound
    "talk":        "Interkom",
    "recording":   "Nahrávání",
    "snapshot":    "Snímky",
    "motion":      "Režim kamery Doma / Pryč",
    "files_view":  "Prohlížet záznamy",
    "files":       "Mazat záznamy",
    "feeder":      "Krmítko",
    "cast":        "Google Cast",
    "logs":        "Logy",
    "system":      "Restart a systém",          # RPIcore and the Pi, fan, Tailscale, USB
    "console":     "Terminál a příkazy",        # anything as root
    "admin":       "Správa přístupu",           # and what belongs to it: passwords, the panel's own settings
}
ALL_PERMS = list(PERM_NAMES)
SCOPED = ("read", "config", "modules")

# A right that is a part of others: who has one of them has it as well.
PART_OF = {"read": ("config", "modules"), "files_view": ("files",), "logs": ("console",), "system": ("console",)}

# What the roles may do until an admin changes it. An admin may do everything.
ROLES = {
    "read":   ["read", "view_stream", "files_view"],
    "editor": ["read", "config", "view_stream", "files_view", "logs"],
}


def allows(have, *needs: str) -> bool:
    """Is at least one of *needs* among the rights somebody *has*?"""
    for need in needs:
        right, _, module = need.partition(":")
        for name in (right, *PART_OF.get(right, ())):
            if name in have or module and f"{name}:{module}" in have:
                return True
    return False


def expand(have) -> list[str]:
    """*have* with the rights that are a part of them, so that a client can just look for a name."""
    parts = [part + sep + module for part, wholes in PART_OF.items() for p in have
             for right, sep, module in [p.partition(":")] if right in wholes]
    return list(dict.fromkeys([*have, *parts]))


def clean(perms) -> list[str]:
    """Only rights that exist, each once; one for a single module only when it isn't there for all of them."""
    out: list[str] = []
    for p in perms if isinstance(perms, (list, tuple)) else []:
        right, sep, module = str(p).partition(":")
        if right in ALL_PERMS and (not sep or right in SCOPED and re.fullmatch(r"[a-z0-9_]+", module)):
            out.append(str(p))
    return [p for p in dict.fromkeys(out) if ":" not in p or p.partition(":")[0] not in out]


# ── /api/call ─────────────────────────────────────────────────────────────────
# Modules run as root and many of their methods can start a command, publish a port or create an account, so this
# is an allow-list: whatever is missing here (a new method, the whole dev module) needs "console". One of the
# rights in the key is enough.
_CALLS = {
    module: {method: tuple(needs.split()) for needs, methods in rights.items() for method in methods.split()}
    for module, rights in {
        "camera": {
            "view_stream read:camera": "get_mode get_status_info clip_status audio_status",
            "read:camera":   "camera_controls speakers",
            "config:camera": "apply_controls set_controls",
            "talk modules:camera": "speaker_test",
            "snapshot":      "take_snapshot",
            "recording":     "start_recording stop_recording is_recording save_clip",
            "motion":        "set_mode toggle_mode",
        },
        "fishfeeder": {
            "feeder read:fishfeeder":   "times_for next_feed get_log get_history get_state get_status_info",
            "feeder config:fishfeeder": "set_schedule set_params",
            "feeder":                   "feed_now stop_feeding test_relay cycle_index",
        },
        "googlecast": {
            "cast read:googlecast": "list_devices get_device_info get_status_info",
            "cast": "discover play pause stop_playback set_volume mute quit_app cast_url cast_camera_stream cast_audio "
                    "cast_radio cast_youtube use_as_speaker",
        },
        "media": {
            "read:media":
                "get_volume bt_get_volume current_song playback_status current_sink browse queue_list list_playlists "
                "get_autoplay list_radio list_audio_cards bt_status bt_receiver_status bt_receiver_now_playing "
                "cast_receiver_status spotify_engines spotify_state spotify_queue get_status_info",
            "modules:media config:media": "set_autoplay set_cover remove_cover add_radio remove_radio bt_receiver_set "
                                          "set_spotify_engine",
            "modules:media":
                "play pause stop_playback next_track prev_track seek set_repeat set_random set_volume bt_set_volume "
                "play_file play_track play_list queue_add queue_play queue_remove queue_clear load_playlist "
                "update_library play_radio bt_scan bt_pair bt_connect bt_disconnect bt_receiver_pair "
                "bt_receiver_stop_pairing bt_receiver_forget bt_receiver_disconnect cast_receiver_start "
                "cast_receiver_stop spotify_control",
            "config:media": "set_soloist_key",
        },
        "utility": {
            "read:utility": "get_climate get_climate_history climate_range get_stats get_history avg_stats "
                                            "get_throttle_advice list_jobs get_status_info",
            "modules:utility config:utility": "climate_apply",
        },
        "automation": {
            "read:automation": "list_rules rule_commands list_switches get_status_info",
            "modules:automation": "gpio_read gpio_write",
            "config:automation":  "add_rule update_rule toggle_rule remove_rule",      # see rule_needs()
        },
        "smarthome": {
            "read:smarthome": "ha_get_state ha_get_all_states list_rules get_overview get_latest "
                                                "get_history get_status_info",
            "modules:smarthome": "ha_set_state ha_call_service ha_toggle ha_turn_on ha_turn_off mqtt_publish",
            "config:smarthome":  "add_rule remove_rule",
        },
        "storage": {
            "read:storage": "list_mounts scan_usb_drives list_block_devices disk_usage list_shares "
                                            "list_smb_users get_status_info",
        },
        "network": {
            "read:network": "pihole_status pihole_list_blocked get_dns_status list_vpn_peers "
                                            "get_vpn_status get_status_info",
            "modules:network": "pihole_enable pihole_disable pihole_gravity_update",
            "config:network":  "pihole_set_upstream pihole_whitelist pihole_blacklist",
        },
        "tailscale": {"read:tailscale": "get_ip get_hostname is_connected get_status_info"},
        "tunnel":    {"read:tunnel": "list_routes get_status_info"},
    }.items()
}
_RULE_CALLS = ("add_rule", "update_rule", "toggle_rule")


def call_needs(module: str, method: str, has_args: bool = False) -> tuple[str, ...]:
    """The rights for module.method, one of them is enough."""
    if module == "webui":
        return ("admin",)
    if method == "get_config":
        return (f"read:{module}",)
    if has_args and module == "camera" and method in ("take_snapshot", "start_recording"):
        return ("console",)          # the argument is a path that gets overwritten, as root
    return _CALLS.get(module, {}).get(method, ("console",))


def action_needs(action: str) -> tuple[str, ...]:
    """The rights for an action of a rule, the same ones as for doing it by hand."""
    kind, _, rest = str(action).strip().partition(":")
    if kind == "camera":
        return ("recording",) if rest.split(":")[0] == "clip" else ("motion",)
    if kind == "module":
        module, _, call = rest.partition(":")
        method, _, value = call.partition(":")
        if method in ("start", "stop", "restart"):
            return (f"modules:{module}",)
        return ("console",) if method in _RULE_CALLS else call_needs(module, method, bool(value))
    return {"gpio": ("modules:automation",), "event": ("modules:automation",), "ha": ("modules:smarthome",)}.get(
        kind, ("console",))


def rule_needs(mod, method: str, args, kwargs) -> list[tuple[str, ...]]:
    """A rule may do only what the one who saves it (or switches it on) may do themselves."""
    import inspect
    if method not in _RULE_CALLS:
        return []
    try:
        said = inspect.signature(getattr(mod, method)).bind(*args, **kwargs).arguments
    except TypeError:
        return []                    # the call will fail anyway and say why
    actions = said.get("action")
    if "action" not in said:         # toggle_rule
        rule = next((r for r in mod.list_rules() if r.get("id") == said.get("rule_id")), {})
        actions = (rule.get("actions") or [rule.get("action", "")]) if said.get("enabled") else []
    return [action_needs(a) for a in ([actions] if isinstance(actions, str) else actions or [])]


# ── settings ──────────────────────────────────────────────────────────────────
# What "config" may change. The other settings decide what the Pi does as root (paths, programs, commands, pins,
# what is open to the network), so they need "console", like every new one that isn't listed here.
_KEYS = {module: keys.split() for module, keys in {
    "camera": "device resolution fps preview_fps preview_transcode preview_scale prefer_mjpeg stream_port stream_enabled "
              "stall_timeout record segment_minutes retention_days motion.* clips.* controls.* audio.enabled audio.gain "
              "audio.rate audio.bitrate intercom.device",
    "fishfeeder": "feed_times schedule_enabled schedule_mode cycle_days cycle_start cycles pulse_on_ms gap_ms pause_ms",
    "googlecast": "auto_discover discovery_timeout devices",
    "media": "volume radio_stations autoplay_library mpd.enabled spotify.enabled spotify.name spotify.bitrate "
             "usb_dac.enabled usb_dac.card bluetooth.enabled bluetooth.mac bluetooth.auto_connect cast_receiver.enabled "
             "cast_receiver.name",
    "utility": "monitor_interval history_samples alert_cpu alert_ram alert_temp throttle.* climate.*",
    "automation": "poll_interval",
    "smarthome": "history_size ha.enabled ha.url ha.token ha.poll_interval ha.entities mqtt.* sensors.enabled "
                 "sensors.poll_interval sensors.dht22.enabled sensors.bmp280.*",
    "network": "pihole.enabled pihole.web_password pihole.upstream_dns",
}.items()}
_ADMIN_KEYS = {"camera": ("timestamp", "timestamp_live")}
# A password is never shown, so it can't be sent to another address without typing it again either.
_SENT_TO = {"smarthome": {"ha.url": "ha.token", "mqtt.host": "mqtt.password"}}


def config_needs(module: str, key: str) -> tuple[str, ...]:
    """The rights for changing one setting ("motion.enabled"), "" = for saving without a change."""
    if module == "webui" or key in _ADMIN_KEYS.get(module, ()):
        return ("admin",)
    if key == "auto_start":
        return (f"modules:{module}",)
    keys = _KEYS.get(module, ())
    if keys and not key or any(key == k or k.endswith(".*") and key.startswith(k[:-1]) for k in keys):
        return (f"config:{module}", "feeder") if module == "fishfeeder" else (f"config:{module}",)
    return ("console",)


def secret_for(module: str, key: str) -> str:
    """The setting with a secret that is sent to the address in *key*, "" = none."""
    return _SENT_TO.get(module, {}).get(key, "")


def scopes(module: str) -> list[str]:
    """Which rights make sense for this module alone."""
    return [r for r in SCOPED if r != "config" or _KEYS.get(module)]


# ── events ────────────────────────────────────────────────────────────────────
_EVENTS = {"camera": ("view_stream", "read:camera"), "fishfeeder": ("feeder", "read:fishfeeder"),
           "cast": ("cast", "read:googlecast"), "dev": ("console",),
           "system": ("read:utility",)}


def event_needs(event: str) -> tuple[str, ...]:
    """The rights for hearing about an event."""
    source = event.partition(".")[0]
    return _EVENTS.get(source) or (f"read:{source}",)


# ── devices and their roles ───────────────────────────────────────────────────

class IPACLManager:
    """
    Tracks IPs that connect to the webui and controls their permissions.

    Roles:
      admin   — everything, login not required
      editor  — may change settings, but not control the Pi       } an admin can change
      read    — may only look                                      } what these may do
      default — a device nobody has given a role (_meta.default_perms, by default nothing beyond dashboard stats)
      custom  — an explicit list of rights for this device

    Modes (_meta.mode):
      acl        — IP roles apply, admins on the LAN / Tailscale skip login
      login_only — login required, everyone gets all perms
      open       — no auth at all on the LAN / Tailscale
    Requests from the internet (Funnel, tunnels, port forwarding) always need the password.

    Storage: ~/.config/rpicore/ip_acl.json
    """

    ROLE_NAMES = ("admin", "editor", "read", "default", "custom")
    SAVE_INTERVAL = 600  # seconds — hit counters (last_seen/count) are flushed lazily to spare the SD card

    def __init__(self):
        self._path = Path.home() / ".config/rpicore/ip_acl.json"
        self._good = self._path.with_name("ip_acl.json.good")      # copy from the last change of the rules
        self._lock = threading.Lock()
        self._data: dict = {}
        self._dirty = False
        self._last_save = 0.0
        self._load()

    @staticmethod
    def _read(path: Path) -> dict:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
            raise ValueError("unexpected content")
        return data

    def _load(self):
        self._data = {}
        if self._path.exists():             # no file = a new installation, even if there is a copy
            try:
                self._data = self._read(self._path)
                if not self._good.exists():
                    write_atomic(self._good, json.dumps(self._data, indent=2), mode=0o600)
            except OSError as exc:
                _log.warning("Could not copy ip_acl.json: %s", exc)
            except Exception as exc:
                # A damaged list must not look like a new installation: there everyone who logs in may
                # do everything until the first admin is chosen.
                try:
                    self._data = self._read(self._good)
                    _log.error("ip_acl.json is damaged (%s), using the copy from the last change of the rules", exc)
                except Exception:
                    self._data = {"_meta": {"mode": "acl", "default_role": "default", "default_perms": [],
                                            "locked": True}}
                    _log.error("ip_acl.json is damaged (%s) and has no copy, so nobody gets any rights. To set "
                               "them again, delete %s and restart RPIcore.", exc, self._path)
        if "_meta" not in self._data:
            self._data["_meta"] = {
                "mode":          "acl",
                "enabled":       True,
                "default_role":  "default",
                "default_perms": [],
            }
        m = self._data["_meta"]
        if "mode" not in m:
            m["mode"] = "acl" if m.get("enabled", True) else "open"

    def _save(self, force: bool = True):
        """Persist. Caller holds the lock. force=False only flushes every SAVE_INTERVAL."""
        self._dirty = True
        if not force and time.time() - self._last_save < self.SAVE_INTERVAL:
            return
        try:
            text = json.dumps(self._data, indent=2)
            write_atomic(self._path, text, sync=force)
            if force:
                write_atomic(self._good, text, mode=0o600, sync=False)
            self._dirty = False
            self._last_save = time.time()
        except Exception as exc:
            _log.warning("Could not save ip_acl.json: %s", exc)

    def flush(self):
        with self._lock:
            if self._dirty:
                self._save()

    def touch(self, ip: str):
        """Log an IP hit. Creates entry with meta default role if unknown."""
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            if ip == "_meta":
                return
            if ip not in self._data:
                meta = self._data.get("_meta", {})
                self._data[ip] = {
                    "role":       meta.get("default_role", "default"),
                    "label":      "",
                    "first_seen": now,
                    "last_seen":  now,
                    "count":      1,
                    "perms":      list(meta.get("default_perms", [])),
                }
                self._save()           # new IP → write immediately
            else:
                self._data[ip]["last_seen"] = now
                self._data[ip]["count"] = self._data[ip].get("count", 0) + 1
                self._save(force=False)

    def _mode(self) -> str:
        return self._data.get("_meta", {}).get("mode", "acl")

    def is_admin(self, ip: str) -> bool:
        with self._lock:
            mode = self._mode()
            if mode == "open":
                return True
            if mode == "login_only":
                return False
            return self._data.get(ip, {}).get("role") == "admin"

    def has_admin(self) -> bool:
        return any(v.get("role") == "admin" for k, v in self._data.items() if k != "_meta")

    def get_perms(self, ip: str) -> list[str]:
        with self._lock:
            mode = self._mode()
            if mode in ("open", "login_only"):
                return ALL_PERMS[:]
            if not self.has_admin() and not self._data.get("_meta", {}).get("locked"):
                # Bootstrap: on a fresh install nobody is admin yet, and without
                # this a logged-in owner couldn't even open the ACL page to fix it.
                return ALL_PERMS[:]
            entry = self._data.get(ip, {})
            role  = entry.get("role", "default")
            return list(entry.get("perms", [])) if role == "custom" else self._role_perms(role)

    def has_perm(self, ip: str, *perms: str) -> bool:
        """At least one of *perms*."""
        return allows(self.get_perms(ip), *perms)

    def role_of(self, ip: str) -> str:
        with self._lock:
            return self._data.get(ip, {}).get("role", "default")

    def _role_perms(self, role: str) -> list[str]:
        meta = self._data.get("_meta", {})
        own = (meta.get("roles") or {}).get(role)
        if role == "admin":          # whatever is taken away, it stays possible to give it back
            return ALL_PERMS[:] if own is None else list(dict.fromkeys([*own, "admin"]))
        if role in ROLES:
            return list(ROLES[role] if own is None else own)
        return list(meta.get("default_perms", []))

    def roles(self) -> dict:
        """{role: {"perms": […], "changed": differs from the original ones}}"""
        with self._lock:
            own = self._data.get("_meta", {}).get("roles") or {}
            return {r: {"perms": self._role_perms(r), "changed": r in own} for r in ("admin", *ROLES, "default")}

    def set_role_perms(self, role: str, perms: list | None) -> dict:
        """What everybody with this role may do; None = the original rights."""
        if role not in ("admin", *ROLES, "default"):
            return {"ok": False, "error": "Invalid role"}
        with self._lock:
            meta = self._data.setdefault("_meta", {})
            if role == "default":
                meta["default_perms"] = clean(perms)
            elif perms is None:
                (meta.get("roles") or {}).pop(role, None)
            else:
                meta.setdefault("roles", {})[role] = clean([*perms, "admin"] if role == "admin" else perms)
            self._save()
        return {"ok": True}

    def _last_admin(self, ip: str) -> bool:
        """Without an admin every signed-in device may do everything."""
        return (self._mode() == "acl" and self._data[ip].get("role") == "admin"
                and not any(v.get("role") == "admin" for k, v in self._data.items() if k not in ("_meta", ip)))

    _LAST_ADMIN = {"ok": False, "error": "Je to poslední Admin. Nejdřív dej tuhle roli jinému zařízení, "
                                         "jinak by měl plný přístup každý přihlášený."}

    def set_role(self, ip: str, role: str, perms: list | None = None) -> dict:
        if role not in self.ROLE_NAMES:
            return {"ok": False, "error": "Invalid role"}
        with self._lock:
            if ip not in self._data or ip == "_meta":
                return {"ok": False, "error": "IP not found"}
            if role != "admin" and self._last_admin(ip):
                return dict(self._LAST_ADMIN)
            self._data[ip]["role"] = role
            if role == "admin":
                self._data.get("_meta", {}).pop("locked", None)
            if role == "custom" and perms is not None:
                self._data[ip]["perms"] = clean(perms)
            self._save()
        return {"ok": True}

    def set_label(self, ip: str, label: str) -> dict:
        with self._lock:
            if ip not in self._data or ip == "_meta":
                return {"ok": False, "error": "IP not found"}
            self._data[ip]["label"] = str(label)[:64]
            self._save()
        return {"ok": True}

    def delete(self, ip: str) -> dict:
        with self._lock:
            if ip not in self._data or ip == "_meta":
                return {"ok": False, "error": "IP not found"}
            if self._last_admin(ip):
                return dict(self._LAST_ADMIN)
            del self._data[ip]
            self._save()
        return {"ok": True}

    def get_meta(self) -> dict:
        with self._lock:
            return dict(self._data.get("_meta", {}))

    def set_meta(self, enabled: bool | None = None,
                 mode: str | None = None,
                 default_role: str | None = None,
                 default_perms: list | None = None) -> dict:
        with self._lock:
            m = self._data.setdefault("_meta", {})
            if mode is not None:
                if mode not in ("acl", "login_only", "open"):
                    return {"ok": False, "error": "Invalid mode"}
                m["mode"] = mode
                m["enabled"] = (mode == "acl")
            elif enabled is not None:
                m["enabled"] = bool(enabled)
                m["mode"] = "acl" if bool(enabled) else "open"
            if default_role is not None:
                if default_role not in self.ROLE_NAMES:
                    return {"ok": False, "error": "Invalid role"}
                m["default_role"] = default_role
            if default_perms is not None:
                m["default_perms"] = clean(default_perms)
            self._save()
        return {"ok": True}

    def list_all(self) -> list[dict]:
        with self._lock:
            return [{"ip": ip, **v} for ip, v in sorted(
                self._data.items(), key=lambda x: x[1].get("last_seen", ""), reverse=True
            ) if ip != "_meta"]
