"""
Bluetooth receiver: the Pi acts as a Bluetooth speaker (A2DP sink) for phones.

- PipeWire/WirePlumber does the audio: a phone's A2DP stream becomes a playback stream that
  goes to the default sink (USB DAC), like any other player.
- `bt-agent` (bluez-tools) answers pairing requests while the pairing window is open
  (discoverable + pairable for a few minutes, started from the WebUI or the app).
- The Pi's own speaker has priority: the Pi Zero 2 W has one radio for Wi-Fi and Bluetooth,
  and a phone→Pi→speaker relay would stutter. While the paired speaker is connected, the
  receiver is off: phones are disconnected and blocked, and unblocked when the speaker leaves.
- When a phone starts streaming, MPD is paused (the DAC can only play one of them).

State comes from BlueZ over D-Bus (`busctl … GetManagedObjects`, one call per poll).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

UUID_AUDIO_SOURCE = "0000110a-0000-1000-8000-00805f9b34fb"   # the device sends A2DP audio (a phone)
AGENT_PINS = Path("/run/rpicore/bt-agent.pins")
BLOCKED_FILE = Path.home() / ".local/share/rpicore/bt-receiver-blocked.json"
WP_CONF_NAME = "60-rpicore-bluetooth.conf"
WP_CONF = """\
# Written by rpicore (media module). Do not edit: rpicore rewrites it.
# - headless Pi has no active logind seat: without seat-monitoring disabled WirePlumber
#   never registers the Bluetooth audio endpoints
# - only A2DP roles: the Pi plays to a speaker (a2dp_source) and receives from phones
#   (a2dp_sink); no headset roles, so phone calls never get routed to the Pi
# - a phone's stream is a playback stream, linked to the default sink automatically
wireplumber.profiles = {
  main = {
    monitor.bluez.seat-monitoring = disabled
  }
}
monitor.bluez.properties = {
  bluez5.roles = [ a2dp_sink a2dp_source ]
  bluez5.media-source-role = playback
}
monitor.bluez.rules = [
  {
    matches = [ { device.name = "~bluez_card.*" } ]
    actions = { update-props = { bluez5.media-source-role = playback } }
  }
]
"""

RECEIVER_DEFAULTS: dict[str, Any] = {
    "enabled":        False,
    "name":           "RPIcore",   # what phones see in their Bluetooth list
    "pair_seconds":   180,         # how long the pairing window stays open
    "pause_mpd":      True,        # pause MPD when a phone starts playing
    "poll_interval":  3,
}


def _v(props: dict, key: str, default=None):
    """busctl --json wraps every value as {"type": …, "data": …}."""
    x = props.get(key)
    return x.get("data", default) if isinstance(x, dict) else default


class BtReceiverMixin:
    """Mixed into MediaModule (uses self._config, self.log, self._btctl, self._stop_event…)."""

    # ── config ─────────────────────────────────────────────────────────────────

    def _rx_cfg(self) -> dict:
        bt = self._config["bluetooth"]
        rx = bt.get("receiver")
        if not isinstance(rx, dict):
            rx = bt["receiver"] = {}
        for k, v in RECEIVER_DEFAULTS.items():
            rx.setdefault(k, v)
        return rx

    def _rx_init(self) -> None:
        self._rx_lock = threading.RLock()
        self._rx_agent_running = False
        self._rx_pair_until = 0.0
        self._rx_pair_timer: threading.Timer | None = None
        self._rx_state: dict = {"phones": [], "speaker_connected": False, "streaming": None}
        self._rx_active: set[str] = set()     # phones whose stream was active at the last poll
        self._rx_blocked: set[str] = set()
        try:
            self._rx_blocked = set(json.loads(BLOCKED_FILE.read_text()))
        except Exception:
            pass

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def _rx_start(self) -> None:
        """Called from start(). Always writes the WirePlumber config (the speaker needs it too)."""
        self._rx_write_wp_conf()
        if not shutil.which("busctl"):
            self.log.warning("BT receiver: busctl missing — receiver unavailable")
            return
        if self._rx_cfg()["enabled"]:
            self._rx_enable_bluez()
        t = threading.Thread(target=self._rx_loop, daemon=True, name="media-btrx")
        t.start()
        self._threads.append(t)

    def _rx_stop(self) -> None:
        """Called from stop(). Close the pairing window and stop the agent; paired phones stay."""
        try:
            self._rx_close_window()
        except Exception:
            pass
        self._rx_stop_agent()

    def _rx_write_wp_conf(self) -> None:
        """Install the WirePlumber fragment into the desktop user's config (restart WP if it changed)."""
        import pwd
        try:
            uid = self._get_uid()
            pw = pwd.getpwuid(uid)
            d = Path(pw.pw_dir) / ".config/wireplumber/wireplumber.conf.d"
            f = d / WP_CONF_NAME
            if f.exists() and f.read_text() == WP_CONF:
                return
            d.mkdir(parents=True, exist_ok=True)
            f.write_text(WP_CONF)
            for p in (d, d.parent, f):
                try:
                    os.chown(p, uid, pw.pw_gid)
                except OSError:
                    pass
            ok, out = self._wp_restart()
            self.log.info("WirePlumber Bluetooth config written (%s)%s", f,
                          "" if ok else f" — restart failed: {out}")
        except Exception as exc:
            self.log.warning("WirePlumber Bluetooth config: %s", exc)

    # ── BlueZ helpers ──────────────────────────────────────────────────────────

    def _rx_objects(self) -> dict:
        r = subprocess.run(["busctl", "--system", "--json=short", "call", "org.bluez", "/",
                            "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"],
                           capture_output=True, text=True, timeout=8)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or "busctl failed").strip())
        data = json.loads(r.stdout).get("data") or [{}]
        return data[0] if data else {}

    def _rx_scan_state(self) -> dict:
        """Phones (paired devices that send audio), the speaker, streams and AVRCP track info."""
        objs = self._rx_objects()
        speaker = (self._config["bluetooth"].get("mac") or "").upper()
        devs: dict[str, dict] = {}      # object path → device info
        adapter: dict = {}
        for path, ifaces in objs.items():
            if "org.bluez.Adapter1" in ifaces and not adapter:
                a = ifaces["org.bluez.Adapter1"]
                adapter = {"discoverable": bool(_v(a, "Discoverable")), "pairable": bool(_v(a, "Pairable")),
                           "alias": _v(a, "Alias", ""), "powered": bool(_v(a, "Powered"))}
            d = ifaces.get("org.bluez.Device1")
            if d is None:
                continue
            mac = str(_v(d, "Address", "")).upper()
            devs[path] = {
                "mac": mac, "name": _v(d, "Alias") or _v(d, "Name") or mac,
                "paired": bool(_v(d, "Paired")), "trusted": bool(_v(d, "Trusted")),
                "blocked": bool(_v(d, "Blocked")), "connected": bool(_v(d, "Connected")),
                "source": UUID_AUDIO_SOURCE in [u.lower() for u in (_v(d, "UUIDs") or [])],
                "speaker": mac == speaker, "streaming": False, "track": None,
            }
        for path, ifaces in objs.items():
            tr = ifaces.get("org.bluez.MediaTransport1")
            if tr is not None:
                dev = devs.get(_v(tr, "Device", ""))
                # an active transport of any device but the speaker = a phone sending audio to us
                if dev and not dev["speaker"] and _v(tr, "State") == "active":
                    dev["streaming"] = True
            mp = ifaces.get("org.bluez.MediaPlayer1")
            if mp is not None:
                dev = next((d for p, d in devs.items() if path.startswith(p + "/")), None)
                t = _v(mp, "Track") or {}
                if dev is not None and isinstance(t, dict):
                    def tv(k):
                        x = t.get(k)
                        return x.get("data") if isinstance(x, dict) else x
                    dev["track"] = {"title": tv("Title") or "", "artist": tv("Artist") or "",
                                    "album": tv("Album") or "",
                                    "duration": (tv("Duration") or 0) / 1000 or None,
                                    "elapsed": (_v(mp, "Position") or 0) / 1000,
                                    "status": _v(mp, "Status", "")}
        phones = [d for d in devs.values() if d["paired"] and not d["speaker"]
                  and (d["source"] or d["mac"] in self._rx_blocked)]
        spk = next((d for d in devs.values() if d["speaker"]), None)
        return {"adapter": adapter, "phones": phones,
                "speaker_connected": bool(spk and spk["connected"]),
                "new_pairings": [d for d in devs.values() if d["paired"] and not d["trusted"]
                                 and not d["speaker"]]}

    def _rx_enable_bluez(self) -> None:
        rx = self._rx_cfg()
        self._btctl("power on", timeout=5)
        if rx.get("name"):
            self._btctl(f"system-alias {rx['name']}", timeout=5)
        self._rx_start_agent()

    # ── pairing agent (bt-agent from bluez-tools) ──────────────────────────────

    def _rx_start_agent(self) -> None:
        """bt-agent -d answers without a terminal: with the pin file "* *" it confirms the
        numeric comparison phones show, and it authorizes services only for paired devices.
        BlueZ itself refuses pairing unless the adapter is pairable (the pairing window)."""
        if not shutil.which("bt-agent"):
            self.log.warning("BT receiver: bt-agent missing (apt install bluez-tools)")
            return
        with self._rx_lock:
            self._rx_stop_agent()
            AGENT_PINS.parent.mkdir(parents=True, exist_ok=True)
            AGENT_PINS.write_text("# rpicore: accept the passkey phones display\n* *\n")
            os.chmod(AGENT_PINS, 0o600)
            r = subprocess.run(["bt-agent", "-c", "DisplayYesNo", "-p", str(AGENT_PINS), "-d"],
                               capture_output=True, text=True, timeout=10)
            self._rx_agent_running = r.returncode == 0
            if not self._rx_agent_running:
                self.log.warning("bt-agent failed: %s", (r.stderr or r.stdout).strip()[:200])
            elif not self._rx_pair_until:
                time.sleep(0.5)            # bt-agent turns the adapter pairable on start
                self._btctl("pairable off", timeout=5)

    _AGENT_PAT = f"^bt-agent .*{AGENT_PINS}"     # anchored: never matches a shell quoting it

    def _rx_stop_agent(self) -> None:
        # bt-agent -d forks; it catches SIGTERM but does not exit (seen with bluez-tools
        # 2.0~20170911), which made systemd wait 90 s on rpicore stop. TERM, then KILL:
        # BlueZ drops the agent by itself when its D-Bus name disappears.
        subprocess.run(["pkill", "-TERM", "-f", self._AGENT_PAT], capture_output=True, timeout=5)
        for _ in range(10):
            if not self._rx_agent_alive():
                break
            time.sleep(0.1)
        else:
            subprocess.run(["pkill", "-KILL", "-f", self._AGENT_PAT], capture_output=True, timeout=5)
        self._rx_agent_running = False

    def _rx_agent_alive(self) -> bool:
        r = subprocess.run(["pgrep", "-f", self._AGENT_PAT], capture_output=True, timeout=5)
        return r.returncode == 0

    # ── pairing window ─────────────────────────────────────────────────────────

    def bt_receiver_pair(self, seconds: int | None = None) -> dict:
        """Make the Pi visible to phones for a few minutes so a new phone can pair."""
        rx = self._rx_cfg()
        if not rx["enabled"]:
            raise RuntimeError("Bluetooth přijímač je vypnutý")
        if self._rx_state.get("speaker_connected"):
            raise RuntimeError("Je připojený Bluetooth reproduktor – přijímač je vypnutý, dokud se neodpojí")
        secs = max(30, min(600, int(seconds or rx.get("pair_seconds", 180))))
        if not self._rx_agent_alive():
            self._rx_enable_bluez()
        self._btctl("power on", timeout=5)
        self._btctl(f"discoverable-timeout {secs}", timeout=5)
        self._btctl("pairable on", timeout=5)
        self._btctl("discoverable on", timeout=5)
        with self._rx_lock:
            if self._rx_pair_timer:
                self._rx_pair_timer.cancel()
            self._rx_pair_until = time.time() + secs
            self._rx_pair_timer = threading.Timer(secs, self._rx_close_window)
            self._rx_pair_timer.daemon = True
            self._rx_pair_timer.start()
        self.log.info("BT receiver: pairing window open for %d s", secs)
        return self.bt_receiver_status(refresh=True)

    def _rx_close_window(self) -> None:
        with self._rx_lock:
            if self._rx_pair_timer:
                self._rx_pair_timer.cancel()
            self._rx_pair_timer = None
            was_open = self._rx_pair_until > 0
            self._rx_pair_until = 0.0
        if was_open:
            self._btctl("discoverable off", timeout=5)
            self._btctl("pairable off", timeout=5)
            self.log.info("BT receiver: pairing window closed")

    def bt_receiver_stop_pairing(self) -> dict:
        self._rx_close_window()
        return self.bt_receiver_status(refresh=True)

    # ── on/off, phones ─────────────────────────────────────────────────────────

    def bt_receiver_set(self, enabled: bool, name: str | None = None) -> dict:
        rx = self._rx_cfg()
        rx["enabled"] = bool(enabled)
        if name is not None and str(name).strip():
            rx["name"] = str(name).strip()[:40]
        self._persist("bluetooth")
        if rx["enabled"]:
            self._rx_enable_bluez()
        else:
            self._rx_close_window()
            self._rx_stop_agent()
            for p in self._rx_state.get("phones", []):
                if p.get("connected"):
                    self._btctl(f"disconnect {p['mac']}", timeout=10)
        return self.bt_receiver_status(refresh=True)

    def bt_receiver_forget(self, mac: str) -> dict:
        """Unpair a phone (it has to pair again during a pairing window)."""
        mac = str(mac).upper()
        if mac == (self._config["bluetooth"].get("mac") or "").upper():
            raise ValueError("To je reproduktor, ne telefon")
        self._btctl(f"remove {mac}", timeout=10)
        if mac in self._rx_blocked:
            self._rx_blocked.discard(mac)
            self._rx_save_blocked()
        return self.bt_receiver_status(refresh=True)

    def bt_receiver_disconnect(self, mac: str | None = None) -> dict:
        """Disconnect the streaming phone (or the given one); it may connect again later."""
        for p in self._rx_state.get("phones", []):
            if p.get("connected") and (not mac or p["mac"] == str(mac).upper()):
                self._btctl(f"disconnect {p['mac']}", timeout=10)
        return self.bt_receiver_status(refresh=True)

    def bt_receiver_status(self, refresh: bool = False) -> dict:
        if refresh:
            try:
                self._rx_poll_once()
            except Exception as exc:
                self.log.debug("BT receiver refresh: %s", exc)
        rx = self._rx_cfg()
        st = self._rx_state
        left = max(0, int(self._rx_pair_until - time.time())) if self._rx_pair_until else 0
        return {
            "enabled":           rx["enabled"],
            "name":              rx.get("name", "RPIcore"),
            "available":         rx["enabled"] and not st.get("speaker_connected"),
            "speaker_connected": bool(st.get("speaker_connected")),
            "agent":             self._rx_agent_running,
            "pairing":           left > 0,
            "pairing_left":      left,
            "phones":            [{k: p[k] for k in ("mac", "name", "connected", "streaming", "blocked")}
                                  for p in st.get("phones", [])],
            "streaming":         st.get("streaming"),
        }

    def bt_receiver_now_playing(self) -> dict:
        """What the streaming phone plays (AVRCP metadata), {} when no phone streams."""
        return dict(self._rx_state.get("streaming") or {})

    # ── policy loop ────────────────────────────────────────────────────────────

    def _rx_save_blocked(self) -> None:
        try:
            BLOCKED_FILE.parent.mkdir(parents=True, exist_ok=True)
            BLOCKED_FILE.write_text(json.dumps(sorted(self._rx_blocked)))
        except Exception as exc:
            self.log.debug("BT receiver blocked list: %s", exc)

    def _rx_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._rx_poll_once()
            except Exception as exc:
                self.log.debug("BT receiver poll: %s", exc)
            rx = self._rx_cfg()
            # idle receiver: poll slowly (only to undo blocks / notice the speaker)
            busy = rx["enabled"] or self._rx_blocked
            self._stop_event.wait(max(2, int(rx.get("poll_interval", 3))) if busy else 30)

    def _rx_poll_once(self) -> None:
        with self._rx_lock:
            rx = self._rx_cfg()
            st = self._rx_scan_state()
            speaker_on = st["speaker_connected"]

            # a phone paired during the window: trust it (reconnects without asking), close the window
            if rx["enabled"]:
                for d in st["new_pairings"]:
                    self._btctl(f"trust {d['mac']}", timeout=5)
                    self.log.info("BT receiver: paired %s (%s)", d["name"], d["mac"])
                    d["trusted"] = True
                if st["new_pairings"] and self._rx_pair_until:
                    threading.Thread(target=self._rx_close_window, daemon=True).start()

            # the speaker has priority: no phone may stay connected while it is connected
            if speaker_on or not rx["enabled"]:
                kick = [p for p in st["phones"] if p["connected"]]
                for p in kick:
                    self.log.info("BT receiver: %s → disconnecting %s",
                                  "speaker connected" if speaker_on else "receiver off", p["name"])
                    self._btctl(f"disconnect {p['mac']}", timeout=10)
                    p["connected"] = p["streaming"] = False
                if speaker_on:
                    if self._rx_pair_until:
                        threading.Thread(target=self._rx_close_window, daemon=True).start()
                    changed = False
                    for p in st["phones"]:      # blocked = the phone stops retrying the connection
                        if not p["blocked"]:
                            self._btctl(f"block {p['mac']}", timeout=5)
                            p["blocked"] = True
                        if p["mac"] not in self._rx_blocked:
                            self._rx_blocked.add(p["mac"])
                            changed = True
                    if changed:                 # SD card: write only when the list changes
                        self._rx_save_blocked()
            if not speaker_on and self._rx_blocked:
                for mac in sorted(self._rx_blocked):
                    self._btctl(f"unblock {mac}", timeout=5)
                    for p in st["phones"]:
                        if p["mac"] == mac:
                            p["blocked"] = False
                self.log.info("BT receiver: speaker gone — phones unblocked")
                self._rx_blocked.clear()
                self._rx_save_blocked()

            # a phone started streaming → pause MPD (the USB DAC can play only one of them)
            active = {p["mac"] for p in st["phones"] if p["streaming"]}
            started = active - self._rx_active
            self._rx_active = active
            if started and rx.get("pause_mpd", True) and getattr(self, "_mpd", None):
                try:
                    if self._cmd(self._mpd.status).get("state") == "play":
                        self.log.info("BT receiver: phone started playing — pausing MPD")
                        self._cmd(self._mpd.pause, 1)
                except Exception:
                    pass
            if started:
                self._bus.emit("media.bt_receiver", {"streaming": sorted(started)})

            # pairable only inside the pairing window (bt-agent or anything else may turn it on)
            if st["adapter"].get("pairable") and not self._rx_pair_until:
                self._btctl("pairable off", timeout=5)

            streaming = next((p for p in st["phones"] if p["streaming"]), None)
            self._rx_state = {
                "phones": st["phones"], "speaker_connected": speaker_on,
                "adapter": st["adapter"],
                "streaming": ({"mac": streaming["mac"], "name": streaming["name"],
                               **(streaming.get("track") or {})} if streaming else None),
            }
            if (rx["enabled"] and not speaker_on and not self._rx_agent_running
                    and time.time() - getattr(self, "_rx_agent_try", 0) > 60):
                self._rx_agent_try = time.time()     # bt-agent missing/failing: retry once a minute
                self._rx_enable_bluez()
