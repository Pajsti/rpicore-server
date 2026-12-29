"""
Intercom: a voice from the phone or the browser on a speaker connected to the Pi.

The sender posts short pieces of raw sound one after another. A thread pours them into a player (pw-cat
or aplay) and fills the gaps with silence, so a piece that comes late doesn't stop the speaker. Which
speaker it is has a setting of its own; the media module doesn't know about it and needn't be running.
"""
from __future__ import annotations

import collections
import contextlib
import json
import math
import os
import re
import secrets
import select
import shutil
import subprocess
import threading
import time
from array import array
from pathlib import Path
from typing import Callable

RATE = 16000                    # samples per second; mono, 16 bits, little-endian
SECOND = RATE * 2               # bytes
STEP = SECOND // 50             # what the player gets at once
MAX_PIECE = 3 * SECOND          # in one request
HOLD_S = 0.15                   # a voice starts this much later, so that a piece may be late
CATCH_UP_S = 0.25               # with more than this waiting, silence between words is left out
KEEP_S = 1.5                    # and with this much the oldest sound goes away
SILENT_S = 3                    # no piece for so long = the sender is gone
LINGER_S = 2                    # the player stays ready for the next sentence
MAX_S = 600                     # a button left on

RUN_DIR = Path("/run/user")
ALSA_DIR = Path("/proc/asound")
DRM_DIR = Path("/sys/class/drm")
BT_DIR = Path("/sys/class/bluetooth")

_MAC = r"(?:[0-9A-Fa-f]{2}[:_]){5}[0-9A-Fa-f]{2}"
_ORDER = {"bluetooth": 0, "usb": 1, "jack": 2, "other": 3, "hdmi": 4}


def check_device(value) -> None:
    """The setting: "" = choose by itself, bt:<MAC>, alsa:<card> or the name of a PipeWire output."""
    if not isinstance(value, str) or not re.fullmatch(r"[^\x00-\x1f]{0,200}", value):
        raise ValueError("Neplatný reproduktor")


# ── which speakers there are ─────────────────────────────────────────────────

def _run(cmd: list[str], timeout: float = 10, **kw) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL, **kw).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _sound_user() -> int | None:
    """The user whose PipeWire is running, None = there is only ALSA. RPIcore itself is root."""
    uids = sorted(int(p.parent.name) for p in RUN_DIR.glob("*/pipewire-0") if p.parent.name.isdigit())
    if len(uids) > 1:
        import pwd
        with contextlib.suppress(KeyError):
            own = pwd.getpwnam(os.environ.get("RPICORE_USER", "")).pw_uid
            return own if own in uids else uids[0]
    return uids[0] if uids else None


def _as_user(uid: int) -> dict:
    """How to start a program in that user's session."""
    args: dict = {"env": {"XDG_RUNTIME_DIR": str(RUN_DIR / str(uid)), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                          "LC_ALL": "C.UTF-8"}}
    if os.geteuid() == 0 and uid:
        import pwd
        args.update(user=uid, group=pwd.getpwuid(uid).pw_gid, extra_groups=[])
    return args


def _kind(*texts) -> str:
    text = " ".join(str(t or "") for t in texts).lower()
    for kind, words in (("hdmi", "hdmi"), ("usb", "usb"), ("jack", "headphone|bcm2835|mailbox")):
        if re.search(words, text):
            return kind
    return "other"


def _name(kind: str, text: str) -> str:
    if kind in ("hdmi", "jack"):
        return {"hdmi": "HDMI", "jack": "Jack 3,5 mm"}[kind]
    return re.sub(r"\s+(Analog|Digital) (Stereo|Mono|Surround).*$", "", text).strip()


def _pipewire_outputs(uid: int) -> list[dict]:
    out = []
    try:
        nodes = json.loads(_run(["pw-dump"], **_as_user(uid)) or "[]")
    except ValueError:
        return out
    for node in nodes:
        p = (node.get("info") or {}).get("props") or {}
        target = p.get("node.name")
        # without any sound card PipeWire makes up an output that plays nowhere
        if p.get("media.class") != "Audio/Sink" or not target or p.get("factory.name") == "support.null-audio-sink":
            continue
        text = p.get("node.description") or p.get("node.nick") or target
        if text.startswith("Built-in Audio"):   # says less than the name of the card
            text = p.get("alsa.card_name") or p.get("api.alsa.card.name") or text
        bt = re.match(rf"bluez_output\.({_MAC})", target)
        if bt:
            out.append({"id": "bt:" + bt[1].replace("_", ":").upper(), "name": text, "kind": "bluetooth",
                        "connected": True, "target": target})
        else:
            kind = _kind(target, p.get("device.bus"), p.get("api.alsa.card.name"))
            out.append({"id": target, "name": _name(kind, text), "kind": kind, "connected": True, "target": target})
    return out


