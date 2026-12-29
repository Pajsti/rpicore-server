"""
WebUI Module v3.0
=================
- Session-based auth (salted PBKDF2 password hash, legacy sha256 still accepted)
- Remember-me cookie (30 days vs session), login rate limiting
- URL routing: /rpicore/<page> → SPA page (responsive, mobile-first dashboard)
- Portal page written to Pi-hole's web root (links to rpicore + pihole)
- Camera stream/snapshot proxied via /rpicore/videostream and /rpicore/snapshot
- All API/page routes protected by auth middleware + per-IP permissions
"""
from __future__ import annotations
import hashlib, hmac, html as _html, ipaddress, json, logging, os, re, queue, secrets, signal, socket, stat, threading, time, subprocess, mimetypes
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, parse_qs, quote
from rpicore.core.files import write_atomic
from rpicore.core.http_server import LOOPBACK as _LOOPBACK, BoundedServer as _Server
from rpicore.modules.base import BaseModule, ModuleInfo, num, why

try:
    from rpicore.core.logger import LOG_FILE
except Exception:
    LOG_FILE = Path.home() / ".local/share/rpicore/logs/rpicore.log"

_log = logging.getLogger("rpicore.webui")

DEFAULTS: dict[str, Any] = {
    "host":          "0.0.0.0",
    "port":          8888,
    "title":         "RPIcore",
    "wled_url":      "",                       # odkaz na portálu (port 80), např. http://192.168.1.50; prázdné = bez dlaždice WLED
    "password_hash": "",          # pbkdf2$salt$hash (or legacy sha256 hex); empty = use `password`
    "password":      "rpicore",   # plain, only used while no password_hash is set
    "gateway_password_hash": "",  # own password of the gateway (gateway.py); empty = the same as RPIcore
    # Own local domains (e.g. ["home.example"]) under which admin devices skip the login too.
    # Under an unknown domain the password is asked for (protection against DNS rebinding).
    "trusted_domains": [],
    # Start page, Pi-hole and WLED for the internet behind one login (gateway.py). `mytail funnel on` then
    # publishes them on 443 and 10000. It listens on loopback only, on this port and the next one.
    "gateway":       False,
    "gateway_port":  8890,
}

# Lokální CLI (`rpicore …` na Pi) se ověřuje tajným tokenem, který služba při startu zapíše sem.
# Číst ho smí root a skupina uživatele RPICORE_USER – CLI tak funguje i bez sudo.
CLI_TOKEN_FILE = Path("/run/rpicore/cli.json")
CLI_HEADER     = "X-RPIcore-CLI"

SESSION_MAX   = 200
SESSION_LONG  = 30 * 86400    # 30 days (remember me)
SESSION_SHORT = 8  * 3600     # 8 hours (session)
COOKIE_NAME   = "rpicore_sess"
PBKDF2_ROUNDS = 100_000       # ~0.3 s on a Pi Zero 2 W

LOGIN_MAX_FAILS = 5           # failed logins per IP …
LOGIN_WINDOW    = 300         # … within this many seconds → locked
LOGIN_LOCK      = 60          # lock duration (s)
PUBLIC_MAX_FAILS = 30         # failed logins from the whole internet within LOGIN_WINDOW → locked
MIN_PASSWORD    = 10

_LOCAL_SUFFIXES = (".ts.net", ".local", ".lan", ".home", ".internal", ".home.arpa", ".localhost")
# LAN, link-local and Tailscale (100.64/10, fd7a:…)
_HOME_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
                                                "100.64.0.0/10", "fc00::/7", "fe80::/10")]


def _norm_ip(raw: str) -> str:
    """Canonical address, or "" when it isn't one."""
    try:
        a = ipaddress.ip_address(raw.strip().strip("[]").split("%")[0])
    except ValueError:
        return ""
    return str(getattr(a, "ipv4_mapped", None) or a)


