"""
Automation Module v0.5.0
========================
Features:
  - GPIO pin control (read / write)
  - Rule engine: IF <triggers> THEN <actions>; all the triggers have to hold, or one is enough
  - Cron-style scheduler
  - GPIO Pin Switches: physical buttons with single/double/triple press + hold
    Actions: camera.toggle_mode, module:start/stop, event:emit, shell:cmd

Triggers: event:<n> | time:<H:MM> | interval:<seconds>             … come at one moment
          gpio:<pin>:<value> | between:<H:MM>-<H:MM> | day:<mon-fri or sat,sun> | camera:<home|away>   … last
          (time accepts 7:00, 07:00 and 7.00 – compared as hour/minute, not as text;
          interval counts from the start or the last run)
A rule runs when its moment comes and all that should last holds. Without a moment it runs once, when all of it
begins to hold. commands.py has the ones the rule editors offer.
Actions:  gpio:set:<pin>:<HIGH|LOW> | event:emit:<n> | shell:<cmd> | module:<n>:<method>[:<value>]
          camera:home | camera:away | camera:toggle | camera:clip[:<seconds>]
          They run one after another; the end of a command isn't waited for.
"""
from __future__ import annotations
import json, logging, subprocess, threading, time, uuid
from dataclasses import dataclass, field
from typing import Any
from rpicore.core.lastruns import LastRuns
from rpicore.modules.automation import commands
from rpicore.modules.base import BaseModule, ModuleInfo, ModuleStatus, check_num, deep_merge, num

log = logging.getLogger("rpicore.automation")

try:
    import RPi.GPIO as GPIO   # type: ignore
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)
    HAS_GPIO = True
except ImportError:
    HAS_GPIO = False
    log.warning("RPi.GPIO not available — GPIO will be simulated")


# ── Rule ──────────────────────────────────────────────────────────────────────

_MOMENTS = ("event", "time", "interval")        # triggers that are over at once, the others last
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass
class Rule:
    id: str
    name: str
    triggers: list[str]
    actions: list[str]
    match: str = "all"        # "all" the triggers have to hold, or "any" is enough
    enabled: bool = True
    last_fired: float = 0.0
    fire_count: int = 0

    def to_dict(self) -> dict:
        # "trigger" and "action" as one text are for older versions of the app and of RPIcore. Joined triggers
        # aren't a valid one, so there such a rule doesn't run at all instead of running too often.
        return {"id": self.id, "name": self.name,
                "trigger": (" & " if self.match == "all" else " | ").join(self.triggers), "action": " + ".join(self.actions),
                "triggers": list(self.triggers), "actions": list(self.actions), "match": self.match,
                "enabled": self.enabled, "last_fired": self.last_fired, "fire_count": self.fire_count}

    def to_config(self) -> dict:
        """A rule with one trigger and one action is saved the simple way."""
        d = self.to_dict()
        if len(self.triggers) == 1:
            del d["triggers"], d["match"]
        if len(self.actions) == 1:
            del d["actions"]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Rule":
        return cls(id=d["id"], name=d["name"], triggers=_texts(d.get("triggers") or d["trigger"]) or [""],
                   actions=_texts(d.get("actions") or d["action"]),
                   match="any" if d.get("match") == "any" else "all",
                   **{k: d[k] for k in ("enabled", "last_fired", "fire_count") if k in d})


def _texts(value: Any) -> list[str]:
    """One trigger or action is a text, more of them a list."""
    items = value if isinstance(value, (list, tuple)) else [value]
    return [t for t in (str(x if x is not None else "").strip() for x in items) if t]


# ── Pin Switch ────────────────────────────────────────────────────────────────

@dataclass
class PinSwitch:
    """A physical button/switch on a GPIO pin with multi-press detection."""
    id: str
    name: str
    pin: int                  # BCM pin number
    pull: str = "up"          # "up" or "down" (pull resistor)
    debounce_ms: int = 50     # debounce window in ms
    multi_window_ms: int = 400  # window to detect double/triple press
    hold_time_ms: int = 1000  # ms held to trigger hold action

    # Actions (same format as Rule actions)
    on_single: str = ""
    on_double: str = ""
    on_triple: str = ""
    on_hold: str = ""
    on_release: str = ""      # fires on release regardless of count
    enabled: bool = True

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("id","name","pin","pull","debounce_ms","multi_window_ms",
                 "hold_time_ms","on_single","on_double","on_triple","on_hold",
                 "on_release","enabled")}

    @classmethod
    def from_dict(cls, d: dict) -> "PinSwitch":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


