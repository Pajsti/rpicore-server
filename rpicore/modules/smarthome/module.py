"""
SmartHome Module
================
Features:
  - Home Assistant REST API integration (read states, call services)
  - Lightweight standalone sensor polling (temperature, humidity via I2C)
  - Sensor history (in-memory ring buffer)
  - IF/THEN automation rules with condition operators
  - Dashboard summary via EventBus
  - MQTT publish support (Home Assistant autodiscovery)
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Any

from rpicore.modules.base import BaseModule, ModuleInfo, deep_merge

DEFAULTS: dict[str, Any] = {
    "ha": {
        "enabled":  False,
        "url":      "http://homeassistant.local:8123",
        "token":    "",          # Long-lived access token
        "poll_interval": 30,     # seconds
        "entities": [],          # entity_id strings to track
    },
    "sensors": {
        "enabled":  False,
        "poll_interval": 10,
        "dht22": {
            "enabled": False,
            "pin":     4,        # BCM GPIO pin
        },
        "bmp280": {
            "enabled": False,
            "i2c_address": "0x76",
        },
    },
    "mqtt": {
        "enabled":  False,
        "host":     "localhost",
        "port":     1883,
        "prefix":   "rpicore",
        "username": "",
        "password": "",
    },
    "rules": [],
    "history_size": 100,
}


# ── SmartHome rule dataclass ──────────────────────────────────────────────────

@dataclass
class SmartRule:
    id: str
    name: str
    entity: str      # sensor or HA entity_id
    operator: str    # >, <, ==, !=, >=, <=, contains
    value: Any
    action: str      # "ha:<domain>/<service>/<entity>", "event:<n>", "shell:<cmd>"
    enabled: bool = True
    last_fired: float = 0.0
    cooldown: float = 60.0

    def to_dict(self) -> dict:
        return asdict(self)


class SmartHomeModule(BaseModule):
    INFO = ModuleInfo(
        name="smarthome",
        version="0.4.0",
        description="Home Assistant integration + sensor polling + smart rules",
        requires_packages=["python3-smbus2"],
    )

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)

        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

        # sensor history: entity_id → deque of {value, unit, ts}
        self._history: dict[str, deque] = {}
        self._latest: dict[str, Any] = {}

        # load rules
        self._rules: dict[str, SmartRule] = {}
        for r in self._config.get("rules", []):
            rule = SmartRule(**{k: v for k, v in r.items()
                                if k in SmartRule.__dataclass_fields__})
            self._rules[rule.id] = rule

        # MQTT client (optional)
        self._mqtt = None

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def load(self) -> None:
        # subscribe once — subscribing in start() stacked a duplicate handler per restart
        self._bus.on("smarthome.sensor", self._on_sensor_for_mqtt)

    def _sensors_wanted(self) -> bool:
        s = self._config["sensors"]
        return bool(s.get("enabled") or s["dht22"].get("enabled") or s["bmp280"].get("enabled"))

    def start(self) -> None:
        self._stop_event.clear()

        if self._config["ha"]["enabled"]:
            t = threading.Thread(target=self._ha_poll_loop,
                                 daemon=True, name="smarthome-ha")
            t.start()
            self._threads.append(t)

        # the dashboard only toggles the individual sensors, not sensors.enabled
        if self._sensors_wanted():
            t = threading.Thread(target=self._sensor_poll_loop,
                                 daemon=True, name="smarthome-sensors")
            t.start()
            self._threads.append(t)

        if self._config["mqtt"]["enabled"]:
            self._start_mqtt()

        self.log.info("SmartHome module started")

    def stop(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=3)
        self._threads.clear()
        if self._mqtt:
            try:
                self._mqtt.loop_stop()
                self._mqtt.disconnect()
            except Exception:
                pass
            self._mqtt = None
        self.log.info("SmartHome module stopped")

    # ── Home Assistant REST API ───────────────────────────────────────────────

    def _ha_request(self, method: str, path: str,
                    body: dict | None = None) -> Any:
        cfg = self._config["ha"]
        url = cfg["url"].rstrip("/") + path
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={
                "Authorization": f"Bearer {cfg['token']}",
                "Content-Type":  "application/json",
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HA API {exc.code}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"HA unreachable: {exc.reason}") from exc

    def ha_get_state(self, entity_id: str) -> dict:
        return self._ha_request("GET", f"/api/states/{entity_id}")

    def ha_set_state(self, entity_id: str, state: str, attrs: dict | None = None) -> dict:
        return self._ha_request("POST", f"/api/states/{entity_id}",
                                {"state": state, "attributes": attrs or {}})

    def ha_call_service(self, domain: str, service: str,
                        data: dict | None = None) -> Any:
        return self._ha_request("POST",
                                f"/api/services/{domain}/{service}",
                                data or {})

    def ha_get_all_states(self) -> list[dict]:
        return self._ha_request("GET", "/api/states")

    def ha_toggle(self, entity_id: str) -> None:
        domain = entity_id.split(".")[0]
        self.ha_call_service(domain, "toggle", {"entity_id": entity_id})

    def ha_turn_on(self, entity_id: str, **kwargs) -> None:
        domain = entity_id.split(".")[0]
        self.ha_call_service(domain, "turn_on", {"entity_id": entity_id, **kwargs})

    def ha_turn_off(self, entity_id: str) -> None:
        domain = entity_id.split(".")[0]
        self.ha_call_service(domain, "turn_off", {"entity_id": entity_id})

    def _ha_poll_loop(self) -> None:
        interval = self._config["ha"]["poll_interval"]
        while not self._stop_event.is_set():
            try:
                self._poll_ha_entities()
            except Exception as exc:
                self.log.warning("HA poll failed: %s", exc)
            self._stop_event.wait(interval)

    def _poll_ha_entities(self) -> None:
        entities = self._config["ha"].get("entities", [])
        for eid in entities:
            try:
                state = self.ha_get_state(eid)
                val = state.get("state")
                self._record_reading(eid, val,
                                     state.get("attributes", {}).get("unit_of_measurement", ""))
                self._bus.emit("smarthome.state", {
                    "entity": eid,
                    "state": val,
                    "attributes": state.get("attributes", {}),
                })
                self._check_rules(eid, val)
            except Exception as exc:
                self.log.debug("HA entity '%s' failed: %s", eid, exc)

    # ── Local sensor polling ──────────────────────────────────────────────────

    def _sensor_poll_loop(self) -> None:
        interval = self._config["sensors"]["poll_interval"]
        while not self._stop_event.is_set():
            self._read_local_sensors()
            self._stop_event.wait(interval)

    def _read_local_sensors(self) -> None:
        cfg = self._config["sensors"]

        # DHT22 temperature + humidity
        if cfg["dht22"]["enabled"]:
            self._read_dht22(cfg["dht22"]["pin"])

        # BMP280 temperature + pressure
        if cfg["bmp280"]["enabled"]:
            self._read_bmp280(cfg["bmp280"]["i2c_address"])

    def _read_dht22(self, pin: int) -> None:
        try:
            import Adafruit_DHT  # type: ignore
            humidity, temperature = Adafruit_DHT.read_retry(Adafruit_DHT.DHT22, pin)
            if temperature is not None:
                self._record_reading("sensor.temperature", round(temperature, 1), "°C")
                self._bus.emit("smarthome.sensor", {
                    "sensor": "dht22",
                    "temperature": round(temperature, 1),
                    "humidity": round(humidity, 1) if humidity else None,
                })
                self._check_rules("sensor.temperature", temperature)
                if humidity:
                    self._record_reading("sensor.humidity", round(humidity, 1), "%")
                    self._check_rules("sensor.humidity", humidity)
        except ImportError:
            # Try RPi.GPIO bit-bang fallback (simplified)
            self.log.debug("Adafruit_DHT not available, skipping DHT22 read")

    def _read_bmp280(self, addr_str: str) -> None:
        try:
            import smbus2  # type: ignore
            addr = int(addr_str, 16)
            bus = smbus2.SMBus(1)
            # Read calibration data (registers 0x88–0x9F)
            calib = bus.read_i2c_block_data(addr, 0x88, 24)
            dig_T1 = calib[1] << 8 | calib[0]
            dig_T2 = self._signed16(calib[3] << 8 | calib[2])
            dig_T3 = self._signed16(calib[5] << 8 | calib[4])

            data = bus.read_i2c_block_data(addr, 0xF7, 6)
            adc_T = (data[3] << 12) | (data[4] << 4) | (data[5] >> 4)

            # BMP280 temperature formula
            var1 = (adc_T / 16384.0 - dig_T1 / 1024.0) * dig_T2
            var2 = ((adc_T / 131072.0 - dig_T1 / 8192.0) ** 2) * dig_T3
            t_fine = var1 + var2
            temperature = t_fine / 5120.0

            self._record_reading("sensor.bmp280_temp", round(temperature, 1), "°C")
            self._bus.emit("smarthome.sensor", {
                "sensor": "bmp280",
                "temperature": round(temperature, 1),
            })
            self._check_rules("sensor.bmp280_temp", temperature)
            bus.close()
        except ImportError:
            self.log.debug("smbus2 not available, skipping BMP280 read")
        except Exception as exc:
            self.log.debug("BMP280 read failed: %s", exc)

    @staticmethod
    def _signed16(val: int) -> int:
        return val - 65536 if val > 32767 else val

    def _record_reading(self, entity: str, value: Any, unit: str = "") -> None:
        if entity not in self._history:
            self._history[entity] = deque(maxlen=self._config["history_size"])
        self._history[entity].append({
            "value": value, "unit": unit, "ts": time.time()
        })
        self._latest[entity] = value

    # ── smart rules ────────────────────────────────────────────────────────────

    def _check_rules(self, entity: str, value: Any) -> None:
        for rule in self._rules.values():
            if not rule.enabled or rule.entity != entity:
                continue
            if time.time() - rule.last_fired < rule.cooldown:
                continue
            if self._evaluate(value, rule.operator, rule.value):
                self._fire_rule(rule, entity, value)

    def _evaluate(self, actual: Any, op: str, expected: Any) -> bool:
        try:
            a, e = float(actual), float(expected)
            return {
                ">": a > e, "<": a < e, ">=": a >= e,
                "<=": a <= e, "==": a == e, "!=": a != e,
            }.get(op, False)
        except (TypeError, ValueError):
            if op == "==":   return str(actual) == str(expected)
            if op == "!=":   return str(actual) != str(expected)
            if op == "contains": return str(expected) in str(actual)
        return False

    def _fire_rule(self, rule: SmartRule, entity: str, value: Any) -> None:
        rule.last_fired = time.time()
        self.log.info("SmartRule '%s' fired (%s %s %s = %s)",
                      rule.name, entity, rule.operator, rule.value, value)
        self._bus.emit("smarthome.rule_fired", {
            "rule": rule.name, "entity": entity, "value": value
        })
        action = rule.action
        try:
            if action.startswith("ha:"):
                # "ha:light/turn_on/light.living_room"
                parts = action[3:].split("/")
                if len(parts) == 3:
                    domain, service, eid = parts
                    self.ha_call_service(domain, service, {"entity_id": eid})
                elif len(parts) == 2:
                    domain, service = parts
                    self.ha_call_service(domain, service)
            elif action.startswith("event:"):
                self._bus.emit(action[6:], {"entity": entity, "value": value})
            elif action.startswith("shell:"):
                import subprocess
                subprocess.Popen(action[6:], shell=True)
            else:
                self.log.warning("Unknown smart action: %s", action)
        except Exception as exc:
            self.log.error("SmartRule '%s' action failed: %s", rule.name, exc)

    # ── rule management ────────────────────────────────────────────────────────

    def add_rule(self, name: str, entity: str, operator: str,
                 value: Any, action: str, cooldown: float = 60.0) -> SmartRule:
        import uuid
        rule = SmartRule(
            id=str(uuid.uuid4())[:8],
            name=name, entity=entity, operator=operator,
            value=value, action=action, cooldown=cooldown,
        )
        if operator not in (">", "<", ">=", "<=", "==", "!=", "contains"):
            raise ValueError(f"Neznámý operátor: {operator}")
        self._rules[rule.id] = rule
        self._persist_rules()
        self.log.info("SmartRule added: '%s' (%s %s %s → %s)",
                      name, entity, operator, value, action)
        return rule.to_dict()

    def remove_rule(self, rule_id: str) -> None:
        del self._rules[rule_id]
        self._persist_rules()

    def _persist_rules(self) -> None:
        self._config["rules"] = [
            {k: v for k, v in r.to_dict().items() if k != "last_fired"}
            for r in self._rules.values()
        ]
        self._persist("rules")

    def list_rules(self) -> list[dict]:
        return [r.to_dict() for r in self._rules.values()]

    # ── MQTT ──────────────────────────────────────────────────────────────────

    def _start_mqtt(self) -> None:
        try:
            import paho.mqtt.client as mqtt  # type: ignore
        except ImportError:
            self.log.warning("paho-mqtt not installed — MQTT disabled")
            return

        cfg = self._config["mqtt"]
        # paho-mqtt 2.x requires an explicit callback API version
        if hasattr(mqtt, "CallbackAPIVersion"):
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                 client_id=f"rpicore-{cfg.get('prefix', 'rpicore')}")
        else:
            client = mqtt.Client()
        if cfg.get("username"):
            client.username_pw_set(cfg["username"], cfg.get("password", ""))
        client.on_connect = lambda *a: self.log.info("MQTT connected")
        try:
            client.connect(cfg["host"], int(cfg["port"]), keepalive=60)
            client.loop_start()
            self._mqtt = client
            self.log.info("MQTT connected to %s:%s", cfg["host"], cfg["port"])
        except Exception as exc:
            self.log.warning("MQTT connect failed: %s", exc)

    def _on_sensor_for_mqtt(self, data: dict) -> None:
        if not self._mqtt:
            return
        prefix = self._config["mqtt"]["prefix"]
        for k, v in data.items():
            if k == "sensor":
                continue
            topic = f"{prefix}/{data.get('sensor', 'unknown')}/{k}"
            self._mqtt.publish(topic, str(v), retain=True)

    def mqtt_publish(self, topic: str, payload: str, retain: bool = False) -> None:
        if not self._mqtt:
            raise RuntimeError("MQTT not connected")
        self._mqtt.publish(topic, payload, retain=retain)

    # ── queries ────────────────────────────────────────────────────────────────

    def get_overview(self) -> dict:
        """Latest values with units for the dashboard."""
        out = {}
        for ent, val in self._latest.items():
            hist = self._history.get(ent)
            out[ent] = {"value": val, "unit": hist[-1]["unit"] if hist else "",
                        "ts": hist[-1]["ts"] if hist else None}
        return out

    def get_latest(self, entity: str | None = None) -> dict:
        if entity:
            return {entity: self._latest.get(entity)}
        return dict(self._latest)

    def get_history(self, entity: str, limit: int = 20) -> list[dict]:
        dq = self._history.get(entity, deque())
        return list(dq)[-limit:]

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["ha_enabled"] = self._config["ha"]["enabled"]
        base["ha_url"] = self._config["ha"]["url"]
        base["sensors_enabled"] = self._config["sensors"]["enabled"]
        base["tracked_entities"] = len(self._latest)
        base["rules"] = len(self._rules)
        base["mqtt_enabled"] = self._config["mqtt"]["enabled"]
        base["latest"] = dict(list(self._latest.items())[:10])
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "state <entity>":                      "Get HA entity state",
            "toggle <entity>":                     "Toggle HA entity",
            "turn_on <entity>":                    "Turn on HA entity",
            "turn_off <entity>":                   "Turn off HA entity",
            "service <domain> <svc> [data]":       "Call HA service",
            "sensor list":                         "Show latest sensor values",
            "sensor history <entity>":             "Sensor reading history",
            "rule add <n> <ent> <op> <v> <act>":  "Add smart rule",
            "rule list":                           "List rules",
            "rule remove <id>":                    "Remove rule",
            "mqtt publish <topic> <payload>":      "Publish MQTT message",
        }
