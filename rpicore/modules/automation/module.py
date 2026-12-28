"""
Automation Module v0.4.0
========================
Features:
  - GPIO pin control (read / write)
  - Rule engine: IF <trigger> THEN <action>
  - Cron-style scheduler
  - GPIO Pin Switches: physical buttons with single/double/triple press + hold
    Actions: camera.toggle_mode, module:start/stop, event:emit, shell:cmd

Triggers: event:<n> | gpio:<pin>:<value> | time:<H:MM> | interval:<seconds>
          (time accepts 7:00, 07:00 and 7.00 – compared as hour/minute, not as text;
          gpio fires when the pin changes to the value; interval counts from the start or the last run)
Actions:  gpio:set:<pin>:<HIGH|LOW> | event:emit:<n> | shell:<cmd> | module:<n>:<method>
          camera:home | camera:away | camera:toggle | camera:clip[:<seconds>]
"""
from __future__ import annotations
import json, logging, subprocess, threading, time, uuid
from dataclasses import dataclass, field
from typing import Any
from rpicore.core.lastruns import LastRuns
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

@dataclass
class Rule:
    id: str
    name: str
    trigger: str
    action: str
    enabled: bool = True
    last_fired: float = 0.0
    fire_count: int = 0

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("id","name","trigger","action","enabled","last_fired","fire_count")}

    @classmethod
    def from_dict(cls, d: dict) -> "Rule":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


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
        version="0.4.0",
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
        self._gpio_cache: dict[str, int] = {}       # rule id → what its pin read last time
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
                self._check_trigger(rule.trigger)
            except ValueError as exc:
                self.log.warning("Rule '%s' won't run: %s", rule.name, exc)

        for s in merged.get("pin_switches", []):
            sw = PinSwitch.from_dict(s)
            self._switches[sw.id] = sw

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def load(self) -> None:
        self._setup_gpio()
        for rule in self._rules.values():
            self._subscribe_event_rule(rule)

    def _subscribe_event_rule(self, rule: Rule) -> None:
        if rule.trigger.startswith("event:"):
            ev = rule.trigger[6:]
            self._bus.on(ev, lambda data, rid=rule.id: self._check_event_rule(rid, data))

    def start(self) -> None:
        self._setup_gpio()      # stop() released the pins; without a pull resistor a button reads as held
        self._gpio_cache.clear()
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
        elif kind != "event" or not spec:
            raise ValueError("Neznámý spouštěč, použij time:, interval:, gpio: nebo event:")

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
            ask = {"module": what, "method": rest, "ok": True}      # stays when there is no manager to ask
            self._bus.emit("_core.check_call", ask)
            if not rest or not ask["ok"]:
                raise ValueError("Takový modul nebo funkce neexistuje, zadej třeba module:fishfeeder:feed_now")
        elif kind == "camera":
            if what not in ("home", "away", "toggle", "clip") or rest and (what != "clip" or num(rest, 0) < 1):
                raise ValueError("Kamera umí camera:home, camera:away, camera:toggle a camera:clip:60")
        elif not (kind == "event" and what == "emit" and rest or kind == "shell" and spec.strip()):
            raise ValueError("Neznámá akce, použij gpio:set:, module:, camera:, event:emit: nebo shell:")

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
            lt = time.localtime(now)
            cur_hm = (lt.tm_hour, lt.tm_min)
            for rule in list(self._rules.values()):
                if not rule.enabled: continue
                try:
                    if rule.trigger.startswith("gpio:"):
                        self._check_gpio_rule(rule)
                    elif rule.trigger.startswith("time:"):
                        # Dřív se porovnával text "07:10" s "7:10" → pravidla zadaná bez nuly nikdy nevystřelila.
                        # Jednou za minutu: dřív stačilo „> 59 s od minulého spuštění“, takže pravidlo
                        # spuštěné v 7:10:00 vystřelilo v 7:10:59 znovu (u krmení by to znamenalo 2× nakrmit).
                        fired_min = time.localtime(rule.last_fired)[:5] if rule.last_fired else None
                        if self._parse_hhmm(rule.trigger[5:]) == cur_hm and fired_min != lt[:5]:
                            self._fire_rule(rule, {})
                    elif rule.trigger.startswith("interval:"):
                        since = self._since.setdefault(rule.id, now)
                        if since > now + 60:                # the clock went back
                            self._since[rule.id] = now
                        elif now - since >= num(rule.trigger[9:], 1e12, lo=1):
                            self._fire_rule(rule, {})
                    self._log_once(rule.id, "", None)
                except Exception as exc:
                    self._log_once(rule.id, f"Rule '{rule.name}' error", exc)
            self._stop_event.wait(interval)

    def _check_gpio_rule(self, rule: Rule) -> None:
        parts = rule.trigger.split(":")
        if len(parts) != 3 or not parts[1].strip().isdigit(): return
        pin      = int(parts[1])
        expected = 1 if parts[2].upper() in ("HIGH", "1") else 0
        current  = self.gpio_read(pin)
        prev     = self._gpio_cache.get(rule.id, current)     # what is there from the start isn't a change
        self._gpio_cache[rule.id] = current
        if current == expected and prev != expected:
            self._fire_rule(rule, {"pin": pin, "value": current})

    def _check_event_rule(self, rule_id: str, data: dict) -> None:
        rule = self._rules.get(rule_id)   # None once the rule was removed
        if rule and rule.enabled and self._status == ModuleStatus.RUNNING:
            self._fire_rule(rule, data)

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
                self._exec_action(sw.on_release, {"switch": sw.name, "pin": sw.pin}, f"{sw.id}:release")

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
                    self._exec_action(sw.on_hold, {"switch": sw.name, "pin": sw.pin, "type": "hold"}, f"{sw.id}:hold")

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
                self._exec_action(action, {"switch": sw.name, "pin": sw.pin,
                                           "type": type_name, "count": count}, f"{sw.id}:{type_name}")

    # ── action executor ────────────────────────────────────────────────────────

    def _exec_action(self, action: str, trigger_data: dict, key: str = "") -> None:
        """Execute an action string. Only pins and commands go off at once; the others can take a while
        (Bluetooth, restart of a module) and must not hold up other rules and buttons. *key* names who runs it:
        the same one doesn't start again until the last run is over."""
        if action.startswith(("gpio:set:", "shell:")):
            self._do_action(action, trigger_data)
            return
        key = key or action
        if key in self._running:
            self.log.info("Action '%s' is still running, not started again", action)
            return
        self._running.add(key)

        def run():
            try:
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
                parts = action.split(":", 2)
                self._bus.emit("_core.call_module", {
                    "module": parts[1], "method": parts[2], "args": []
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

    def _fire_rule(self, rule: Rule, trigger_data: dict) -> None:
        rule.last_fired = self._since[rule.id] = time.time()
        rule.fire_count += 1
        # only what is planned; and not the frequent ones, to spare the card
        if rule.trigger.startswith("time:") or (rule.trigger.startswith("interval:") and num(rule.trigger[9:], 0) >= 300):
            self._runs.set(rule.id, rule.last_fired)
        self.log.info("Rule '%s' fired (%s)", rule.name, rule.trigger)
        self._bus.emit("automation.rule_fired", {"rule_id": rule.id, "name": rule.name})
        self._exec_action(rule.action, trigger_data, rule.id)

    # ── public rule API ───────────────────────────────────────────────────────

    def add_rule(self, name: str, trigger: str, action: str) -> Rule:
        name, trigger, action = name.strip(), trigger.strip(), action.strip()
        if not name or not trigger or not action:
            raise ValueError("Vyplň název, spouštěč i akci")
        self._check_trigger(trigger)
        self._check_action(action)
        rule = Rule(id=str(uuid.uuid4())[:8], name=name, trigger=trigger, action=action)
        self._since[rule.id] = time.time()
        self._rules[rule.id] = rule
        self._subscribe_event_rule(rule)
        self._persist_rules()
        return rule.to_dict()

    def remove_rule(self, rule_id: str) -> None:
        if rule_id not in self._rules:
            raise KeyError(f"Rule '{rule_id}' not found")
        del self._rules[rule_id]
        self._gpio_cache.pop(rule_id, None)
        self._runs.forget(rule_id)
        self._persist_rules()

    def toggle_rule(self, rule_id: str, enabled: bool) -> None:
        rule = self._rules[rule_id]
        if enabled and not rule.enabled:            # what happened while it was off doesn't count
            self._gpio_cache.pop(rule_id, None)
            self._since[rule_id] = time.time()
        rule.enabled = bool(enabled)
        self._persist_rules()

    def list_rules(self) -> list[dict]:
        return [r.to_dict() for r in self._rules.values()]

    def _persist_rules(self) -> None:
        self._config["rules"] = [r.to_dict() for r in self._rules.values()]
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