DEFAULTS: dict[str, Any] = {
    "rules": [],
    "gpio": {
        "outputs": [],
        "inputs":  [],
    },
    "pin_switches": [],
    "poll_interval": 0.5,
}


class AutomationModule(BaseModule):
    INFO = ModuleInfo(
        name="automation",
        version="0.5.0",
        description="GPIO control + IF/THEN rule engine + pin switches (multi-press)",
        requires_packages=["python3-rpi.gpio"],
    )

    def __init__(self, config: dict, event_bus) -> None:
        merged = deep_merge(DEFAULTS, config)
        super().__init__(merged, event_bus)
        self._rules: dict[str, Rule] = {}
        self._switches: dict[str, PinSwitch] = {}
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._held: dict[str, list[bool]] = {}      # rule id → what held last time
        self._broken: set[str] = set()              # rules from the config that can't run
        self._firing: set[tuple[str, int]] = set()  # rules being started right now, and in which thread
        self._subs: dict[str, list[tuple[str, Any]]] = {}       # rule id → its handlers on the bus
        self._mode: str | None = None               # mode of the camera, None = ask
        self._runs = LastRuns("rules.json")
        self._since: dict[str, float] = {}          # rule id → what "interval:" counts from
        self._errors: dict[str, str] = {}           # rule or switch id → its last error, logged once
        self._running: set[str] = set()             # actions in progress
        # Press tracking for multi-press detection, by switch id (a pin can have more switches)
        self._press_state: dict[str, dict] = {}
        self._out_pins: set[int] = set()     # pins we configured as outputs
        self._claimed_pins: set[int] = set() # every pin we touched (for cleanup)

        for r in merged.get("rules", []):
            rule = Rule.from_dict(r)
            self._rules[rule.id] = rule
            try:
                self._check_triggers(rule.triggers, rule.match)
            except ValueError as exc:
                self._broken.add(rule.id)
                self.log.warning("Rule '%s' won't run: %s", rule.name, exc)

        for s in merged.get("pin_switches", []):
            sw = PinSwitch.from_dict(s)
            self._switches[sw.id] = sw

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def load(self) -> None:
        self._setup_gpio()
        for rule in self._rules.values():
            self._subscribe(rule)
        for event in ("camera.mode_changed", "module.loaded", "module.unloaded"):
            self._bus.on(event, self._forget_mode)

    def unload(self) -> None:
        for rule_id in list(self._subs):
            self._unsubscribe(rule_id)
        for event in ("camera.mode_changed", "module.loaded", "module.unloaded"):
            self._bus.off(event, self._forget_mode)

    def _subscribe(self, rule: Rule) -> None:
        for event in dict.fromkeys(t[6:] for t in rule.triggers if t.startswith("event:")):
            handler = lambda data, rid=rule.id: self._on_event(rid, data)
            self._subs.setdefault(rule.id, []).append((event, handler))
            self._bus.on(event, handler)

    def _unsubscribe(self, rule_id: str) -> None:
        for event, handler in self._subs.pop(rule_id, []):
            self._bus.off(event, handler)

    def _forget_mode(self, _data: dict) -> None:
        self._mode = None

    def start(self) -> None:
        self._setup_gpio()      # stop() released the pins; without a pull resistor a button reads as held
        self._held.clear()
        self._mode = None
        for rule in self._rules.values():       # a restart isn't a reason to run a rule again
            last = self._runs.get(rule.id)
            rule.last_fired = max(rule.last_fired, last)
            self._since[rule.id] = last or time.time()
        self._stop_event.clear()
        t = threading.Thread(target=self._poll_loop, daemon=True, name="automation-poll")
        t.start()
        self._threads.append(t)
        if HAS_GPIO:
            # always run — switches added later from the UI need the loop too
            ts = threading.Thread(target=self._switch_loop, daemon=True, name="automation-switch")
            ts.start()
            self._threads.append(ts)
        self.log.info("Automation started — %d rules, %d switches",
                      len(self._rules), len(self._switches))

    def stop(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=2)
        self._threads.clear()
        if HAS_GPIO and self._claimed_pins:
            # only release our own pins — other modules (fishfeeder) share the GPIO chip
            try:
                GPIO.cleanup(list(self._claimed_pins))
            except Exception as exc:
                self.log.debug("GPIO cleanup: %s", exc)
            self._claimed_pins.clear()
            self._out_pins.clear()
        self.log.info("Automation stopped")

    # ── GPIO setup ────────────────────────────────────────────────────────────

    def check_config(self, changed: dict) -> None:
        for key in ("gpio.outputs", "gpio.inputs"):
            for pin in changed.get(key) or []:
                self._check_pin(pin)
                if key == "gpio.outputs":
                    self._check_no_button(pin)

    def _check_pin(self, pin) -> int:
        """Raises for a pin that isn't there, and for the feeder's relay: here it would open without a time limit."""
        check_num(pin, "GPIO pin", 0, 27)
        pin = int(float(pin))
        if str(pin) == str(self._setting_of("fishfeeder", "relay_pin", 17)):
            raise ValueError("Na tomhle pinu je relé krmítka")
        return pin

    def _check_no_button(self, pin) -> None:
        """Raises for a pin with a button: a low output looks like a press, and a pressed button shorts a high one."""
        for sw in self._switches.values():
            if str(sw.pin) == str(int(float(pin))):
                raise ValueError(f"Na tomhle pinu je tlačítko „{sw.name}“")

    def _setup_gpio(self) -> None:
        if not HAS_GPIO:
            return
        for pin in self._config["gpio"]["outputs"] or []:
            self._safe_setup(pin, GPIO.OUT)
        for pin in self._config["gpio"]["inputs"] or []:
            self._safe_setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
        for sw in self._switches.values():
            self._setup_switch(sw)

    def _setup_switch(self, sw: PinSwitch) -> None:
        self._safe_setup(sw.pin, GPIO.IN, pull_up_down=GPIO.PUD_UP if sw.pull == "up" else GPIO.PUD_DOWN)

    def _claim(self, pin, mode, **kw) -> int:
        pin = self._check_pin(pin)
        if HAS_GPIO and not (mode == GPIO.OUT and pin in self._out_pins):
            GPIO.setup(pin, mode, **kw)
            self._claimed_pins.add(pin)
            (self._out_pins.add if mode == GPIO.OUT else self._out_pins.discard)(pin)
        return pin

    def _safe_setup(self, pin, mode, **kw) -> None:
        try:
            self._claim(pin, mode, **kw)
        except Exception as exc:
            self.log.error("GPIO setup pin %s failed: %s", pin, exc)

    def gpio_write(self, pin: int, value: bool) -> None:
        pin = self._check_pin(pin)
        self._check_no_button(pin)
        if HAS_GPIO:
            self._claim(pin, GPIO.OUT)          # writing to an un-configured pin raises in RPi.GPIO
            GPIO.output(pin, GPIO.HIGH if value else GPIO.LOW)
        self.log.debug("GPIO %d → %s", pin, "HIGH" if value else "LOW")
        self._bus.emit("gpio.write", {"pin": pin, "value": value})

    def gpio_read(self, pin: int) -> int:
        if pin not in self._claimed_pins:
            pin = self._check_pin(pin)
        if not HAS_GPIO:
            return 0
        if pin not in self._claimed_pins:
            up = any(sw.pin == pin and sw.pull == "up" for sw in self._switches.values())
            self._claim(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP if up else GPIO.PUD_DOWN)
        return GPIO.input(pin)

    # ── rule poll loop ────────────────────────────────────────────────────────

    @staticmethod
    def _parse_hhmm(spec: str) -> tuple[int, int] | None:
        """'7:10' / '07:10' / '7.10' / ' 7:10 ' → (7, 10); invalid → None."""
        parts = spec.strip().replace(".", ":").split(":")
        if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
            return None
        h, m = int(parts[0]), int(parts[1])
        return (h, m) if 0 <= h <= 23 and 0 <= m <= 59 else None

    @classmethod
    def _parse_window(cls, spec: str) -> tuple[tuple[int, int], tuple[int, int]] | None:
        """'22:00-6:00' → ((22, 0), (6, 0)); invalid or empty → None."""
        start, _, end = spec.replace("–", "-").partition("-")
        a, b = cls._parse_hhmm(start), cls._parse_hhmm(end)
        return (a, b) if a and b and a != b else None

    @staticmethod
    def _parse_days(spec: str) -> set[int]:
        """'mon-wed,sun' → {0, 1, 2, 6}; invalid → empty."""
        days: set[int] = set()
        for part in spec.lower().replace("–", "-").split(","):
            first, dash, last = (p.strip() for p in part.partition("-"))
            last = last if dash else first
            if first not in _DAYS or last not in _DAYS:
                return set()
            a, b = _DAYS.index(first), _DAYS.index(last)
            days.update(d % 7 for d in range(a, b + (1 if a <= b else 8)))
        return days

    def _check_triggers(self, triggers: list[str], match: str) -> None:
        """Raises when the rule could never run, or would run when nobody expects it."""
        for t in triggers:
            self._check_trigger(t)
        if all(t.startswith("day:") for t in triggers):         # it would run at midnight
            raise ValueError("Samotný den nestačí, přidej k němu třeba čas")
        if match == "any":
            if any(t.startswith("day:") for t in triggers):
                raise ValueError("Den se dá použít, jen když musí platit všechny podmínky")
            return
        taken: dict[str, str] = {}
        for t in triggers:
            kind, _, spec = t.partition(":")
            what = "moment" if kind in _MOMENTS else f"gpio {int(spec.partition(':')[0])}" if kind == "gpio" else kind
            if what in taken:
                if kind == "day":
                    raise ValueError("Víc dní napiš do jedné podmínky, třeba day:mon,wed")
                raise ValueError(f"„{taken[what]}“ a „{t}“ nemůžou platit zároveň, vyber „Stačí jedna“")
            taken[what] = t

    def _check_trigger(self, trigger: str) -> None:
        """Raises when the trigger could never fire (or would fire all the time)."""
        kind, _, spec = trigger.partition(":")
        if kind == "time":
            if self._parse_hhmm(spec) is None:
                raise ValueError("Čas zadej jako time:7:00 (hodiny 0–23, minuty 0–59)")
        elif kind == "interval":
            if num(spec, 0) < 1:
                raise ValueError("Interval zadej jako interval:60 (sekundy, nejméně 1)")
        elif kind == "gpio":
            pin, _, value = spec.partition(":")
            if not pin.strip().isdigit() or value.upper() not in ("HIGH", "LOW", "1", "0"):
                raise ValueError("Pin zadej jako gpio:22:HIGH nebo gpio:22:LOW")
            self._check_pin(pin)
        elif kind == "between":
            if self._parse_window(spec) is None:
                raise ValueError("Dobu zadej jako between:22:00-6:00")
        elif kind == "day":
            if not self._parse_days(spec):
                raise ValueError("Dny zadej jako day:mon-fri nebo day:sat,sun")
        elif kind == "camera":
            if spec not in ("home", "away"):
                raise ValueError("Režim kamery zadej jako camera:home nebo camera:away")
        elif kind != "event" or not spec.strip():
            raise ValueError(f"Neznámá podmínka „{trigger}“, vyber ji ze seznamu")

    def _check_action(self, action: str) -> None:
        """Raises when the action could never work."""
        kind, _, spec = action.partition(":")
        what, _, rest = spec.partition(":")
        if kind == "gpio":
            pin, _, value = rest.partition(":")
            if what != "set" or value.upper() not in ("HIGH", "LOW", "1", "0", "TRUE", "FALSE"):
                raise ValueError("Pin zadej jako gpio:set:18:HIGH nebo gpio:set:18:LOW")
            self._check_no_button(self._check_pin(pin))
        elif kind == "module":
            method, _, value = rest.partition(":")
            ask = {"module": what, "method": method, "args": [value] if value else [], "ok": True, "fits": True}
            self._bus.emit("_core.check_call", ask)                 # both stay when there is no manager to ask
            if not method or not ask["ok"]:
                raise ValueError("Takový modul nebo funkce neexistuje, zadej třeba module:fishfeeder:feed_now")
            if not ask["fits"]:
                raise ValueError(f"Funkce {method} žádnou hodnotu nepotřebuje" if value else
                                 f"Funkce {method} potřebuje i hodnotu, třeba module:media:set_volume:30")
        elif kind == "camera":
            if what not in ("home", "away", "toggle", "clip") or rest and (what != "clip" or num(rest, 0) < 1):
                raise ValueError("Kamera umí camera:home, camera:away, camera:toggle a camera:clip:60")
        elif not (kind == "event" and what == "emit" and rest or kind == "shell" and spec.strip()):
            raise ValueError(f"Neznámá akce „{action}“, vyber ji ze seznamu")

    def _log_once(self, key: str, name: str, exc: Exception | None) -> None:
        """The loops run many times a second, so an error that lasts is logged only once."""
        text = repr(exc) if exc else ""
        if text and self._errors.get(key) != text:
            self.log.error("%s: %s", name, exc)
        self._errors[key] = text

    def _poll_loop(self) -> None:
        interval = num(self._config.get("poll_interval"), 0.5, lo=0.05)
        while not self._stop_event.is_set():
            now = time.time()
            for rule in list(self._rules.values()):
                if not rule.enabled or rule.id in self._broken: continue
                try:
                    self._check_rule(rule, now, time.localtime(now))
                    self._log_once(rule.id, "", None)
                except Exception as exc:
                    self._log_once(rule.id, f"Rule '{rule.name}' error", exc)
            self._stop_event.wait(interval)

    def _check_rule(self, rule: Rule, now: float, lt: time.struct_time) -> None:
        moments, lasting = self._split(rule)
        data: dict = {}
        fire = planned = False
        for t in moments:
            if self._is_due(rule, t, now, lt):
                if rule.match == "any" or self._all_hold(lasting, lt, data):
                    fire = True
                    # what a restart must not repeat; not the frequent ones, to spare the card
                    planned |= t.startswith("time:") or num(t[9:], 0) >= 300
                elif t.startswith("interval:"):
                    self._since[rule.id] = now              # not this time, the next one is in a whole interval
        # What lasts runs a rule when it begins, unless the rule waits for its moment.
        held = []
        for together in [[t] for t in lasting] if rule.match == "any" else [lasting] if not moments else []:
            pin: dict = {}
            held.append(self._all_hold(together, lt, pin))
            was = self._held.get(rule.id, held)             # what is there from the start isn't a change
            if held[-1] and not was[len(held) - 1]:
                fire, data = True, data or pin
        self._held[rule.id] = held
        if fire:
            self._fire_rule(rule, data, planned)

    @staticmethod
    def _split(rule: Rule) -> tuple[list[str], list[str]]:
        """Triggers that come at one moment, and those that last."""
        moments = [t for t in rule.triggers if t.partition(":")[0] in _MOMENTS]
        return moments, [t for t in rule.triggers if t not in moments]

    def _is_due(self, rule: Rule, trigger: str, now: float, lt: time.struct_time) -> bool:
        if trigger.startswith("time:"):
            # Dřív se porovnával text "07:10" s "7:10" → pravidla zadaná bez nuly nikdy nevystřelila.
            # Jednou za minutu: dřív stačilo „> 59 s od minulého spuštění“, takže pravidlo
            # spuštěné v 7:10:00 vystřelilo v 7:10:59 znovu (u krmení by to znamenalo 2× nakrmit).
            fired_min = time.localtime(rule.last_fired)[:5] if rule.last_fired else None
            return self._parse_hhmm(trigger[5:]) == (lt.tm_hour, lt.tm_min) and fired_min != lt[:5]
        if trigger.startswith("interval:"):
            since = self._since.setdefault(rule.id, now)
            if since > now + 60:                            # the clock went back
                self._since[rule.id] = since = now
            return now - since >= num(trigger[9:], 1e12, lo=1)
        return False                                        # an event comes by itself

    def _all_hold(self, lasting: list[str], lt: time.struct_time, data: dict) -> bool:
        """Do all these hold now? A pin that does leaves its number and value in *data*."""
        cur, day = (lt.tm_hour, lt.tm_min), lt.tm_wday
        for t in lasting:
            window = self._parse_window(t[8:]) if t.startswith("between:") else None
            if window and cur < window[1] < window[0]:
                day = (day - 1) % 7                         # Friday 22:00-6:00 ends on Saturday morning
        return all(self._holds(t, cur, day, data) for t in lasting)

    def _holds(self, trigger: str, cur: tuple[int, int], day: int, data: dict) -> bool:
        kind, _, spec = trigger.partition(":")
        if kind == "between":
            start, end = self._parse_window(spec)
            return start <= cur < end if start < end else cur >= start or cur < end
        if kind == "day":
            return day in self._parse_days(spec)
        if kind == "camera":
            if self._mode is None:
                self._mode = str(self._setting_of("camera", "mode", ""))
            return self._mode == spec
        pin, _, value = spec.partition(":")                 # gpio
        now = self.gpio_read(int(pin))
        if now != (1 if value.upper() in ("HIGH", "1") else 0):
            return False
        data.update(pin=int(pin), value=now)
        return True

    def _on_event(self, rule_id: str, data: dict) -> None:
        rule = self._rules.get(rule_id)   # None once the rule was removed
        if (not rule or not rule.enabled or self._status != ModuleStatus.RUNNING or rule_id in self._broken
                or (rule_id, threading.get_ident()) in self._firing):       # its own automation.rule_fired
            return
        try:
            if rule.match == "any" or self._all_hold(self._split(rule)[1], time.localtime(time.time()), {}):
                self._fire_rule(rule, data)
            self._log_once(rule_id, "", None)
        except Exception as exc:
            self._log_once(rule_id, f"Rule '{rule.name}' error", exc)

    # ── switch loop (multi-press detection) ───────────────────────────────────

    def _switch_loop(self) -> None:
        """
        Poll GPIO pins for switches and detect single/double/triple press + hold.

        State machine per pin:
          IDLE → press (falling edge) → track press_count + timestamps
          After multi_window_ms of no new presses → dispatch on_single/double/triple
          If held > hold_time_ms → dispatch on_hold
        """
        POLL = 0.05  # 50ms poll — sufficient for debounce, easier on Pi Zero CPU
        # Initialize state for each switch
        for sw in list(self._switches.values()):
            self._press_state[sw.id] = self._new_press_state(sw)

        while not self._stop_event.is_set():
            now = time.time()
            for sw in list(self._switches.values()):
                if not sw.enabled or not HAS_GPIO:
                    continue
                try:
                    self._process_switch(sw, now)
                    self._log_once(sw.id, "", None)
                except Exception as e:
                    self._log_once(sw.id, f"Switch '{sw.name}' error", e)
            self._stop_event.wait(POLL)

    def _new_press_state(self, sw: PinSwitch) -> dict:
        """Starts from what the pin really reads. A button that is down from the beginning (held, short circuit,
        loose wire) does nothing until it is released, so its hold action can't run again after every start."""
        try:
            now = self.gpio_read(sw.pin)
        except Exception:                 # reported by the loop
            now = 1 if sw.pull == "up" else 0
        return {
            "last_val":    now,
            "press_count": 0,
            "press_time":  0.0,   # time of first press in sequence
            "last_press":  0.0,   # time of last press
            "held":        False,
            "hold_fired":  False,
        }

    def _process_switch(self, sw: PinSwitch, now: float) -> None:
        state = self._press_state.get(sw.id)
        if state is None:
            state = self._press_state[sw.id] = self._new_press_state(sw)
        raw   = self.gpio_read(sw.pin)
        # Active-low when pull=up (pressed = 0), active-high when pull=down
        pressed = (raw == 0) if sw.pull == "up" else (raw == 1)
        prev_pressed = (state["last_val"] == 0) if sw.pull == "up" else (state["last_val"] == 1)
        state["last_val"] = raw

        debounce = sw.debounce_ms / 1000
        multi_win = sw.multi_window_ms / 1000
        hold_t   = sw.hold_time_ms / 1000

        # Rising edge (button pressed)
        if pressed and not prev_pressed:
            if (now - state["last_press"]) > debounce:
                state["press_count"] += 1
                state["last_press"]   = now
                state["held"]         = True
                state["hold_fired"]   = False
                if state["press_count"] == 1:
                    state["press_time"] = now

        # Falling edge (button released)
        if not pressed and prev_pressed:
            state["held"] = False
            if sw.on_release:
                self._run_actions([sw.on_release], {"switch": sw.name, "pin": sw.pin}, f"{sw.id}:release")

        # Hold detection while button is held
        if state["held"] and not state["hold_fired"]:
            if (now - state["press_time"]) >= hold_t:
                state["hold_fired"] = True
                state["press_count"] = 0
                state["held"]        = False
                if sw.on_hold:
                    self.log.info("Switch '%s' HOLD", sw.name)
                    self._bus.emit("automation.switch_fired",
                                   {"switch": sw.name, "type": "hold"})
                    self._run_actions([sw.on_hold], {"switch": sw.name, "pin": sw.pin, "type": "hold"}, f"{sw.id}:hold")

        # Multi-press window expired → dispatch
        if (state["press_count"] > 0
                and not state["held"]
                and (now - state["last_press"]) > multi_win):
            count = state["press_count"]
            state["press_count"] = 0
            action_map = {1: sw.on_single, 2: sw.on_double, 3: sw.on_triple}
            action = action_map.get(min(count, 3), "")
            type_name = {1: "single", 2: "double", 3: "triple"}.get(min(count, 3), "single")
            self.log.info("Switch '%s' %s press", sw.name, type_name)
            self._bus.emit("automation.switch_fired",
                           {"switch": sw.name, "type": type_name, "count": count})
            if action:
                self._run_actions([action], {"switch": sw.name, "pin": sw.pin,
                                             "type": type_name, "count": count}, f"{sw.id}:{type_name}")

    # ── action executor ────────────────────────────────────────────────────────

    def _run_actions(self, actions: list[str], trigger_data: dict, key: str) -> None:
        """Run the actions one after another. Pins and commands at the beginning go off at once; the others can
        take a while (Bluetooth, restart of a module) and must not hold up other rules and buttons. *key* names
        who runs them: the same one doesn't start again until the last run is over."""
        if key in self._running:
            self.log.info("'%s' is still running, not started again", " + ".join(actions))
            return
        todo = list(actions)
        while todo and todo[0].startswith(("gpio:set:", "shell:")):
            self._do_action(todo.pop(0), trigger_data)
        if not todo:
            return
        self._running.add(key)

        def run():
            try:
                for action in todo:             # one that fails doesn't stop the rest
                    self._do_action(action, trigger_data)
            finally:
                self._running.discard(key)
        threading.Thread(target=run, daemon=True, name="automation-action").start()

    def _do_action(self, action: str, trigger_data: dict) -> None:
        try:
            if action.startswith("gpio:set:"):
                _, _, pin_s, val_s = action.split(":")
                self.gpio_write(int(pin_s), val_s.upper() in ("HIGH", "1", "TRUE"))

            elif action.startswith("event:emit:"):
                self._bus.emit(action[11:], trigger_data)

            elif action.startswith("shell:"):
                subprocess.Popen(action[6:], shell=True)

            elif action.startswith("module:"):
                module, method, *value = action[7:].split(":", 2)
                self._bus.emit("_core.call_module", {
                    "module": module, "method": method, "args": [v for v in value if v]
                })

            # Camera shorthand actions
            elif action == "camera:toggle":
                self._bus.emit("camera.toggle_mode", {})
            elif action == "camera:home":
                self._bus.emit("camera.set_mode", {"mode": "home"})
            elif action == "camera:away":
                self._bus.emit("camera.set_mode", {"mode": "away"})
            elif action == "camera:clip" or action.startswith("camera:clip:"):
                secs = action.split(":", 2)[2] if action.count(":") >= 2 else None
                self._bus.emit("camera.save_clip", {"seconds": float(secs) if secs else None,
                                                    "reason": "automatizace"})

            else:
                self.log.warning("Unknown action: %s", action)
        except Exception as exc:
            self.log.error("Action '%s' failed: %s", action, exc)

    # ── rule execution ────────────────────────────────────────────────────────

    def _fire_rule(self, rule: Rule, trigger_data: dict, planned: bool = False) -> None:
        rule.last_fired = self._since[rule.id] = time.time()
        rule.fire_count += 1
        if planned:
            self._runs.set(rule.id, rule.last_fired)
        self.log.info("Rule '%s' fired (%s)", rule.name, ", ".join(rule.triggers))
        here = (rule.id, threading.get_ident())
        self._firing.add(here)
        try:
            self._bus.emit("automation.rule_fired", {"rule_id": rule.id, "name": rule.name})
        finally:
            self._firing.discard(here)
        self._run_actions(rule.actions, trigger_data, rule.id)

    # ── public rule API ───────────────────────────────────────────────────────

    def rule_commands(self) -> dict:
        """What the rule editors offer: {"conditions": […], "actions": […]}, each with a name for people."""
        ask: dict = {"loaded": None}
        self._bus.emit("_core.get_loaded", ask)
        stations = self._setting_of("media", "radio_stations", []) or []
        return commands.offer(ask["loaded"], [str(s["name"]) for s in stations if isinstance(s, dict) and s.get("name")])

    def _checked(self, name: str, trigger: str | list[str], action: str | list[str], match: str) -> dict:
        name, triggers, actions = str(name).strip(), list(dict.fromkeys(_texts(trigger))), _texts(action)
        if not name or not triggers or not actions:
            raise ValueError("Vyplň název, podmínku i akci")
        match = "any" if match == "any" and len(triggers) > 1 else "all"
        self._check_triggers(triggers, match)
        for a in actions:
            self._check_action(a)
        return {"name": name, "triggers": triggers, "actions": actions, "match": match}

    def add_rule(self, name: str, trigger: str | list[str], action: str | list[str], match: str = "all") -> dict:
        """*trigger* and *action* are one text or a list; *match* says if "all" the triggers have to hold, or "any"."""
        rule = Rule(id=str(uuid.uuid4())[:8], **self._checked(name, trigger, action, match))
        self._since[rule.id] = time.time()
        self._rules[rule.id] = rule
        self._subscribe(rule)
        self._persist_rules()
        return rule.to_dict()

    def update_rule(self, rule_id: str, name: str, trigger: str | list[str], action: str | list[str], match: str = "all") -> dict:
        old = self._rules.get(rule_id)
        if old is None:
            raise ValueError("Tohle pravidlo už neexistuje")
        # when it last ran stays, so a rule edited in the minute it ran doesn't run again
        rule = Rule(id=rule_id, **self._checked(name, trigger, action, match),
                    enabled=old.enabled, last_fired=old.last_fired, fire_count=old.fire_count)
        if rule.triggers != old.triggers:
            self._since[rule_id] = time.time()
        self._unsubscribe(rule_id)
        self._broken.discard(rule_id)
        self._held.pop(rule_id, None)
        self._rules[rule_id] = rule
        self._subscribe(rule)
        self._persist_rules()
        return rule.to_dict()

    def remove_rule(self, rule_id: str) -> None:
        if rule_id not in self._rules:
            raise KeyError(f"Rule '{rule_id}' not found")
        del self._rules[rule_id]
        self._unsubscribe(rule_id)
        self._broken.discard(rule_id)
        self._held.pop(rule_id, None)
        self._runs.forget(rule_id)
        self._persist_rules()

    def toggle_rule(self, rule_id: str, enabled: bool) -> None:
        rule = self._rules[rule_id]
        if enabled and not rule.enabled:            # what happened while it was off doesn't count
            self._held.pop(rule_id, None)
            self._since[rule_id] = time.time()
        rule.enabled = bool(enabled)
        self._persist_rules()

    def list_rules(self) -> list[dict]:
        return [r.to_dict() for r in self._rules.values()]

    def _persist_rules(self) -> None:
        self._config["rules"] = [r.to_config() for r in self._rules.values()]
        self._persist("rules")

    # ── public switch API ────────────────────────────────────────────────────

    def add_switch(self, name: str, pin: int,
                   on_single: str = "", on_double: str = "", on_triple: str = "",
                   on_hold: str = "", pull: str = "up",
                   hold_time_ms: int = 1000) -> dict:
        name, actions = name.strip(), [(a or "").strip() for a in (on_single, on_double, on_triple, on_hold)]
        if not name:
            raise ValueError("Vyplň název")
        pin, pull = self._check_pin(pin), "down" if pull == "down" else "up"
        for other in self._switches.values():
            if other.pin == pin and other.pull != pull:         # the other resistor would look like a press of that one
                raise ValueError(f"Na tomhle pinu je tlačítko „{other.name}“ s jiným zapojením")
        if str(pin) in map(str, self._config["gpio"]["outputs"] or []):
            raise ValueError("Tenhle pin je nastavený jako výstup")
        check_num(hold_time_ms, "Podržení (ms)", 100, 60_000)
        if not any(actions):
            raise ValueError("Vyplň aspoň jednu akci")
        for action in filter(None, actions):
            self._check_action(action)
        sw = PinSwitch(
            id=str(uuid.uuid4())[:8],
            name=name, pin=pin, pull=pull,
            on_single=actions[0], on_double=actions[1],
            on_triple=actions[2], on_hold=actions[3],
            hold_time_ms=int(float(hold_time_ms)),
        )
        if HAS_GPIO:
            self._setup_switch(sw)
        self._press_state[sw.id] = self._new_press_state(sw)
        self._switches[sw.id] = sw          # the last step: the loop may take it from here
        self._persist_switches()
        self.log.info("Switch '%s' added (pin %d)", name, pin)
        return sw.to_dict()

    def remove_switch(self, switch_id: str) -> None:
        if switch_id not in self._switches:
            raise KeyError(f"Switch '{switch_id}' not found")
        sw = self._switches.pop(switch_id)
        self._press_state.pop(switch_id, None)
        if HAS_GPIO:
            for other in self._switches.values():       # the pin keeps the resistor of the one that stays
                if other.pin == sw.pin:
                    self._setup_switch(other)
        self._persist_switches()

    def toggle_switch(self, switch_id: str, enabled: bool) -> None:
        self._switches[switch_id].enabled = enabled
        self._persist_switches()

    def list_switches(self) -> list[dict]:
        return [s.to_dict() for s in self._switches.values()]

    def _persist_switches(self) -> None:
        self._config["pin_switches"] = [s.to_dict() for s in self._switches.values()]
        self._persist("pin_switches")

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["rules_total"]    = len(self._rules)
        base["rules_enabled"]  = sum(1 for r in self._rules.values() if r.enabled)
        base["switches_total"] = len(self._switches)
        base["gpio_available"] = HAS_GPIO
        base["gpio_outputs"]   = self._config["gpio"]["outputs"]
        base["gpio_inputs"]    = self._config["gpio"]["inputs"]
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "rule add <n> <trigger> <action>": "Add automation rule",
            "rule list":                       "List all rules",
            "rule remove <id>":                "Remove rule",
            "switch add <n> <pin> <action>":   "Add GPIO switch",
            "switch list":                     "List switches",
            "gpio read <pin>":                 "Read GPIO pin",
            "gpio write <pin> <HIGH|LOW>":     "Write GPIO pin",
        }
