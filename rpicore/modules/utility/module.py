"""
Utility Module
==============
Features:
  - System monitoring  (CPU %, CPU temp, RAM, disk, network)
  - Smart throttle advisor — detects overheating / high RAM and recommends
    (or auto-stops) the most expensive running modules
  - Cron-style job scheduler
  - Alert thresholds with EventBus notifications
"""

from __future__ import annotations

import errno
import math
import re
import subprocess
import threading
import time
from dataclasses import dataclass, asdict
from typing import Any

import psutil

from rpicore.core.lastruns import LastRuns
from rpicore.modules.base import BaseModule, ModuleInfo, ModuleStatus, deep_merge, num
from rpicore.modules.utility.climate_log import ClimateLog

DEFAULTS: dict[str, Any] = {
    "monitor_interval": 10,   # seconds between samples
    "history_samples":  30,   # how many samples to keep in memory
    "alert_cpu":        85,   # % threshold → event
    "alert_ram":        90,
    "alert_temp":       75,   # °C
    # Smart throttle — auto-stop modules when thresholds are exceeded
    "throttle": {
        "enabled":          True,
        "cpu_threshold":    90,   # % — start suggesting/stopping
        "ram_threshold":    92,   # %
        "temp_threshold":   80,   # °C
        "auto_stop":        False,  # False = only suggest, True = actually stop
        # Modules that should NEVER be auto-stopped (e.g. core ones)
        "protected":        ["utility", "webui", "fishfeeder"],
        # Cost weights — higher = stopped first when resources are tight
        # (auto-populated from runtime measurements if left empty)
        "costs": {
            "camera":    10,
            "media":      7,
            "smarthome":  5,
            "storage":    4,
            "dev":        3,
            "network":    6,
            "automation": 3,
            "tunnel":     4,
        },
    },
    "jobs": [],
    # Čidlo klimatu BME280/BMP280 na I2C (teplota, tlak, vlhkost) – panel na přehledu
    "climate": {
        "enabled":    True,
        "bus":        3,        # /dev/i2c-3 (dtoverlay i2c-gpio, SDA 23 / SCL 24)
        "address":    "0x76",   # nebo 0x77
        "interval":   30,       # s mezi měřeními
        "altitude_m": 0,        # > 0 → navíc tlak přepočtený na hladinu moře
    },
}


@dataclass
class CronJob:
    id: str
    name: str
    cron: str       # "HH:MM" | "*/N" (every N seconds) | "boot"
    command: str
    enabled: bool = True
    last_run: float = 0.0
    run_count: int = 0


