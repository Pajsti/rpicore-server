"""
Media Module v0.6.0
===================
- MPD audio player (local files, playlists)
- Internet radio
- Spotify Connect (librespot)
- USB DAC support (ALSA hw device)
- Bluetooth speaker (pipewire or bluealsa)
- Reliable BT pairing via step-by-step bluetoothctl
- Bluetooth receiver: phones play to the Pi like to a BT speaker (bt_receiver.py)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from rpicore.modules.base import BaseModule, ModuleInfo, deep_merge, num
from rpicore.modules.media.bt_receiver import RECEIVER_DEFAULTS, BtReceiverMixin

DEFAULTS: dict[str, Any] = {
    # Když dohraje poslední písnička fronty, pokračovat další písničkou z celé knihovny
    # (fronta tak může zůstat prázdná – klik na písničku pustí jen ji).
    "autoplay_library": True,
    "mpd": {
        "enabled":      True,
        "host":         "localhost",
        "port":         6600,
        "music_dir":    "~/Music",
        "playlist_dir": "~/Music/playlists",
        "conf_path":    "/etc/mpd.conf",
    },
    "spotify": {
        "enabled":  False,
        "name":     "RPIcore",
        "bitrate":  320,
        "backend":  "alsa",
        "binary":   "librespot",
        # "official" = librespot from raspotify; "mix" = unofficial build with Spotify Mix
        # transitions (librespot fork, github.com/ArviFoxy/librespot feat/spotify-mix-transitions).
        "engine":     "official",
        "mix_mode":   "auto",          # off | auto (mixed playlists) | force-auto (any playlist)
        "mix_binary": "/usr/local/lib/rpicore/librespot-mix",
        # "soloist" = official Spotify Soloist (developer.spotify.com/documentation/soloist).
        # Needs a personal API key (Spotify for Developers › Spotify Soloist API Key, Premium).
        "soloist": {
            "binary":  "/usr/local/lib/rpicore/soloist",
            "api_key": "",
            "ws_port": 47290,          # local WebSocket API (now-playing info), 127.0.0.1 only
            "cache_mb": 200,
            "key_stored": False,       # key saved in Soloist's data dir (setup-api-key) → not on the cmdline
            "volume": None,            # last Soloist volume, passed as --initial-volume (its default is 40)
        },
    },
    "radio_stations": [
        {"name": "Radio Paradise", "url": "http://stream.radioparadise.com/mp3-128"},
        {"name": "Radiožurnál",    "url": "https://rozhlas.stream/radiozurnal_mp3_128.mp3"},
        {"name": "Vltava",         "url": "https://rozhlas.stream/vltava_mp3_128.mp3"},
    ],
    "volume": 80,
    "usb_dac": {
        "enabled":     False,
        "card":        "",
        "device":      0,
        "mixer":       "",
        "buffer_time": 0,
        "period_time": 0,
    },
    "cast_receiver": {
        "enabled":  False,
        "name":     "RPIcore Speaker",
        "port":     8097,        # go2rtc web port
    },
        "bluetooth": {
        "enabled":            False,
        "mac":                "",
        "auto_connect":       True,
        "backend":            "pipewire",   # pipewire | bluealsa
        "sink_name":          "",
        "reconnect_interval": 30,
        # The Pi as a Bluetooth speaker for phones (A2DP sink). Off while the speaker above
        # is connected (one radio on the Pi Zero for Wi-Fi + both Bluetooth links).
        "receiver":           dict(RECEIVER_DEFAULTS),
    },
}


# ── Minimal MPD TCP client ────────────────────────────────────────────────────

_CONTROL = re.compile(r"[\x00\r\n]")      # ends a command of the MPD protocol

# a part of MPD's answer → what the user reads instead of it
_MPD_ERRORS = (
    ("outputs are disabled",   "Zvukový výstup teď není dostupný (odpojený reproduktor nebo DAC)"),
    ("not playing",            "Teď nic nehraje"),
    ("bad song index",         "Tahle skladba už ve frontě není"),
    ("no such directory",      "Soubor v knihovně není, zkus ji přeskenovat"),
    ("no such song",           "Soubor v knihovně není, zkus ji přeskenovat"),
    ("no such playlist",       "Takový playlist neexistuje"),
    ("unsupported uri scheme", "Takovou adresu přehrávač neumí"),
)


class MPDError(RuntimeError):
    """MPD refused a command: the text is for the user, .raw is what MPD answered."""
    def __init__(self, raw: str):
        self.raw = raw
        super().__init__(next((text for part, text in _MPD_ERRORS if part in raw.lower()), f"MPD: {raw}"))


class _MPDClient:
    def __init__(self, host="localhost", port=6600, timeout=5.0):
        self.host    = host
        self.port    = port
        self.timeout = timeout
        self._sock   = None

    def connect(self):
        self.disconnect()
        self._sock = socket.create_connection(
            (self.host, self.port), timeout=self.timeout
        )
        self._readline()   # OK MPD x.y.z

    def disconnect(self):
        if self._sock:
            try: self._sock.close()
            except Exception: pass
            self._sock = None

    def _send(self, cmd):
        # one line = one command; only add_many sends more
        if _CONTROL.search(cmd) and not cmd.startswith("command_list_begin\n"):
            raise ValueError("invalid character in an MPD command")
        if not self._sock:
            self.connect()
        self._sock.sendall((cmd + "\n").encode())
        lines = []
        while True:
            line = self._readline()
            if line.startswith("OK"):    break
            if line.startswith("ACK"):   raise MPDError(line)
            lines.append(line)
        return lines

    def _readline(self):
        buf = b""
        while not buf.endswith(b"\n"):
            c = self._sock.recv(1)
            if not c:
                # MPD closed the idle connection — without this _send() looped forever
                self.disconnect()
                raise ConnectionError("MPD connection closed")
            buf += c
        return buf.decode(errors="replace").rstrip("\n")

    def _parse(self, lines):
        r = {}
        for l in lines:
            if ": " in l:
                k, v = l.split(": ", 1)
                r[k.lower()] = v
        return r

    def status(self):        return self._parse(self._send("status"))
    def currentsong(self):   return self._parse(self._send("currentsong"))
    def play(self, pos=None):self._send(f"play {pos}" if pos is not None else "play")
    def pause(self, s=1):    self._send(f"pause {s}")
    def stop(self):          self._send("stop")
    def next(self):          self._send("next")
    def previous(self):      self._send("previous")
    def setvol(self, v):     self._send(f"setvol {max(0, min(100, int(v)))}")
    def clear(self):         self._send("clear")
    def delete(self, pos):   self._send(f"delete {int(pos)}")
    def delete_range(self, start, end): self._send(f"delete {int(start)}:{int(end)}")
    def playlistinfo(self):
        items, cur = [], {}
        for l in self._send("playlistinfo"):
            if ": " not in l:
                continue
            k, v = l.split(": ", 1)
            k = k.lower()
            if k == "file" and cur:
                items.append(cur); cur = {}
            cur[k] = v
        if cur: items.append(cur)
        return items
    def add_many(self, uris):
        """Add many URIs in one round-trip (command list)."""
        if not uris:
            return
        self._send("command_list_begin\n"
                   + "\n".join(f'add "{self._q(u)}"' for u in uris)
                   + "\ncommand_list_end")
    @staticmethod
    def _q(v):
        if _CONTROL.search(str(v)):          # a new line would start another MPD command
            raise ValueError("invalid character in a path")
        return str(v).replace("\\", "\\\\").replace('"', '\\"')
    def add(self, uri):      self._send(f'add "{self._q(uri)}"')
    def load(self, pl):      self._send(f'load "{self._q(pl)}"')
    def update(self):        self._send("update")
    def repeat(self, s):     self._send(f"repeat {s}")
    def random(self, s):     self._send(f"random {s}")
    def seek(self, s):       self._send(f"seekcur {s}")
    def outputs(self):
        lines = self._send("outputs")
        result, cur = [], {}
        for l in lines:
            if l.startswith("outputid"):
                if cur: result.append(cur)
                cur = {}
            if ": " in l:
                k, v = l.split(": ", 1)
                cur[k.lower()] = v
        if cur: result.append(cur)
        return result
    def enableoutput(self, oid): self._send(f"enableoutput {oid}")
    def listplaylists(self):
        return [l.split(": ", 1)[1] for l in self._send("listplaylists")
                if l.startswith("playlist:")]
    def listall(self):
        """All song files in the MPD database (relative URIs)."""
        return [l.split(": ", 1)[1] for l in self._send("listall") if l.startswith("file: ")]

    def lsinfo(self, path=""):
        lines = self._send(f'lsinfo "{self._q(path)}"')
        items, cur = [], {}
        for l in lines:
            if ": " in l:
                k, v = l.split(": ", 1)
                if k.lower() in ("file", "directory", "playlist") and cur:
                    items.append(cur); cur = {}
                cur[k.lower()] = v
        if cur: items.append(cur)
        return items


class _NoMPD:
    """Stands in for the client while MPD is switched off: false, and any use of it says why."""
    def __bool__(self):
        return False

    def __getattr__(self, name):
        raise RuntimeError("Přehrávač MPD je vypnutý")


# ── Module ────────────────────────────────────────────────────────────────────

class MediaModule(BtReceiverMixin, BaseModule):
    INFO = ModuleInfo(
        name="media",
        version="0.6.0",
        description="MPD + USB DAC + Bluetooth speaker + radio + Spotify",
        requires_packages=["mpd", "alsa-utils", "bluez", "bluez-tools"],
    )
    LIMITS = {
        "volume":             ("Hlasitost", 0, 100),
        "mpd.port":           ("Port MPD", 1, 65535),
        "cast_receiver.port": ("Port přijímače", 1, 65535),
    }

    def check_config(self, changed):
        self._check_mac(changed.get("bluetooth.mac"))
        self._check_port(changed.get("mpd.port"))
        folder = changed.get("mpd.music_dir")
        if folder and folder != self._config["mpd"].get("music_dir") and not Path(folder).expanduser().is_dir():
            raise ValueError("Složka s hudbou neexistuje")

    @staticmethod
    def _check_mac(mac):
        if mac and not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", str(mac).strip()):
            raise ValueError("MAC adresu zadej jako AA:BB:CC:DD:EE:FF")

    def __init__(self, config, event_bus):
        super().__init__(deep_merge(DEFAULTS, config), event_bus)
        # Hlasitost se nastavuje hned, ale na SD kartu se ukládá až po chvíli klidu (držení tlačítka
        # hlasitosti v appce = desítky volání → jinak desítky zápisů configu).
        self._persist_timers: dict[str, threading.Timer] = {}
        self._persist_lock = threading.Lock()

        self._mpd: _MPDClient | _NoMPD = _NoMPD()
        self._mpd_ready = False
        self._mpd_lock = threading.RLock()   # watcher thread + API calls share one socket
        self._go2rtc_proc = None
        self._spotify_proc = None
        self._stop_event   = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_song    = ""
        self._bt_connected = False
        self._bt_wanted = True               # False after "Odpojit": don't connect the speaker again by itself
        self._active_output = "default"
        self._rx_init()

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self):
        self._stop_event.clear()
        self._bt_wanted = True
        self._resolve_audio_output()

        if self._config["mpd"]["enabled"]:
            self._ensure_mpd_conf()
            self._start_mpd_daemon()
            self._mpd = _MPDClient(self._config["mpd"]["host"], self._config["mpd"]["port"])
            self._mpd_ready = False
            for _ in range(5):             # MPD may take a moment to start
                if self._mpd_setup():
                    break
                time.sleep(1)
            else:                          # with a big library or a slow card even longer
                self.log.warning("MPD doesn't answer yet, trying again in the background")

            t = threading.Thread(target=self._watch_playback,
                                 daemon=True, name="media-watch")
            t.start(); self._threads.append(t)

        if self._config["bluetooth"]["auto_connect"]:
            t = threading.Thread(target=self._bt_reconnect_loop,
                                 daemon=True, name="media-bt")
            t.start(); self._threads.append(t)

        self._rx_start()

        if self._config["spotify"]["enabled"]:
            self._start_spotify()
        if self._config.get("cast_receiver", {}).get("enabled"):
            self._start_cast_receiver()

        if self._active_output == "bluetooth":
            # WirePlumber needs a moment to create the speaker's sink
            threading.Timer(6, self._apply_bt_volume).start()

        self.log.info("Media module started")

    def _mpd_setup(self) -> bool:
        """Connect and give MPD what it needs: outputs on and our volume. False = it doesn't answer (yet)."""
        try:
            with self._mpd_lock:
                self._mpd.connect()
        except OSError:
            return False
        self._mpd_ready = True
        try:
            self._cmd(self._ensure_outputs)
            self._cmd(self._mpd.setvol, self._config["volume"])
            self.log.info("MPD connected (output: %s)", self._active_output)
            self._restore_dac_volume_later()
        except Exception as e:
            self.log.warning("MPD setup warning: %s", e)
        return True

    def _persist_later(self, key: str, delay: float = 2.0) -> None:
        """Uloží klíč configu, až [delay] s nepřijde další změna (RAM hned, SD karta jednou)."""
        with self._persist_lock:
            old = self._persist_timers.pop(key, None)
            if old:
                old.cancel()
            t = threading.Timer(delay, self._persist_due, args=(key,))
            t.daemon = True
            self._persist_timers[key] = t
            t.start()

    def _persist_due(self, key: str) -> None:
        with self._persist_lock:
            self._persist_timers.pop(key, None)
        self._persist(key)

    def _flush_persist(self) -> None:
        with self._persist_lock:
            pending = list(self._persist_timers.items())
            self._persist_timers.clear()
        for key, t in pending:
            t.cancel()
            self._persist(key)

    def stop(self):
        self._flush_persist()          # neuložená hlasitost nesmí při restartu zmizet
        self._stop_event.set()
        self._rx_stop()
        if self._mpd:
            try: self._mpd.stop(); self._mpd.disconnect()
            except Exception: pass
        for proc in (self._spotify_proc, getattr(self, "_spotify_sink", None)):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
        self._spotify_proc = None
        self._spotify_sink = None
        self._stop_cast_receiver()
        for t in self._threads:
            t.join(timeout=2)
        self._threads.clear()
        self.log.info("Media module stopped")

    # ── audio output resolution ───────────────────────────────────────────────

    def _resolve_audio_output(self):
        bt  = self._config["bluetooth"]
        dac = self._config["usb_dac"]

        if bt["enabled"] and bt.get("mac"):
            connected = self._bt_connect_silent(bt["mac"])
            # With PipeWire, MPD plays into the session's default sink: the
            # speaker while it is connected, the other sink (USB adapter)
            # otherwise. So a speaker switched on later still gets the music.
            if connected or bt.get("backend", "pipewire") == "pipewire":
                self._active_output = "bluetooth"
                self.log.info("Audio output: Bluetooth (%s)%s", bt["mac"],
                              "" if connected else " via PipeWire — speaker not connected yet")
                return

        if dac["enabled"]:
            card = self._find_usb_dac_card(dac.get("card", ""))
            if card is not None:
                dac["_resolved_card"] = card
                self._active_output = "usb_dac"
                self.log.info("Audio output: USB DAC (card %s)", card)
                return
            else:
                self.log.warning("USB DAC enabled but no matching card found")

        self._active_output = "default"
        self.log.info("Audio output: ALSA default")

    # ── USB DAC ───────────────────────────────────────────────────────────────

    def _find_usb_dac_card(self, hint: str) -> str | None:
        try:
            out = subprocess.check_output(["aplay", "-l"], text=True,
                                          stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            return None
        for line in out.splitlines():
            m = re.match(r"card (\d+):([^[]+)\[([^\]]+)\]", line)
            if not m: continue
            idx, short, full = m.group(1), m.group(2).strip(), m.group(3).strip()
            searchable = (short + " " + full).lower()
            if hint:
                if hint.lower() in searchable: return idx
            elif "usb" in searchable:
                return idx
        return None

    def list_audio_cards(self) -> list[dict]:
        try:
            out = subprocess.check_output(["aplay", "-l"], text=True,
                                          stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            return []
        cards = []
        for line in out.splitlines():
            m = re.match(r"card (\d+):([^[]+)\[([^\]]+)\]", line)
            if m:
                cards.append({
                    "index": m.group(1),
                    "short": m.group(2).strip(),
                    "name":  m.group(3).strip(),
                    "usb":   "usb" in (m.group(2) + m.group(3)).lower(),
                })
        return cards

    def _usb_dac_mixer_name(self) -> str:
        name = self._config["usb_dac"].get("mixer", "")
        if name: return name
        card = self._config["usb_dac"].get("_resolved_card", "")
        if not card: return "PCM"
        try:
            out = subprocess.check_output(
                ["amixer", "-c", card, "scontrols"], text=True,
                stderr=subprocess.DEVNULL
            )
            for line in out.splitlines():
                m = re.search(r"'([^']+)'", line)
                if m: return m.group(1)
        except Exception:
            pass
        return "PCM"

    # ── Bluetooth — reliable step-by-step ────────────────────────────────────

    def _btctl(self, cmd: str, timeout: int = 10) -> str:
        """Run a single bluetoothctl command and return output."""
        try:
            r = subprocess.run(
                ["bluetoothctl", "--", *cmd.split()],
                capture_output=True, text=True, timeout=timeout
            )
            return r.stdout + r.stderr
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return ""

    def _bt_connect_silent(self, mac: str) -> bool:
        """Try connecting without raising — used during startup."""
        out = self._btctl(f"connect {mac}", timeout=15)
        ok  = any(phrase in out for phrase in [
            "Connection successful",
            "Connected: yes",
            "org.bluez.MediaTransport",
            "Already connected",
        ])
        if ok:
            self._bt_connected = True
        return ok

    def _bt_is_connected(self, mac: str) -> bool:
        out = self._btctl(f"info {mac}", timeout=5)
        if "Connected: yes" in out:
            return True
        # secondary check via pactl for pipewire
        if self._config["bluetooth"].get("backend") == "pipewire":
            mac_u = mac.replace(":", "_")
            try:
                r = subprocess.run(["pactl", "list", "short", "sinks"],
                                   capture_output=True, text=True, timeout=3)
                if mac_u.lower() in r.stdout.lower():
                    return True
            except Exception:
                pass
        return False

    def bt_scan(self, duration: int = 8) -> list[dict]:
        """Scan for nearby Bluetooth devices. Returns [{mac, name}]."""
        if not shutil.which("bluetoothctl"):
            raise RuntimeError("bluetoothctl not found — install bluez")

        self.log.info("BT scan for %ds…", duration)

        # Use a single bluetoothctl session with proper timing
        proc = subprocess.Popen(
            ["bluetoothctl"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1
        )

        output_lines = []

        def _reader():
            for line in proc.stdout:
                output_lines.append(line)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()

        try:
            proc.stdin.write("power on\n"); proc.stdin.flush(); time.sleep(1)
            proc.stdin.write("agent on\n"); proc.stdin.flush(); time.sleep(0.3)
            proc.stdin.write("scan on\n");  proc.stdin.flush(); time.sleep(duration)
            proc.stdin.write("devices\n");  proc.stdin.flush(); time.sleep(1)
            proc.stdin.write("scan off\n"); proc.stdin.flush(); time.sleep(0.3)
            proc.stdin.write("quit\n");     proc.stdin.flush()
        except BrokenPipeError:
            pass

        try: proc.wait(timeout=3)
        except subprocess.TimeoutExpired: proc.kill()
        t.join(timeout=2)

        # bluetoothctl first reports "[NEW] Device <mac> <mac-with-dashes>" and only
        # later "[CHG] Device <mac> Name: <real name>" — keep the best name seen.
        mac_like = re.compile(r"^([0-9A-Fa-f]{2}[-:]){5}[0-9A-Fa-f]{2}$")
        devices: dict[str, str] = {}
        for raw in "".join(output_lines).splitlines():
            line = re.sub(r"\x1b\[[0-9;]*m|\r", "", raw)  # strip ANSI colours
            m = re.search(r"Device\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s*(.*)$", line)
            if not m:
                continue
            mac, rest = m.group(1).upper(), m.group(2).strip()
            if "[DEL]" in line:
                continue
            devices.setdefault(mac, "")
            prop = re.match(r"^(Name|Alias):\s*(.*)$", rest)
            if prop:
                rest = prop.group(2).strip()
            elif "[CHG]" in line:
                continue              # RSSI is nil, ManufacturerData … — not a name
            if rest and not mac_like.match(rest):
                devices[mac] = rest

        result = sorted(({"mac": m, "name": n} for m, n in devices.items()),
                        key=lambda d: (not d["name"], d["name"].lower()))
        self.log.info("BT scan found %d devices (%d named)",
                      len(result), sum(1 for d in result if d["name"]))
        return result

    def bt_pair(self, mac: str) -> dict:
        """
        Reliable BT pairing — mirrors the working manual flow:
        pair → trust → restart wireplumber → connect
        Returns {ok, steps}
        """
        mac = mac.upper()
        steps = []

        def step(name, cmd, timeout=15, expect=None):
            out = self._btctl(cmd, timeout=timeout)
            ok = True
            if expect:
                ok = any(e.lower() in out.lower() for e in expect)
            steps.append({"step": name, "ok": ok, "output": out[:200]})
            self.log.info("BT %s: %s — %s", name, "OK" if ok else "FAIL", out[:80])
            return ok, out

        # 1. power on + agent
        self._btctl("power on", timeout=5)
        self._btctl("agent on", timeout=5)
        self._btctl("default-agent", timeout=5)

        # 2. scan briefly if device not known
        if not self._device_known(mac):
            self.log.info("Scanning to discover device %s…", mac)
            proc = subprocess.Popen(
                ["bluetoothctl"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True
            )
            try:
                proc.stdin.write("scan on\n"); proc.stdin.flush()
                time.sleep(8)
                proc.stdin.write("scan off\nquit\n"); proc.stdin.flush()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

        # 3. pair
        ok_pair, _ = step("Pair", f"pair {mac}", timeout=20,
             expect=["Pairing successful", "already paired", "Already Paired"])

        # 4. trust
        step("Trust", f"trust {mac}", timeout=10,
             expect=["trust succeeded", "Changing", "trusted"])

        # 5. restart wireplumber — THIS is the key fix
        #    wireplumber must be restarted after pairing so it loads A2DP profile
        self.log.info("Restarting wireplumber to load A2DP profile…")
        steps.append({"step": "Restart wireplumber", "ok": True, "output": ""})
        try:
            ok, out = self._wp_restart()
            steps[-1]["ok"], steps[-1]["output"] = ok, out[:200]
            time.sleep(3)  # wait for wireplumber to load BT profiles
        except Exception as exc:
            self.log.warning("wireplumber restart: %s", exc)
            steps[-1]["ok"] = False
            steps[-1]["output"] = str(exc)

        # 6. connect
        ok_conn, _ = step("Connect", f"connect {mac}", timeout=20,
                  expect=["Connection successful", "already connected",
                          "Connected", "org.bluez.MediaTransport"])

        if ok_conn:
            self._config["bluetooth"]["mac"]     = mac
            self._config["bluetooth"]["enabled"] = True
            self._bt_connected = self._bt_wanted = True
            self._persist("bluetooth")
            self.log.info("BT paired + connected: %s", mac)
        else:
            self.log.warning("BT connect failed for %s — try manually: bluetoothctl connect %s", mac, mac)

        if self._rx_cfg()["enabled"]:
            self._rx_start_agent()     # bluetoothctl's own agent above replaced it as default
        return {"ok": ok_conn, "mac": mac, "steps": steps}

    def _wp_restart(self) -> tuple[bool, str]:
        """Restart WirePlumber in the desktop user's session (rpicore runs as root)."""
        import pwd
        uid = self._get_uid()
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            return False, f"no user with uid {uid}"
        try:
            r = subprocess.run(
                ["runuser", "-u", user, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
                 f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
                 "systemctl", "--user", "restart", "wireplumber"],
                timeout=15, capture_output=True, text=True)
            return r.returncode == 0, (r.stderr or r.stdout).strip()
        except Exception as exc:
            return False, str(exc)

    def _get_uid(self) -> int:
        """Get UID of the actual logged-in user (not root)."""
        import pwd
        user = __import__("os").environ.get("RPICORE_USER", "")
        if not user:
            # fallback: find first non-root user with running session
            try:
                out = subprocess.check_output(["who"], text=True)
                for line in out.splitlines():
                    u = line.split()[0]
                    if u != "root":
                        return pwd.getpwnam(u).pw_uid
            except Exception:
                pass
        try:
            return pwd.getpwnam(user).pw_uid if user else 1000
        except Exception:
            return 1000

    def _device_known(self, mac: str) -> bool:
        out = self._btctl(f"info {mac}", timeout=5)
        return "Device" in out and "not available" not in out

    def bt_connect(self, mac: str | None = None) -> bool:
        cfg = self._config["bluetooth"]
        mac = (mac or cfg.get("mac", "")).strip().upper()
        if not mac:
            raise ValueError("Zadej MAC adresu reproduktoru")
        self._check_mac(mac)
        # restart wireplumber first to ensure A2DP profile is loaded
        try:
            self._wp_restart()
            time.sleep(2)
        except Exception as exc:
            self.log.debug("wireplumber restart: %s", exc)
        if not self._bt_connect_silent(mac):
            return False                    # the speaker used until now stays chosen
        self._bt_wanted = True
        if (cfg.get("mac"), cfg.get("enabled")) != (mac, True):
            cfg.update(mac=mac, enabled=True)
            self._persist("bluetooth")
        return True

    def bt_disconnect(self) -> None:
        self._bt_wanted = False             # until the next connecting or start of the module
        mac = self._config["bluetooth"].get("mac", "")
        if mac:
            self._btctl(f"disconnect {mac}", timeout=10)
            self._bt_connected = False

    def bt_status(self) -> dict:
        mac = self._config["bluetooth"].get("mac", "")
        connected = self._bt_is_connected(mac) if mac else False
        self._bt_connected = connected
        # get device name if possible
        name = ""
        if mac:
            try:
                out = self._btctl(f"info {mac}", timeout=3)
                m = re.search(r"Name: (.+)", out)
                if m: name = m.group(1).strip()
            except Exception:
                pass
        return {
            "mac":       mac,
            "name":      name,
            "connected": connected,
            "backend":   self._config["bluetooth"].get("backend", "pipewire"),
            "enabled":   self._config["bluetooth"].get("enabled", False),
        }

    def _bt_reconnect_loop(self):
        while not self._stop_event.is_set():
            cfg = self._config["bluetooth"]         # the speaker can change while the module runs
            mac = cfg.get("mac", "")
            if mac and cfg.get("enabled") and self._bt_wanted and not self._bt_is_connected(mac):
                self._bt_connected = False
                self.log.debug("BT not connected — retrying %s", mac)
                if self._bt_connect_silent(mac):
                    if not self._bt_wanted or cfg.get("mac") != mac:     # changed by the user in the meantime
                        self._btctl(f"disconnect {mac}", timeout=10)
                        self._bt_connected = False
                    else:
                        self._stop_event.wait(5)
                        self._apply_bt_volume()
            self._stop_event.wait(num(cfg.get("reconnect_interval"), 30, lo=5))

    # ── pipewire sink detection ───────────────────────────────────────────────

    def _pw_find_bt_sink(self, mac: str) -> str:
        """Find pipewire sink name for a given BT MAC."""
        mac_u = mac.replace(":", "_")
        # try pw-cli
        for cmd in [["pw-cli", "ls", "Node"], ["pactl", "list", "short", "sinks"]]:
            try:
                out = subprocess.check_output(cmd, text=True,
                                              stderr=subprocess.DEVNULL)
                for line in out.splitlines():
                    if mac_u.lower() in line.lower():
                        # extract sink name
                        m = re.search(r'(bluez[_\w.]+)', line.lower())
                        if m: return m.group(1)
            except Exception:
                continue
        # fallback: standard pipewire BT sink naming
        return f"bluez_sink.{mac_u}.a2dp_sink"

    # ── MPD config generation ─────────────────────────────────────────────────

    def _ensure_mpd_conf(self):
        cfg   = self._config["mpd"]
        music = str(Path(cfg["music_dir"]).expanduser())
        pldir = str(Path(cfg["playlist_dir"]).expanduser())
        Path(music).mkdir(parents=True, exist_ok=True)
        Path(pldir).mkdir(parents=True, exist_ok=True)

        db_dir = Path.home() / ".local/share/rpicore/mpd"
        db_dir.mkdir(parents=True, exist_ok=True)

        ao_block = self._build_audio_output_block()

        pid_file   = str(db_dir / "mpd.pid")
        state_file = str(db_dir / "mpd.state")
        conf = (
            f'music_directory    "{music}"\n'
            f'playlist_directory "{pldir}"\n'
            f'db_file            "{db_dir}/tag_cache"\n'
            f'log_file           "{db_dir}/mpd.log"\n'
            f'pid_file           "{pid_file}"\n'
            f'state_file         "{state_file}"\n'
            f'bind_to_address    "127.0.0.1"\n'
            f'port               "{cfg["port"]}"\n'
            'input {\n'
            '    plugin "curl"\n'
            '}\n'
            f"\n{ao_block}\n"
        )

        # try system conf, fallback to user conf
        for conf_path in [Path(cfg["conf_path"]),
                          Path.home() / ".config/mpd/mpd.conf"]:
            try:
                conf_path.parent.mkdir(parents=True, exist_ok=True)
                conf_path.write_text(conf)
                self.log.info("MPD conf → %s", conf_path)
                break
            except PermissionError:
                continue

    def _build_audio_output_block(self) -> str:
        bt  = self._config["bluetooth"]
        dac = self._config["usb_dac"]

        if self._active_output == "bluetooth":
            backend = bt.get("backend", "pipewire")
            mac     = bt.get("mac", "")

            if backend == "pipewire":
                # MPD runs as a system service, PipeWire runs in the user's
                # session. MPD's "pipewire" output can't find that session, so
                # go through the user's pipewire-pulse socket instead. Without
                # an explicit sink PipeWire plays on the default sink, which
                # switches to the speaker when it connects.
                uid  = self._get_uid()
                sink = bt.get("sink_name", "")
                return (
                    "audio_output {\n"
                    '    type   "pulse"\n'
                    '    name   "Bluetooth (PipeWire)"\n'
                    f'    server "unix:/run/user/{uid}/pulse/native"\n'
                    + (f'    sink   "{sink}"\n' if sink else "")
                    + "}"
                )
            else:
                # bluealsa ALSA device
                device = f"bluealsa:PROFILE=a2dp:DEV={mac}"
                return self._alsa_block("Bluetooth (bluealsa)", device,
                                        mixer_type="disabled")

        elif self._active_output == "usb_dac":
            card  = dac.get("_resolved_card", "1")
            dev   = dac.get("device", 0)
            mixer = self._usb_dac_mixer_name()
            buf   = dac.get("buffer_time", 0)
            per   = dac.get("period_time", 0)
            return self._alsa_block("USB DAC", f"hw:{card},{dev}",
                                    mixer_control=mixer,
                                    buffer_time=buf, period_time=per)
        else:
            # Default — let MPD pick best available output
            # Use "default" ALSA device which works everywhere
            return (
                "audio_output {\n"
                '    type         "alsa"\n'
                '    name         "Default"\n'
                '    device       "default"\n'
                '    mixer_type   "software"\n'
                "}"
            )

    def _alsa_block(self, name, device, mixer_type="software",
                    mixer_control="", buffer_time=0, period_time=0) -> str:
        lines = [
            "audio_output {",
            '    type         "alsa"',
            f'    name         "{name}"',
            f'    device       "{device}"',
            f'    mixer_type   "{mixer_type}"',
        ]
        if mixer_control:  lines.append(f'    mixer_control "{mixer_control}"')
        if buffer_time:    lines.append(f'    buffer_time   "{buffer_time}"')
        if period_time:    lines.append(f'    period_time   "{period_time}"')
        lines.append("}")
        return "\n".join(lines)

    def _start_mpd_daemon(self):
        """Start MPD if not running. Handles both system and user MPD."""
        r = subprocess.run(["systemctl", "is-active", "mpd"],
                           capture_output=True, text=True)
        if r.stdout.strip() == "active":
            # restart to pick up new config
            subprocess.run(["systemctl", "restart", "mpd"], capture_output=True)
            time.sleep(1)
            return
        # try system start
        r2 = subprocess.run(["systemctl", "start", "mpd"],
                            capture_output=True, text=True)
        if r2.returncode == 0:
            time.sleep(1)
            return
        # fallback: start user mpd directly
        user_conf = Path.home() / ".config/mpd/mpd.conf"
        if user_conf.exists():
            subprocess.Popen(["mpd", str(user_conf)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)

    # ── playback controls ─────────────────────────────────────────────────────

    def _cmd(self, fn, *args):
        with self._mpd_lock:
            try:
                return fn(*args)
            except RuntimeError:
                raise                      # MPD ACK error — reconnecting won't help
            except Exception:
                # reconnect once (idle timeout, mpd restart …)
                try:
                    self._mpd.connect()
                    return fn(*args)
                except RuntimeError:
                    raise
                except Exception as e:
                    self.log.debug("MPD: %s", e)
                    raise RuntimeError("MPD neodpovídá") from e

    def _ensure_outputs(self):
        for out in self._mpd.outputs():
            if out.get("outputenabled") == "0":
                self._mpd.enableoutput(out["outputid"])

    def _cmd_play(self, fn, *args):
        """Start playback; recover from MPD's transient "All outputs are
        disabled" (seen right after MPD restarts) by re-enabling and retrying."""
        try:
            return self._cmd(fn, *args)
        except RuntimeError as exc:
            if "outputs are disabled" not in getattr(exc, "raw", ""):
                raise
            self.log.warning("MPD: all outputs disabled — re-enabling and retrying")
            self._cmd(self._ensure_outputs)
            time.sleep(1)
            r = self._cmd(fn, *args)
            try:   # the volume set while the output was disabled never reached MPD
                self._cmd(self._mpd.setvol, int(self._config.get("volume", 80)))
            except Exception:
                pass
            return r

    def play(self):
        st = self._cmd(self._mpd.status)
        if st.get("playlistlength") == "0":            # nothing to go on with
            nxt = self._next_library_file("", st.get("random") == "1") if self.get_autoplay() else None
            if not nxt:
                raise RuntimeError("Fronta je prázdná, vyber skladbu nebo rádio")
            self._cmd(self._mpd.add, nxt)
        self._cmd_play(self._mpd.play)

    def pause(self):
        try:
            s = self._cmd(self._mpd.status)
            self._cmd(self._mpd.pause, 1 if s.get("state") == "play" else 0)
        except Exception:
            pass

    def stop_playback(self):   self._cmd(self._mpd.stop)
    def next_track(self):
        st = self._cmd(self._mpd.status)
        if "nextsong" not in st and st.get("state") in ("play", "pause") and not self._queue_from_library(st):
            return                 # radio or an empty library: nowhere to go, MPD would only stop playing
        self._cmd(self._mpd.next)

    def prev_track(self):      self._cmd(self._mpd.previous)
    def set_repeat(self, on):  self._cmd(self._mpd.repeat, 1 if on else 0)
    def set_random(self, on):  self._cmd(self._mpd.random, 1 if on else 0)
    def seek(self, s):         self._cmd(self._mpd.seek, s)

    # ── Bluetooth speaker volume (PipeWire sink) ──────────────────────────────

    def _user_cmd(self, *args, timeout: int = 8) -> subprocess.CompletedProcess:
        """Run a PipeWire tool inside the desktop user's session (we are root)."""
        import pwd
        uid  = self._get_uid()
        user = pwd.getpwuid(uid).pw_name
        return subprocess.run(["runuser", "-u", user, "--", "env",
                               f"XDG_RUNTIME_DIR=/run/user/{uid}", *args],
                              capture_output=True, text=True, timeout=timeout)

    def _bt_sink_id(self) -> int | None:
        mac = self._config["bluetooth"].get("mac", "").upper().replace(":", "_")
        if not mac:
            return None
        try:
            nodes = json.loads(self._user_cmd("pw-dump", timeout=10).stdout or "[]")
        except Exception:
            return None
        for n in nodes:
            props = (n.get("info") or {}).get("props") or {}
            if (props.get("media.class") == "Audio/Sink"
                    and str(props.get("node.name", "")).upper().startswith(f"BLUEZ_OUTPUT.{mac}")):
                return n.get("id")
        return None

    def bt_get_volume(self) -> dict:
        """Volume of the paired speaker's PipeWire sink (0–100)."""
        sid = self._bt_sink_id()
        if sid is None:
            return {"available": False, "volume": self._config["bluetooth"].get("volume")}
        out = self._user_cmd("wpctl", "get-volume", str(sid)).stdout
        m = re.search(r"Volume:\s*([\d.]+)", out)
        return {"available": True,
                "volume": round(float(m.group(1)) * 100) if m else None,
                "muted": "MUTED" in out}

    def bt_set_volume(self, vol: int) -> dict:
        vol = max(0, min(100, int(vol)))
        sid = self._bt_sink_id()
        if sid is None:
            raise RuntimeError("Bluetooth reproduktor není připojený")
        self._user_cmd("wpctl", "set-volume", str(sid), f"{vol / 100:.2f}")
        self._user_cmd("wpctl", "set-mute", str(sid), "0")
        self._config["bluetooth"]["volume"] = vol
        self._persist_later("bluetooth")
        return self.bt_get_volume()

    def _apply_bt_volume(self) -> None:
        """Re-apply the saved speaker volume after (re)connecting."""
        vol = self._config["bluetooth"].get("volume")
        if vol is None:
            return
        try:
            sid = self._bt_sink_id()
            if sid is not None:
                self._user_cmd("wpctl", "set-volume", str(sid), f"{int(vol) / 100:.2f}")
        except Exception as exc:
            self.log.debug("BT volume restore: %s", exc)

    def set_volume(self, vol: int):
        vol = max(0, min(100, int(vol)))
        self._config["volume"] = vol
        self._persist_later("volume")   # survives restarts (start() re-applies it); SD write debounced
        try:
            self._cmd(self._mpd.setvol, vol)
        except Exception as e:
            # MPD disables its output when the sound card disappears (DAC unplugged / sink gone);
            # setvol then fails with "All outputs are disabled" → re-enable and retry.
            if "outputs are disabled" in str(e):
                try:
                    self._cmd(self._ensure_outputs)
                    self._cmd(self._mpd.setvol, vol)
                except Exception as e2:
                    self.log.warning("setvol: %s", e2)
            else:
                self.log.warning("setvol: %s", e)
        # also hardware volume on USB DAC
        self._apply_dac_volume()
        self._bus.emit("media.volume", {"volume": vol})

    def _apply_dac_volume(self) -> None:
        """Push the saved volume to the USB DAC's own hardware mixer."""
        if self._active_output != "usb_dac":
            return
        card = self._config["usb_dac"].get("_resolved_card", "")
        if card:
            subprocess.run(["amixer", "-c", card, "sset", self._usb_dac_mixer_name(),
                            f"{int(self._config['volume'])}%"], capture_output=True, timeout=5)

    def _restore_dac_volume_later(self) -> None:
        """After a restart the DAC mixer comes up at an old/low level, and WirePlumber may restore
        its own saved level a little later still — so re-apply the saved volume a few times."""
        def run():
            for delay in (2, 15, 45):
                if self._stop_event.wait(delay):
                    return
                try:
                    self._apply_dac_volume()
                except Exception as exc:
                    self.log.debug("DAC volume restore: %s", exc)
        threading.Thread(target=run, daemon=True, name="media-dac-volume").start()

    def get_volume(self) -> int:
        try:
            s = self._cmd(self._mpd.status)
            v = s.get("volume", str(self._config["volume"]))
            return int(v) if str(v).lstrip("-").isdigit() else self._config["volume"]
        except Exception:
            return self._config["volume"]

    # ── library + radio ───────────────────────────────────────────────────────

    def update_library(self):       self._cmd(self._mpd.update)
    def list_playlists(self):       return self._cmd(self._mpd.listplaylists)
    def browse(self, path=""):      return self._cmd(self._mpd.lsinfo, path)
    def current_song(self):         return self._cmd(self._mpd.currentsong)
    def playback_status(self):      return self._cmd(self._mpd.status)

    def load_playlist(self, name):
        self._cmd(self._mpd.clear)
        self._cmd(self._mpd.load, name)
        self._cmd_play(self._mpd.play)

    def play_file(self, path):
        """Replace the queue with a file or a whole folder ("" = entire library) and play."""
        self._cmd(self._mpd.clear)
        self._cmd(self._mpd.add, path or "/")
        self._cmd_play(self._mpd.play)

    def queue_add(self, path):
        """Append a file or folder to the end of the play queue."""
        self._cmd(self._mpd.add, path or "/")
        st = self._cmd(self._mpd.status)
        if st.get("state") != "play":
            self._cmd_play(self._mpd.play)

    def play_list(self, paths, index=0):
        """Replace the queue with *paths* and start at *index* — so clicking a
        song in the middle of a list continues with the songs below it."""
        paths = [p for p in (paths or []) if p]
        if not paths:
            raise ValueError("Prázdný seznam")
        index = max(0, min(int(index), len(paths) - 1))
        self._cmd(self._mpd.clear)
        self._cmd(self._mpd.add_many, paths)
        self._cmd_play(self._mpd.play, index)

    def queue_list(self) -> dict:
        items = self._cmd(self._mpd.playlistinfo)
        st = self._cmd(self._mpd.status)
        return {
            "items": [{"pos": int(i.get("pos", n)), "file": i.get("file", ""),
                       "title": i.get("title", ""), "artist": i.get("artist", ""),
                       "name": i.get("name", ""),
                       "duration": i.get("duration") or i.get("time")}
                      for n, i in enumerate(items)],
            "current": int(st["song"]) if "song" in st else None,
            "state": st.get("state", "stop"),
        }

    def queue_play(self, pos):   self._cmd_play(self._mpd.play, int(pos))
    def queue_remove(self, pos): self._cmd(self._mpd.delete, int(pos))
    def queue_clear(self):       self._cmd(self._mpd.clear)

    # ── jedna písnička + automatické pokračování knihovnou ─────────────────────

    def play_track(self, path):
        """Pustí jen tuhle písničku (fronta za ní zůstane prázdná). Po jejím konci pokračuje
        automatický playlist celé knihovny, pokud je zapnutý (autoplay_library)."""
        if not path:
            raise ValueError("Chybí písnička")
        self._autofill_file = None
        self._cmd(self._mpd.clear)
        self._cmd(self._mpd.add, path)
        self._cmd_play(self._mpd.play, 0)

    def get_autoplay(self) -> bool:
        return bool(self._config.get("autoplay_library", True))

    def set_autoplay(self, on) -> bool:
        self._config["autoplay_library"] = bool(on)
        self._persist("autoplay_library")
        return self.get_autoplay()

    def _library_files(self) -> list[str]:
        """Seřazený seznam všech písniček; cache 10 min (listall na Pi Zero chvíli trvá)."""
        now = time.time()
        cache = getattr(self, "_lib_cache", None)
        if cache and now - cache[0] < 600:
            return cache[1]
        files = sorted(self._cmd(self._mpd.listall), key=str.lower)
        self._lib_cache = (now, files)
        return files

    def _next_library_file(self, current: str, shuffle: bool) -> str | None:
        files = self._library_files()
        if not files:
            return None
        if shuffle and len(files) > 1:
            import random
            return random.choice([f for f in files if f != current] or files)
        try:
            i = files.index(current)
        except ValueError:
            # současná písnička není v knihovně (rádio, smazaná) → první, která následuje abecedně
            i = next((n - 1 for n, f in enumerate(files) if f.lower() > (current or "").lower()), -1)
        return files[(i + 1) % len(files)]

    def _queue_from_library(self, st: dict) -> bool:
        """"Next" on the last song of the queue (a song played from the library is alone there): add the next
        one from the library. Also with autoplay_library off, that setting is about going on by itself."""
        cur = self._cmd(self._mpd.currentsong).get("file", "")
        nxt = None if not cur or "://" in cur else self._next_library_file(cur, st.get("random") == "1")
        if nxt:
            self._cmd(self._mpd.add, nxt)
        return bool(nxt)

    def _autofill(self) -> None:
        """Hraje poslední písnička fronty a blíží se konec → připojit další z knihovny (plynule, bez pauzy)."""
        if not self.get_autoplay() or not self._mpd:
            return
        st = self._cmd(self._mpd.status)
        if st.get("state") != "play" or st.get("repeat") == "1" or st.get("single") == "1":
            return
        try:
            pos, qlen = int(st.get("song", -1)), int(st.get("playlistlength", 0))
            elapsed, dur = float(st.get("elapsed", 0)), float(st.get("duration", 0) or 0)
        except (TypeError, ValueError):
            return
        if dur <= 0 or pos != qlen - 1 or dur - elapsed > 12:
            return
        songid = st.get("songid")
        if songid == getattr(self, "_autofill_for", None):
            return
        cur = self._cmd(self._mpd.currentsong).get("file", "")
        if "://" in cur:                      # rádio/stream nepokračuje knihovnou
            return
        nxt = self._next_library_file(cur, st.get("random") == "1")
        if nxt:
            self._autofill_for = songid
            self._autofill_file = nxt
            self._cmd(self._mpd.add, nxt)
            self.log.info("Automatický playlist: další %s", nxt)

    def _trim_after_autofill(self) -> None:
        """Hraje písnička přidaná automatickým playlistem → dohrané písničky před ní z fronty odebrat,
        ať fronta ukazuje jen to, co hraje a co si uživatel přidal."""
        want = getattr(self, "_autofill_file", None)
        if not want or not self._mpd:
            return
        st = self._cmd(self._mpd.status)
        try:
            pos = int(st.get("song", -1))
        except (TypeError, ValueError):
            return
        if self._cmd(self._mpd.currentsong).get("file") != want:
            return
        self._autofill_file = None
        if pos > 0:
            self._cmd(self._mpd.delete_range, 0, pos)

    # ── obaly písniček ─────────────────────────────────────────────────────────
    # 1) obal nahraný z WebUI/appky (~/.local/share/rpicore/covers/<sha1>.<ext>)
    # 2) obal vložený v souboru (MPD readpicture)

    _COVER_TYPES = {b"\xff\xd8\xff": ("jpg", "image/jpeg"), b"\x89PNG": ("png", "image/png"),
                    b"RIFF": ("webp", "image/webp")}

    @classmethod
    def _image_type(cls, data: bytes) -> tuple[str, str] | None:
        kind = next((v for k, v in cls._COVER_TYPES.items() if data.startswith(k)), None)
        return None if kind and kind[0] == "webp" and data[8:12] != b"WEBP" else kind

    @staticmethod
    def _cover_dir() -> Path:
        d = Path.home() / ".local" / "share" / "rpicore" / "covers"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _cover_files(self, file: str) -> list[Path]:
        import hashlib
        h = hashlib.sha1(file.encode()).hexdigest()
        return [self._cover_dir() / f"{h}.{ext}" for ext, _ in self._COVER_TYPES.values()]

    def set_cover(self, file: str, data_b64: str) -> dict:
        import base64
        if not file or "://" in file:
            raise ValueError("Obal jde nastavit jen písničce z knihovny")
        data = base64.b64decode(data_b64 or "", validate=False)
        if not 100 <= len(data) <= 700_000:
            raise ValueError("Obrázek je prázdný nebo moc velký (max 700 kB)")
        kind = self._image_type(data)
        if not kind:
            raise ValueError("Podporované formáty: JPEG, PNG, WebP")
        self.remove_cover(file)
        import hashlib
        out = self._cover_dir() / f"{hashlib.sha1(file.encode()).hexdigest()}.{kind[0]}"
        tmp = out.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(out)
        self._bus.emit("media.cover_changed", {"file": file})
        return {"file": file, "type": kind[1], "size": len(data)}

    def remove_cover(self, file: str) -> bool:
        removed = False
        for f in self._cover_files(file):
            if f.exists():
                f.unlink(); removed = True
        if removed:
            self._bus.emit("media.cover_changed", {"file": file})
        return removed

    def get_cover(self, file: str) -> tuple[bytes, str] | None:
        """(data, content-type) nebo None."""
        if not file or "://" in file or _CONTROL.search(file):
            return None
        for f in self._cover_files(file):
            if f.exists():
                return f.read_bytes(), {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[f.suffix[1:]]
        return self._embedded_picture(file)

    def _embedded_picture(self, file: str) -> tuple[bytes, str] | None:
        """MPD ≥ 0.22 `readpicture`: obal vložený v MP3/FLAC. Vlastní krátké spojení – binární odpověď
        by rozbila sdílený řádkový klient. Výsledek (i „nic“) se pamatuje, chyba ne."""
        cache = self.__dict__.setdefault("_pic_cache", {})
        if file in cache:
            return cache[file]
        cfg = self._config.get("mpd", {})
        res = None
        def got(data: bytes) -> bytes:
            if not data:
                raise ConnectionError("MPD connection closed")
            return data
        try:
            with socket.create_connection((cfg.get("host", "localhost"), int(cfg.get("port", 6600))), timeout=5) as s:
                f = s.makefile("rb")
                f.readline()                               # OK MPD x.y.z
                q = _MPDClient._q(file)
                data, off = b"", 0
                while True:
                    s.sendall(f'readpicture "{q}" {off}\n'.encode())
                    size = binary = None
                    while True:
                        line = got(f.readline()).decode(errors="replace").rstrip("\n")
                        if line.startswith("ACK"):       # e.g. the library is being updated
                            raise RuntimeError(line)
                        if line == "OK":
                            break
                        k, _, v = line.partition(": ")
                        if k == "size": size = int(v)
                        elif k == "binary":
                            binary = int(v); data += f.read(binary); got(f.readline())   # \n za daty
                    if not binary or size is None or len(data) >= size or len(data) > 5_000_000:
                        break
                    off = len(data)
                # The type comes from the data, not from the tag: a file tagged text/html would
                # otherwise open as a page of the dashboard.
                kind = self._image_type(data)
                if kind:
                    res = (data, kind[1])
        except Exception as e:
            self.log.debug("readpicture %s: %s", file, e)
            return None
        if len(cache) > 200:
            cache.clear()
        cache[file] = res
        return res

    def play_radio(self, name_or_url):
        url = name_or_url
        for st in self._config.get("radio_stations", []):
            if st["name"].lower() == name_or_url.lower():
                url = st["url"]; break
        if "://" not in str(url):
            raise ValueError("Taková stanice v seznamu není")
        self._cmd(self._mpd.clear)
        self._cmd(self._mpd.add, url)
        self._cmd_play(self._mpd.play)
        self.log.info("Playing radio: %s", url)
        self._bus.emit("media.radio", {"url": url})

    def list_radio(self):    return list(self._config.get("radio_stations", []))
    def add_radio(self, name, url):
        name, url = str(name or "").strip(), str(url or "").strip()
        if not name or not url.startswith(("http://", "https://")):
            raise ValueError("Zadej název a URL začínající http(s)://")
        stations = self._config.setdefault("radio_stations", [])
        if any(s["name"].lower() == name.lower() for s in stations):      # they are played and removed by name
            raise ValueError("Stanice s tímhle názvem už v seznamu je")
        stations.append({"name": name, "url": url})
        self._bus.emit("_core.module_config_changed",
                       {"module": "media", "config": self._config})
        return list(stations)
    def remove_radio(self, name):
        self._config["radio_stations"] = [
            s for s in self._config.get("radio_stations", []) if s["name"] != name
        ]
        self._bus.emit("_core.module_config_changed",
                       {"module": "media", "config": self._config})
        return list(self._config["radio_stations"])

    # ── Spotify ───────────────────────────────────────────────────────────────

    def _pulse_server(self) -> str | None:
        """The desktop user's pipewire-pulse socket, if PipeWire is running."""
        sock = Path(f"/run/user/{self._get_uid()}/pulse/native")
        return f"unix:{sock}" if sock.exists() else None

    _SPOTIFY_ENGINES = ("official", "mix", "soloist")
    _SOLOIST_URL = "https://soloist-builds.spotifycdn.com/soloist_release_{arch}.tar.gz"
    _SOLOIST_ARCH = {"aarch64": "arm64", "armv7l": "arm32", "x86_64": "x86_64"}
    _MIX_MODES = ("off", "auto", "force-auto")

    def _mix_binary(self) -> str | None:
        b = self._config["spotify"].get("mix_binary") or DEFAULTS["spotify"]["mix_binary"]
        return b if os.path.isfile(b) and os.access(b, os.X_OK) else None

    def _binary_version(self, binary: str | None) -> str | None:
        if not binary:
            return None
        cache = self.__dict__.setdefault("_ver_cache", {})
        try:
            key = (binary, os.path.getmtime(binary))
        except OSError:
            return None
        if key not in cache:
            try:
                out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
                cache[key] = (out.stdout or out.stderr).strip().splitlines()[0][:120]
            except Exception:
                cache[key] = None
        return cache[key]

    def _soloist_cfg(self) -> dict:
        return {**DEFAULTS["spotify"]["soloist"], **(self._config["spotify"].get("soloist") or {})}

    def _soloist_binary(self) -> str | None:
        b = self._soloist_cfg().get("binary") or DEFAULTS["spotify"]["soloist"]["binary"]
        return b if os.path.isfile(b) and os.access(b, os.X_OK) else None

    def soloist_install(self) -> dict:
        """Download / update the official Spotify Soloist build for this CPU from Spotify's CDN.

        Builds expire 90 days after their build date, so this is also the update path.
        The archive is fetched onto this Pi only (Spotify asks not to redistribute it).
        """
        import platform, tarfile, tempfile, urllib.request
        arch = self._SOLOIST_ARCH.get(platform.machine())
        if not arch:
            raise RuntimeError(f"Soloist nemá build pro {platform.machine()}")
        dest = Path(self._soloist_cfg().get("binary") or DEFAULTS["spotify"]["soloist"]["binary"])
        with tempfile.TemporaryDirectory() as tmp:
            tgz = Path(tmp) / "soloist.tar.gz"
            with urllib.request.urlopen(self._SOLOIST_URL.format(arch=arch), timeout=60) as r, \
                    open(tgz, "wb") as f:
                shutil.copyfileobj(r, f)
            with tarfile.open(tgz) as tf:
                m = next((m for m in tf.getmembers() if m.isfile() and Path(m.name).name == "soloist"), None)
                if m is None:
                    raise RuntimeError("archiv neobsahuje program soloist")
                src = tf.extractfile(m)
                new = Path(tmp) / "soloist"
                new.write_bytes(src.read())
            new.chmod(0o755)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(new, dest.with_suffix(".new"))
            os.replace(dest.with_suffix(".new"), dest)
        self.log.info("Spotify Soloist installed → %s (%s)", dest, self._binary_version(str(dest)))
        restarted = False
        p = self._spotify_proc
        if self._config["spotify"].get("engine") == "soloist" and p is not None:
            self._soloist_expired = False
            built = self._spotify_args()
            if built:
                self._spotify_cmd = built[0]
                if p.poll() is None:
                    p.terminate()
                restarted = True
        return {**self.spotify_engines(), "restarted": restarted}

    def _soloist_dirs(self) -> tuple[Path, Path]:
        base = self._DATA_DIR
        return base / "soloist", base / "soloist-cache"

    def _soloist_store_key(self, key: str) -> bool:
        """Save the key with `soloist setup-api-key` (into its data dir, root-only) so it never
        has to appear on the command line (visible in `ps`) or in config.yaml."""
        sb = self._soloist_binary()
        if not sb:
            return False
        data, _ = self._soloist_dirs()
        data.mkdir(parents=True, exist_ok=True)
        os.chmod(data, 0o700)
        r = subprocess.run([sb, "setup-api-key", "--data-dir", str(data)], input=key + "\n",
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            self.log.warning("Soloist setup-api-key failed (rc=%s)", r.returncode)
            return False
        return True

    def set_soloist_key(self, api_key: str) -> dict:
        """Store the personal Soloist API key (never returned to clients)."""
        key = str(api_key or "").strip()
        if key and (len(key) < 8 or any(c.isspace() for c in key)):
            raise ValueError("API klíč nevypadá správně")
        sol = self._config["spotify"].setdefault("soloist", {})
        if key and self._soloist_store_key(key):
            sol["api_key"], sol["key_stored"] = "", True       # Soloist keeps it, we don't
        else:
            sol["api_key"], sol["key_stored"] = key, False     # not installed yet → keep until it is
        self._persist("spotify")
        self._soloist_expired = False
        if self._config["spotify"].get("engine") == "soloist":
            self._restart_spotify_engine()
        return self.spotify_engines()

    def _restart_spotify_engine(self) -> None:
        p = self._spotify_proc
        if self._config["spotify"].get("enabled") and p is not None:
            built = self._spotify_args()
            if built:
                self._spotify_cmd = built[0]
                if p.poll() is None:
                    p.terminate()          # watchdog starts the new command within ~5 s

    def spotify_engines(self) -> dict:
        """Which librespot runs and which are available (for the WebUI / app switch)."""
        cfg = self._config["spotify"]
        official = shutil.which(cfg.get("binary", "librespot")) or next(
            (c for c in ("/usr/bin/librespot", "/usr/local/bin/librespot") if os.path.exists(c)), None)
        mix = self._mix_binary()
        sol = self._soloist_binary()
        running = None
        p = self._spotify_proc
        if p is not None and p.poll() is None and self._spotify_cmd:
            b = self._spotify_cmd[0][0]
            running = "mix" if mix and b == mix else "soloist" if sol and b == sol else "official"
        return {
            "engine": cfg.get("engine", "official"), "mix_mode": cfg.get("mix_mode", "auto"),
            "running": running, "enabled": bool(cfg.get("enabled")),
            "official": {"available": bool(official), "version": self._binary_version(official)},
            "mix": {"available": bool(mix), "version": self._binary_version(mix)},
            "soloist": {"available": bool(sol), "version": self._binary_version(sol),
                        "has_key": bool(self._soloist_cfg().get("api_key") or self._soloist_cfg().get("key_stored")),
                        "expired": bool(getattr(self, "_soloist_expired", False)),
                        "logged_in": getattr(self, "_soloist_logged_in", None)},
        }

    def set_spotify_engine(self, engine: str, mix_mode: str | None = None) -> dict:
        """Switch official ↔ unofficial (Mix) librespot; restarts only librespot (~5 s)."""
        engine = str(engine)
        if engine not in self._SPOTIFY_ENGINES:
            raise ValueError(f"neznámý engine '{engine}' (official | mix)")
        if engine == "mix" and not self._mix_binary():
            raise RuntimeError("Neoficiální librespot (Mix) na RPi není nainstalovaný")
        if engine == "soloist":
            if not self._soloist_binary():
                raise RuntimeError("Spotify Soloist na RPi není nainstalovaný – nejdřív ho stáhni")
            if not (self._soloist_cfg().get("api_key") or self._soloist_cfg().get("key_stored")):
                raise RuntimeError("Chybí API klíč pro Spotify Soloist")
        cfg = self._config["spotify"]
        if mix_mode is not None:
            if mix_mode not in self._MIX_MODES:
                raise ValueError(f"neznámý režim Mix '{mix_mode}' (off | auto | force-auto)")
            cfg["mix_mode"] = mix_mode
        cfg["engine"] = engine
        self._persist("spotify")
        self._soloist_expired = False
        self.log.info("Spotify engine → %s%s", engine, f" (mix {cfg.get('mix_mode')})" if engine == "mix" else "")
        self._restart_spotify_engine()
        return self.spotify_engines()

    def _start_spotify(self):
        built = self._spotify_args()
        if not built:
            return
        (args, env), name, backend = built
        self.log.info("Starting Spotify Connect '%s' (output: %s, engine: %s)", name, backend,
                      "mix" if args[0] == self._mix_binary()
                      else "soloist" if args[0] == self._soloist_binary() else "official")
        self._spotify_cmd = (args, env)
        self._spawn_spotify()
        for target, tname in ((self._spotify_watchdog, "media-spotify"),
                              (self._soloist_ws_loop, "media-soloist-ws")):
            t = threading.Thread(target=target, daemon=True, name=tname)
            t.start()
            self._threads.append(t)

    def _spotify_args(self):
        """((args, env), name, backend) for librespot per config, or None when not installed."""
        import os
        cfg    = self._config["spotify"]
        binary = cfg.get("binary", "librespot")

        # find librespot — check common locations
        if not shutil.which(binary):
            for candidate in ["/usr/bin/librespot", "/usr/local/bin/librespot",
                              "/opt/librespot/librespot"]:
                if os.path.exists(candidate):
                    binary = candidate
                    break
            else:
                self.log.warning("librespot not found. Install: "
                                 "curl -sL https://dtcooper.github.io/raspotify/install.sh | sh")
                return None

        mix_args: list[str] = []
        if cfg.get("engine") == "mix":
            mb = self._mix_binary()
            if mb:
                binary = mb
                mode = cfg.get("mix_mode", "auto")
                mix_args = ["--mix-mode", mode if mode in self._MIX_MODES else "auto"]
            else:
                self.log.warning("Spotify engine 'mix' selected but %s is missing — using official librespot",
                                 cfg.get("mix_binary"))

        name = cfg.get("name", "rpicore")
        if cfg.get("engine") == "soloist":
            built = self._soloist_args(name)
            if built:
                return built
            self.log.warning("Spotify engine 'soloist' selected but it is not installed or has no "
                             "API key — using official librespot")
        args = [binary, "--name", name, "--bitrate", str(cfg.get("bitrate", 320))]
        env  = dict(os.environ)
        bt   = self._config["bluetooth"]
        pulse = self._pulse_server()

        if self._active_output == "bluetooth" and bt.get("backend") == "bluealsa":
            backend = "alsa (bluealsa)"
            args += ["--backend", "alsa",
                     "--device", f"bluealsa:PROFILE=a2dp:DEV={bt.get('mac', '')}"]
        elif pulse:
            # PipeWire owns the sound cards. Opening ALSA directly fails with
            # "Device … Busy" the moment Spotify starts playing (and the phone
            # drops the connection). Going through PipeWire also follows the
            # selected output: BT speaker when connected, USB adapter otherwise.
            backend = "pulseaudio → PipeWire"
            args += ["--backend", "pulseaudio"]
            env["PULSE_SERVER"] = pulse
        elif self._active_output == "usb_dac" and self._config["usb_dac"].get("_resolved_card"):
            card = self._config["usb_dac"]["_resolved_card"]
            dev  = self._config["usb_dac"].get("device", 0)
            backend = f"alsa hw:{card},{dev}"
            args += ["--backend", "alsa", "--device", f"hw:{card},{dev}"]
        else:
            backend = "alsa default"
            args += ["--backend", "alsa", "--device", "default"]

        if cfg.get("username") and cfg.get("password"):
            args += ["--username", cfg["username"], "--password", cfg["password"]]

        hook = self._spotify_hook()
        if hook:
            args += ["--onevent", hook]
        args += mix_args
        return (args, env), name, backend

    _DATA_DIR = Path.home() / ".local/share/rpicore"
    # now-playing state changes with every Spotify event and is reset on every start:
    # keep it in RAM (/run is tmpfs) instead of wearing the SD card
    _SPOTIFY_STATE = Path("/run/rpicore/spotify-state.json")

    def _soloist_args(self, name: str):
        """((args, env), name, backend) for Spotify Soloist, or None."""
        sb, sc = self._soloist_binary(), self._soloist_cfg()
        if not sb:
            return None
        # a key still in config.yaml (saved before Soloist was installed) → move it into Soloist
        if sc.get("api_key") and self._soloist_store_key(sc["api_key"]):
            sol = self._config["spotify"].setdefault("soloist", {})
            sol["api_key"], sol["key_stored"] = "", True
            self._persist("spotify")
            sc = self._soloist_cfg()
        if not sc.get("key_stored"):
            return None
        data, cache = self._soloist_dirs()
        for d in (data, cache):
            d.mkdir(parents=True, exist_ok=True)
        args = [sb, "--device-name", name,
                "--data-dir", str(data), "--cache-dir", str(cache),
                "--ws", f"127.0.0.1:{int(sc.get('ws_port') or 47290)}"]
        vol = sc.get("volume")
        if isinstance(vol, (int, float)) and 0 <= vol <= 100:
            args += ["--initial-volume", str(int(vol))]
        mb = int(sc.get("cache_mb") or 0)
        if mb:
            args += ["--cache-size", str(max(100, mb))]
        # Soloist plays through PipeWire/PulseAudio of the desktop user (like librespot here)
        env, uid = dict(os.environ), self._get_uid()
        env["XDG_RUNTIME_DIR"] = env["PIPEWIRE_RUNTIME_DIR"] = f"/run/user/{uid}"
        pulse = self._pulse_server()
        if pulse:
            env["PULSE_SERVER"] = pulse
        self._write_spotify_state({})                        # fresh process = nothing playing
        return (args, env), name, "PipeWire (Spotify Soloist)"

    def _write_spotify_state(self, st: dict) -> None:
        try:
            self._SPOTIFY_STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._SPOTIFY_STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(st))
            os.replace(tmp, self._SPOTIFY_STATE)
        except Exception as exc:
            self.log.debug("spotify state: %s", exc)

    def _soloist_ws_loop(self) -> None:
        """While Soloist runs, mirror its WebSocket events into spotify-state.json so the
        dashboard, app and watch show what Spotify plays (same format as the librespot hook)."""
        from rpicore.modules.media import soloist_ws
        while not self._stop_event.wait(2):
            cmd = self._spotify_cmd
            p = self._spotify_proc
            if not cmd or cmd[0][0] != self._soloist_binary() or p is None or p.poll() is not None:
                continue
            port = int(self._soloist_cfg().get("ws_port") or 47290)
            st: dict = {}
            try:
                for ev in soloist_ws.events("127.0.0.1", port, stop=self._stop_event,
                                            alive=lambda: self._spotify_proc is p and p.poll() is None):
                    if soloist_ws.apply_event(st, ev):
                        self._soloist_logged_in = st.get("connected")
                        self._write_spotify_state(st)
                        v = st.get("volume")
                        sol = self._config["spotify"].setdefault("soloist", {})
                        if isinstance(v, (int, float)) and v != sol.get("volume"):
                            sol["volume"] = int(v)          # next start keeps the same loudness
                            self._persist_later("spotify")
            except OSError:
                pass                                       # not listening yet / restarted
            except Exception as exc:
                self.log.debug("Soloist WebSocket: %s", exc)

    def _spotify_hook(self) -> str | None:
        """Write the librespot --onevent script (records now-playing info)."""
        try:
            hook = self._DATA_DIR / "spotify-event.py"              # /run is noexec
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text('#!/usr/bin/env python3\n# Written by rpicore: librespot --onevent hook. Stores what Spotify Connect is\n# playing so the rpicore dashboard can show it.\nimport json, os, time\nP = __STATE__\ne, now = os.environ, time.time()\nev = e.get("PLAYER_EVENT", "")\ntry:\n    with open(P) as f:\n        st = json.load(f)\nexcept Exception:\n    st = {}\nif ev == "track_changed":\n    st.update(track_id=e.get("TRACK_ID", ""), name=e.get("NAME", ""),\n              artists=[a for a in e.get("ARTISTS", "").split("\\n") if a],\n              album=e.get("ALBUM", ""), duration_ms=int(e.get("DURATION_MS") or 0),\n              cover=(e.get("COVERS", "").split("\\n") or [""])[0])\nelif ev in ("playing", "paused", "seeked", "position_correction"):\n    if ev in ("playing", "paused"):\n        st["state"] = "play" if ev == "playing" else "pause"\n    st["position_ms"] = int(e.get("POSITION_MS") or 0)\n    st["ts"] = now\nelif ev in ("stopped", "unavailable"):\n    st["state"] = "stop"\nelif ev == "session_disconnected":\n    st.update(state="stop", connected=False, client="")\nelif ev == "session_connected":\n    st.update(connected=True, user=e.get("USER_NAME", ""))\nelif ev == "session_client_changed":\n    st["client"] = e.get("CLIENT_NAME", "")\nst["event"], st["event_ts"] = ev, now\ntmp = P + ".tmp"\nwith open(tmp, "w") as f:\n    json.dump(st, f)\nos.replace(tmp, P)\n'.replace("__STATE__", repr(str(self._SPOTIFY_STATE))))
            hook.chmod(0o755)
            self._SPOTIFY_STATE.parent.mkdir(parents=True, exist_ok=True)
            self._SPOTIFY_STATE.unlink(missing_ok=True)     # fresh librespot = nothing playing
            return str(hook)
        except Exception as exc:
            self.log.warning("Spotify event hook: %s", exc)
            return None

    def spotify_state(self) -> dict:
        """What Spotify Connect is playing right now ({} when nothing)."""
        try:
            st = json.loads(self._SPOTIFY_STATE.read_text())
        except Exception:
            return {}
        if st.get("connected") is False:
            return {}
        state = st.get("state", "stop")
        pos = (st.get("position_ms") or 0) / 1000
        if state == "play" and st.get("ts"):
            pos += time.time() - st["ts"]
        dur = (st.get("duration_ms") or 0) / 1000 or None
        if dur:
            pos = min(pos, dur)
        out = {"state": state, "title": st.get("name", ""),
               "artist": ", ".join(st.get("artists") or []), "album": st.get("album", ""),
               "elapsed": round(pos, 1), "duration": dur, "client": st.get("client", ""),
               "cover": st.get("cover", ""), "event_ts": st.get("event_ts", 0)}
        if self._soloist_running():
            # Soloist can be controlled through its WebSocket (librespot can't)
            vol = st.get("volume")
            out.update(controls=True, shuffle=bool(st.get("shuffle")),
                       repeat=st.get("repeat") or "off", actions=st.get("actions") or [],
                       spotify_volume=int(vol) if isinstance(vol, (int, float)) else None,
                       context=st.get("context") or "", context_type=st.get("context_type") or "")
        return out

    # ── Spotify Soloist remote control (WebSocket commands) ───────────────────

    def _soloist_running(self) -> bool:
        cmd, p = self._spotify_cmd, self._spotify_proc
        return bool(cmd and p is not None and p.poll() is None
                    and cmd[0][0] == self._soloist_binary())

    def _soloist_request(self, command: str, expect: str = "command_result", **fields):
        from rpicore.modules.media import soloist_ws
        if not self._soloist_running():
            raise RuntimeError("Ovládání Spotify umí jen Spotify Soloist a ten teď neběží")
        port = int(self._soloist_cfg().get("ws_port") or 47290)
        try:
            return soloist_ws.request("127.0.0.1", port, command, expect=expect, **fields)
        except soloist_ws.SoloistError as exc:
            if "authentication" in str(exc):
                raise RuntimeError("Soloist není přihlášený – nejdřív na RPIcore pusť hudbu "
                                   "z aplikace Spotify") from None
            raise RuntimeError(f"Spotify: {exc}") from None
        except OSError as exc:
            raise RuntimeError(f"Spotify Soloist neodpovídá ({exc})") from None

    _SPOTIFY_ACTIONS = ("play", "pause", "toggle", "next", "prev", "seek",
                        "shuffle", "repeat", "volume")

    def spotify_control(self, action: str, value=None) -> dict:
        """Control Spotify Soloist like the Spotify app does.
        action: play | pause | toggle | next | prev | seek (value = seconds) |
                shuffle (value = bool) | repeat (value = off|context|track) | volume (value = 0–100).
        Returns the new spotify_state()."""
        action = str(action or "").lower()
        if action == "toggle":
            action = "pause" if self.spotify_state().get("state") == "play" else "play"
        if action in ("play", "pause"):
            self._soloist_request(action)
        elif action == "next":
            self._soloist_request("skip_next")
        elif action == "prev":
            self._soloist_request("skip_prev")
        elif action == "seek":
            self._soloist_request("seek", position_ms=max(0, int(float(value or 0) * 1000)))
        elif action == "shuffle":
            on = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "on")
            self._soloist_request("set_shuffle", enabled=on)
        elif action == "repeat":
            mode = ("context" if value else "off") if isinstance(value, bool) \
                else str(value or "off").lower()
            if mode not in ("off", "context", "track"):
                raise ValueError("repeat: off | context | track")
            # Soloist sets repeat with two switches; the order avoids a moment with both on
            if mode == "track":
                self._soloist_request("set_repeat_context", enabled=False)
                self._soloist_request("set_repeat_track", enabled=True)
            else:
                self._soloist_request("set_repeat_track", enabled=False)
                self._soloist_request("set_repeat_context", enabled=mode == "context")
        elif action == "volume":
            vol = max(0, min(100, int(float(value))))
            self._soloist_request("set_volume", volume=vol)
            sol = self._config["spotify"].setdefault("soloist", {})
            sol["volume"] = vol
            self._persist_later("spotify")
        else:
            raise ValueError("action: " + " | ".join(self._SPOTIFY_ACTIONS))
        self._bus.emit("media.spotify_control", {"action": action})
        time.sleep(0.25)                     # let the WebSocket event land in spotify-state.json
        return self.spotify_state()

    def spotify_queue(self, limit: int = 20) -> dict:
        """What Spotify plays next / played before (Soloist only, at most 10 each way)."""
        from rpicore.modules.media import soloist_ws
        ev = self._soloist_request("get_queue", expect="queue_changed", limit=max(0, int(limit)))
        def item(e):
            e = e.get("item", e) if isinstance(e, dict) else {}
            st: dict = {}
            soloist_ws._apply_item(st, e)
            return {"title": st.get("name", ""), "artist": ", ".join(st.get("artists") or []),
                    "duration": (st.get("duration_ms") or 0) / 1000 or None,
                    "cover": st.get("cover", ""), "uri": st.get("track_id", "")}
        return {"previous": [item(e) for e in ev.get("previous") or []],
                "upcoming": [item(e) for e in ev.get("upcoming") or []]}

    def _spawn_spotify(self) -> None:
        args, env = self._spotify_cmd
        tag = "soloist" if args[0] == self._soloist_binary() else "librespot"
        if tag == "soloist":      # Soloist logs to stdout; keep all of it (it is not chatty)
            proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            stream = proc.stdout
        else:
            proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            stream = proc.stderr
        self._spotify_proc = proc
        self._spotify_sink = None

        # keep draining the pipe (a full pipe would freeze the player); surface errors
        def _log_output():
            for raw in stream:
                line = raw.decode(errors="replace").rstrip()
                if not line:
                    continue
                if tag == "soloist":
                    low = line.lower()
                    lvl = self.log.warning if any(w in low for w in ("error", "fail", "expire", "warn")) \
                        else self.log.debug if ": playing spotify:" in line \
                        else self.log.info            # ↑ progress line every 10 s → not on the SD card
                    lvl("[soloist] %s", line[-400:])
                elif " ERROR " in line or (" WARN " in line and "Websocket" not in line):
                    self.log.warning("[%s] %s", tag, line.split("] ", 1)[-1])
                else:
                    self.log.debug("[%s] %s", tag, line)
        threading.Thread(target=_log_output, daemon=True).start()

    def _spotify_watchdog(self) -> None:
        """Restart librespot if it exits while the module is running."""
        while not self._stop_event.wait(5):
            proc = self._spotify_proc
            if proc is not None and proc.poll() is not None:   # poll() also reaps it
                if self._spotify_cmd and self._spotify_cmd[0][0] == self._soloist_binary():
                    if proc.returncode == 10:          # Soloist build expired (90-day builds)
                        if not getattr(self, "_soloist_expired", False):
                            self.log.error("Spotify Soloist build expired — update it in WebUI › Média")
                        self._soloist_expired = True
                        continue
                    if proc.returncode == 1 and time.time() - getattr(self, "_soloist_fail_ts", 0) < 60:
                        continue                       # bad key / config: retry at most once a minute
                    self._soloist_fail_ts = time.time() if proc.returncode == 1 else 0
                self.log.warning("Spotify Connect exited (rc=%s) — restarting", proc.returncode)
                try:
                    self._spawn_spotify()
                except Exception as exc:
                    self.log.error("librespot restart failed: %s", exc)

    # ── track watcher ─────────────────────────────────────────────────────────

    def _watch_playback(self):
        while not self._stop_event.is_set():
            if not self._mpd_ready and not self._mpd_setup():       # it started later than we did
                self._stop_event.wait(3)
                continue
            try:
                sp = self.spotify_state()
                if (sp.get("state") == "play" and self._mpd
                        and sp.get("event_ts", 0) > getattr(self, "_sp_handled", 0)):
                    self._sp_handled = sp["event_ts"]
                    if self._cmd(self._mpd.status).get("state") == "play":
                        self.log.info("Spotify started playing — pausing MPD")
                        self._cmd(self._mpd.pause, 1)
            except Exception:
                pass
            try:
                if self._mpd:
                    song  = self._cmd(self._mpd.currentsong)
                    title = song.get("title", song.get("file", ""))
                    if title != self._last_song:
                        self._last_song = title
                        self._bus.emit("media.track_changed", {"song": song})
                        self._trim_after_autofill()
                    self._autofill()
            except Exception:
                pass
            self._stop_event.wait(3)


    # ── go2rtc Cast Receiver ─────────────────────────────────────────────────

    def _start_cast_receiver(self):
        """Start go2rtc as a Google Cast receiver."""
        cfg = self._config.get("cast_receiver", {})
        import os, shutil
        binary = shutil.which("go2rtc") or "/usr/local/bin/go2rtc"
        if not os.path.exists(binary):
            self.log.warning("go2rtc not found — install via install.sh or webui Google Cast tab")
            return
        self._stop_cast_receiver()
        (Path.home() / ".config/rpicore/go2rtc/go2rtc.yaml").unlink(missing_ok=True)    # older versions
        # go2rtc has no login and can start programs, so nothing of it is open to the network (by
        # default it also listens on 8554 and 8555), it has no file to save changes to, and it
        # doesn't run as root.
        conf = {"app": {"modules": ["api"]}, "api": {"listen": f"127.0.0.1:{int(cfg.get('port') or 8097)}"},
                **{k: {"listen": ""} for k in ("rtsp", "webrtc", "srtp")}}
        who = {}
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            import pwd
            nobody = pwd.getpwnam("nobody")
            who = {"user": nobody.pw_uid, "group": nobody.pw_gid, "extra_groups": []}
        self.log.info("Starting go2rtc Cast receiver as '%s'", cfg.get("name", "RPIcore Speaker"))
        self._go2rtc_proc = subprocess.Popen(
            [binary, "-config", json.dumps(conf)], cwd="/", env={"PATH": "/usr/bin:/bin"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **who
        )
        self.log.info("go2rtc started (PID %s)", self._go2rtc_proc.pid)

    def _stop_cast_receiver(self):
        if getattr(self, "_go2rtc_proc", None):
            try:
                self._go2rtc_proc.terminate()
                self._go2rtc_proc.wait(timeout=3)
            except Exception:
                try: self._go2rtc_proc.kill()
                except Exception: pass
            self._go2rtc_proc = None

    def cast_receiver_status(self) -> dict:
        import os, shutil
        binary = shutil.which("go2rtc") or "/usr/local/bin/go2rtc"
        installed = os.path.exists(binary)
        proc = getattr(self, "_go2rtc_proc", None)
        running = proc is not None and proc.poll() is None
        return {
            "installed": installed,
            "running":   running,
            "name":      self._config.get("cast_receiver", {}).get("name", "RPIcore Speaker"),
        }

    def cast_receiver_start(self):
        if not self.cast_receiver_status()["installed"]:
            raise RuntimeError("Přijímač potřebuje program go2rtc, který není nainstalovaný")
        self._start_cast_receiver()
        time.sleep(1)
        if not self.cast_receiver_status()["running"]:
            self.log.error("go2rtc ended right away (rc=%s)", self._go2rtc_proc.returncode)
            raise RuntimeError("Přijímač se nespustil")
        self._config.setdefault("cast_receiver", {})["enabled"] = True      # only when it works
        self._persist("cast_receiver")
        return self.cast_receiver_status()

    def cast_receiver_stop(self):
        self._stop_cast_receiver()
        self._config.setdefault("cast_receiver", {})["enabled"] = False
        self._persist("cast_receiver")
        return {"running": False}

    # ── status ────────────────────────────────────────────────────────────────
    def current_sink(self) -> dict:
        """Where the sound really goes now: with PipeWire the default sink is the BT speaker
        when connected, otherwise the USB DAC (or nothing). Cached for 30 s (wpctl is slow on a Pi Zero)."""
        now = time.monotonic()
        c = getattr(self, "_sink_cache", None)
        if c and now - c[0] < 30:
            return c[1]
        info = {"name": None, "kind": "none"}
        if self._active_output == "bluetooth":
            try:
                out = self._user_cmd("wpctl", "inspect", "@DEFAULT_AUDIO_SINK@", timeout=12).stdout
                props = dict(re.findall(r'^\s*\*?\s*([\w.]+) = "(.*)"\s*$', out, re.M))
                node = props.get("node.name", "")
                if node:
                    info = {"name": props.get("node.description") or props.get("node.nick") or node,
                            "kind": "bluetooth" if node.startswith("bluez") else
                                    "usb" if ".usb-" in node or "usb" in node.lower() else "other"}
            except Exception as e:
                # slow/failed wpctl ≠ "no output": keep the last known answer, don't cache the failure
                if c:
                    return c[1]
                return {"name": None, "kind": "unknown", "error": str(e)}
        elif self._active_output == "usb_dac":
            card = self._config["usb_dac"].get("_resolved_card")
            name = next((x["name"] for x in self.list_audio_cards() if x["index"] == card), None)
            info = {"name": name or f"karta {card}", "kind": "usb"}
        else:
            info = {"name": "ALSA default", "kind": "other"}
        self._sink_cache = (now, info)
        return info

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        # never hand the personal Soloist API key to clients (status goes to the WebUI/app/CLI)
        sol = (base["config"].get("spotify") or {}).get("soloist")
        if isinstance(sol, dict) and sol.get("api_key"):
            base["config"] = {**base["config"], "spotify": {**base["config"]["spotify"],
                              "soloist": {**sol, "api_key": "•••"}}}
        base["active_output"] = self._active_output
        # Status must not wait for wpctl: last known value, refreshed in the background.
        c = getattr(self, "_sink_cache", None)
        if c:
            base["sink"] = c[1]
        if (not c or time.monotonic() - c[0] >= 30) and not getattr(self, "_sink_busy", False):
            self._sink_busy = True
            def refresh():
                try:
                    self.current_sink()
                except Exception:
                    pass
                finally:
                    self._sink_busy = False
            threading.Thread(target=refresh, daemon=True).start()
        try:
            s    = self.playback_status()
            song = self.current_song()
            base["playback"]     = s.get("state", "unknown")
            base["volume"]       = s.get("volume", self._config["volume"])
            base["current_song"] = song.get("title", song.get("file", "—"))
        except Exception:
            base["playback"] = "disconnected"
        base["bluetooth"]      = self.bt_status()
        base["bt_receiver"]    = self.bt_receiver_status()
        base["usb_dac_enabled"]= self._config["usb_dac"]["enabled"]
        base["spotify_running"]= (
            self._spotify_proc is not None and self._spotify_proc.poll() is None
        )
        return base
