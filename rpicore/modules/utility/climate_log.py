"""Measurements of the climate sensor kept on the card, so that a restart doesn't lose them.

One line of a CSV file for every point (one in 5 minutes): time,temperature,humidity,pressure. That is 3 MB a year.
In memory it takes 2 MB a year, so long ranges are drawn without reading the card.
"""
from __future__ import annotations

import math
from array import array
from bisect import bisect_left, bisect_right
from pathlib import Path

STEP_S = 300
MAX_POINTS = 3 * 366 * 86400 // STEP_S          # three years, then the oldest year goes
_NONE = math.nan
_STEPS = [m * 60 for m in (10, 15, 20, 30, 60, 120, 180, 360, 720, 1440)]


def _val(x: float, digits: int) -> float | None:
    return None if math.isnan(x) else round(x, digits)


class ClimateLog:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path.home() / ".local/share/rpicore/climate.csv"
        self._t = array("d")
        self._v = (array("f"), array("f"), array("f"))      # temperature, humidity, pressure
        self._new_line = False                              # the last line was cut off (power cut)

    def __len__(self) -> int:
        return len(self._t)

    def load(self, now: float) -> None:
        """Read the file; broken lines are skipped. A time in the future comes from a clock that was wrong."""
        rows = []
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                line = ""
                for line in f:
                    try:
                        t, *v = (float(x) if x.strip() else _NONE for x in line.split(","))
                    except ValueError:
                        continue
                    if len(v) == 3 and 1.5e9 < t <= now + 86400 and not math.isnan(v[0]):
                        rows.append((t, *v))
                self._new_line = bool(line) and not line.endswith("\n")
        except FileNotFoundError:
            pass
        rows.sort(key=lambda r: r[0])
        self._v = tuple(array("f", (r[i] for r in rows)) for i in (1, 2, 3))
        self._t = array("d", (r[0] for r in rows))          # last, others may be reading by its length
        if len(rows) > MAX_POINTS:
            self._shorten()

    def _shorten(self) -> None:
        from rpicore.core.files import write_atomic
        cut = len(self._t) - MAX_POINTS * 2 // 3
        del self._t[:cut]
        for v in self._v:
            del v[:cut]
        write_atomic(self.path, "".join(self._line(i) for i in range(len(self._t))))
        self._new_line = False

    def _line(self, i: int) -> str:
        return f"{self._t[i]:.0f}," + ",".join(
            "" if math.isnan(v[i]) else f"{v[i]:.{d}f}" for v, d in zip(self._v, (2, 1, 1))) + "\n"

    def due(self, now: float) -> bool:
        return not self._t or now - self._t[-1] >= STEP_S

    def add(self, now: float, *values: float | None) -> None:
        """Raises OSError when it can't be written; the point stays at least in memory."""
        for v, x in zip(self._v, values):
            v.append(_NONE if x is None else x)
        self._t.append(now)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(("\n" if self._new_line else "") + self._line(len(self._t) - 1))
        self._new_line = False

    def rows(self, start: float, end: float = math.inf) -> list[tuple]:
        """Points as they were measured: (time, temperature, humidity, pressure)."""
        a, b = bisect_left(self._t, start), bisect_right(self._t, end)
        return [(self._t[i], *(_val(v[i], d) for v, d in zip(self._v, (2, 1, 1)))) for i in range(a, b)]

    def view(self, start: float, end: float, points: int) -> tuple[int, list[list]]:
        """At most *points* points between two times, and how many seconds one stands for. Longer ranges are averaged."""
        a, b = bisect_left(self._t, start), bisect_right(self._t, end)
        if b - a <= points:
            return STEP_S, [[round(t), *v] for t, *v in self.rows(start, end)]
        need = (self._t[b - 1] - self._t[a]) / points
        step = next((s for s in _STEPS if s >= need), math.ceil(need / 86400) * 86400)
        out = []
        while a < b:
            to = bisect_left(self._t, (self._t[a] // step + 1) * step, a, b)    # the same buckets wherever it starts
            row = [round(sum(self._t[a:to]) / (to - a))]
            for v, d in zip(self._v, (2, 1, 1)):
                have = [x for x in v[a:to] if not math.isnan(x)]
                row.append(round(sum(have) / len(have), d) if have else None)
            out.append(row)
            a = to
        return step, out

    @property
    def first(self) -> float | None:
        return self._t[0] if self._t else None
