"""Minimal client for the Spotify Soloist local WebSocket API (stdlib only).

Soloist (`--ws 127.0.0.1:PORT`) pushes JSON events: auth_state, playback_state,
track_changed, playback_changed, position_sync, volume_changed, device_changed …
See https://developer.spotify.com/documentation/soloist/reference/websocket-api

`events()` yields decoded event dicts; `apply_event()` folds them into the same
now-playing dict that the librespot --onevent hook writes (spotify-state.json).
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
from typing import Any, Callable, Iterator


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed")
        buf += chunk
    return buf


def _send_frame(sock: socket.socket, opcode: int, payload: bytes = b"") -> None:
    """Client frames must be masked (RFC 6455 §5.3)."""
    head = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack("!H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", n)
    mask = os.urandom(4)
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def send_command(sock: socket.socket, command: str, **fields: Any) -> None:
    _send_frame(sock, 0x1, json.dumps({"type": "command", "command": command, **fields}).encode())


def connect(host: str, port: int, timeout: float = 5.0) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                  "Sec-WebSocket-Version: 13\r\n\r\n").encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = sock.recv(1)            # nothing past the header: the first message may follow at once
        if not chunk:
            raise ConnectionError("no WebSocket handshake")
        resp += chunk
        if len(resp) > 16384:
            raise ConnectionError("handshake too long")
    if b" 101 " not in resp.split(b"\r\n", 1)[0]:
        raise ConnectionError(resp.split(b"\r\n", 1)[0].decode(errors="replace"))
    return sock


def events(host: str, port: int, stop=None, alive: Callable[[], bool] | None = None
           ) -> Iterator[dict]:
    """Yield events until the socket closes, `stop` is set or `alive()` turns False."""
    sock = connect(host, port)
    try:
        send_command(sock, "get_state")
        yield from _messages(sock, lambda: not (stop is not None and stop.is_set())
                             and (alive is None or alive()))
    finally:
        try:
            _send_frame(sock, 0x8)
        except OSError:
            pass
        sock.close()


class SoloistError(RuntimeError):
    """Soloist answered a command with an `error` event."""


def request(host: str, port: int, command: str, expect: str = "command_result",
            timeout: float = 6.0, **fields: Any) -> dict:
    """Send one command on a short-lived connection and return Soloist's answer: the
    `command_result` for control commands, or the event named by `expect` for queries
    (get_queue → queue_changed). An `error` event raises SoloistError."""
    sock = connect(host, port, timeout=timeout)
    deadline = time.monotonic() + timeout
    try:
        send_command(sock, command, **fields)
        for ev in _messages(sock, lambda: time.monotonic() < deadline, poll=0.5):
            t = ev.get("type")
            if t == "error":
                raise SoloistError(str(ev.get("message") or "Soloist error"))
            if t == expect and (expect != "command_result" or ev.get("command") in (None, command)):
                return ev
        raise TimeoutError(f"Soloist neodpověděl na {command}")
    finally:
        try:
            _send_frame(sock, 0x8)
        except OSError:
            pass
        sock.close()


def _messages(sock: socket.socket, keep_going: Callable[[], bool], poll: float = 2.0
              ) -> Iterator[dict]:
    """Decode JSON text messages from the socket while `keep_going()` is True."""
    sock.settimeout(poll)
    msg, msg_op = b"", 0
    while keep_going():
        try:
            b0, b1 = _recv_exact(sock, 2)
        except socket.timeout:
            continue
        sock.settimeout(10.0)               # rest of a frame arrives promptly
        fin, op, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
        if n == 126:
            n = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if b1 & 0x80 else b""
        data = _recv_exact(sock, n) if n else b""
        sock.settimeout(poll)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if op == 0x8:                       # close
            return
        if op == 0x9:                       # ping → pong
            _send_frame(sock, 0xA, data)
            continue
        if op in (0x1, 0x2):
            msg, msg_op = data, op
        elif op == 0x0:
            msg += data
        else:
            continue
        if fin and msg_op == 0x1:
            try:
                ev = json.loads(msg.decode("utf-8"))
            except ValueError:
                ev = None
            msg = b""
            if isinstance(ev, dict):
                yield ev


# ── event → now-playing dict ──────────────────────────────────────────────────

def _name(entity: Any) -> str:
    if not isinstance(entity, dict):
        return ""
    dec = entity.get("decorations") or {}
    return ((dec.get("identity") or {}).get("name") or entity.get("name") or "").strip()


def _cover(entity: dict) -> str:
    covers = ((entity.get("decorations") or {}).get("visual_identity") or {}).get("cover") or []
    best = ""
    for want in ("large", "default", "xlarge", "small"):
        for c in covers:
            if isinstance(c, dict) and c.get("size") == want:
                url = c.get("url") or c.get("uri") or ""
                if url:
                    return url
    for c in covers:
        if isinstance(c, dict):
            best = best or c.get("url") or c.get("uri") or ""
        elif isinstance(c, str):
            best = best or c
    return best


def _apply_item(st: dict, item: Any) -> None:
    if not isinstance(item, dict):
        return
    dec = item.get("decorations") or {}
    parent = (dec.get("parent") or {}).get("entity") or dec.get("parent") or {}
    creators = [n for n in (_name(c.get("entity", c)) if isinstance(c, dict) else str(c)
                            for c in (dec.get("creators") or [])) if n]
    st.update(track_id=item.get("uri", ""), name=_name(item), artists=creators,
              album=_name(parent),
              duration_ms=int((dec.get("playback") or {}).get("duration_ms") or 0),
              cover=_cover(item))


_STATUS = {"playing": "play", "buffering": "play", "paused": "pause", "idle": "stop"}


def _apply_position(st: dict, pos: Any) -> None:
    if isinstance(pos, dict):
        st["position_ms"] = int(pos.get("position_ms") or 0)
        ts = pos.get("timestamp_ms")
        st["ts"] = (float(ts) / 1000.0) if ts else time.time()
    elif isinstance(pos, (int, float)):
        st["position_ms"], st["ts"] = int(pos), time.time()


def _apply_options(st: dict, opts: Any) -> None:
    if isinstance(opts, dict):
        if "shuffle" in opts:
            st["shuffle"] = bool(opts.get("shuffle"))
        if opts.get("repeat") in ("off", "context", "track"):
            st["repeat"] = opts["repeat"]


def _apply_context(st: dict, ctx: Any) -> None:
    if isinstance(ctx, dict):
        st["context"] = _name(ctx)
        st["context_type"] = ctx.get("entity_type") or ""


def apply_event(st: dict, ev: dict) -> bool:
    """Fold one Soloist event into `st`; True when something visible changed."""
    t = ev.get("type")
    if t == "auth_state":
        st["connected"] = bool(ev.get("logged_in"))
        if not ev.get("logged_in"):
            st["state"] = "stop"
    elif t == "playback_state":
        st["connected"] = True
        _apply_item(st, ev.get("item"))
        st["state"] = _STATUS.get(ev.get("status"), st.get("state", "stop"))
        _apply_position(st, ev.get("position"))
        if ev.get("volume") is not None:
            st["volume"] = ev.get("volume")
        _apply_options(st, ev.get("options"))
        _apply_context(st, ev.get("context"))
        acts = ev.get("available_actions")
        if isinstance(acts, dict):
            st["actions"] = sorted(acts)
    elif t == "options_changed":
        _apply_options(st, ev.get("options") if isinstance(ev.get("options"), dict) else ev)
    elif t == "context_changed":
        _apply_context(st, ev.get("context") if isinstance(ev.get("context"), dict) else ev)
    elif t == "track_changed":
        _apply_item(st, ev.get("item"))
    elif t == "playback_changed":
        st["state"] = _STATUS.get(ev.get("status"), st.get("state", "stop"))
        _apply_position(st, ev.get("position"))
        acts = ev.get("available_actions")
        if isinstance(acts, dict):
            st["actions"] = sorted(acts)
    elif t == "position_sync":
        _apply_position(st, ev.get("position"))
    elif t == "volume_changed":
        st["volume"] = ev.get("volume")
    elif t == "device_changed":
        if ev.get("is_active") is False:
            st["state"] = "stop"
    else:
        return False
    st["event"], st["event_ts"] = t, time.time()
    return True
