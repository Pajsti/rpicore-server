"""
Bluetooth receiver: the Pi acts as a Bluetooth speaker (A2DP sink) for phones.

- PipeWire/WirePlumber does the audio: a phone's A2DP stream becomes a playback stream that
  goes to the default sink (USB DAC), like any other player.
- A pairing agent (a `bluetoothctl` session on a pseudo-terminal, kept by rpicore) confirms
  pairing while the pairing window is open (discoverable + pairable for a few minutes, started
  from the WebUI or the app). `bt-agent -d` from bluez-tools was tried first: its daemon never
  answers BlueZ (the phone waits on "Pairing…") and ignores SIGTERM.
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
BLOCKED_FILE = Path.home() / ".local/share/rpicore/bt-receiver-blocked.json"
WP_CONF_NAME = "60-rpicore-bluetooth.conf"
WP_CONF = """\
# Written by rpicore (media module). Do not edit: rpicore rewrites it.
# - headless Pi has no active logind seat: without seat-monitoring disabled WirePlumber
#   never registers the Bluetooth audio endpoints
# - only A2DP roles: the Pi plays to a speaker (a2dp_source) and receives from phones
#   (a2dp_sink); no headset roles, so phone calls never get routed to the Pi
# - a phone's stream is a playback stream, linked to the default sink automatically
# - a phone's stream gets a big buffer (~85 ms): the Pi Zero shares one radio between Wi-Fi and
#   Bluetooth, packets arrive in bursts, and a small quantum turns every gap into a stutter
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
  {
    matches = [ { node.name = "~bluez_input.*" } ]
    actions = { update-props = { node.latency = "4096/48000" } }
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
        # the poll thread may hold the lock during slow Bluetooth calls: don't wait for it forever
        if self._rx_lock.acquire(timeout=5):
            try:
                self._rx_close_window()
            except Exception:
                pass
            finally:
                self._rx_lock.release()
        else:
            self.log.warning("BT receiver: busy, stopping without closing the pairing window")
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
                "speaker": mac == speaker, "streaming": False, "a2dp": False, "track": None,
            }
        for path, ifaces in objs.items():
            tr = ifaces.get("org.bluez.MediaTransport1")
            if tr is not None:
                dev = devs.get(_v(tr, "Device", ""))
                if dev:
                    dev["a2dp"] = True             # an A2DP stream is set up (idle or playing)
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

    # ── pairing agent (bluetoothctl on a pty) ─────────────────────────────────

    def _rx_start_agent(self) -> None:
        """Run `bluetoothctl --agent DisplayYesNo` as the default agent and answer its prompts:
        passkey confirmation / pairing only while the pairing window is open, service
        authorization unless the speaker is connected. BlueZ itself refuses pairing outside
        the window anyway (adapter not pairable)."""
        if not shutil.which("bluetoothctl"):
            self.log.warning("BT receiver: bluetoothctl missing (apt install bluez)")
            return
        with self._rx_lock:
            if self._stop_event.is_set():
                return                     # the module is stopping
            if self._rx_agent_alive():
                self._rx_agent_send("default-agent")      # e.g. after bt_pair's own agent
                return
            import pty
            master, slave = pty.openpty()
            try:
                proc = subprocess.Popen(["bluetoothctl", "--agent", "DisplayYesNo"],
                                        stdin=slave, stdout=slave, stderr=slave, close_fds=True,
                                        start_new_session=True)
            finally:
                os.close(slave)
            self._rx_agent = (proc, master)
            self._rx_agent_running = True
            threading.Thread(target=self._rx_agent_reader, args=(proc, master),
                             daemon=True, name="media-btagent").start()
            self._stop_event.wait(1)
            self._rx_agent_send("default-agent")
            if not self._rx_pair_until:
                time.sleep(0.5)            # registering an agent makes the adapter pairable
                self._btctl("pairable off", timeout=5)
        self.log.info("BT receiver: pairing agent running (bluetoothctl pid %s)", proc.pid)

    def _rx_agent_send(self, line: str) -> None:
        a = getattr(self, "_rx_agent", None)
        if a:
            try:
                os.write(a[1], (line + "\n").encode())
            except OSError:
                pass

    def _rx_agent_reader(self, proc, master: int) -> None:
        import re as _re
        import select
        buf = ""
        while proc.poll() is None:
            try:
                r, _, _ = select.select([master], [], [], 1.0)
                if not r:
                    continue
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            chunk = _re.sub(r"\x1b\[[0-9;]*[A-Za-z]|\r", "", data.decode(errors="replace"))
            buf = (buf + chunk)[-2000:]
            # Trust a phone the moment it is bonded: right after pairing it connects A2DP, and an
            # untrusted device would wait for authorization (the phone then says "Couldn't connect").
            for m in _re.finditer(r"Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2}) (?:Paired|Bonded): yes", chunk):
                if self._rx_pair_until and m.group(1) != (self._config["bluetooth"].get("mac") or "").upper():
                    try:
                        os.write(master, f"trust {m.group(1)}\n".encode())
                    except OSError:
                        pass
                    self.log.info("BT receiver: trusting %s right after pairing", m.group(1))
            if "(yes/no)" not in buf:
                continue
            prompt = buf[buf.rfind("[agent]"):] if "[agent]" in buf else buf[-300:]
            buf = ""
            pairing = bool(self._rx_pair_until) and self._rx_cfg()["enabled"]
            if "Authorize service" in prompt:
                ok = self._rx_cfg()["enabled"] and not self._rx_state.get("speaker_connected")
            else:                          # Confirm passkey / Accept pairing / Authorize
                ok = pairing
            self.log.info("BT receiver agent: %s → %s", " ".join(prompt.split())[:120],
                          "yes" if ok else "no")
            try:
                os.write(master, b"yes\n" if ok else b"no\n")
            except OSError:
                break
        try:
            os.close(master)
        except OSError:
            pass
        a = getattr(self, "_rx_agent", None)
        if a and a[0] is proc:
            self._rx_agent = None
            self._rx_agent_running = False

    def _rx_stop_agent(self) -> None:
        a = getattr(self, "_rx_agent", None)
        self._rx_agent = None
        self._rx_agent_running = False
        if not a:
            return
        proc, _ = a
        try:
            proc.terminate()               # no write to the pty here, that could block
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

    def _rx_agent_alive(self) -> bool:
        a = getattr(self, "_rx_agent", None)
        return bool(a and a[0].poll() is None)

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
            if started:
                # the DAC may have been re-plugged: WirePlumber then opens it at its own saved
                # (often low) volume, MPD/rpicore would only fix it on the next volume change
                try:
                    self._apply_dac_volume()
                except Exception as exc:
                    self.log.debug("DAC volume: %s", exc)
            if started and rx.get("pause_mpd", True) and getattr(self, "_mpd", None):
                try:
                    if self._cmd(self._mpd.status).get("state") == "play":
                        self.log.info("BT receiver: phone started playing — pausing MPD")
                        self._cmd(self._mpd.pause, 1)
                except Exception:
                    pass
            if started:
                self._bus.emit("media.bt_receiver", {"streaming": sorted(started)})

            # A phone connected but A2DP did not come up (seen right after pairing: the phone's own
            # attempt hangs and it says "Couldn't connect") → the Pi connects the audio itself.
            if rx["enabled"] and not speaker_on:
                now = time.time()
                waiting = getattr(self, "_rx_no_a2dp", {})
                for p in st["phones"]:
                    if p["connected"] and not p["a2dp"]:
                        since = waiting.setdefault(p["mac"], now)
                        last = getattr(self, "_rx_a2dp_try", {}).get(p["mac"], 0)
                        if now - since >= 6 and now - last > 60:
                            self._rx_a2dp_try = {**getattr(self, "_rx_a2dp_try", {}), p["mac"]: now}
                            self.log.info("BT receiver: %s connected without audio — connecting A2DP", p["name"])
                            threading.Thread(target=self._btctl, args=(f"connect {p['mac']}",),
                                             kwargs={"timeout": 25}, daemon=True).start()
                    else:
                        waiting.pop(p["mac"], None)
                self._rx_no_a2dp = waiting

            # pairable only inside the pairing window (registering an agent turns it on)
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
                    and not self._stop_event.is_set()
                    and time.time() - getattr(self, "_rx_agent_try", 0) > 60):
                self._rx_agent_try = time.time()     # agent died / missing: retry once a minute
                self._rx_enable_bluez()