def _alsa_outputs() -> list[dict]:
    try:
        cards, pcm = (ALSA_DIR / "cards").read_text(), (ALSA_DIR / "pcm").read_text()
    except OSError:
        return []
    out = []
    for number, card, driver, text in re.findall(r"^\s*(\d+) \[(\S+)\s*\]: (\S+) - (.*)$", cards, re.M):
        device = re.search(rf"^{int(number):02d}-(\d+):.*playback", pcm, re.M)
        if not device:                          # only records, like the microphone of a webcam
            continue
        kind = _kind(card, driver, text)
        if kind == "hdmi" and not _screen():
            continue
        out.append({"id": f"alsa:{card}", "name": _name(kind, text), "kind": kind, "connected": True,
                    "target": f"plughw:CARD={card},DEV={int(device[1])}"})
    return out


def _screen() -> bool:
    """Is anything plugged into HDMI? ALSA offers the output either way."""
    states = [p.read_text().strip() for p in DRM_DIR.glob("card*-HDMI*/status")]
    return "connected" in states or not states


def _btctl(*args: str, timeout: float = 5) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", _run(["bluetoothctl", "--", *args], timeout))


def _paired() -> list[dict]:
    """Paired Bluetooth speakers, also the ones that are switched off. A phone isn't a speaker."""
    if not shutil.which("bluetoothctl") or not any(BT_DIR.glob("hci*")):
        return []
    text = _btctl("devices", "Paired")
    if "Device " not in text:
        text = _btctl("paired-devices")         # BlueZ before 5.65
    out = []
    for mac, name in re.findall(rf"^Device ({_MAC}) (.*)$", text, re.M):
        info = _btctl("info", mac)
        if "Audio Sink" in info:
            alias = re.search(r"^\s*Alias: (.+)$", info, re.M)
            out.append({"id": f"bt:{mac.upper()}", "name": (alias[1] if alias else name).strip(), "kind": "bluetooth",
                        "connected": False, "target": ""})
    return out


def _outputs() -> list[dict]:
    """What can be played on right now, the best choice first."""
    uid = _sound_user()
    return sorted(_alsa_outputs() if uid is None else _pipewire_outputs(uid), key=lambda s: _ORDER[s["kind"]])


def find_speakers() -> list[dict]:
    """The same with paired Bluetooth speakers that aren't connected."""
    found = _outputs()
    if _sound_user() is not None:               # Bluetooth plays only through PipeWire
        have = {s["id"] for s in found}
        found += [s for s in _paired() if s["id"] not in have]
    seen: collections.Counter = collections.Counter()
    for s in found:                             # two HDMI ports, two cards of the same kind
        seen[s["name"]] += 1
        if seen[s["name"]] > 1:
            s["name"] += f" ({seen[s['name']]})"
    return found


def _missing(device: str) -> dict:
    """The chosen speaker when it isn't there: its name can only be guessed from the setting."""
    kind = "bluetooth" if device.startswith("bt:") else _kind(device)
    text = re.sub(r"^(bt:|alsa:|alsa_output\.)(usb-)?|-\d+(\.[\w-]+)?$", "", device)
    return {"id": device, "name": _name(kind, text.replace("_", " ")), "kind": kind, "connected": False}


# ── playing ──────────────────────────────────────────────────────────────────

def _chime() -> bytes:
    """Ding-dong, to find out which speaker it is."""
    out = array("h")
    for freq, secs in ((880, 0.3), (659.3, 0.6)):
        for n in range(int(RATE * secs)):
            t = n / RATE
            out.append(int(9000 * min(1, t * 200) * math.exp(-6 * t) * math.sin(2 * math.pi * freq * t)))
    if out.itemsize == 2 and array("h", [1]).tobytes() != b"\x01\x00":
        out.byteswap()
    return out.tobytes()


def _quiet(piece: bytearray) -> bool:
    samples = array("h", bytes(piece))
    return max(samples) - min(samples) < 700


