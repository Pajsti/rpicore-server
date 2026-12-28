"""
Fishfeeder Module v1.0.0
========================
Krmítko pro rybičky — relé na GPIO Raspberry Pi (port standalone projektu
`fishfeeder` do rpicore).

- Relé je přímo na GPIO (výchozí BCM 17 = fyzický pin 11, aktivní HIGH)
- Plánované krmení podle systémového času RPi (NTP), více časů denně
- Ruční krmení z dashboardu / automatizace (`module:fishfeeder:feed_now`)
- Historie krmení přežije restart (~/.local/share/rpicore/fishfeeder.json)
- Naplánované krmení proběhne nejvýš jednou, i když se RPIcore v té minutě restartuje
  nebo se hodiny vrátí. Krmení, které propadlo, se nedohání: zapíše se do historie
  jako „vynecháno“ a pošle se událost `fishfeeder.missed`.

Bezpečnost relé:
  Pin se nastaví do stavu OFF hned v load() — ještě před startem plánovače
  nebo webového rozhraní. Relé se vypíná i při chybě (finally), při stop()
  modulu i při ručním přerušení krmení.

Krmící cyklus (stejný jako v původním feeder.py), opakuje se `cycles`×:
  relé ON  pulse_on_ms → OFF gap_ms → ON pulse_on_ms → OFF pause_ms

Config:
  relay_pin:        17
  relay_active_high: true
  feed_times:       ["07:01"]     # HH:MM, prázdné = jen ruční krmení
  schedule_enabled: true
  cycles:           2
  pulse_on_ms:      1000
  gap_ms:           15000
  pause_ms:         2000
"""
from __future__ import annotations

import collections
import json
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from rpicore.core.files import write_atomic
from rpicore.modules.base import BaseModule, ModuleInfo, deep_merge

DEFAULTS: dict[str, Any] = {
    "relay_pin":         17,
    "relay_active_high": True,
    "feed_times":        ["07:01"],
    "schedule_enabled":  True,
    # "daily" = feed_times every day; "cycle" = cycle_days repeat in a loop,
    # e.g. [["07:00","18:00"], [], ["07:00","12:00","18:00"]] → 2×, nothing, 3×, 2×, …
    "schedule_mode":     "daily",
    "cycle_days":        [["07:01"]],
    "cycle_start":       "",       # YYYY-MM-DD of "day 1" (set automatically)
    "cycles":            2,
    "pulse_on_ms":       1000,
    "gap_ms":            15000,
    "pause_ms":          2000,
}

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_STATE_FILE = Path.home() / ".local" / "share" / "rpicore" / "fishfeeder.json"
_HISTORY_MAX = 50
_SLOT = "%Y-%m-%d %H:%M"      # one planned feeding; as text it also sorts by time
_MISSED = "vynecháno"
# The web server and the clock (NTP) come up after this module; a report sent earlier wouldn't reach the app
# or would be about a wrong time.
_REPORT_AFTER_S = 120
_PLAN_KEYS = {"feed_times", "schedule_enabled", "schedule_mode", "cycle_days", "cycle_start"}


