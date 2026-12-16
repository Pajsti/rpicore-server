"""
Lightweight synchronous event bus for inter-module communication.

Usage:
    bus = EventBus()
    bus.on("sensor.temp", lambda data: print(data))
    bus.emit("sensor.temp", {"value": 23.5})

Wildcard support:
    bus.on("sensor.*", handler)   # matches any sensor.X event
"""

from __future__ import annotations

import fnmatch
import logging
import threading
from collections import defaultdict
from typing import Any, Callable

log = logging.getLogger("rpicore.eventbus")

Handler = Callable[[dict[str, Any]], None]


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._lock = threading.Lock()
        self._history: list[tuple[str, dict]] = []   # last N events for debug
        self._history_limit = 200
        self._taps: list[Callable[[str, dict[str, Any]], None]] = []   # (event, data) – e.g. SSE push

    # ── subscribe ──────────────────────────────────────────────────────────────

    def on(self, event: str, handler: Handler) -> None:
        """Subscribe *handler* to *event* (supports fnmatch wildcards)."""
        with self._lock:
            self._handlers[event].append(handler)

    def off(self, event: str, handler: Handler) -> None:
        """Unsubscribe *handler* from *event*."""
        with self._lock:
            self._handlers[event] = [
                h for h in self._handlers[event] if h is not handler
            ]

    def tap(self, fn: Callable[[str, dict[str, Any]], None]) -> None:
        """Observe every event with its name (must not block – e.g. queue.put_nowait)."""
        with self._lock:
            self._taps.append(fn)

    def untap(self, fn: Callable[[str, dict[str, Any]], None]) -> None:
        with self._lock:
            self._taps = [t for t in self._taps if t is not fn]

    def once(self, event: str, handler: Handler) -> None:
        """Subscribe handler that auto-removes after first call."""
        def _wrapper(data):
            handler(data)
            self.off(event, _wrapper)
        self.on(event, _wrapper)

    # ── emit ───────────────────────────────────────────────────────────────────

    def emit(self, event: str, data: dict[str, Any] | None = None) -> int:
        """
        Fire *event* with *data*.
        Returns number of handlers called.
        """
        data = data or {}
        called = 0

        with self._lock:
            # snapshot to avoid mutation during iteration
            matched: list[Handler] = []
            for pattern, handlers in self._handlers.items():
                if fnmatch.fnmatch(event, pattern):
                    matched.extend(handlers)

            # record history
            self._history.append((event, data))
            if len(self._history) > self._history_limit:
                self._history.pop(0)
            taps = list(self._taps)

        for tap in taps:
            try:
                tap(event, data)
            except Exception as exc:
                log.error("Event tap raised on event '%s': %s", event, exc)

        for handler in matched:
            try:
                handler(data)
                called += 1
            except Exception as exc:
                log.error("Handler %s raised on event '%s': %s",
                          handler.__qualname__, event, exc, exc_info=True)

        return called

    # ── async emit (fire-and-forget in thread) ─────────────────────────────────

    def emit_async(self, event: str, data: dict[str, Any] | None = None) -> None:
        t = threading.Thread(target=self.emit, args=(event, data), daemon=True)
        t.start()

    # ── introspection ──────────────────────────────────────────────────────────

    def get_history(self, limit: int = 20) -> list[tuple[str, dict]]:
        return self._history[-limit:]

    def get_listeners(self) -> dict[str, int]:
        with self._lock:
            return {k: len(v) for k, v in self._handlers.items() if v}