class UtilityModule(BaseModule):
    INFO = ModuleInfo(
        name="utility",
        version="0.3.0",
        description="System monitor + smart throttle advisor + cron scheduler",
        requires_packages=["python3-psutil"],
    )
    LIMITS = {
        "monitor_interval":        ("Interval měření", 1, 3600),
        "alert_cpu":               ("CPU %", 1, 100),
        "alert_ram":               ("RAM %", 1, 100),
        "alert_temp":              ("Teplota °C", 30, 110),
        "throttle.cpu_threshold":  ("CPU %", 1, 100),
        "throttle.ram_threshold":  ("RAM %", 1, 100),
        "throttle.temp_threshold": ("Teplota °C", 30, 110),
        "climate.bus":             ("I2C sběrnice", 0, 255),
        "climate.interval":        ("Interval měření", 5, 3600),
        "climate.altitude_m":      ("Nadmořská výška", 0, 5000),
    }

    def check_config(self, changed: dict) -> None:
        if "climate.address" in changed and not re.fullmatch(r"0x[0-7][0-9A-Fa-f]", str(changed["climate.address"])):
            raise ValueError("Adresu čidla zadej jako 0x76 nebo 0x77")

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)

        self._stop = threading.Event()
        self._jobs: dict[str, CronJob] = {}
        self._runs = LastRuns("jobs.json")
        self._since: dict[str, float] = {}      # job id → what "*/N" counts from
        self._last_error = ""
        self._history: list[dict] = []
        self._latest: dict = {}
        self._quiet_until = 0.0

        # throttle state: module_name → timestamp when it was last auto-stopped
        self._throttled: dict[str, float] = {}

        # klima: poslední měření + body po 5 min, které přežijí restart (~/.local/share/rpicore/climate.csv)
        self._climate: dict | None = None
        self._climate_err: str | None = None
        self._climate_log = ClimateLog()
        self._climate_log_err: str | None = None
        self._climate_key: tuple[int, int] | None = None        # (bus, address) it was measured on
        self._climate_since = 0.0       # a trend compares only values of the same sensor

        for j in self._config.get("jobs", []):
            jb = CronJob(**{k: v for k, v in j.items()
                            if k in CronJob.__dataclass_fields__})
            try:
                jb.cron = self._parse_cron(jb.cron)
            except ValueError as exc:
                self.log.warning("Job '%s' won't run: %s", jb.name, exc)
            self._jobs[jb.id] = jb

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._stop.clear()
        self._quiet_until = time.monotonic() + 60
        t = threading.Thread(target=self._loop, daemon=True, name="utility-monitor")
        t.start()
        threading.Thread(target=self._climate_loop, daemon=True, name="utility-climate").start()
        now = time.time()
        for job in list(self._jobs.values()):
            job.last_run = self._runs.get(job.id)       # a restart of RPIcore isn't a reason to run it again
            self._since[job.id] = job.last_run or now
            if job.cron == "boot" and job.enabled and self._runs.first_since_boot(job.id):
                self._run_job(job)
        self.log.info("Utility module started")

    def stop(self) -> None:
        self._stop.set()
        ev = getattr(self, "_climate_wake", None)
        if ev:
            ev.set()
        self._latest = {}                       # old numbers would look like the present ones
        self.log.info("Utility module stopped")

    # ── main loop ──────────────────────────────────────────────────────────────

    def _loop(self) -> None:
        next_sample = 0.0
        while not self._stop.is_set():
            if time.monotonic() >= next_sample:
                self._guarded(self._sample)
                next_sample = time.monotonic() + num(self._config["monitor_interval"], 10, lo=1)
            self._guarded(self._tick_jobs)
            # jobs are planned to the minute, so they are checked more often than a long interval measures
            self._stop.wait(min(max(min(next_sample - time.monotonic(), self._next_job()), 0.2), 10))

    def _next_job(self) -> float:
        """Seconds to the next "*/N" job."""
        now = time.time()
        return min((self._since.get(j.id, now) + num(j.cron[2:], 1e12) - now for j in list(self._jobs.values())
                    if j.enabled and j.cron.startswith("*/")), default=math.inf)

    def _sample(self) -> None:
        stats = self._collect_stats()
        if time.monotonic() < self._quiet_until:
            return              # the start of RPIcore itself takes the whole CPU for a while
        self._check_alerts(stats)
        self._check_throttle(stats)

    def _guarded(self, step) -> None:
        """One failure must not end the monitoring. The same error is logged only once."""
        try:
            step()
        except Exception as exc:
            text = f"{step.__name__}: {exc!r}"
            if text != self._last_error:
                self._last_error = text
                self.log.error("Monitoring failed: %s", text, exc_info=True)

    # ── klima (BME280) ─────────────────────────────────────────────────────────

    def _climate_loop(self) -> None:
        """Nastavení se čte při každém průchodu – změna z WebUI/appky platí do pár sekund bez restartu."""
        from .bme280 import BME280
        sensor, key, fails = None, self._climate_key, 0
        self._climate_wake = threading.Event()
        if not len(self._climate_log):
            try:
                self._climate_log.load(time.time())
            except OSError as exc:
                self.log.warning("Historie klimatu se nenačetla: %s", exc)
        while not self._stop.is_set():
            cfg = self._config["climate"]
            try:
                want = (int(cfg.get("bus", 3)), int(str(cfg.get("address", "0x76")), 16))
            except (TypeError, ValueError):
                want = None
            if not cfg.get("enabled") or want != key:
                if sensor is not None:
                    sensor.close(); sensor = None
                if key is not None and want is not None and want != key:
                    self._climate_since = time.time()
                key, fails = want, 0
                self._climate_key = want
                self._climate, self._climate_err = None, None
            if cfg.get("enabled"):
                try:
                    if want is None:
                        raise ValueError("Neplatná sběrnice nebo adresa čidla")
                    if sensor is None:
                        sensor = BME280(*want)
                        self.log.info("Čidlo klimatu %s na i2c-%s, 0x%02x", sensor.model, *want)
                    self._climate_store(sensor.model, sensor.read())
                    self._climate_err, fails = None, 0
                except Exception as exc:
                    fails += 1
                    self._climate_err = self._climate_reason(exc)
                    if fails in (1, 10) or fails % 120 == 0:
                        self.log.warning("Čidlo klimatu: %s (%r)", self._climate_err, exc)
                    if sensor is not None:
                        sensor.close(); sensor = None
            try:
                interval = max(5, int(cfg.get("interval", 30)))
            except (TypeError, ValueError):
                interval = 30
            self._climate_wake.wait(interval if fails < 3 else 120)
            self._climate_wake.clear()
        if sensor is not None:
            sensor.close()

    @staticmethod
    def _climate_reason(exc: Exception) -> str:
        code = getattr(exc, "errno", None)
        if code == errno.ENOENT:
            return "tahle I2C sběrnice na RPi není zapnutá"
        if code == errno.EACCES:
            return "RPIcore nemá přístup k I2C"
        if code is not None:
            return "nic se neozvalo, zkontroluj zapojení, sběrnici a adresu"
        return str(exc) or exc.__class__.__name__

    def climate_apply(self) -> dict:
        """Po uložení nastavení hned změřit (nečekat na další interval)."""
        ev = getattr(self, "_climate_wake", None)
        if ev:
            ev.set()
        return self.get_climate()

    def _climate_store(self, model: str, r: dict) -> None:
        now = time.time()
        t, h, p = r["temperature"], r["humidity"], r["pressure"]
        alt = float(self._config["climate"].get("altitude_m") or 0)
        d = {"model": model, "ts": now,
             "temperature": round(t, 1),
             "humidity": round(h, 1) if h is not None else None,
             "pressure": round(p, 1) if p is not None else None}
        if alt > 0 and p is not None:
            d["pressure_sea"] = round(p * (1 - 0.0065 * alt / (t + 0.0065 * alt + 273.15)) ** -5.257, 1)
        if self._climate_log.due(now):
            try:
                self._climate_log.add(now, t, h, p)
                self._climate_log_err = None
            except OSError as exc:
                if str(exc) != self._climate_log_err:           # a full card: say it once, not every 5 minutes
                    self._climate_log_err = str(exc)
                    self.log.warning("Historie klimatu se neuložila: %s", exc)
        hist = self._climate_log.rows(now - 86400, now)
        ago = next((x for x in hist if now - x[0] <= 3900 and x[0] >= self._climate_since), None)   # bod zhruba před hodinou
        if ago and now - ago[0] >= 1800:
            d["trend"] = {"temperature": round(t - ago[1], 1),
                          "humidity": round(h - ago[2], 1) if h is not None and ago[2] is not None else None,
                          "pressure": round(p - ago[3], 1) if p is not None and ago[3] is not None else None}
        ts = [x[1] for x in hist] + [t]
        d["temp_min"], d["temp_max"] = round(min(ts), 1), round(max(ts), 1)
        d["span_h"] = round((now - hist[0][0]) / 3600, 1) if hist else 0
        self._climate = d

    def get_climate(self) -> dict:
        """Poslední měření čidla klimatu (None = zatím nic / vypnuto) + případná chyba."""
        if not self._config["climate"].get("enabled"):
            return {"enabled": False}
        out = dict(self._climate or {})
        out["enabled"] = True
        if self._climate_err:
            out["error"] = self._climate_err
        if out.get("ts") and time.time() - out["ts"] > 600:
            out["stale"] = True
        return out

    def get_climate_history(self) -> list[list]:
        """Body po 5 min za posledních 24 h: [ts, teplota, vlhkost, tlak]."""
        now = time.time()
        return [[round(t), *v] for t, *v in self._climate_log.rows(now - 86400, now)]

    def climate_range(self, start: float | None = None, end: float | None = None, points: int = 300) -> dict:
        """Úsek uložené historie (bez mezí celá), nejvýš *points* bodů: {"from", "to", "step", "points"}.
        from = první měření vůbec, step = kolik sekund zastupuje jeden bod (delší úseky jsou zprůměrované)."""
        now, first = time.time(), self._climate_log.first
        a = float(start) if start is not None else first or now
        b = float(end) if end is not None else now
        if not (math.isfinite(a) and math.isfinite(b)):
            raise ValueError("Neplatný úsek")
        step, rows = self._climate_log.view(a, b, max(10, min(1000, int(points))))
        return {"from": round(first) if first else None, "to": round(now), "step": step, "points": rows}

    # ── stats collection ───────────────────────────────────────────────────────

    def _collect_stats(self) -> dict:
        temp = self._read_cpu_temp()
        vm   = psutil.virtual_memory()
        net  = psutil.net_io_counters()
        disk = psutil.disk_usage("/")

        stats = {
            "cpu_percent":   psutil.cpu_percent(interval=None if self._latest else 0.3),    # the first one has nothing to compare with
            "cpu_freq_mhz":  getattr(psutil.cpu_freq(), "current", 0),
            "cpu_temp":      temp,
            "ram_percent":   vm.percent,
            "ram_used_mb":   vm.used    // (1024 * 1024),
            "ram_total_mb":  vm.total   // (1024 * 1024),
            "ram_free_mb":   vm.available // (1024 * 1024),
            "disk_percent":  disk.percent,
            "disk_free_gb":  round(disk.free / 1e9, 2),
            "net_sent_mb":   net.bytes_sent // (1024 * 1024),
            "net_recv_mb":   net.bytes_recv // (1024 * 1024),
            "timestamp":     time.time(),
        }
        self._latest = stats

        # rolling history
        self._history.append(stats)
        limit = int(num(self._config.get("history_samples"), 30, lo=1))
        if len(self._history) > limit:
            self._history = self._history[-limit:]

        self._bus.emit("system.stats", stats)
        return stats

    def _read_cpu_temp(self) -> float:
        # Method 1: psutil sensors
        try:
            temps = psutil.sensors_temperatures()
            for key in ("cpu_thermal", "coretemp", "soc_thermal"):
                if key in temps and temps[key]:
                    return round(temps[key][0].current, 1)
            # fallback: first available
            for entries in temps.values():
                if entries:
                    return round(entries[0].current, 1)
        except Exception:
            pass
        # Method 2: Pi thermal zone file
        try:
            raw = open("/sys/class/thermal/thermal_zone0/temp").read().strip()
            return round(int(raw) / 1000, 1)
        except Exception:
            pass
        return 0.0

    def get_stats(self) -> dict:
        return dict(self._latest)

    def get_history(self, samples: int = 10) -> list[dict]:
        return self._history[-samples:]

    def avg_stats(self, samples: int = 5) -> dict:
        window = self._history[-samples:]
        if not window:
            return {}
        keys = ["cpu_percent", "cpu_temp", "ram_percent"]
        return {k: round(sum(s.get(k, 0) for s in window) / len(window), 1)
                for k in keys}

    # ── alert checking ─────────────────────────────────────────────────────────

    def _check_alerts(self, s: dict) -> None:
        pairs = [
            ("cpu_percent", num(self._config["alert_cpu"],  DEFAULTS["alert_cpu"]),  "system.alert.cpu"),
            ("ram_percent", num(self._config["alert_ram"],  DEFAULTS["alert_ram"]),  "system.alert.ram"),
            ("cpu_temp",    num(self._config["alert_temp"], DEFAULTS["alert_temp"]), "system.alert.temp"),
        ]
        for key, threshold, event in pairs:
            val = s.get(key, 0)
            if val > threshold:
                self._bus.emit(event, {"value": val, "threshold": threshold})
                self.log.warning("ALERT %s: %.1f > %g", key, val, threshold)

    # ── smart throttle ─────────────────────────────────────────────────────────

    def _check_throttle(self, s: dict) -> None:
        tc = self._config["throttle"]
        if not tc.get("enabled"):
            return

        overheating = s.get("cpu_temp",    0) >= self._limit("temp_threshold")
        high_cpu    = s.get("cpu_percent", 0) >= self._limit("cpu_threshold")
        high_ram    = s.get("ram_percent", 0) >= self._limit("ram_threshold")

        if not (overheating or high_cpu or high_ram):
            return

        reasons = []
        if overheating: reasons.append(f"temp {s['cpu_temp']}°C")
        if high_cpu:    reasons.append(f"CPU {s['cpu_percent']}%")
        if high_ram:    reasons.append(f"RAM {s['ram_percent']}%")

        candidates = self._throttle_candidates()
        if not candidates:
            return

        self._bus.emit("system.throttle_needed", {
            "reasons":    reasons,
            "candidates": [c["module"] for c in candidates],
        })
        self.log.warning("Throttle needed (%s) — candidates: %s",
                         ", ".join(reasons),
                         ", ".join(c["module"] for c in candidates))

        if tc.get("auto_stop") and candidates:
            top = candidates[0]["module"]
            self.log.warning("AUTO-STOPPING '%s' to relieve resources", top)
            self._throttled[top] = time.time()
            # ask manager to stop via event (manager listens on _core.stop_module)
            self._bus.emit("_core.stop_module", {"module": top, "reason": "throttle"})

    def _limit(self, key: str) -> float:
        return num(self._config["throttle"].get(key), DEFAULTS["throttle"][key])

    def _throttle_candidates(self) -> list[dict]:
        """
        Return running modules sorted by cost (highest first),
        excluding protected ones and recently throttled ones.
        """
        tc = self._config["throttle"]
        # webui (our only remote control) and fishfeeder (mid-cycle relay) are never auto-stopped
        protected = set(tc.get("protected", [])) | {"utility", "webui", "fishfeeder"}
        costs     = tc.get("costs", {})
        cooldown  = 120  # don't re-throttle same module within 2 min

        # ask manager for loaded modules via event bus (synchronous trick)
        loaded: list[str] = []
        def _collect(data):
            loaded.extend(data.get("modules", []))
        self._bus.once("_core.loaded_modules_response", _collect)
        self._bus.emit("_core.get_loaded_modules", {})
        time.sleep(0.05)  # give synchronous handlers a moment

        candidates = []
        for name in loaded:
            if name in protected:
                continue
            last_throttled = self._throttled.get(name, 0)
            if time.time() - last_throttled < cooldown:
                continue
            candidates.append({
                "module": name,
                "cost":   num(costs.get(name), 5),
            })

        return sorted(candidates, key=lambda x: x["cost"], reverse=True)

    def get_throttle_advice(self) -> dict:
        """
        Return current resource situation + recommended modules to stop.
        Use this in CLI / web UI.
        """
        s = self._latest
        if not s:
            return {"status": "no data yet"}

        tc = self._config["throttle"]
        issues = []
        if s.get("cpu_temp",    0) > self._limit("temp_threshold"): issues.append("overheating")
        if s.get("cpu_percent", 0) > self._limit("cpu_threshold"):  issues.append("high CPU")
        if s.get("ram_percent", 0) > self._limit("ram_threshold"):  issues.append("high RAM")

        candidates = self._throttle_candidates() if issues else []
        return {
            "status":     "ok" if not issues else "stressed",
            "issues":     issues,
            "cpu_temp":   s.get("cpu_temp",    0),
            "cpu_percent":s.get("cpu_percent", 0),
            "ram_percent":s.get("ram_percent", 0),
            "candidates": candidates,
            "auto_stop":  tc.get("auto_stop", False),
        }

    # ── cron jobs ──────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_cron(cron: str) -> str:
        """The plan in one form ("7:00" → "07:00"); raises when it can't be one."""
        cron = str(cron).strip()
        m = re.match(r"^(\d{1,2}):(\d{2})$", cron)
        if m and int(m[1]) < 24 and int(m[2]) < 60:
            return f"{int(m[1]):02d}:{m[2]}"
        if cron == "boot" or (re.match(r"^\*/\d+(\.\d+)?$", cron) and float(cron[2:]) >= 1):
            return cron
        raise ValueError("Plán musí být HH:MM, */N (sekundy) nebo boot")

    def _tick_jobs(self) -> None:
        now = time.time()
        for job in list(self._jobs.values()):
            if not job.enabled or job.cron == "boot":
                continue
            if job.cron.startswith("*/"):
                since = self._since.setdefault(job.id, now)
                if since > now + 60:                    # the clock went back
                    self._since[job.id] = now
                elif now - since >= num(job.cron[2:], 1e12):
                    self._run_job(job)
            elif time.strftime("%H:%M", time.localtime(now)) == job.cron \
                    and time.localtime(job.last_run)[:5] != time.localtime(now)[:5]:
                self._run_job(job)

    def _run_job(self, job: CronJob) -> None:
        import subprocess as sp
        self.log.info("Cron '%s': %s", job.name, job.command)
        job.last_run  = self._since[job.id] = time.time()
        job.run_count += 1
        if not (job.cron.startswith("*/") and num(job.cron[2:], 0) < 300):    # often = spare the card
            self._runs.set(job.id, job.last_run)
        threading.Thread(
            target=sp.run, args=(job.command,),
            kwargs={"shell": True}, daemon=True
        ).start()
        self._bus.emit("cron.job_run", {"job": job.name})

    def add_job(self, name: str, cron: str, command: str) -> dict:
        import uuid
        name, command = str(name or "").strip(), str(command or "").strip()
        if not name or not command:
            raise ValueError("Vyplň název i příkaz")
        cron = self._parse_cron(cron)
        job = CronJob(id=str(uuid.uuid4())[:8], name=name,
                      cron=cron, command=command)
        self._jobs[job.id] = job
        self._count_from_now(job)
        self._persist_jobs()
        return asdict(job)

    def _count_from_now(self, job: CronJob) -> None:
        """A new or switched on job waits for its time; "boot" for the next start of the Pi."""
        self._since[job.id] = time.time()
        if job.cron == "boot":
            self._runs.first_since_boot(job.id)

    def _job(self, job_id: str) -> CronJob:
        if job_id not in self._jobs:
            raise RuntimeError("Tahle úloha už neexistuje")
        return self._jobs[job_id]

    def remove_job(self, job_id: str) -> None:
        del self._jobs[self._job(job_id).id]
        self._runs.forget(job_id)
        self._persist_jobs()

    def toggle_job(self, job_id: str, enabled: bool) -> None:
        job = self._job(job_id)
        if enabled and not job.enabled:
            self._count_from_now(job)
        job.enabled = bool(enabled)
        self._persist_jobs()

    def _persist_jobs(self) -> None:
        self._config["jobs"] = [
            {k: v for k, v in asdict(j).items() if k not in ("last_run", "run_count")}
            for j in self._jobs.values()
        ]
        self._persist("jobs")

    def list_jobs(self) -> list[dict]:
        return [asdict(j) for j in self._jobs.values()]

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["stats"]  = self._latest
        base["jobs"]   = len(self._jobs)
        base["advice"] = self.get_throttle_advice()
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "stats":                      "Show current system stats",
            "advice":                     "Show throttle recommendations",
            "throttle auto on/off":       "Enable/disable auto module stopping",
            "cron add <n> <cron> <cmd>":  "Add cron job",
            "cron list":                  "List cron jobs",
            "cron remove <id>":           "Remove cron job",
        }