class _Relay:
    """GPIO relay with gpiozero → RPi.GPIO → simulation fallback."""

    def __init__(self, pin: int, active_high: bool, log) -> None:
        self.pin = pin
        self.active_high = active_high
        self.backend = "sim"
        self._dev = None
        self._gpio = None
        self._is_on = False
        try:
            from gpiozero import OutputDevice  # type: ignore
            self._dev = OutputDevice(pin, active_high=active_high, initial_value=False)
            self.backend = "gpiozero"
        except Exception as exc:
            log.debug("gpiozero unavailable (%s), trying RPi.GPIO", exc)
            try:
                import RPi.GPIO as GPIO  # type: ignore
                GPIO.setmode(GPIO.BCM)
                GPIO.setwarnings(False)
                GPIO.setup(pin, GPIO.OUT, initial=self._level(False, GPIO))
                self._gpio = GPIO
                self.backend = "RPi.GPIO"
            except Exception as exc2:
                log.warning("GPIO not available (%s) — relay is SIMULATED", exc2)

    def _level(self, on: bool, GPIO):
        return GPIO.HIGH if on == self.active_high else GPIO.LOW

    def on(self) -> None:
        if self._dev:
            self._dev.on()
        elif self._gpio:
            self._gpio.output(self.pin, self._level(True, self._gpio))
        self._is_on = True

    def off(self) -> None:
        try:
            if self._dev:
                self._dev.off()
            elif self._gpio:
                self._gpio.output(self.pin, self._level(False, self._gpio))
        finally:
            self._is_on = False

    @property
    def is_on(self) -> bool:
        return self._is_on

    def close(self) -> None:
        self.off()
        if self._dev:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None
        elif self._gpio:
            try:
                self._gpio.cleanup(self.pin)
            except Exception:
                pass
            self._gpio = None