def _is_home_ip(ip: str) -> bool:
    """LAN or Tailscale address. Loopback is not: tunnels and proxies on the Pi connect from it."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a.version == n.version and a in n for n in _HOME_NETS)


def _hostname(netloc: str) -> str:
    return (urlparse("//" + netloc.strip()).hostname or "").rstrip(".").lower()

# config keys never sent to the browser
_SECRET_KEYS = {"password", "password_hash", "gateway_password_hash", "token", "web_password", "secret",
                "authtoken", "cloudflare_token", "private_key", "stream_token", "api_key"}


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def _verify_password(pw: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        try:
            _, salt, dk = stored.split("$", 2)
            calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS)
            return hmac.compare_digest(calc.hex(), dk)
        except ValueError:
            return False
    return hmac.compare_digest(_sha256(pw), stored)   # legacy unsalted sha256


def _redact(cfg: Any) -> Any:
    if isinstance(cfg, dict):
        return {k: ("•••" if k in _SECRET_KEYS and v else _redact(v))
                for k, v in cfg.items() if not str(k).startswith("_")}
    if isinstance(cfg, list):
        return [_redact(x) for x in cfg]
    return cfg


_ANSI = re.compile(r"\x1b\[[0-9;]*m")       # colours in a log written by older versions


def _follow_log(path: Path, go_on, poll: float = 0.3):
    """New lines of the log, also after it was rotated (renamed and started anew). None = nothing new now."""
    def text(raw: bytes) -> str:
        return _ANSI.sub("", raw.decode(errors="replace")).rstrip()

    f = open(path, "rb")
    try:
        f.seek(0, 2)
        while go_on():
            if line := f.readline():
                yield text(line)
                continue
            try:
                now, mine = os.stat(path), os.fstat(f.fileno())
                if (now.st_dev, now.st_ino) != (mine.st_dev, mine.st_ino) or now.st_size < f.tell():
                    fresh = open(path, "rb")
                    for line in f.readlines():               # written just before the change
                        yield text(line)
                    f.close(); f = fresh
                    continue
            except FileNotFoundError:                        # in the middle of the change
                pass
            yield None
            time.sleep(poll)
    finally:
        f.close()


class _SessionStore:
    """Signed-in browsers. Those with "Zapamatovat zařízení" are also in a file and stay signed in after a restart.
    The file has only hashes of the tokens, so nobody can sign in with it, and belongs to one password:
    when that changes in any way (even in config.yaml), the file counts for nothing."""
    def __init__(self):
        self._sessions: dict[str, float] = {}  # hash of the token → expires_ts
        self._kept: set[str] = set()           # the remembered ones
        self._file: Path | None = None
        self._password = lambda: ""
        self._lock = threading.Lock()

    def open(self, file: Path, password) -> None:
        """Keep the remembered ones in *file*. *password()* is the stored password they belong to."""
        with self._lock:
            self._file, self._password = file, password
            try:
                saved = json.loads(file.read_text())
                if saved["for"] == _sha256(password()):
                    kept = {str(k): float(v) for k, v in saved["sessions"].items() if time.time() < float(v)}
                    self._sessions.update(kept); self._kept |= set(kept)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                _log.warning("Remembered sign-ins can't be read, everybody signs in again: %s", e)

    def _save(self) -> None:
        self._kept &= set(self._sessions)
        if self._file:
            try:
                write_atomic(self._file, json.dumps({"for": _sha256(self._password()),
                                                     "sessions": {k: self._sessions[k] for k in sorted(self._kept)}}), mode=0o600)
            except OSError as e:
                _log.warning("Remembered sign-ins can't be saved: %s", e)

    def create(self, remember: bool) -> str:
        token   = secrets.token_hex(32)
        expires = time.time() + (SESSION_LONG if remember else SESSION_SHORT)
        with self._lock:
            self._sessions[_sha256(token)] = expires
            if len(self._sessions) > SESSION_MAX:
                oldest = min(self._sessions, key=self._sessions.get)
                del self._sessions[oldest]
            if remember:
                self._kept.add(_sha256(token))
                self._save()
        return token

    def valid(self, token: str) -> bool:
        if not token:
            return False
        with self._lock:
            token = _sha256(token)
            exp = self._sessions.get(token, 0)
            if time.time() < exp:
                return True
            self._sessions.pop(token, None)
            return False

    def revoke(self, token: str):
        with self._lock:
            token = _sha256(token)
            self._sessions.pop(token, None)
            if token in self._kept:
                self._save()

    def revoke_all(self, keep: str = ""):
        with self._lock:
            keep = _sha256(keep) if keep else ""
            self._sessions = {t: e for t, e in self._sessions.items() if t == keep}
            if self._kept:
                self._save()               # also the one that stays: it belongs to the new password now


_store = _SessionStore()
_gate_store = _SessionStore()     # gateway.py: opens the start page, Pi-hole and WLED, not RPIcore


class _LoginLimiter:
    def __init__(self):
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self.busy  = threading.Lock()     # one password check at a time (parallel guesses, CPU)

    @staticmethod
    def _key(ip: str) -> str:
        # one IPv6 customer has a whole /64, so count per network
        return str(ipaddress.ip_network(ip + "/64", strict=False)) if ":" in ip else ip

    def locked(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            for k in list(self._fails):
                self._fails[k] = [t for t in self._fails[k] if now - t < LOGIN_WINDOW]
                if not self._fails[k]:
                    del self._fails[k]
            # many addresses guessing together; home devices are not affected
            if not _is_home_ip(ip) and len(self._fails.get("public", [])) >= PUBLIC_MAX_FAILS:
                return True
            fails = self._fails.get(self._key(ip), [])
            return len(fails) >= LOGIN_MAX_FAILS and now - fails[-1] < LOGIN_LOCK

    def fail(self, ip: str):
        with self._lock:
            for k in [self._key(ip)] + ([] if _is_home_ip(ip) else ["public"]):
                self._fails.setdefault(k, []).append(time.time())

    def reset(self, ip: str):
        with self._lock:
            self._fails.pop(self._key(ip), None)


_limiter = _LoginLimiter()
# For a gateway with its own password. Signing in resets the counter, so with a common one somebody who
# knows only the gateway's password could go on guessing RPIcore's.
_gate_limiter = _LoginLimiter()


ALL_PERMS = [
    "view_stream",    # camera live stream
    "talk",           # talk through the camera's speaker (intercom)
    "console",        # shell / logs access
    "modules",        # start/stop modules + module actions
    "config",         # change configuration
    "files",          # file browser + download
    "recording",      # manual recording start/stop
    "snapshot",       # take snapshots
    "motion",         # motion detection / camera mode
    "cast",           # google cast control
    "feeder",         # fish feeder (feed now, schedule)
]

_PERM_NAMES = {"view_stream": "Stream kamery", "talk": "Interkom", "console": "Konzole / logy", "modules": "Správa modulů", "config": "Konfigurace",
               "files": "Soubory", "recording": "Nahrávání", "snapshot": "Snímky", "motion": "Režim kamery / pohyb",
               "cast": "Google Cast", "feeder": "Krmítko"}

# /api/call → the right each module method needs. Modules run as root and many of their methods
# can start a command, publish a port or create an account, so this is an allow-list: whatever
# is missing here (a new method, the whole dev module) needs "console".
_CALL_PERMS = {
    module: {method: perm for perm, methods in rights.items() for method in methods.split()}
    for module, rights in {
        "camera": {
            "view_stream": "get_mode get_status_info clip_status audio_status",
            "snapshot":    "take_snapshot",
            "recording":   "start_recording stop_recording is_recording save_clip",
            "motion":      "set_mode toggle_mode",
            "config":      "camera_controls apply_controls set_controls speakers speaker_test",
        },
        "fishfeeder": {
            "feeder": "feed_now stop_feeding test_relay cycle_index times_for next_feed set_schedule "
                      "set_params get_log get_history get_state get_status_info",
        },
        "googlecast": {
            "cast": "list_devices discover play pause stop_playback set_volume mute quit_app cast_url "
                    "cast_camera_stream cast_audio cast_radio cast_youtube use_as_speaker "
                    "get_device_info get_status_info",
        },
        "media": {
            "modules": "play pause stop_playback next_track prev_track seek set_repeat set_random "
                       "set_volume get_volume bt_set_volume bt_get_volume current_song playback_status "
                       "current_sink browse play_file play_track play_list queue_add queue_list queue_play "
                       "queue_remove queue_clear list_playlists load_playlist update_library "
                       "get_autoplay set_autoplay set_cover remove_cover play_radio list_radio add_radio "
                       "remove_radio list_audio_cards bt_scan bt_pair bt_connect bt_disconnect bt_status "
                       "bt_receiver_pair bt_receiver_stop_pairing bt_receiver_set bt_receiver_forget "
                       "bt_receiver_disconnect bt_receiver_status bt_receiver_now_playing "
                       "cast_receiver_status cast_receiver_start cast_receiver_stop spotify_engines "
                       "set_spotify_engine spotify_state spotify_control spotify_queue get_status_info",
            "config":  "soloist_install set_soloist_key",
        },
        "utility": {
            "modules": "climate_apply get_climate get_climate_history get_stats get_history avg_stats "
                       "get_throttle_advice list_jobs get_status_info",
        },
        "automation": {
            "modules": "gpio_read gpio_write list_rules rule_commands list_switches get_status_info",
        },
        "smarthome": {
            "modules": "ha_get_state ha_get_all_states ha_set_state ha_call_service ha_toggle ha_turn_on "
                       "ha_turn_off mqtt_publish list_rules get_overview get_latest get_history get_status_info",
        },
        "storage": {
            "modules": "list_mounts scan_usb_drives list_block_devices disk_usage list_shares "
                       "list_smb_users get_status_info",
        },
        "network": {
            "modules": "pihole_enable pihole_disable pihole_status pihole_gravity_update "
                       "pihole_list_blocked get_dns_status list_vpn_peers get_vpn_status get_status_info",
            "config":  "pihole_set_upstream pihole_whitelist pihole_blacklist generate_vpn_peer remove_vpn_peer",
        },
        "tailscale": {"modules": "get_ip get_hostname is_connected get_status_info"},
        "tunnel":    {"modules": "list_routes get_status_info"},
    }.items()
}


def _call_perm(module: str, method: str, has_args: bool) -> str:
    """The right needed to call module.method through /api/call."""
    if module == "webui" or method == "get_config":
        return "config"
    if has_args and module == "camera" and method in ("take_snapshot", "start_recording"):
        return "console"             # the argument is a path that gets overwritten, as root
    return _CALL_PERMS.get(module, {}).get(method, "console")


class IPACLManager:
    """
    Tracks IPs that connect to the webui and controls their permissions.

    Roles:
      admin   — full access, login not required
      custom  — explicit permission list from ALL_PERMS
      default — meta default_perms (by default nothing beyond dashboard stats)

    Modes (_meta.mode):
      acl        — IP roles apply, admins on the LAN / Tailscale skip login
      login_only — login required, everyone gets all perms
      open       — no auth at all on the LAN / Tailscale
    Requests from the internet (Funnel, tunnels, port forwarding) always need the password.

    Storage: ~/.config/rpicore/ip_acl.json
    """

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
        now = __import__("datetime").datetime.now().isoformat(timespec="seconds")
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
            if role == "admin":
                return ALL_PERMS[:]
            if role == "custom":
                return list(entry.get("perms", []))
            return list(self._data.get("_meta", {}).get("default_perms", []))

    def has_perm(self, ip: str, perm: str) -> bool:
        return perm in self.get_perms(ip)

    def set_role(self, ip: str, role: str, perms: list | None = None) -> dict:
        if role not in ("admin", "custom", "default"):
            return {"ok": False, "error": "Invalid role"}
        with self._lock:
            if ip not in self._data or ip == "_meta":
                return {"ok": False, "error": "IP not found"}
            self._data[ip]["role"] = role
            if role == "admin":
                self._data.get("_meta", {}).pop("locked", None)
            if role == "custom" and perms is not None:
                self._data[ip]["perms"] = [p for p in perms if p in ALL_PERMS]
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
                if default_role not in ("admin", "custom", "default"):
                    return {"ok": False, "error": "Invalid role"}
                m["default_role"] = default_role
            if default_perms is not None:
                m["default_perms"] = [p for p in default_perms if p in ALL_PERMS]
            self._save()
        return {"ok": True}

    def list_all(self) -> list[dict]:
        with self._lock:
            return [{"ip": ip, **v} for ip, v in sorted(
                self._data.items(), key=lambda x: x[1].get("last_seen", ""), reverse=True
            ) if ip != "_meta"]


_acl = IPACLManager()


# ── Icons / favicon ───────────────────────────────────────────────────────────
_ICON_DIR = Path(__file__).parent / "icons"
# public URL → (file, content type). /favicon.ico serves a PNG: browsers sniff
# the real type, and Safari/iOS can't use an SVG favicon.
_ICON_FILES = {
    "/favicon.ico":          ("favicon-48.png",       "image/png"),
    "/favicon.svg":          ("favicon.svg",          "image/svg+xml"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/icon-192.png":         ("icon-192.png",         "image/png"),
    "/icon-512.png":         ("icon-512.png",         "image/png"),
}
_ICON_CACHE: dict[str, bytes] = {}

# <head> links for pages served by rpicore itself
_ICON_LINKS = ('<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">'
               '<link rel="icon" type="image/png" sizes="48x48" href="/favicon.ico">'
               '<link rel="apple-touch-icon" href="/apple-touch-icon.png">')


def _icon_bytes(url_path: str) -> bytes | None:
    entry = _ICON_FILES.get(url_path)
    if not entry:
        return None
    if url_path not in _ICON_CACHE:
        try:
            _ICON_CACHE[url_path] = (_ICON_DIR / entry[0]).read_bytes()
        except OSError:
            return None
    return _ICON_CACHE[url_path]


# The portal on port 80 is served by Pi-hole's FTL webserver. Its CSP forbids
# inline scripts and data: images, so the icon and the link script are real
# files (FTL serves them once webserver.serve_all is on). Not under /admin: that is
# Pi-hole's git checkout and `pihole -up` deletes foreign files there.
_PORTAL_ROOT = Path("/var/www/html")
_PORTAL_ICON_DIR = "rpicore-icons"
_PORTAL_ICONS = ("icon-192.png", "favicon-48.png", "apple-touch-icon.png", "wled.png")
_PORTAL_ICON_LINKS = (
    '<link rel="icon" type="image/png" sizes="192x192" href="/rpicore-icons/icon-192.png">'
    '<link rel="icon" type="image/png" sizes="48x48" href="/rpicore-icons/favicon-48.png">'
    '<link rel="apple-touch-icon" href="/rpicore-icons/apple-touch-icon.png">'
)


# ── Language (cs / en) ────────────────────────────────────────────────────────
_I18N_DIR = Path(__file__).parent / "i18n"
_i18n_cache: dict = {}


def _i18n_scripts(page_html: "str | None" = None) -> str:
    """<script> tags with the cs→en dictionary and the translator (i18n/i18n.js).
    For small pages pass their HTML: only the phrases that occur in it are sent."""
    if "js" not in _i18n_cache:
        try:
            _i18n_cache["js"] = (_I18N_DIR / "i18n.js").read_text(encoding="utf-8")
            _i18n_cache["d"] = json.loads((_I18N_DIR / "en.json").read_text(encoding="utf-8"))
        except Exception:
            _i18n_cache["js"], _i18n_cache["d"] = "", {}
    js, d = _i18n_cache["js"], _i18n_cache["d"]
    if not js:
        return ""
    if page_html is not None:
        low = page_html.lower()
        d = {k: v for k, v in d.items() if k.lower() in low}
    data = json.dumps(d, ensure_ascii=False).replace("</", "<\\/")
    return f"<script>window.I18N_EN={data};</script><script>{js}</script>"


def _i18n_file(page_html: str) -> str:
    """The same as _i18n_scripts, as one .js file for pages that only allow external scripts."""
    tags = _i18n_scripts(page_html)
    return re.sub(r"</?script>", "\n", tags).strip() + "\n" if tags else ""


_LANG_BTN_CSS = (".lang-sw{position:fixed;top:12px;right:12px;font:700 12px system-ui,sans-serif;"
                 "padding:6px 10px;border-radius:8px;border:1px solid rgba(127,127,127,.4);"
                 "background:transparent;color:inherit;cursor:pointer;opacity:.8}.lang-sw:hover{opacity:1}")
# the label (CZ/EN) and the click handler come from i18n.js – the portal page allows no inline script
_LANG_BTN = '<button class="lang-sw" type="button" translate="no" title="Čeština / English"></button>'


# ── Login page HTML ───────────────────────────────────────────────────────────
_LOGIN_HTML = """<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#16181b">
<title>RPIcore — přihlášení</title>
<!--ICON_LINKS-->
<!--I18N-->
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{color-scheme:dark;--bg:#16181b;--card:#1f2226;--line:#2d3137;--accent:#2f8cff;--ring:rgba(47,140,255,.28);--text:#e4e6e9;--muted:#969ca4;--red:#e5675d;--bw:1px}
@media (prefers-color-scheme:light){:root{color-scheme:light;--bg:#f1f2f4;--card:#fff;--line:#cbd0d6;--accent:#1672e6;--ring:rgba(22,114,230,.22);--text:#1b1e22;--muted:#596068;--red:#c8463b;--bw:2px}}
html,body{height:100%}
body{background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;display:flex;align-items:center;justify-content:center;padding:16px}
.wrap{width:100%;max-width:380px}
.logo{display:flex;align-items:center;gap:12px;margin-bottom:28px;justify-content:center}
.logo-icon{width:44px;height:44px;border-radius:12px;display:block}
.logo-text{font-size:22px;font-weight:700;letter-spacing:-.3px}
.card{background:var(--card);border:var(--bw) solid var(--line);border-radius:16px;padding:28px 24px;box-shadow:0 1px 2px rgba(0,0,0,.2)}
h2{font-size:18px;margin-bottom:4px}
p{font-size:14px;color:var(--muted);margin-bottom:22px}
label.f{display:block;font-size:13px;font-weight:600;color:var(--muted);margin-bottom:6px}
input[type=password]{width:100%;background:var(--bg);border:var(--bw) solid var(--line);color:var(--text);padding:13px 14px;border-radius:10px;font-size:16px;outline:none}
input[type=password]:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--ring)}
.remember{display:flex;align-items:center;gap:10px;font-size:14px;color:var(--muted);margin:18px 0 22px;cursor:pointer}
.remember input{width:20px;height:20px;accent-color:var(--accent)}
.btn{width:100%;background:var(--accent);color:#fff;border:none;padding:14px;border-radius:10px;font-size:16px;font-weight:600;cursor:pointer}
.btn:disabled{opacity:.6}
.err{color:var(--red);font-size:14px;margin-top:14px;text-align:center;min-height:20px}
<!--LANG_CSS--></style>
</head>
<body>
<!--LANG_BTN-->
<div class="wrap">
  <div class="logo"><img class="logo-icon" src="/icon-192.png" alt=""><div class="logo-text">RPIcore</div></div>
  <form class="card" id="f">
    <h2>Přihlášení</h2>
    <p>Zadej heslo k ovládacímu panelu.</p>
    <label class="f" for="pw">Heslo</label>
    <input type="password" id="pw" autocomplete="current-password" autofocus required>
    <label class="remember"><input type="checkbox" id="rem"> Zapamatovat zařízení (30 dní)</label>
    <button class="btn" id="b" type="submit">Přihlásit</button>
    <div class="err" id="err"></div>
  </form>
</div>
<script>
document.getElementById('f').addEventListener('submit',async e=>{
  e.preventDefault();
  const b=document.getElementById('b'),err=document.getElementById('err');
  b.disabled=true;err.textContent='';
  try{
    const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({password:document.getElementById('pw').value,remember:document.getElementById('rem').checked})});
    const d=await r.json();
    if(d.ok){
      // compare the parsed address: browsers drop tabs and newlines, so "/<tab>/evil.example" is another site
      let dest='/rpicore';
      try{const u=new URL(new URLSearchParams(location.search).get('next')||dest,location.origin);
        if(u.origin===location.origin) dest=u.href;}catch(x){}
      location.href=dest; return;
    }
    err.textContent=d.error==='locked'?'Příliš mnoho pokusů — zkus to za minutu.':'Špatné heslo';
    document.getElementById('pw').value='';document.getElementById('pw').focus();
  }catch(x){err.textContent='Server neodpovídá';}
  b.disabled=false;
});
</script>
</body>
</html>"""

_PORTAL_HTML_TEMPLATE = """<!DOCTYPE html>
<!-- rpicore-portal v7 -->
<html lang="cs">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RPIcore · {hostname}</title>
{icon_links}
<!--I18N-->
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
:root{{--bg:#16181b;--card:#1f2226;--line:#2d3137;--accent:#2f8cff;--text:#e4e6e9;--muted:#969ca4;--bw:1px}}
@media (prefers-color-scheme:light){{:root{{--bg:#f1f2f4;--card:#fff;--line:#cbd0d6;--accent:#1672e6;--text:#1b1e22;--muted:#596068;--bw:2px}}}}
body{{background:var(--bg);color:var(--text);font-family:system-ui,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px}}
.wrap{{max-width:720px;width:100%}}
.logo{{text-align:center;margin-bottom:28px}}
.logo img{{width:64px;height:64px;border-radius:16px}}
.logo h1{{font-size:22px;font-weight:700;margin-top:12px;letter-spacing:-.3px}}
.logo p{{font-size:14px;color:var(--muted);margin-top:4px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px}}
.card{{background:var(--card);border:var(--bw) solid var(--line);border-radius:16px;padding:26px 20px;text-align:center;text-decoration:none;color:inherit;display:block;transition:.2s}}
.card:hover{{border-color:var(--accent);transform:translateY(-2px)}}
.card.ph:hover{{border-color:#29d62e}}
.card.wl:hover{{border-color:#ff9b2e}}
.card-icon{{height:56px;display:flex;align-items:center;justify-content:center;margin-bottom:12px}}
.card-icon img{{max-height:56px;max-width:56px}}
.card.rc .card-icon img{{border-radius:14px}}
.card h2{{font-size:16px;margin-bottom:4px}}
.card p{{font-size:13px;color:var(--muted)}}
<!--LANG_CSS--></style>
</head>
<body>
<!--LANG_BTN-->
<div class="wrap">
  <div class="logo">
    <img src="/rpicore-icons/icon-192.png" alt="">
    <h1>RPIcore</h1>
    <p>Domácí server · {hostname}</p>
  </div>
  <div class="grid">
    <a class="card rc" id="rc-link" href="{rpicore_url}">
      <div class="card-icon"><img src="/rpicore-icons/icon-192.png" alt=""></div>
      <h2>RPIcore</h2>
      <p>Dashboard, krmítko, kamera, média</p>
    </a>
    <a class="card ph" id="ph-link" href="{pihole_url}">
      <div class="card-icon"><img src="/admin/img/logo.svg" alt=""></div>
      <h2>Pi-hole</h2>
      <p>DNS blokování reklam</p>
    </a>
    <a class="card wl" href="{wled_url}">
      <div class="card-icon"><img src="/rpicore-icons/wled.png" alt=""></div>
      <h2>WLED</h2>
      <p>LED pásek</p>
    </a>
  </div>
</div>
<script src="/rpicore-portal.js"></script>
</body>
</html>"""


def _portal_html(hostname: str, rpicore_url: str, pihole_url: str, wled_url: str) -> str:
    """The start page. The <!--I18N--> mark is left for the caller: Pi-hole's CSP needs a file, others don't."""
    q = lambda s: _html.escape(s, quote=True)
    html = _PORTAL_HTML_TEMPLATE.format(hostname=q(hostname), rpicore_url=q(rpicore_url), pihole_url=q(pihole_url),
                                        icon_links=_PORTAL_ICON_LINKS, wled_url=q(wled_url or "#"))
    if not wled_url:
        html = re.sub(r'\s*<a class="card wl".*?</a>', "", html, flags=re.S)
    return html.replace("<!--LANG_CSS-->", _LANG_BTN_CSS).replace("<!--LANG_BTN-->", _LANG_BTN)


# Points the rpicore link at whatever address the visitor used to open the
# portal (LAN IP, Tailscale IP, hostname …). Without it the static LAN link stays.
# Under the ts.net name it takes the https port, when Tailscale publishes it.
_PORTAL_JS = """(function(){{
  var h = location.hostname;
  if (!h) return;
  if (h.indexOf(':') >= 0) h = '[' + h + ']';
  var a = document.getElementById('rc-link');
  if (a) a.href = ({https} && /\\.ts\\.net$/.test(h) ? 'https://' + h + ':8443' : 'http://' + h + ':{port}') + '/rpicore';
  var p = document.getElementById('ph-link');
  if (p) p.href = 'https://' + h + '/admin/';
}})();
"""


# Minimal service worker: makes the dashboard installable as an app and shows
# an offline note instead of the browser error page. It only touches page
# navigations — API calls, the camera stream and log streams go straight out.
_SW_JS = """// Shown when the server can't be reached, so everything it needs is in here.
const OFFLINE = `<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>RPIcore</title>
<style>:root{color-scheme:dark;--bg:#16181b;--text:#e4e6e9;--muted:#969ca4;--accent:#2f8cff}
@media (prefers-color-scheme:light){:root{color-scheme:light;--bg:#f1f2f4;--text:#1b1e22;--muted:#596068;--accent:#1672e6}}
body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);display:grid;place-items:center;height:100vh;margin:0;text-align:center}
p{color:var(--muted)}a{display:inline-block;background:var(--accent);color:#fff;text-decoration:none;font-weight:600;padding:12px 22px;border-radius:10px}</style></head>
<body><div><h2 id="h">RPIcore je nedostupné</h2><p id="t">Zkontroluj připojení k síti (nebo Tailscale).</p><a id="a" href="">Zkusit znovu</a></div>
<script>let l; try { l = localStorage.getItem('rpicore-lang'); } catch (e) {}
if ((l || (/^(cs|sk)/i.test(navigator.language) ? 'cs' : 'en')) === 'en') {
  document.documentElement.lang = 'en'; h.textContent = "Can't reach RPIcore";
  t.textContent = 'Check your network connection (or Tailscale).'; a.textContent = 'Try again';
}
setInterval(() => fetch('/login', {cache: 'no-store'}).then(r => { if (r.ok) location.reload(); }).catch(() => {}), 4000);
</script></body></html>`;
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.mode !== 'navigate') return;
  e.respondWith(fetch(e.request).catch(() =>
    new Response(OFFLINE, {headers: {'Content-Type': 'text/html; charset=utf-8'}})));
});
"""

# the picture over the whole window; the text is behind it
_CAMERA_HTML = """<!DOCTYPE html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kamera</title><style>html,body{height:100%;margin:0;background:#000;overflow:hidden}
img{position:relative;display:block;width:100%;height:100%;object-fit:contain}
p{position:fixed;inset:0;display:grid;place-items:center;margin:0;padding:20px;color:#9aa0a6;font:16px system-ui,sans-serif;text-align:center}</style></head>
<body><p id="t">Čekám na obraz…</p><img id="i" src="/rpicore/videostream/mjpeg" alt="">
<script>i.onerror = () => {
  t.textContent = 'Kamera teď nemá obraz'; i.style.visibility = 'hidden';
  setTimeout(() => { i.style.visibility = ''; i.src = '/rpicore/videostream/mjpeg?' + Date.now(); }, 5000);
};</script></body></html>"""


# ── Main request handler ──────────────────────────────────────────────────────

class _H(BaseHTTPRequestHandler):
    webui: "WebuiModule" = None
    protocol_version = "HTTP/1.0"
    timeout = 60                 # a client that stops reading / sending doesn't hold a thread forever
    def log_message(self, *a): pass
    def version_string(self): return "rpicore"       # not the exact Python version

    def _cookie(self) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k.strip() == COOKIE_NAME:
                return v.strip()
        return ""

    def _client_ip(self) -> str:
        peer = self.client_address[0]
        # Trust X-Forwarded-For only from a local reverse proxy (Caddy, cloudflared).
        # Otherwise anyone could send "X-Forwarded-For: <admin IP>" and skip login.
        if peer in _LOOPBACK:
            # Proxies append to the header, so only its END is trustworthy – the beginning may
            # have been sent by the client itself.
            for part in reversed(",".join(self.headers.get_all("X-Forwarded-For", [])).split(",")):
                ip = _norm_ip(part)
                if not ip:
                    break
                if not ipaddress.ip_address(ip).is_loopback:
                    return ip
            return "127.0.0.1"
        return _norm_ip(peer) or peer

    def _login_free(self) -> bool:
        """May this request skip the login (admin device / open mode)? Only at home: LAN or
        Tailscale, opened by a local name. The internet always needs the password."""
        if self.headers.get("Tailscale-Funnel-Request") or not _is_home_ip(self._client_ip()):
            return False
        host = _hostname(self.headers.get("Host", ""))
        if not host or "." not in host or _norm_ip(host) or host.endswith(_LOCAL_SUFFIXES):
            return True
        own = [str(d).lower().strip(".") for d in self.webui._config.get("trusted_domains") or []]
        return any(host == d or host.endswith("." + d) for d in own if d)

    def _same_origin(self) -> bool:
        """False for a POST sent by a foreign web page. Admin devices have no cookie that the
        browser would hold back, so without this any site could control the Pi through them."""
        origin = self.headers.get("Origin")
        if origin is None:
            return self.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin")
        o = urlparse(origin).netloc.lower()
        ok = [self.headers.get("Host", "")]
        if self.client_address[0] in _LOOPBACK:
            ok.append(self.headers.get("X-Forwarded-Host", ""))
        return bool(o) and o in [h.strip().lower() for h in ok]

    def _cli(self) -> bool:
        """Požadavek z lokálního CLI: spojení z loopbacku, bez proxy hlavičky, se správným tokenem."""
        ok = False
        tok = self.headers.get(CLI_HEADER, "")
        if tok and self.webui._cli_token and not self.headers.get("X-Forwarded-For"):
            if self.client_address[0] in _LOOPBACK:
                ok = hmac.compare_digest(tok, self.webui._cli_token)
        return ok

    def _signed_in(self) -> bool:
        return self._cli() or (self._login_free() and _acl.is_admin(self._client_ip())) or _store.valid(self._cookie())

    def _still_allowed(self, perm: str = ""):
        """For endless streams: a function that says whether the client may go on. Asks again every
        2 s, so a logout, a new password or a removed permission also ends what is already open."""
        due = 0.0

        def check() -> bool:
            nonlocal due
            if time.monotonic() < due:
                return True
            due = time.monotonic() + 2
            return self._signed_in() and (not perm or self._cli() or _acl.has_perm(self._client_ip(), perm))
        return check

    def _authed(self) -> bool:
        if self._cli():
            return True
        ip = self._client_ip()
        ok = self._signed_in()
        # scanners from the internet must not fill the list (and the SD card)
        if ok or _is_home_ip(ip):
            _acl.touch(ip)
        return ok

    def _perms(self) -> list[str]:
        if self._cli():
            return list(ALL_PERMS)
        return _acl.get_perms(self._client_ip())

    def _require_perm(self, perm: str) -> bool:
        """Return True if allowed. Sends 403 JSON and returns False if not."""
        if self._cli() or _acl.has_perm(self._client_ip(), perm):
            return True
        self._json({"ok": False, "error": f"Nemáš oprávnění: {_PERM_NAMES.get(perm, perm)}", "perm": perm}, 403)
        return False

    def _login_redirect(self):
        path = urlparse(self.path).path
        self.send_response(302)
        self.send_header("Location", f"/login?next={quote(path)}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        import posixpath
        parsed = urlparse(self.path)
        p  = posixpath.normpath(parsed.path) or "/"
        if p.startswith("//"):
            p = "/" + p.lstrip("/")
        qs = parse_qs(parsed.query)

        # ── Always public ──────────────────────────────────────────────────────
        if p == "/login":
            html = _LOGIN_HTML.replace("<!--ICON_LINKS-->", _ICON_LINKS)
            html = (html.replace("<!--LANG_CSS-->", _LANG_BTN_CSS).replace("<!--LANG_BTN-->", _LANG_BTN)
                        .replace("<!--I18N-->", _i18n_scripts(html)))
            return self._send(200, "text/html; charset=utf-8", html.encode())
        if p in _ICON_FILES:
            data = _icon_bytes(p)
            if data is None:
                return self.send_error(404)
            return self._send(200, _ICON_FILES[p][1], data, cache=True)
        if p == "/sw.js":
            # served from the root so its scope covers the whole app
            return self._send(200, "application/javascript; charset=utf-8", _SW_JS.encode(),
                              nocache=True)
        if p == "/manifest.webmanifest":
            return self._send(200, "application/manifest+json", self.webui._manifest(), cache=True)

        # ── Auth wall — EVERYTHING else requires a valid session ───────────────
        if not self._authed():
            if p.startswith("/api/") or p in ("/camera-stream", "/camera-snapshot"):
                return self._json({"ok": False, "error": "unauthorized"}, 401)
            if p == "/":
                return self._redirect("/login?next=/rpicore")
            return self._login_redirect()

        # ── Authenticated routes ───────────────────────────────────────────────
        if p == "/":
            return self._redirect("/rpicore")

        # camera proxy routes must be matched before the /rpicore SPA catch-all
        if p == "/rpicore/videostream":
            if not self._require_perm("view_stream"): return
            page = _CAMERA_HTML.replace("<title>", _ICON_LINKS + _i18n_scripts(_CAMERA_HTML) + "<title>")
            return self._send(200, "text/html; charset=utf-8", page.encode())
        if p in ("/rpicore/videostream/mjpeg", "/camera-stream"):
            if not self._require_perm("view_stream"): return
            return self._proxy_camera_stream(low=qs.get("q", [""])[0] == "low")
        if p == "/rpicore/audio":
            if not self._require_perm("view_stream"): return
            return self._stream_audio()
        if p in ("/camera-snapshot", "/rpicore/snapshot"):
            if not self._require_perm("view_stream"): return
            return self._proxy_camera_snapshot()

        if p == "/rpicore" or p.startswith("/rpicore/"):
            html = self.webui._build_html(p)
            return self._send(200, "text/html; charset=utf-8", html.encode(), nocache=True)

        if p == "/api/status":
            d = self.webui._api_status(self._perms())
            d["perms"] = self._perms()
            d["is_admin"] = self._cli() or _acl.is_admin(self._client_ip())
            d["client_ip"] = self._client_ip()
            return self._json(d)
        if p == "/api/logs":
            if not self._require_perm("console"): return
            try:
                n = max(1, min(int(qs.get("n", ["200"])[0]), 5000))
            except ValueError:
                n = 200
            return self._json(self.webui._api_logs(n, qs.get("mod", [""])[0]))
        if p == "/api/logs/stream":
            if not self._require_perm("console"): return
            return self._sse_logs()
        if p == "/api/events/stream":   # S-1: push událostí (appka, oznámení)
            since = self.headers.get("Last-Event-ID") or qs.get("since", [""])[0]
            return self._sse_events(int(since) if str(since).isdigit() else None,
                                    [t for t in qs.get("types", [""])[0].split(",") if t])
        if p.startswith("/api/config/"):
            if not self._require_perm("config"): return
            return self._json(self.webui._api_get_config(p.split("/")[-1]))
        if p == "/api/files":
            if not self._require_perm("files"): return
            return self._json(self.webui._api_list_files(qs.get("folder", [""])[0]))
        if p == "/api/files/download":
            if not self._require_perm("files"): return
            return self.webui._api_download_file(self, qs.get("path", [""])[0],
                                                 inline=qs.get("inline", ["0"])[0] == "1",
                                                 low=qs.get("q", [""])[0] == "low")
        if p == "/api/media/cover":     # obal písničky: nahraný, nebo vložený v souboru
            if not self._require_perm("modules"): return
            f = qs.get("file", [""])[0]
            if not f:
                return self._json({"ok": False, "error": "file chybí"})   # sonda appky: endpoint existuje
            got = self.webui._media_cover(f)
            if not got:
                return self._json({"ok": False, "error": "bez obalu"}, 404)
            data, ct = got
            try:
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "private, max-age=300")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if p == "/api/module/methods":   # veřejné metody modulu (CLI: nápověda, doplňování)
            if not self._require_perm("modules"): return
            return self._json(self.webui._api_module_methods(qs.get("module", [""])[0]))
        if p == "/api/wol/devices":
            if not self._require_perm("modules"): return
            return self._json(self.webui._api_wol_devices())
        if p == "/api/acl":
            if not self._require_perm("config"): return
            return self._json({"ok": True, "entries": _acl.list_all(),
                               "all_perms": ALL_PERMS, "meta": _acl.get_meta(),
                               "has_admin": _acl.has_admin()})
        self._json({"ok": False, "error": "not found"}, 404)

    def _login(self, body: dict, store: _SessionStore) -> dict | None:
        """Check the password and open a session in *store*. None = refused, the answer is already sent.
        The gateway uses it too: while it has no password of its own, wrong ones at both doors count together."""
        ip = self._client_ip()
        own = store is _gate_store and self.webui.gateway_has_password()
        limiter = _gate_limiter if own else _limiter
        if not _limiter.busy.acquire(timeout=5):
            return self._json({"ok": False, "error": "locked"}, 429)
        try:
            if limiter.locked(ip):
                return self._json({"ok": False, "error": "locked"}, 429)
            # the well-known default password never works from the internet
            blocked = self.webui._default_pw and not own and not _is_home_ip(ip)
            result = {"ok": False} if blocked else self.webui._api_login(body, store)
            if not result["ok"]:
                limiter.fail(ip)
        finally:
            _limiter.busy.release()
        if not result["ok"]:
            self.webui.log.warning("Failed login from %s", ip)
            time.sleep(0.5)          # slow down brute force a little more
            return self._json({"ok": False})
        limiter.reset(ip)
        return result

    def do_POST(self):
        import posixpath
        p = posixpath.normpath(urlparse(self.path).path) or "/"
        if p.startswith("//"):
            p = "/" + p.lstrip("/")
        foreign = not self._same_origin()
        if p == "/api/camera/talk":
            return self._talk(foreign)
        try:
            body = self._read_json()      # read even when refusing, or the browser may see a reset instead of 403
        except (ValueError, RecursionError):
            if not foreign:
                return self._json({"ok": False, "error": "invalid JSON"}, 400)
        if foreign:
            return self._json({"ok": False, "error": "Požadavek z cizí stránky odmítnut"}, 403)

        # Public
        if p == "/api/login":
            result = self._login(body, _store)
            if not result:
                return
            resp = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self._set_cookie(result["token"], SESSION_LONG if result.get("remember") else -1)
            self.end_headers()
            self.wfile.write(resp)
            return
        if p == "/api/logout":
            _store.revoke(self._cookie())
            resp = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self._set_cookie("", 0)
            self.end_headers()
            self.wfile.write(resp)
            return

        if not self._authed():
            return self._json({"ok": False, "error": "unauthorized"}, 401)

        w = self.webui
        if p == "/api/portal/update":
            if not self._require_perm("config"): return
            return self._json({"ok": True, "path": w.create_portal_page()})
        if p == "/api/module":
            if not self._require_perm("modules"): return
            return self._json(w._api_module_action(body))
        if p == "/api/call":
            perm = _call_perm(str(body.get("module", "")), str(body.get("method", "")),
                              bool(body.get("args") or body.get("kwargs")))
            if not self._require_perm(perm): return
            return self._json(w._api_call(body))
        if p == "/api/shell":
            if not self._require_perm("console"): return
            return self._json(w._api_shell(body))
        if p == "/api/server":
            # restart / shut down the whole service → same right as the shell, not just modules
            if not self._require_perm("console"): return
            return self._json(w._api_server_action(body))
        if p == "/api/system":
            # Fixed system actions (reboot/poweroff, fan, mytail) without a generic shell –
            # usable from the watch relay, which blocks /api/shell. Same right as the shell.
            if not self._require_perm("console"): return
            return self._json(w._api_system(body))
        if p == "/api/password":
            if not self._require_perm("config"): return
            return self._json(w._api_change_password(body, self._cookie()))
        if p == "/api/camera/mode":
            if not self._require_perm("motion"): return
            return self._json(w._api_camera_mode(body))
        if p == "/api/camera/record/start":
            if not self._require_perm("recording"): return
            return self._json(w._cam_call("start_recording"))
        if p == "/api/camera/record/stop":
            if not self._require_perm("recording"): return
            return self._json(w._cam_call("stop_recording"))
        if p == "/api/camera/snapshot":
            if not self._require_perm("snapshot"): return
            return self._json(w._cam_call("take_snapshot"))
        if p == "/api/files/delete":
            if not self._require_perm("files"): return
            return self._json(w._api_delete_file(body.get("path", "")))
        if p == "/api/wol":
            if not self._require_perm("modules"): return
            return self._json(w._api_wol(body))
        if p == "/api/wol/devices":
            if not self._require_perm("config"): return
            return self._json(w._api_wol_devices_save(body))
        if p == "/api/acl/set":
            if not self._require_perm("config"): return
            return self._json(_acl.set_role(body.get("ip", ""), body.get("role", "default"), body.get("perms")))
        if p == "/api/acl/label":
            if not self._require_perm("config"): return
            return self._json(_acl.set_label(body.get("ip", ""), body.get("label", "")))
        if p == "/api/acl/delete":
            if not self._require_perm("config"): return
            return self._json(_acl.delete(body.get("ip", "")))
        if p == "/api/acl/meta":
            if not self._require_perm("config"): return
            return self._json(_acl.set_meta(
                mode=body.get("mode"),
                enabled=body.get("enabled"),
                default_role=body.get("default_role"),
                default_perms=body.get("default_perms"),
            ))
        if p.startswith("/api/config/"):
            if not self._require_perm("config"): return
            return self._json(w._api_set_config(p.split("/")[-1], body))
        self._json({"ok": False, "error": "not found"}, 404)

    def _set_cookie(self, token: str, max_age: int = -1):
        """max_age -1 → session cookie, 0 → delete, >0 → persistent (seconds)."""
        if max_age == 0:
            age_str = "Max-Age=0; "
        elif max_age > 0:
            age_str = f"Max-Age={max_age}; "
        else:
            age_str = ""
        secure = "Secure; " if self.headers.get("X-Forwarded-Proto", "") == "https" else ""
        self.send_header("Set-Cookie",
            f"{COOKIE_NAME}={token}; {age_str}{secure}Path=/; HttpOnly; SameSite=Lax")

    # ── camera proxy ──────────────────────────────────────────────────────────

    def _cam_target(self) -> tuple[int, str]:
        mgr = self.webui._manager
        if mgr and "camera" in mgr._loaded:
            cam = mgr._loaded["camera"]
            return cam._config.get("stream_port", 8080), getattr(cam, "_stream_token", "")
        return 8080, ""

    def _proxy_camera_stream(self, low: bool = False):
        port, tok = self._cam_target()
        try:
            s = socket.socket()
            s.settimeout(5)
            # small buffers on the whole way: a slow line then skips frames instead of lagging
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, (16 if low else 64) * 1024)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, (24 if low else 96) * 1024)
            s.connect(("127.0.0.1", port))
        except OSError as e:
            s.close()
            return self._json({"ok": False, "error": f"Kamera nedostupná: {e}"}, 503)
        try:
            s.settimeout(12)                     # a camera that has just been turned on needs a while
            s.sendall(f"GET /stream?token={quote(tok)}{'&q=low' if low else ''} HTTP/1.0\r\n"
                      "Host: localhost\r\n\r\n".encode())
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                chunk = s.recv(1024)
                if not chunk:
                    break
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            status = head.split(b"\r\n", 1)[0]
            if b" 200 " not in status + b" ":
                code = 503
                try:
                    code = int(status.split()[1])
                except Exception:
                    pass
                return self._json({"ok": False, "error": "Kamera neposílá obraz (režim Doma?)"}, code)
            s.settimeout(30)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            if rest:
                self.wfile.write(rest)
            allowed = self._still_allowed("view_stream")
            while True:
                chunk = s.recv(16384)
                if not chunk or not allowed():
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass
        finally:
            s.close()

    def _stream_audio(self):
        """Live microphone as an endless MP3 stream (plays in an <audio> tag)."""
        mgr = self.webui._manager
        cam = mgr._loaded.get("camera") if mgr else None
        if cam is None or cam.status.value != "running":
            return self._json({"ok": False, "error": "Modul kamery neběží"}, 503)
        try:
            q = cam.audio_subscribe()
        except RuntimeError as e:
            return self._json({"ok": False, "error": why(e)}, 503)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            allowed = self._still_allowed("view_stream")
            while not self.webui._stopping.is_set():
                try:
                    chunk = q.get(timeout=10)
                except queue.Empty:
                    break               # capture stopped (mode home, disabled …)
                if not allowed():
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            cam.audio_unsubscribe(q)

    def _talk(self, foreign: bool):
        """A piece of a voice for the intercom: raw sound in the body, ?s= who is talking, &end=1 = the last one."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= 100_000:
            return self._json({"ok": False, "error": "Neplatný zvuk"}, 413)
        sound = self.rfile.read(n)          # even when refusing, see do_POST
        if foreign:
            return self._json({"ok": False, "error": "Požadavek z cizí stránky odmítnut"}, 403)
        if not self._authed():
            return self._json({"ok": False, "error": "unauthorized"}, 401)
        if not self._require_perm("talk"):
            return
        mgr = self.webui._manager
        cam = mgr._loaded.get("camera") if mgr else None
        if cam is None or cam.status.value != "running":
            return self._json({"ok": False, "error": "Modul kamery neběží"}, 503)
        ask = parse_qs(urlparse(self.path).query)
        try:
            self._json({"ok": True, **cam.talk(ask.get("s", [""])[0], sound, ask.get("end", [""])[0] == "1")})
        except (RuntimeError, ValueError) as e:
            self._json({"ok": False, "error": why(e)})

    def _proxy_camera_snapshot(self):
        port, tok = self._cam_target()
        import urllib.request as _ur
        try:
            data = _ur.urlopen(f"http://127.0.0.1:{port}/snapshot?token={quote(tok)}", timeout=4).read()
            self._send(200, "image/jpeg", data, nocache=True)
        except Exception:
            self._json({"ok": False, "error": "Snímek nedostupný"}, 503)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not 0 <= n <= 1_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("expected object")
        return data

    def _json(self, data, code: int = 200):
        body = json.dumps(data, default=str).encode()
        self._send(code, "application/json", body, nocache=True)

    def _send(self, code, ct, body, cache=False, nocache=False):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "same-origin")
            if cache:
                self.send_header("Cache-Control", "public, max-age=86400")
            elif nocache:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _sse_logs(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last_ping = time.time()
        allowed = self._still_allowed("console")
        try:
            for line in _follow_log(Path(LOG_FILE), lambda: not self.webui._stopping.is_set() and allowed()):
                if line is not None:
                    self.wfile.write(f"data: {json.dumps({'line': line})}\n\n".encode())
                    self.wfile.flush()
                elif time.time() - last_ping > 15:       # keep-alive comment also detects disconnected clients
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.time()
        except Exception:
            pass


    def _sse_events(self, since: int | None, types: list[str]):
        """S-1: EventBus → Server-Sent Events. ID + ring buffer = dohnání po výpadku (Last-Event-ID)."""
        def allowed(event: str) -> bool:
            if types and not any(event.startswith(t) for t in types):
                return False
            need = next((pm for pre, pm in _EVENT_PERMS if event.startswith(pre)), "modules")
            return need in self._perms()            # asked for each event: the permissions may change

        q = self.webui._events_subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 5000\n\n")
            for eid, event, payload in self.webui._events_since(since):
                if allowed(event):
                    self.wfile.write(f"id: {eid}\nevent: {event}\ndata: {payload}\n\n".encode())
            self.wfile.flush()
            while not self.webui._stopping.is_set():
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    if not self._signed_in():
                        break
                    self.wfile.write(b": ping\n\n")      # keep-alive + detekce odpojení
                    self.wfile.flush()
                    continue
                if item is None:                            # fronta přetekla / server končí
                    break
                if not self._signed_in():                   # logged out, new password
                    break
                eid, event, payload = item
                if allowed(event):
                    self.wfile.write(f"id: {eid}\nevent: {event}\ndata: {payload}\n\n".encode())
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            self.webui._events_unsubscribe(q)


# S-1: které oprávnění je potřeba k události (první shoda prefixu; jinak "modules")
_EVENT_PERMS = [("camera.", "view_stream"), ("fishfeeder.", "feeder"), ("dev.", "console"), ("cast.", "cast")]
# Šum, který se ven neposílá (_core.* nese nesserializovatelné objekty, system.stats chodí každých 10 s)
_EVENT_SKIP = ("_core.", "system.stats")
_ALERT_COOLDOWN_S = 600


# ── Module ────────────────────────────────────────────────────────────────────

class WebuiModule(BaseModule):
    INFO = ModuleInfo(name="webui", version="3.0.0",
                      description="Web dashboard + auth + portal")

    def __init__(self, config, event_bus):
        merged = {**DEFAULTS, **config}
        self._plain_pw = ""           # the hash of a plain password is a new one at every start
        if not merged.get("password_hash"):
            self._plain_pw = merged.get("password") or "rpicore"
            merged["password_hash"] = _hash_password(merged.get("password") or "rpicore")
            self._default_pw = (merged.get("password") or "rpicore") == "rpicore"
        else:
            self._default_pw = False
        super().__init__(merged, event_bus)
        self._server        = None
        self._gates: list   = []
        self._cli_token     = ""
        self._threads: list[threading.Thread] = []
        self._manager       = None
        self._stopping      = threading.Event()
        self._local_ip      = ""
        self._bus.on("_core.manager_ready",
                     lambda d: setattr(self, "_manager", d.get("manager")))
        # S-1 push událostí
        self._ev_lock  = threading.Lock()
        # Od času, ne od 0: po restartu by se čísla opakovala a appka by nové události zahodila jako duplicity.
        self._ev_id    = int(time.time() * 1000)
        self._ev_ring: list[tuple[int, str, str]] = []
        self._ev_subs: set[queue.Queue] = set()
        self._ev_alert_at: dict[str, float] = {}

    def start(self):
        h, p = self._config["host"], int(self._config["port"])
        handler = type("H", (_H,), {"webui": self})
        self._stopping.clear()
        self._open_sessions()
        self._bus.tap(self._on_event)
        try:
            self._server = _Server((h, p), handler)
        except OSError as e:
            raise RuntimeError(f"Port {p} je obsazený: {e}") from e
        t = threading.Thread(target=self._server.serve_forever, daemon=True, name="webui-http")
        t.start(); self._threads.append(t)
        self.log.info("Web UI → http://localhost:%s/rpicore", p)
        self._write_cli_token(p)
        if self._config.get("gateway"):
            from rpicore.modules.webui import gateway
            try:
                self._gates = gateway.start(self)
            except OSError as e:          # the dashboard is more important than the gateway
                self.log.error("Gateway (start page, Pi-hole, WLED) didn't start: %s", e)
        if self._default_pw:
            self.log.warning("Web UI uses the DEFAULT password 'rpicore' — change it in the dashboard (System page)")
        threading.Thread(target=self._create_portal_page_if_missing,
                         daemon=True, name="webui-portal").start()

    def _write_cli_token(self, port: int) -> None:
        self._cli_token = secrets.token_hex(32)
        try:
            CLI_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CLI_TOKEN_FILE.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"port": port, "token": self._cli_token}, f)
            gid = None
            user = os.environ.get("RPICORE_USER") or os.environ.get("SUDO_USER")
            if user and os.geteuid() == 0:
                import pwd
                try:
                    gid = pwd.getpwnam(user).pw_gid
                except KeyError:
                    pass
            if gid is not None:
                os.chown(tmp, 0, gid); os.chmod(tmp, 0o640)
                os.chown(CLI_TOKEN_FILE.parent, 0, gid); os.chmod(CLI_TOKEN_FILE.parent, 0o750)
            os.replace(tmp, CLI_TOKEN_FILE)
        except OSError as e:
            self.log.warning("CLI token se nepodařilo zapsat (%s) – příkaz rpicore poběží jen se sudo/heslem", e)

    def stop(self):
        self._stopping.set()
        self._bus.untap(self._on_event)
        with self._ev_lock:
            for q in self._ev_subs:
                try: q.put_nowait(None)
                except queue.Full: pass
        _acl.flush()
        for srv in self._gates:
            srv.shutdown(); srv.server_close()
        self._gates = []
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        for t in self._threads: t.join(timeout=2)
        self._threads.clear()

    # ── S-1: push událostí ────────────────────────────────────────────────────

    def _on_event(self, event: str, data: dict) -> None:
        """EventBus tap – běží ve vlákně emitujícího modulu, proto jen put_nowait."""
        if event.startswith(_EVENT_SKIP):
            return
        now = time.time()
        # tyhle se emitují při každém měření nad prahem
        if event.startswith("system.alert.") or event == "system.throttle_needed":
            if now - self._ev_alert_at.get(event, 0) < _ALERT_COOLDOWN_S:
                return
            self._ev_alert_at[event] = now
        try:
            payload = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, "data": data},
                                 default=str, ensure_ascii=False)
        except Exception:
            return
        with self._ev_lock:
            self._ev_id += 1
            item = (self._ev_id, event, payload)
            self._ev_ring.append(item)
            del self._ev_ring[:-200]
            dead = []
            for q in self._ev_subs:
                try:
                    q.put_nowait(item)
                except queue.Full:                     # pomalý klient → odpojit
                    dead.append(q)
            for q in dead:
                self._ev_subs.discard(q)
                try:
                    q.get_nowait(); q.put_nowait(None)
                except Exception:
                    pass

    def _events_subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._ev_lock:
            self._ev_subs.add(q)
        return q

    def _events_unsubscribe(self, q: queue.Queue) -> None:
        with self._ev_lock:
            self._ev_subs.discard(q)

    def _events_since(self, since: int | None) -> list[tuple[int, str, str]]:
        """Zmeškané události po `since`, i když se server mezitím restartoval (ID jen rostou)."""
        if since is None:
            return []
        with self._ev_lock:
            return [it for it in self._ev_ring if it[0] > since]

    # ── Auth ──────────────────────────────────────────────────────────────────

    def _api_login(self, body: dict, store: _SessionStore) -> dict:
        pw       = str(body.get("password", ""))
        remember = bool(body.get("remember", False))
        own      = store is _gate_store and self.gateway_has_password()
        stored   = self._config["gateway_password_hash"] if own else self._config.get("password_hash", "")
        if pw and _verify_password(pw, stored):
            if not stored.startswith("pbkdf2$"):
                self._store_password_hash(_hash_password(pw))   # upgrade legacy hash
            return {"ok": True, "token": store.create(remember), "remember": remember}
        return {"ok": False}

    def _open_sessions(self) -> None:
        state = Path.home() / ".local/share/rpicore"
        mine = lambda: self._plain_pw or self._config.get("password_hash", "")
        _store.open(state / "sessions.json", mine)
        _gate_store.open(state / "sessions-gateway.json", lambda: self._config.get("gateway_password_hash") or mine())

    def _store_password_hash(self, h: str) -> None:
        self._config["password_hash"] = h
        self._config["password"] = self._plain_pw = ""     # never keep the plain text password on disk
        self._default_pw = False
        self._persist("password_hash", "password")

    def set_password(self, new_password: str, keep_session: str = "") -> dict:
        """Change dashboard password (all other sessions are logged out)."""
        if len(new_password or "") < MIN_PASSWORD:
            raise ValueError("Heslo musí mít aspoň 10 znaků")
        self._store_password_hash(_hash_password(new_password))
        _store.revoke_all(keep_session)
        if not self.gateway_has_password():
            _gate_store.revoke_all()
        return {"ok": True}

    def gateway_has_password(self) -> bool:
        return bool(self._config.get("gateway_password_hash"))

    def set_gateway_password(self, new_password: str = "") -> dict:
        """Give the gateway (start page, Pi-hole and WLED from the internet) its own password; empty = the
        same as RPIcore. Everyone signed in there is logged out."""
        if new_password and len(new_password) < MIN_PASSWORD:
            raise ValueError("Heslo musí mít aspoň 10 znaků")
        self._config["gateway_password_hash"] = _hash_password(new_password) if new_password else ""
        self._persist("gateway_password_hash")
        _gate_store.revoke_all()
        return {"ok": True}

    def _api_change_password(self, body: dict, session: str = "") -> dict:
        if not _verify_password(str(body.get("old", "")), self._config.get("password_hash", "")):
            return {"ok": False, "error": "Současné heslo nesouhlasí"}
        target, new = body.get("target", "rpicore"), str(body.get("new") or "")
        try:
            if target == "gateway":
                self.set_gateway_password(new)
            elif target == "rpicore":
                self.set_password(new, session)
            else:
                return {"ok": False, "error": "unknown target"}
        except ValueError as e:
            return {"ok": False, "error": why(e)}
        return {"ok": True}

    # ── HTML builder ─────────────────────────────────────────────────────────

    def _build_html(self, path: str = "/rpicore") -> str:
        parts = [p for p in path.split("/") if p and p != "rpicore"]
        initial_page = parts[0] if parts else "dashboard"
        if not initial_page.replace("_", "").isalnum():
            initial_page = "dashboard"
        html_path = Path(__file__).parent / "dashboard.html"
        try:
            html = html_path.read_text(encoding="utf-8")
            return (html.replace("<!-- INITIAL_PAGE -->",
                                 f'<script>window.__INITIAL_PAGE__="{initial_page}";</script>')
                        .replace("<!-- I18N -->", _i18n_scripts()))
        except Exception as e:
            return f"<html><body><h1>Dashboard load error: {e}</h1></body></html>"

    def _manifest(self) -> bytes:
        return json.dumps({
            "name": self._config.get("title", "RPIcore"),
            "short_name": "RPIcore",
            "id": "/rpicore",
            "description": "Ovládání domácího serveru — krmítko, kamera, média",
            "start_url": "/rpicore",
            "scope": "/",
            "display": "standalone",
            "display_override": ["standalone", "minimal-ui"],
            "orientation": "any",
            "lang": "cs",
            "background_color": "#16181b",
            "theme_color": "#16181b",
            "icons": [
                {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        }).encode()

    # ── API ───────────────────────────────────────────────────────────────────

    @staticmethod
    def _timezone() -> dict:
        """Times in the API are the Pi's local time; a phone in another time zone needs to know which one."""
        out = {"utc_offset": time.localtime().tm_gmtoff}
        name = os.path.realpath("/etc/localtime").replace("\\", "/").partition("zoneinfo/")[2]
        if name and not os.environ.get("TZ"):
            out["tz"] = name.removeprefix("posix/")
        return out

    def _host_info(self) -> dict:
        info = {"hostname": socket.gethostname(), "time": time.strftime("%Y-%m-%d %H:%M:%S"), **self._timezone()}
        try:
            import psutil
            info["uptime_s"] = int(time.time() - psutil.boot_time())
        except Exception:
            pass
        if not self._local_ip:
            self._local_ip = self._get_hostname()
        info["ip"] = self._local_ip
        return info

    @staticmethod
    def _fallback_stats() -> dict:
        """Basic stats when the utility module isn't running."""
        try:
            import psutil
            vm, disk = psutil.virtual_memory(), psutil.disk_usage("/")
            temp = 0.0
            try:
                temp = round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
            except Exception:
                pass
            return {
                "cpu_percent": psutil.cpu_percent(interval=None), "cpu_temp": temp,
                "ram_percent": vm.percent, "ram_used_mb": vm.used // 1048576,
                "ram_total_mb": vm.total // 1048576, "disk_percent": disk.percent,
                "disk_free_gb": round(disk.free / 1e9, 2),
            }
        except Exception:
            return {}

    def _api_status(self, perms: list[str] | None = None):
        mgr = self._manager
        if not mgr:
            return {"modules": {}, "available": [], "stats": self._fallback_stats(),
                    "advice": {}, "host": self._host_info()}
        modules = {}
        # Lightweight on purpose — get_status_info() of some modules shells out
        # (bluetoothctl, tailscale, systemctl) and this endpoint is polled every few seconds.
        for name, mod in list(mgr._loaded.items()):
            modules[name] = {"status":      mod.status.value,
                             "version":     mod.INFO.version,
                             "description": mod.INFO.description,
                             "config":      {"auto_start": bool(mod._config.get("auto_start"))}}
        stats, advice, clim = {}, {}, None
        if "utility" in mgr._loaded and mgr._loaded["utility"].status.value == "running":
            u      = mgr._loaded["utility"]
            stats  = u.get_stats()
            advice = u.get_throttle_advice()
            try:
                clim = u.get_climate()
            except Exception:
                clim = None
        if not stats:
            stats = self._fallback_stats()
        out = {"modules": modules, "available": mgr.available_modules(),
               "stats": stats, "advice": advice, "host": self._host_info(),
               "profile": mgr._config.get("core", "profile", default="lite"),
               "ui": mgr._config.get("ui", default={}) or {},
               "gateway": bool(self._config.get("gateway"))}
        broken = getattr(mgr._config, "broken", "")
        if broken and (perms is None or "config" in perms):
            out["config_broken"] = broken
        if clim and clim.get("enabled"):
            out["climate"] = clim
        cam = mgr._loaded.get("camera")
        if (cam and cam.status.value == "running" and perms is not None
                and "view_stream" in perms):
            out["camera"] = cam.live_state()
        ff = mgr._loaded.get("fishfeeder")
        if ff and perms is not None and "feeder" in perms:
            try:
                out["feeder"] = ff.get_state()
            except Exception:
                pass
        md = mgr._loaded.get("media")
        if (md and md.status.value == "running" and perms is not None
                and "modules" in perms):
            out["media"] = self._media_state(md)
        # auto-start flags for modules that aren't loaded
        for name in out["available"]:
            if name not in modules:
                cfg = mgr._config.get_module_config(name)
                out.setdefault("autostart", {})[name] = bool(cfg.get("auto_start"))
        return out

    def _media_cover(self, file: str):
        md = self._manager._loaded.get("media") if getattr(self, "_manager", None) else None
        if not md or md.status.value != "running":
            return None
        try:
            return md.get_cover(file)
        except Exception:
            return None

    @staticmethod
    def _media_state(md) -> dict:
        """Now-playing info for the dashboard widget (MPD, or Spotify Connect)."""
        try:
            st, cs = md.playback_status(), md.current_song()
        except Exception:
            st, cs = {"state": "offline"}, {}
        try:
            sp = md.spotify_state()
        except Exception:
            sp = {}
        if st.get("state") != "play" and sp.get("state") in ("play", "pause"):
            # hlasitost RPIcore (MPD + hardwarový mixer DAC) platí i pro Spotify – bez ní by
            # posuvník v aplikaci při Spotify ukazoval 0 a po puštění skákal zpátky
            try:
                vol = float(st.get("volume")) if str(st.get("volume", "")).lstrip("-").isdigit() \
                    else float(md._config.get("volume", 0))
            except (TypeError, ValueError):
                vol = None
            return {**sp, "source": "spotify", "radio": False, "pos": None, "qlen": None, "volume": vol}
        try:
            bt = md.bt_receiver_now_playing() if st.get("state") != "play" else {}
        except Exception:
            bt = {}
        if bt and sp.get("state") != "play":
            # a phone plays to the Pi over Bluetooth (AVRCP title, if the phone sends it)
            try:
                vol = float(md._config.get("volume", 0))
            except (TypeError, ValueError):
                vol = None
            return {"state": "pause" if bt.get("status") == "paused" else "play",
                    "source": "bluetooth", "title": bt.get("title") or bt.get("name", ""),
                    "artist": bt.get("artist", ""), "album": bt.get("album", ""),
                    "elapsed": bt.get("elapsed"), "duration": bt.get("duration"),
                    "client": bt.get("name", ""), "radio": False, "pos": None, "qlen": None,
                    "volume": vol}
        if st.get("state") == "offline":
            return {"state": "offline", "source": "mpd"}
        f = cs.get("file", "")
        name = f.rsplit("/", 1)[-1].rsplit(".", 1)[0] if f and "://" not in f else ""
        def _num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        return {
            "source":   "mpd",
            "state":    st.get("state", "stop"),
            "title":    cs.get("title") or name or cs.get("name") or f,
            "artist":   cs.get("artist") or (cs.get("name") if cs.get("title") else ""),
            "radio":    "://" in f,
            "elapsed":  _num(st.get("elapsed")),
            "duration": _num(st.get("duration") or cs.get("duration") or cs.get("time")),
            "volume":   _num(st.get("volume")),
            "pos":      int(st["song"]) if str(st.get("song", "")).isdigit() else None,
            "qlen":     int(st.get("playlistlength", 0) or 0),
            "file":     f if f and "://" not in f else None,
            "album":    cs.get("album") or "",
            "repeat":   st.get("repeat") == "1",
            "random":   st.get("random") == "1",
            "autoplay": bool(md._config.get("autoplay_library", True)),
        }

    def _api_logs(self, n, mod_filter):
        log_path = Path(LOG_FILE)
        if not log_path.exists():
            return {"lines": []}
        try:
            # read only the tail — the log can be several MB
            with open(log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - n * 400))
                lines = _ANSI.sub("", f.read().decode(errors="replace")).splitlines()[-n:]
            if mod_filter:
                lines = [l for l in lines if mod_filter.lower() in l.lower()]
            return {"lines": lines}
        except Exception as e:
            return {"lines": [], "error": why(e)}

    def _api_get_config(self, module):
        mgr = self._manager
        if not mgr: return {}
        cfg = mgr._config.get_module_config(module) or {}
        if module in mgr._loaded:
            cfg = mgr._loaded[module]._config   # includes runtime defaults
        return _redact(cfg)

    def _api_set_config(self, module, body):
        mgr = self._manager
        if not mgr: return {"ok": False, "error": "no manager"}
        if module == "webui" and {k.split(".")[0] for k in body} & {"password", "password_hash", "gateway_password_hash"}:
            return {"ok": False, "error": "Heslo měň přes Systém › Zabezpečení"}
        if module not in mgr.available_modules():
            return {"ok": False, "error": "Takový modul neexistuje"}
        body = {k: v for k, v in body.items() if v != "•••"}      # a password sent back unchanged
        try:
            mgr.check_config(module, body)                        # before any of it is stored
            for dotkey, val in body.items():
                parts = dotkey.split(".")
                mgr._config.set("modules", module, *parts, val)
                if module in mgr._loaded:
                    cfg = mgr._loaded[module]._config
                    for pp in parts[:-1]:
                        if not isinstance(cfg.get(pp), dict): cfg[pp] = {}
                        cfg = cfg[pp]
                    cfg[parts[-1]] = val
            mgr._config.save_user()
            if module in mgr._loaded:
                try:
                    mgr._loaded[module]._on_config_change(
                        {k.split(".")[0]: v for k, v in body.items()})
                except Exception as e:
                    self.log.warning("%s config hook: %s", module, e)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    def _api_module_action(self, body):
        mgr    = self._manager
        action = body.get("action", "")
        name   = body.get("module", "")
        if not mgr: return {"ok": False, "error": "no manager"}
        if name == "webui" and action in ("stop", "disable"):
            return {"ok": False, "error": "Web UI nejde vypnout z webu (odřízl bys se)."}
        try:
            if   action == "start":
                if name not in mgr._loaded: mgr.load(name)
                mgr.start(name)
            elif action == "stop":    mgr.stop(name)
            elif action == "restart":
                if name not in mgr._loaded: mgr.load(name)
                mgr.restart(name)
            elif action == "enable":  mgr.enable(name)
            elif action == "disable": mgr.disable(name)
            elif action == "autostart_on":
                mgr.set_autostart(name, True)
            elif action == "autostart_off":
                mgr.set_autostart(name, False)
            else: return {"ok": False, "error": f"unknown: {action}"}
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    def _api_module_methods(self, name: str) -> dict:
        import inspect
        mgr = self._manager
        if not mgr or name not in mgr._loaded:
            return {"ok": False, "error": f"Modul '{name}' není načtený"}
        mod, out = mgr._loaded[name], []
        for attr in sorted(dir(mod)):
            if attr.startswith("_") or attr in ("start", "stop", "restart", "load", "unload", "configure"):
                continue
            fn = getattr(mod, attr, None)
            if not callable(fn) or isinstance(fn, type):
                continue
            try:
                sig = str(inspect.signature(fn))
            except (TypeError, ValueError):
                sig = "(...)"
            doc = (inspect.getdoc(fn) or "").strip().split(chr(10))[0][:120]
            out.append({"name": attr, "sig": sig, "doc": doc})
        return {"ok": True, "methods": out}

    def _api_call(self, body):
        mgr    = self._manager
        module = str(body.get("module", ""))
        method = str(body.get("method", ""))
        args   = body.get("args",   []) or []
        kwargs = body.get("kwargs", {}) or {}
        if not mgr: return {"ok": False, "error": "no manager"}
        if module not in mgr._loaded:
            # a tunnel without an account needs no settings, and without them the module can't be started
            if module != "tunnel" or method not in ("quick_tunnel", "add_route", "remove_route"):
                return {"ok": False, "error": f"Modul '{module}' není načtený"}
            mgr.load(module)
        mod = mgr._loaded[module]
        if (method.startswith("_") or method in ("start", "stop", "restart", "load", "unload", "configure")
                or not callable(getattr(mod, method, None))):
            return {"ok": False, "error": f"Metoda '{method}' není dostupná"}
        try:
            result = getattr(mod, method)(*args, **kwargs)
            secret = module == "webui" or method in ("get_status_info", "get_config")
            return {"ok": True, "result": _redact(result) if secret else result}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    def _api_shell(self, body):
        cmd = str(body.get("cmd", "")).strip()
        if not cmd: return {"ok": False, "error": "empty"}
        try:
            # a group of its own, so that everything the command has started can be ended with it
            proc = subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
            late = False
            try:
                out, err = proc.communicate(timeout=num(body.get("timeout"), 60, 1, 900))
            except subprocess.TimeoutExpired:
                late = True
                self._end_group(proc, "SIGTERM")
                try:
                    out, err = proc.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    self._end_group(proc, "SIGKILL")
                    out, err = proc.communicate(timeout=3)
            res = {"ok": not late, "stdout": out[-200_000:], "stderr": err[-50_000:], "exit_code": proc.returncode}
            return {**res, "error": "Příkaz běžel příliš dlouho, proto byl ukončen"} if late else res
        except Exception as e:
            return {"ok": False, "error": why(e)}

    @staticmethod
    def _end_group(proc: subprocess.Popen, name: str) -> None:
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, getattr(signal, name))
            else:
                proc.kill()
        except ProcessLookupError:
            pass

    def _api_server_action(self, body):
        action = body.get("action", "")
        if action == "shutdown":
            threading.Thread(target=self._do_shutdown, daemon=True).start()
            return {"ok": True, "message": "Vypínám…"}
        elif action == "restart":
            threading.Thread(target=self._do_restart, daemon=True).start()
            return {"ok": True, "message": "Restartuji…"}
        return {"ok": False, "error": f"unknown: {action}"}

    _MYTAIL_KEYS = ("funnel", "lan", "exit")

    @staticmethod
    def _run_fixed(args: list[str], timeout: int) -> tuple[int, str]:
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
            return r.returncode, (r.stdout + r.stderr).strip()
        except FileNotFoundError:
            return 127, f"{args[0]} nenalezen"
        except subprocess.TimeoutExpired:
            return 124, "timeout"

    @staticmethod
    def _parse_mytail(text: str) -> dict | None:
        heads = ["Funnel", "LAN access", "Exit node"]
        idx = []
        for h in heads:
            m = re.search(r"(?m)^" + re.escape(h) + ":", text)
            if not m:
                return None
            idx.append(m.start())
        def sec(i):
            nxt = [x for x in idx if x > idx[i]]
            return text[idx[i]: min(nxt) if nxt else len(text)]
        return {"funnel": "funnel on" in sec(0).lower(), "lan": "ZAPNUT" in sec(1), "exit": "ZAPNUT" in sec(2)}

    def _api_system(self, body) -> dict:
        action = str(body.get("action", ""))
        if action in ("reboot", "poweroff"):
            def later():
                time.sleep(2)
                subprocess.Popen(["systemctl", action])
            threading.Thread(target=later, daemon=True).start()
            return {"ok": True, "message": "Restartuji RPi…" if action == "reboot" else "Vypínám RPi…"}
        if action in ("fan", "fan_on", "fan_off"):
            if action != "fan":
                code, out = self._run_fixed(["rpifan", action[4:]], 20)
                if code != 0:
                    return {"ok": False, "error": out or f"rpifan: {code}"}
            code, out = self._run_fixed(["rpifan", "status"], 20)
            if code != 0:
                return {"ok": False, "error": out or f"rpifan: {code}"}
            return {"ok": True, "on": bool(re.search(r"\b(on|manual)\b", out, re.I)), "text": out[:200]}
        if action in ("mytail", "mytail_set"):
            if action == "mytail_set":
                key = str(body.get("key", ""))
                if key not in self._MYTAIL_KEYS:
                    return {"ok": False, "error": "neznámý přepínač"}
                code, out = self._run_fixed(["mytail", key, "on" if body.get("on") else "off"], 60)
                if code != 0:
                    return {"ok": False, "error": out[-300:] or f"mytail: {code}"}
            code, out = self._run_fixed(["mytail", "status"], 30)
            st = self._parse_mytail(out) if code == 0 else None
            if st is None:
                return {"ok": False, "error": out[-300:] or "mytail nevrátil stav", "raw": out[-4000:]}
            return {"ok": True, **st, "raw": out[-4000:]}
        if action in ("usb", "usb_reset"):
            # scripts/reset_usb: --check = jen stav; --no-reboot = znovu načte ovladač DACu, když
            # je na USB, ale chybí zvuková karta (restart RPi nikdy – ten jde přes action=reboot).
            mode = "--check" if action == "usb" else "--no-reboot"
            code, out = self._run_fixed(["reset_usb", mode], 60)
            if code == 127:
                return {"ok": False, "error": "reset_usb na RPi chybí (sudo install -m 755 scripts/reset_usb /usr/local/bin/)"}
            text = re.sub(r"\x1b\[[0-9;]*m", "", out)
            state = {0: "ok", 1: "card_missing", 2: "no_device", 3: "feeding"}.get(code, "error")
            return {"ok": True, "state": state, "needs_reboot": state == "no_device",
                    "text": text[-3000:], "fixed": action == "usb_reset" and code == 0 and "Hotovo" in text}
        return {"ok": False, "error": f"unknown: {action}"}

    def _do_shutdown(self):
        """"Zastavit RPIcore": the unit has Restart=on-failure, so only an exit with an error brings it
        back, as the button promises. `systemctl stop rpicore` stops it for good."""
        time.sleep(1)
        self._stop_modules()
        os._exit(1)

    def _do_restart(self):
        import sys
        time.sleep(1)
        self._stop_modules()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def _stop_modules(self, limit: float = 40) -> None:
        """A module that hangs must not leave RPIcore half stopped, without the dashboard to try again."""
        if self._manager:
            t = threading.Thread(target=self._manager.stop_all, daemon=True, name="webui-stop-all")
            t.start(); t.join(limit)
            if t.is_alive():
                self.log.error("Some module hasn't stopped in %s s, going on without it", limit)

    def _cam(self):
        mgr = self._manager
        if not mgr or "camera" not in mgr._loaded:
            raise RuntimeError("Modul kamery neběží")
        return mgr._loaded["camera"]

    def _cam_call(self, method: str) -> dict:
        try:
            return {"ok": True, "path": getattr(self._cam(), method)()}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    def _api_camera_mode(self, body):
        try:
            cam  = self._cam()
            mode = body.get("mode", "")
            if mode == "toggle":
                return {"ok": True, "mode": cam.toggle_mode()}
            if mode in ("home", "away"):
                cam.set_mode(mode)
                return {"ok": True, "mode": mode}
            return {"ok": False, "error": f"invalid mode: {mode}"}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    # ── Wake-on-LAN ───────────────────────────────────────────────────────────

    _WOL_FILE = Path.home() / ".config/rpicore/wol_devices.json"

    @staticmethod
    def _clean_mac(mac: str) -> str | None:
        import re
        clean = re.sub(r"[:\-\s]", "", mac or "").upper()
        if len(clean) != 12 or not all(c in "0123456789ABCDEF" for c in clean):
            return None
        return ":".join(clean[i:i + 2] for i in range(0, 12, 2))

    def _api_wol(self, body):
        mac   = self._clean_mac(body.get("mac", ""))
        bcast = body.get("broadcast") or "255.255.255.255"
        port  = num(body.get("port"), 9 if body.get("port") in (None, "") else 0)
        if not mac:
            return {"ok": False, "error": f"Neplatná MAC: {body.get('mac', '')}"}
        if port != int(port) or not 1 <= port <= 65535:
            return {"ok": False, "error": "Port musí být číslo 1–65535"}
        if not self._is_ipv4(bcast):
            return {"ok": False, "error": "Broadcast zadej jako IP adresu, třeba 192.168.1.255"}
        try:
            pkt = bytes.fromhex("ff" * 6 + mac.replace(":", "") * 16)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.sendto(pkt, (str(bcast), int(port)))
            return {"ok": True, "message": f"WOL odesláno na {mac}"}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    @staticmethod
    def _is_ipv4(text) -> bool:
        try:
            return bool(ipaddress.IPv4Address(str(text)))
        except ValueError:
            return False

    def _api_wol_devices(self):
        try:
            p = self._WOL_FILE
            return {"devices": json.loads(p.read_text()) if p.exists() else []}
        except Exception:
            return {"devices": []}

    def _api_wol_devices_save(self, body):
        devices = self._api_wol_devices()["devices"]
        mac = self._clean_mac(body.get("mac", ""))
        if not mac:
            return {"ok": False, "error": "Neplatná MAC"}
        devices = [d for d in devices if self._clean_mac(d.get("mac", "")) != mac]
        if body.get("action", "save") == "save":
            if body.get("broadcast") and not self._is_ipv4(body["broadcast"]):
                return {"ok": False, "error": "Broadcast zadej jako IP adresu, třeba 192.168.1.255"}
            devices.append({"name": str(body.get("name") or mac)[:64], "mac": mac,
                            "broadcast": body.get("broadcast") or "255.255.255.255"})
        try:
            write_atomic(self._WOL_FILE, json.dumps(devices, indent=2))
            return {"ok": True, "devices": devices}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    # ── files (camera recordings / snapshots) ─────────────────────────────────

    def _media_dirs(self) -> tuple[Path, Path]:
        mgr      = self._manager
        rec_dir  = Path("~/recordings").expanduser()
        snap_dir = Path("~/snapshots").expanduser()
        if mgr and "camera" in mgr._loaded:
            cfg      = mgr._loaded["camera"]._config
            rec_dir  = Path(cfg.get("record_dir",  "~/recordings")).expanduser()
            snap_dir = Path(cfg.get("snapshot_dir", "~/snapshots")).expanduser()
        return rec_dir, snap_dir

    def _allowed_file(self, filepath: str) -> Path | None:
        """Only files directly inside the recordings/snapshots folders are reachable."""
        try:
            p = Path(filepath).resolve()
        except Exception:
            return None
        for base in self._media_dirs():
            try:
                if p.parent == base.resolve():
                    return p
            except Exception:
                continue
        return None

    def _api_list_files(self, folder: str) -> dict:
        rec_dir, snap_dir = self._media_dirs()
        base = snap_dir if folder == "snapshots" else rec_dir
        if not base.exists():
            return {"files": [], "folder": str(base)}
        files, entries = [], []
        try:
            for f in base.iterdir():
                if not f.name.startswith("."):
                    try:
                        s = f.stat()
                    except OSError:
                        continue                 # deleted just now
                    if stat.S_ISREG(s.st_mode):
                        entries.append((f, s))
        except OSError as e:
            return {"files": [], "folder": str(base), "error": why(e)}
        entries.sort(key=lambda x: x[1].st_mtime, reverse=True)
        total = 0
        for f, s in entries:
            total += s.st_size
            if len(files) < 500:
                files.append({"name": f.name, "path": str(f),
                              "size": s.st_size, "size_str": self._fmt_size(s.st_size),
                              "mtime": s.st_mtime, "ext": f.suffix.lower()})
        return {"files": files, "folder": str(base), "count": len(entries),
                "total_str": self._fmt_size(total)}

    def _api_download_file(self, handler, filepath: str, inline: bool = False, low: bool = False):
        p = self._allowed_file(filepath)
        if p is None:
            return handler._json({"ok": False, "error": "Přístup odepřen"}, 403)
        if not p.is_file():
            return handler._json({"ok": False, "error": "Soubor nenalezen"}, 404)
        mime, _ = mimetypes.guess_type(str(p))
        size = p.stat().st_size
        pieces = first = None
        if low and p.suffix.lower() == ".mkv":       # lower quality for phones on mobile data
            from rpicore.modules.camera.saver import low_clip
            pieces = low_clip(p)
            try:
                first = next(pieces, None)
            except TimeoutError:
                return handler._json({"ok": False, "error": "Právě se připravuje jiný záznam"}, 503)
            except OSError as e:                     # no ffmpeg → the original
                self.log.warning("Lower quality isn't available: %s", e)
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", mime or "application/octet-stream")
            if not first:
                handler.send_header("Content-Length", str(size))
            disp = "inline" if inline else "attachment"
            ascii_name = p.name.encode("ascii", "replace").decode().replace('"', "")
            handler.send_header("Content-Disposition",
                                f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(p.name)}")
            handler.end_headers()
            if first:                         # the size isn't known ahead; saver.CLIP_END marks the end
                handler.connection.settimeout(20)
                handler.wfile.write(first)
                for chunk in pieces:
                    handler.wfile.write(chunk)
                return
            with open(p, "rb") as f:          # stream — recordings can be hundreds of MB
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            if pieces:
                pieces.close()                # ends ffmpeg when the phone stopped listening

    def _api_delete_file(self, filepath: str) -> dict:
        p = self._allowed_file(filepath)
        if p is None:
            return {"ok": False, "error": "Přístup odepřen"}
        if not p.exists():
            return {"ok": False, "error": "Soubor nenalezen"}
        try:
            p.unlink()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": why(e)}

    @staticmethod
    def _fmt_size(n: float) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024: return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} TB"

    def _get_hostname(self) -> str:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close()
            return ip
        except Exception:
            return "localhost"

    def _pihole_serve_all(self) -> None:
        """Pi-hole v6 serves only "/" and /admin unless webserver.serve_all is
        on — the portal needs /rpicore-portal.js. Takes effect without restart."""
        import shutil
        if not shutil.which("pihole-FTL"):
            return
        try:
            cur = subprocess.run(["pihole-FTL", "--config", "webserver.serve_all"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            if cur != "true":
                subprocess.run(["pihole-FTL", "--config", "webserver.serve_all", "true"],
                               capture_output=True, text=True, timeout=10)
                self.log.info("Pi-hole webserver.serve_all enabled (portal script)")
        except Exception as exc:
            self.log.warning("Pi-hole serve_all: %s", exc)

    def _write_portal_icons(self, webroot: Path) -> None:
        dest = webroot / _PORTAL_ICON_DIR
        try:
            dest.mkdir(parents=True, exist_ok=True)
            for name in _PORTAL_ICONS:
                src = _ICON_DIR / name
                if src.is_file():
                    (dest / name).write_bytes(src.read_bytes())
                    (dest / name).chmod(0o644)
                (webroot / "admin/img/rpicore" / name).unlink(missing_ok=True)       # older versions
        except OSError as exc:
            self.log.warning("Portal icons: %s", exc)

    def _create_portal_page_if_missing(self) -> None:
        self.create_portal_page(overwrite=False)

    def refresh_portal_links(self) -> bool:
        """Rewrite the start page's link script; `mytail funnel on/off` calls it. True = RPIcore has its https port."""
        code, out = self._run_fixed(["tailscale", "serve", "status", "--json"], 10)
        try:
            https = code == 0 and any(k.endswith(":8443") for k in json.loads(out).get("Web") or {})
        except (ValueError, AttributeError):
            https = False
        js = _PORTAL_ROOT / "rpicore-portal.js"
        if js.parent.exists():
            js.write_text(_PORTAL_JS.format(port=self._config["port"], https=str(https).lower()))
        return https

    def create_portal_page(self, overwrite: bool = True) -> str:
        """Write portal page to /var/www/html/index.html (Pi-hole's lighttpd web root)."""
        pi_ip  = self._get_hostname()
        html   = _portal_html(pi_ip, f"http://{pi_ip}:{self._config['port']}/rpicore", f"https://{pi_ip}/admin/",
                              str(self._config.get("wled_url") or "").strip())
        i18n_js = _i18n_file(html)
        html = html.replace("<!--I18N-->", '<script src="/rpicore-i18n.js"></script>' if i18n_js else "")
        dest   = _PORTAL_ROOT / "index.html"
        try:
            if not dest.parent.exists():
                return ""          # no web server installed — nothing to do
            # icons + link script are refreshed on every start, the page only on request
            self._write_portal_icons(dest.parent)
            self.refresh_portal_links()
            (dest.parent / "rpicore-i18n.js").write_text(i18n_js, encoding="utf-8")
            self._pihole_serve_all()
            # starší vygenerovanou stránku (bez „v6“) při startu nahradit novou verzí
            if not overwrite and dest.exists() and "rpicore-portal v7" in dest.read_text(errors="replace"):
                return str(dest)
            if not overwrite and dest.exists() and "rpicore-portal" not in dest.read_text(errors="replace"):
                return str(dest)          # cizí stránka – nepřepisovat
            dest.write_text(html, encoding="utf-8")
            self.log.info("Portal page written → %s", dest)
            return str(dest)
        except PermissionError:
            self.log.warning("No permission to write %s (needs root)", dest)
            return ""
        except Exception as e:
            self.log.warning("Portal page error: %s", e)
            return ""

    def get_status_info(self):
        base = super().get_status_info()
        base["config"] = _redact(base["config"])
        base["url"] = f"http://localhost:{self._config['port']}/rpicore"
        return base