class Intercom:
    """One voice at a time on one speaker."""

    def __init__(self, log, device: Callable[[], str]) -> None:
        self._log = log
        self._device = device                   # asks for the setting
        self._lock = threading.Lock()
        self._who = ""                          # the one who is talking
        self._ending = False                    # said everything, the rest is being played
        self._since = self._heard = self._played = self._hold = 0.0
        self._sound = bytearray()               # waiting for the player
        self._over: dict[str, str] = {}         # the last ones who finished, with the reason when it went wrong
        self._thread: threading.Thread | None = None
        self._last: threading.Thread | None = None
        self._turn = 0                          # every player has its own; a changed one = give up
        self._speaker = ""
        self._ready = False
        self._error = ""

    def status(self) -> dict:
        with self._lock:
            return {"device": self._device(), "talking": bool(self._who), "ready": self._ready,
                    "speaker": self._speaker if self._ready else "", "error": self._error}

    def speakers(self) -> dict:
        """What can be chosen and what the automatic choice would take now."""
        found, device = find_speakers(), self._device()
        auto = found[0]["name"] if found else ""
        if device and all(s["id"] != device for s in found):
            found.append(_missing(device))
        return {"device": device, "automatic": auto,
                "speakers": [{k: s[k] for k in ("id", "name", "kind", "connected")} for s in found]}

    def talk(self, who: str, sound: bytes, end: bool = False) -> dict:
        """The next piece of a voice. RuntimeError = it can't be played, with a text for the user."""
        if not re.fullmatch(r"[\w-]{8,64}", who):
            raise ValueError("Neplatné označení hovoru")
        if len(sound) % 2 or len(sound) > MAX_PIECE:
            raise ValueError("Neplatný zvuk")
        now = time.monotonic()
        with self._lock:
            if who in self._over:               # a late piece, or the first one after it went wrong
                if self._over[who]:
                    raise RuntimeError(self._over[who])
                return {"ready": False, "ended": True}
            if self._who and self._who != who:
                if not self._ending:
                    raise RuntimeError("Do kamery teď mluví někdo jiný")
                self._finish("")
            if self._who != who:
                self._who, self._since, self._ending, self._error = who, now, False, ""
            self._heard = now
            if len(self._sound) > KEEP_S * SECOND:
                del self._sound[:len(self._sound) - int(KEEP_S / 2 * RATE) * 2]
            if sound:
                if not self._sound:
                    self._hold = now + HOLD_S
                self._sound += sound
            self._ending = self._ending or end
            if self._thread is None:
                self._turn += 1
                self._thread = threading.Thread(target=self._play, args=(self._turn, self._last), daemon=True,
                                                name="camera-intercom")
                self._last = self._thread
                self._thread.start()
            return {"ready": self._ready, "speaker": self._speaker if self._ready else ""}

    def test(self, timeout: float = 40) -> str:
        """Play a chime on the chosen speaker and say which one it is."""
        who = "test-" + secrets.token_hex(8)
        self.talk(who, _chime(), end=True)
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            with self._lock:
                if who in self._over:
                    if self._over[who]:
                        raise RuntimeError(self._over[who])
                    return self._speaker
            time.sleep(0.05)
        raise RuntimeError("Reproduktor neodpovídá")

    def stop(self, reason: str = "Interkom byl vypnut") -> None:
        """End everything now: the module stops, or another speaker was chosen."""
        with self._lock:
            self._turn += 1
            if self._who:
                self._finish(reason)
            self._sound.clear()
            self._thread, self._ready = None, False

    def _finish(self, reason: str) -> None:
        """The one who is talking is done. Called with the lock."""
        self._over[self._who] = reason
        while len(self._over) > 16:
            del self._over[next(iter(self._over))]
        self._who, self._ending = "", False

    def _next(self, turn: int) -> bytes | None:
        """What to play now: the voice, or silence. None = enough."""
        now = time.monotonic()
        with self._lock:
            if turn != self._turn:
                return None
            if self._sound and now >= self._hold:
                while len(self._sound) > CATCH_UP_S * SECOND and _quiet(self._sound[:STEP]):
                    del self._sound[:STEP]
                piece = bytes(self._sound[:STEP])
                del self._sound[:STEP]
                self._played = now
                return piece.ljust(STEP, b"\0")
            if self._who and not self._sound:
                if self._ending:
                    self._finish("")
                elif now - self._heard > SILENT_S:
                    self._who = ""              # may go on later with the same mark
                elif now - self._since > MAX_S:
                    self._finish("Mluvení se po 10 minutách samo vypnulo")
            if not self._who and not self._sound and now - self._played > LINGER_S:
                self._thread, self._ready = None, False
                return None
        return bytes(STEP)

    def _play(self, turn: int, before: threading.Thread | None) -> None:
        proc = None
        try:
            if before:
                before.join(5)                  # it may still hold the speaker
            speaker = self._pick(turn)
            proc = self._start(speaker)
            with self._lock:
                if turn != self._turn:
                    return
                self._speaker, self._ready, self._played = speaker["name"], True, time.monotonic()
            self._log.info("Intercom → %s", speaker["name"])
            fd = proc.stdin.fileno()
            poll = select.poll()
            poll.register(fd, select.POLLOUT)
            while (data := self._next(turn)) is not None:
                # the player takes the sound at the speed it plays, that is what keeps the time here
                if not poll.poll(3000):
                    raise RuntimeError("Reproduktor nehraje, možná ho používá něco jiného")
                os.write(fd, data)
        except Exception as exc:
            self._fail(turn, self._why(exc, proc))
        finally:
            if proc:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                proc.kill()                     # only silence is left in it
                proc.wait()
                proc.stderr.close()

    @staticmethod
    def _why(exc: Exception, proc) -> str:
        if not isinstance(exc, OSError):
            return str(exc) or type(exc).__name__
        if proc is None:
            return "Chybí program pro přehrávání zvuku" if isinstance(exc, FileNotFoundError) else str(exc)
        with contextlib.suppress(subprocess.TimeoutExpired):        # the player gave up, it says why
            proc.wait(timeout=1)
            said = proc.stderr.read().decode(errors="replace").strip()
            if "busy" in said.lower():
                return "Reproduktor teď používá něco jiného, třeba hudba"
        return "Reproduktor přestal hrát, možná se odpojil"

    def _fail(self, turn: int, text: str) -> None:
        with self._lock:
            if turn != self._turn:
                return
            if self._who:
                self._finish(text)
            self._error = text
            self._sound.clear()
            self._thread, self._ready = None, False
        self._log.warning("Intercom: %s", text)

    def _pick(self, turn: int) -> dict:
        """The speaker from the settings, or the best one. A sleeping Bluetooth speaker is woken up."""
        device = self._device()
        ready = [s for s in _outputs() if not device or s["id"] == device]
        if ready:
            return ready[0]
        asleep = [s for s in _paired() if not device or s["id"] == device] if _sound_user() is not None else []
        if not asleep:
            raise RuntimeError("Vybraný reproduktor není připojený" if device else "Žádný reproduktor není připojený")
        speaker = asleep[0]
        self._log.info("Intercom: connecting %s", speaker["name"])
        answer = _btctl("connect", speaker["id"][3:], timeout=20)
        until = time.monotonic() + (1 if "Failed" in answer else 8)
        while time.monotonic() < until and turn == self._turn:
            for s in _outputs():                # it appears a moment later
                if s["id"] == speaker["id"]:
                    return s
            time.sleep(0.5)
        raise RuntimeError(f"Reproduktor {speaker['name']} se nepodařilo připojit. Je zapnutý a blízko?")

    @staticmethod
    def _start(speaker: dict):
        """The player, waiting for sound on its input."""
        uid = _sound_user()
        if speaker["id"].startswith("alsa:") or uid is None:
            cmd, args = ["aplay", "-q", "-D", speaker["target"], "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1",
                         "--buffer-time=200000", "-"], {}
        else:
            args = _as_user(uid)
            if "--raw" in _run(["pw-cat", "--help"], **args):
                # when the speaker goes away, the voice must not come out of another one
                cmd = ["pw-cat", "-p", "-a", "--rate", str(RATE), "--channels", "1", "--format", "s16",
                       "--target", speaker["target"], "-P",
                       "{ media.role=Communication node.description=Interkom node.dont-reconnect=true "
                       "node.dont-fallback=true }", "-"]
            else:                               # an older PipeWire can't play raw sound from a pipe
                cmd = ["ffmpeg", "-loglevel", "error", "-probesize", "32", "-f", "s16le", "-ar", str(RATE), "-ac", "1",
                       "-i", "pipe:0", "-f", "pulse", "-buffer_duration", "150", "-device", speaker["target"], "Interkom"]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **args)
        with contextlib.suppress(OSError, ImportError, AttributeError):
            import fcntl
            # a full pipe of the usual size would be two seconds of delay
            fcntl.fcntl(proc.stdin.fileno(), fcntl.F_SETPIPE_SZ, 8192)
        return proc