class FishfeederModule(BaseModule):
    INFO = ModuleInfo(
        name="fishfeeder",
        version="1.0.0",
        description="Krmítko pro rybičky — relé na GPIO + plánované krmení",
        requires_packages=["python3-gpiozero"],
    )
    # Hard limits so a typo in the UI can't keep the motor running for minutes.
    LIMITS = {
        "relay_pin":   ("GPIO pin relé", 0, 27),
        "cycles":      ("Počet cyklů", 1, 20),
        "pulse_on_ms": ("Pulz relé (ms)", 50, 10_000),
        "gap_ms":      ("Mezera (ms)", 0, 120_000),
        "pause_ms":    ("Pauza (ms)", 0, 120_000),
    }

    def __init__(self, config: dict, event_bus) -> None:
        cfg = dict(config or {})
        # migrate the standalone feeder.py config (feed_hour / feed_minute)
        if "feed_times" not in cfg and "feed_hour" in cfg:
            cfg["feed_times"] = [f"{int(cfg['feed_hour']):02d}:{int(cfg.get('feed_minute', 0)):02d}"]
        cfg.pop("feed_hour", None)
        cfg.pop("feed_minute", None)
        super().__init__(deep_merge(DEFAULTS, cfg), event_bus)

        self._relay: _Relay | None = None
        self._feed_lock = threading.Lock()
        self._feeding = False
        self._abort = threading.Event()
        self._stop_event = threading.Event()
        self._sched_thread: threading.Thread | None = None
        self._feed_started: float | None = None
        self._feed_progress = (0, 0)  # (cycle, total)
        self._events = collections.deque(maxlen=200)
        # what survives a restart
        self._state_lock = threading.Lock()
        self._history: list[dict] = []
        self._slots: list[str] = []         # planned feedings already carried out
        self._checked = ""                  # planned feedings up to this minute are dealt with
        self._running: dict | None = None   # feeding in progress
        self._load_state()
        self._cut_off, self._running = self._running, None     # RPIcore ended in the middle of it

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def load(self) -> None:
        # Relay OFF as early as possible — before scheduler or web UI do anything.
        self._open_relay()

    def start(self) -> None:
        if self._relay is None:
            self._open_relay()
        self._begin_cycle()
        self._stop_event.clear()
        self._sched_thread = threading.Thread(target=self._scheduler_loop,
                                              daemon=True, name="fishfeeder-sched")
        self._sched_thread.start()
        self._event("sys", f"Krmítko spuštěno (GPIO{self._config['relay_pin']}, "
                           f"{self._relay.backend}); plán: {self._schedule_text()}")

    def stop(self) -> None:
        self._stop_event.set()
        self._abort.set()
        if self._relay:
            self._relay.off()
        if self._sched_thread:
            self._sched_thread.join(timeout=3)
            self._sched_thread = None
        self._event("sys", "Krmítko zastaveno")

    def unload(self) -> None:
        if self._relay:
            self._relay.close()
            self._relay = None

    def _open_relay(self) -> None:
        self._relay = _Relay(int(self._config["relay_pin"]),
                             bool(self._config["relay_active_high"]), self.log)
        self._relay.off()

    # ── feeding ────────────────────────────────────────────────────────────────

    def feed_now(self) -> dict:
        """Start a manual feeding cycle in the background."""
        return self._feed_async("ruční")

    def _feed_async(self, source: str) -> dict:
        with self._feed_lock:
            if self._feeding:
                self._event("err", "Krmení už běží, žádost ignorována")
                return {"ok": False, "error": "Krmení už běží"}
            self._feeding = True
            self._abort.clear()
        # Saved before the relay moves: a restart from now on must not feed a second time.
        self._running = {"ts": datetime.now().isoformat(timespec="seconds"), "source": source}
        self._save_state()
        threading.Thread(target=self._do_feed, args=(source,),
                         daemon=True, name="fishfeeder-feed").start()
        return {"ok": True}

    def _sleep(self, ms: float) -> bool:
        """Interruptible sleep. Returns False when feeding was aborted."""
        return not self._abort.wait(max(ms, 0) / 1000)

    def _do_feed(self, source: str) -> None:
        cfg = self._config
        cycles = int(cfg["cycles"])
        self._feed_started = time.time()
        self._event("feed", f"Krmení start ({source})")
        per_cycle = 2 * int(cfg["pulse_on_ms"]) + int(cfg["gap_ms"]) + int(cfg["pause_ms"])
        self._bus.emit("fishfeeder.started", {"source": source,
                                              "duration_s": round(cycles * per_cycle / 1000, 1)})
        aborted = False
        error = ""
        try:
            for i in range(cycles):
                self._feed_progress = (i + 1, cycles)
                for pause_key in ("gap_ms", "pause_ms"):
                    self._relay.on()
                    if not self._sleep(cfg["pulse_on_ms"]):
                        aborted = True
                        break
                    self._relay.off()
                    if not self._sleep(cfg[pause_key]):
                        aborted = True
                        break
                if aborted:
                    break
        except Exception as exc:
            error = str(exc)
            self.log.error("Feeding failed: %s", exc)
        finally:
            if self._relay:
                self._relay.off()  # bezpečnostní pojistka — relé vždy skončí vypnuté
            result = "přerušeno" if aborted else ("chyba" if error else "ok")
            self._running = None
            self._record(datetime.now().isoformat(timespec="seconds"), source, result, cycles)
            self._save_state()
            with self._feed_lock:
                self._feeding = False
            self._feed_progress = (0, 0)
            self._feed_started = None

        if error:
            self._event("err", f"Chyba při krmení: {error}")
        elif aborted:
            self._event("err", "Krmení přerušeno")
        else:
            self._event("feed", "Nakrmeno")
        self._bus.emit("fishfeeder.fed", {"source": source, "result": result})

    def stop_feeding(self) -> dict:
        """Abort a running feeding cycle (relay goes OFF immediately)."""
        if not self._feeding:
            return {"ok": False, "error": "Krmení neběží"}
        self._abort.set()
        if self._relay:
            self._relay.off()
        return {"ok": True}

    def test_relay(self, ms: int = 500) -> dict:
        """Short single relay pulse — to check wiring."""
        ms = max(50, min(int(ms), 3000))
        with self._feed_lock:
            if self._feeding:
                return {"ok": False, "error": "Krmení právě běží"}
            self._feeding = True
        try:
            self._relay.on()
            time.sleep(ms / 1000)
        finally:
            self._relay.off()
            with self._feed_lock:
                self._feeding = False
        self._event("sys", f"Test relé ({ms} ms)")
        return {"ok": True}

    # ── scheduler ──────────────────────────────────────────────────────────────

    def _scheduler_loop(self) -> None:
        started, minute = time.monotonic(), ""
        while not self._stop_event.is_set():
            now = datetime.now()
            slot = now.strftime(_SLOT)
            if slot != minute and time.monotonic() - started >= _REPORT_AFTER_S:
                minute = slot
                try:
                    self._report_missed(now)
                except Exception as exc:            # feeding must go on whatever happens here
                    self.log.error("Checking for missed feedings failed: %s", exc)
                    self._checked = ""
            if (self._config.get("schedule_enabled", True)
                    and slot[11:] in self.times_for(now.date())
                    and slot not in self._slots):
                self._slots = [*self._slots, slot][-_HISTORY_MAX:]
                self._feed_async("automatické")
            self._stop_event.wait(1.0)

    def _report_missed(self, now: datetime) -> None:
        """Planned feedings nobody carried out, because RPIcore didn't run or the clock jumped over them.
        They are only reported: the owner may have fed the fish by hand in the meantime."""
        cut, self._cut_off = self._cut_off, None
        if cut:
            self._record(cut["ts"], cut["source"], "přerušeno", int(self._config["cycles"]))
            self._event("err", f"Krmení z {cut['ts'][11:16]} přerušil restart nebo výpadek")
            self._bus.emit("fishfeeder.fed", {"source": cut["source"], "result": "přerušeno"})
        slot, last = now.strftime(_SLOT), (now - timedelta(minutes=1)).strftime(_SLOT)
        if self._checked > (now + timedelta(days=1)).strftime(_SLOT):
            self._checked = ""                      # the clock used to be wrong
        missed: list[str] = []
        if self._checked and self._config.get("schedule_enabled", True):
            day = max(date.fromisoformat(self._checked[:10]), now.date() - timedelta(days=31))
            while day <= now.date():
                missed += [s for s in (f"{day} {t}" for t in self.times_for(day))
                           if self._checked < s < slot and s not in self._slots]
                day += timedelta(days=1)
        first, self._checked = not self._checked, max(self._checked, last)
        for s in missed[-5:]:                       # a long outage must not push out the real feedings
            self._record(s.replace(" ", "T") + ":00", "automatické", _MISSED, 0)
        if missed:
            when = missed[-1].replace(" ", "T") + ":00"
            self._event("err", f"Vynechaná krmení: {len(missed)}, naposledy {when[8:10]}. {when[5:7]}. {when[11:16]}")
            self._bus.emit("fishfeeder.missed", {"count": len(missed), "last": when})
        if missed or cut or first:
            self._save_state()

    def _plan_changed(self) -> None:
        """The new plan says nothing about the time before now."""
        self._checked = (datetime.now() - timedelta(minutes=1)).strftime(_SLOT)
        self._save_state()

    @staticmethod
    def _norm(times) -> list[str]:
        out = []
        for t in times or []:
            m = _TIME_RE.match(str(t).strip())
            if m:
                out.append(f"{int(m.group(1)):02d}:{m.group(2)}")
        return sorted(set(out))

    @staticmethod
    def _strict_norm(times) -> list[str]:
        """Like _norm but rejects invalid entries (used when saving)."""
        out = []
        for t in times or []:
            m = _TIME_RE.match(str(t).strip())
            if not m:
                raise ValueError(f"Neplatný čas: {t!r} (formát HH:MM)")
            out.append(f"{int(m.group(1)):02d}:{m.group(2)}")
        return sorted(set(out))

    def _normalized_times(self) -> list[str]:
        return self._norm(self._config.get("feed_times", []))

    def _cycle_days(self) -> list[list[str]]:
        return [self._norm(d) for d in (self._config.get("cycle_days") or [])]

    def _has_cycle_start(self) -> bool:
        try:
            return bool(date.fromisoformat(str(self._config.get("cycle_start") or "")))
        except ValueError:
            return False

    def _cycle_start(self) -> date:
        return date.fromisoformat(str(self._config["cycle_start"])) if self._has_cycle_start() else date.today()

    def _begin_cycle(self) -> None:
        """A cycle saved while the module was stopped may not say when it began, and every day would be day 1."""
        if self._config.get("schedule_mode") == "cycle" and not self._has_cycle_start():
            self._config["cycle_start"] = date.today().isoformat()
            self._persist("cycle_start")

    def cycle_index(self, d: date | None = None) -> int | None:
        """0-based position of day *d* in the feeding cycle (None in daily mode)."""
        days = self._cycle_days()
        if self._config.get("schedule_mode") != "cycle" or not days:
            return None
        return ((d or date.today()) - self._cycle_start()).days % len(days)

    def times_for(self, d: date) -> list[str]:
        """Feeding times scheduled for calendar day *d*."""
        idx = self.cycle_index(d)
        if idx is not None:
            return self._cycle_days()[idx]
        if self._config.get("schedule_mode") == "cycle":
            return []
        return self._normalized_times()

    def _schedule_text(self) -> str:
        if not self._config.get("schedule_enabled", True):
            return "jen ruční"
        if self._config.get("schedule_mode") == "cycle":
            days = self._cycle_days()
            if not any(days):
                return "jen ruční"
            return "cyklus " + " | ".join(
                f"den {i + 1}: {', '.join(t) if t else '—'}" for i, t in enumerate(days))
        times = self._normalized_times()
        return ", ".join(times) if times else "jen ruční"

    def next_feed(self) -> str | None:
        if not self._config.get("schedule_enabled", True):
            return None
        now = datetime.now()
        horizon = max(2, len(self._cycle_days()) + 1)   # a full cycle + today
        for day in range(horizon):
            base = (now + timedelta(days=day)).replace(second=0, microsecond=0)
            for t in self.times_for(base.date()):
                h, m = map(int, t.split(":"))
                cand = base.replace(hour=h, minute=m)
                if cand > now:
                    return cand.isoformat(timespec="minutes")
        return None

    # ── configuration API (called from the dashboard) ─────────────────────────

    def set_schedule(self, feed_times: list[str], enabled: bool = True,
                     mode: str | None = None, cycle_days: list | None = None,
                     restart_cycle: bool = False) -> dict:
        """Save the plan. mode "daily" uses feed_times every day, mode "cycle"
        repeats cycle_days (one list of times per day, [] = no feeding)."""
        new: dict[str, Any] = {"feed_times": self._strict_norm(feed_times), "schedule_enabled": bool(enabled)}
        if mode is not None:
            if mode not in ("daily", "cycle"):
                raise ValueError("Režim musí být daily nebo cycle")
            new["schedule_mode"] = mode
        if cycle_days is not None:
            days = [self._strict_norm(d) for d in cycle_days]
            if not 1 <= len(days) <= 31:
                raise ValueError("Cyklus musí mít 1 až 31 dní")
            new["cycle_days"] = days
        if restart_cycle or not self._has_cycle_start():
            new["cycle_start"] = date.today().isoformat()            # today = day 1
        self._config.update(new)                                     # all of it is right, or nothing changes
        self._plan_changed()
        self._persist("feed_times", "schedule_enabled", "schedule_mode",
                      "cycle_days", "cycle_start")
        self._event("sys", f"Plán krmení uložen: {self._schedule_text()}")
        return self.get_state()

    def set_params(self, cycles: int, pulse_on_ms: int, gap_ms: int, pause_ms: int) -> dict:
        vals = {"cycles": cycles, "pulse_on_ms": pulse_on_ms,
                "gap_ms": gap_ms, "pause_ms": pause_ms}
        self.check_limits(vals)
        vals = {k: int(float(v)) for k, v in vals.items()}
        self._config.update(vals)
        self._persist(*vals)
        self._event("sys", "Parametry krmení uloženy")
        return self.get_state()

    def check_config(self, changed: dict) -> None:
        if "relay_pin" in changed:
            gpio = self._setting_of("automation", "gpio") or {}
            used = [*(gpio.get("outputs") or []), *(gpio.get("inputs") or []),
                    *(s.get("pin") for s in self._setting_of("automation", "pin_switches") or [])]
            if str(int(float(changed["relay_pin"]))) in map(str, used):
                raise ValueError("Tenhle pin už používá Automatizace")

    def _on_config_change(self, changed: dict) -> None:
        if _PLAN_KEYS & set(changed):
            self._begin_cycle()
            self._plan_changed()
        if {"relay_pin", "relay_active_high"} & set(changed) and not self._feeding:
            if self._relay:
                self._relay.close()
            self._open_relay()

    # ── state / history ────────────────────────────────────────────────────────

    def _event(self, kind: str, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._events.append({"ts": ts, "kind": kind, "msg": msg})
        (self.log.warning if kind == "err" else self.log.info)(msg)

    def get_log(self, n: int = 100) -> list[dict]:
        return list(self._events)[-int(n):]

    def get_history(self, n: int = 20) -> list[dict]:
        return self._history[:int(n)]

    def get_state(self) -> dict:
        cfg = self._config
        cycles = int(cfg["cycles"])
        per_cycle = 2 * int(cfg["pulse_on_ms"]) + int(cfg["gap_ms"]) + int(cfg["pause_ms"])
        last = next((h for h in self._history if h.get("result") != _MISSED), None)
        return {
            "feeding":          self._feeding,
            "progress":         list(self._feed_progress),
            "feed_started":     self._feed_started,
            "relay_on":         bool(self._relay and self._relay.is_on),
            "gpio_backend":     self._relay.backend if self._relay else "none",
            "relay_pin":        cfg["relay_pin"],
            "relay_active_high": cfg["relay_active_high"],
            "feed_times":       self._normalized_times(),
            "schedule_enabled": bool(cfg.get("schedule_enabled", True)),
            "schedule_mode":    cfg.get("schedule_mode", "daily"),
            "cycle_days":       self._cycle_days(),
            "cycle_start":      cfg.get("cycle_start", ""),
            "cycle_day":        self.cycle_index(),          # 0-based, None = daily
            "today_times":      self.times_for(date.today()),
            "next_feed":        self.next_feed(),
            "last_feed":        last,
            "cycles":           cycles,
            "pulse_on_ms":      cfg["pulse_on_ms"],
            "gap_ms":           cfg["gap_ms"],
            "pause_ms":         cfg["pause_ms"],
            "duration_s":       round(cycles * per_cycle / 1000, 1),
            "now":              datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _record(self, ts: str, source: str, result: str, cycles: int) -> None:
        self._history = [{"ts": ts, "source": source, "result": result, "cycles": cycles},
                         *self._history][:_HISTORY_MAX]

    def _load_state(self) -> None:
        try:
            data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            self._history = list(data.get("history") or [])[:_HISTORY_MAX]
            self._slots   = list(data.get("slots") or [])
            self._checked = str(data.get("checked") or "")
            self._running = data.get("running") or None
        except FileNotFoundError:
            pass
        except Exception as exc:
            self.log.warning("Could not read feed history: %s", exc)

    def _save_state(self) -> None:
        with self._state_lock:
            try:
                write_atomic(_STATE_FILE, json.dumps(
                    {"history": self._history, "slots": self._slots, "checked": self._checked,
                     "running": self._running}, ensure_ascii=False, indent=1))
            except Exception as exc:
                self.log.warning("Could not save feed history: %s", exc)

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base.update(self.get_state())
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "feed_now":      "Nakrmit teď",
            "stop_feeding":  "Přerušit krmení",
            "test_relay":    "Krátký test relé",
            "set_schedule":  "Nastavit časy krmení",
        }
