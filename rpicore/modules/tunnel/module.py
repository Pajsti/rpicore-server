"""
Tunnel Module
=============
Exposes local rpicore services to the internet WITHOUT port forwarding
or router access. Pi initiates outbound connections only.

Supported backends:
  1. Cloudflare Tunnel (cloudflared)  — free, custom domain, persistent
  2. ngrok                            — free tier, random URL, easy setup
  3. bore / frp                       — self-hosted alternatives

Cloudflare Tunnel flow:
  Pi (cloudflared) ──outbound HTTPS──► Cloudflare edge ◄── browser
                                         (no inbound ports needed)

Setup:
  1. Free Cloudflare account + domain on Cloudflare DNS
  2. `rpicore tunnel cf-login`        (opens browser OAuth once)
  3. `rpicore tunnel cf-create mypi`  (creates named tunnel)
  4. `rpicore config tunnel domain home.yourdomain.com`
  5. `rpicore enable tunnel`
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from rpicore.core.basic_auth import OWN_LOGIN, BasicAuth, new_login
from rpicore.modules.base import BaseModule, ModuleInfo, ModuleStatus, check_num, deep_merge
from rpicore.modules.tunnel.door import Door

DEFAULTS: dict[str, Any] = {
    "backend":   "cloudflare",       # cloudflare | ngrok | bore

    # ── Cloudflare Tunnel ─────────────────────────────────────────────────────
    "cloudflare": {
        "tunnel_name":   "",          # name you give the tunnel (e.g. "mypi")
        "tunnel_id":     "",          # filled automatically after cf-create
        "domain":        "",          # home.yourdomain.com
        "credentials_file": "",       # ~/.cloudflared/<id>.json  (auto)
        "config_path":   "~/.cloudflared/config.yml",
        # List of services to expose  →  path-based routing on one domain
        # OR set ingress directly in extra_ingress
        "routes": [
            {"service": "camera",  "path": "/stream", "port": 8080},
            {"service": "files",   "path": "/files",  "port": 8000},
        ],
        # Raw extra ingress rules appended before the catch-all
        "extra_ingress": [],
        # Basic-auth via Cloudflare Access (free, no password mgmt on Pi needed)
        "access": {
            "enabled":  False,
            "team":     "",           # your-team.cloudflareaccess.com
            "policy":   "one-time-pin",  # one-time-pin | google | github | etc.
        },
    },

    # ── ngrok ─────────────────────────────────────────────────────────────────
    "ngrok": {
        "authtoken":  "",             # from ngrok dashboard
        "port":       8000,           # single port to expose
        "region":     "eu",
        "subdomain":  "",             # paid feature
        "config_path": "~/.ngrok2/ngrok.yml",
    },

    # ── bore (self-hosted, no account needed) ─────────────────────────────────
    "bore": {
        "server":   "bore.pub",       # public server or your own
        "port":     8000,
        "secret":   "",
    },

    "auth": {
        "enabled":  True,
        "users":    [],               # [{username, password_hash}]
        # The browser asks for it before it gets to the service (door.py). Not for what has a login of
        # its own (the dashboard, the web server of the dev module) and not with Cloudflare Access.
    },
}


class TunnelModule(BaseModule):
    INFO = ModuleInfo(
        name="tunnel",
        version="0.3.0",
        description="Cloudflare Tunnel / ngrok — public HTTPS, zero port-forwarding",
        requires_packages=[],        # cloudflared / ngrok installed separately
    )
    LIMITS = {"ngrok.port": ("Port", 1, 65535), "bore.port": ("Port", 1, 65535)}

    def check_config(self, changed: dict) -> None:
        if changed.get("backend", "cloudflare") not in ("cloudflare", "ngrok", "bore"):
            raise ValueError("Typ tunelu musí být cloudflare, ngrok nebo bore")
        if "cloudflare.routes" in changed:
            for r in changed["cloudflare.routes"] or []:
                self._check_route(r.get("service"), r.get("path"), r.get("port"))

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)

        self._proc: subprocess.Popen | None = None
        self._doors: dict[int, Door] = {}                # port of the service → the login in front of it
        self._auth = BasicAuth(lambda: self._config["auth"].get("users"))
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._public_url: str = ""

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._stop_event.clear()
        self._close_doors()
        backend = self._config["backend"]

        if backend == "cloudflare":
            self._start_cloudflare()
        elif backend == "ngrok":
            self._start_ngrok()
        elif backend == "bore":
            self._start_bore()
        else:
            raise ValueError(f"Unknown tunnel backend: {backend!r}")

        self.log.info("Tunnel module started (backend=%s)", backend)

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc                               # also a quick tunnel
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._proc = None
        self._close_doors()
        self._public_url = ""
        for t in self._threads:
            t.join(timeout=2)
        self._threads.clear()
        self.log.info("Tunnel stopped")

    # ── login in front of the services ────────────────────────────────────────

    def _asks(self, port: int) -> bool:
        """Does the tunnel ask for a name and password before it lets anybody to this port?"""
        if not self._config["auth"].get("enabled", True) or port == self._panel_port():
            return False
        own = OWN_LOGIN.get(port)
        return not (own and own())

    def _panel_port(self) -> int:
        return int(self._setting_of("webui", "port", 8888) or 8888)

    def _way_to(self, port: int, anonymous: bool = False) -> int:
        """The port to give to the program of the tunnel for the service on *port*.
        *anonymous* = the tunnel passes on raw data, so the visitor could pretend to be a device at home."""
        port = int(port)
        self._check_login(port)
        if port == self._panel_port() and not anonymous:
            return port
        if port not in self._doors:
            self._doors[port] = Door(port, self._auth, lambda: self._asks(port), anonymous)
        return self._doors[port].port

    def _check_login(self, port: int) -> None:
        if self._asks(int(port)) and not self._auth.users():
            raise RuntimeError("Nastav pro tunel jméno a heslo, nebo přihlášení vypni")

    def _close_doors(self) -> None:
        for door in self._doors.values():
            door.close()
        self._doors = {}

    def set_login(self, username: str, password: str) -> None:
        """Name and password that the tunnel asks for. They replace the old ones at once."""
        self._config["auth"]["users"] = [new_login(username, password)]
        self._persist("auth")

    # ── Cloudflare Tunnel ─────────────────────────────────────────────────────

    def _start_cloudflare(self) -> None:
        if not shutil.which("cloudflared"):
            self._print_cf_install_hint()
            raise RuntimeError("Chybí program cloudflared, návod k instalaci je v logu")

        cfg = self._config["cloudflare"]
        if not cfg.get("tunnel_id"):
            self.log.error("No tunnel configured. Run:\n"
                           "  rpicore tunnel cf-login\n"
                           "  rpicore tunnel cf-create <name>")
            raise RuntimeError("Cloudflare Tunnel nemá vyplněné ID, bez účtu použij Rychlý tunel")

        self._write_cf_config()
        config_path = str(Path(cfg["config_path"]).expanduser())

        cmd = ["cloudflared", "tunnel", "--config", config_path, "run"]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        t = threading.Thread(target=self._watch_output, daemon=True, name="cf-tunnel")
        t.start()
        self._threads.append(t)

        domain = cfg.get("domain", "")
        self._public_url = f"https://{domain}" if domain else "(domain not set)"
        self.log.info("Cloudflare Tunnel running → %s", self._public_url)
        self._bus.emit("tunnel.started", {
            "backend": "cloudflare",
            "url": self._public_url,
        })

    def _write_cf_config(self) -> None:
        cfg = self._config["cloudflare"]
        tunnel_id = cfg["tunnel_id"]
        domain    = cfg.get("domain", "")
        routes    = cfg.get("routes", [])
        creds     = cfg.get("credentials_file") or \
                    str(Path.home() / ".cloudflared" / f"{tunnel_id}.json")

        # Build ingress rules
        ingress: list[dict] = []

        # Extra raw ingress first
        for rule in cfg.get("extra_ingress", []):
            ingress.append(dict(rule))

        # Path-based routes (all on same hostname)
        for route in routes:
            ingress.append({
                "hostname": domain,
                "path":     route.get("path", "/"),
                "service":  f"http://localhost:{route['port']}",
            })

        # Cloudflare Access asks by itself, but only where the rule has a host name
        access_cfg = cfg.get("access", {})
        access = bool(access_cfg.get("enabled") and access_cfg.get("team"))
        for rule in ingress:
            if access and "hostname" in rule:
                continue
            service = str(rule.get("service", ""))
            here = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::(\d+))?/?", service)
            if here:
                rule["service"] = f"http://localhost:{self._way_to(here[1] or 80)}"
            elif self._config["auth"].get("enabled", True) and "://" in service:
                self.log.warning("The tunnel doesn't ask for a password in front of %s, only in front of http on this Pi", service)

        # Mandatory catch-all
        ingress.append({"service": "http_status:404"})

        config = {
            "tunnel":           tunnel_id,
            "credentials-file": creds,
            "ingress":          ingress,
        }

        # Cloudflare Access (zero-trust auth, no Pi-side password needed)
        if access:
            config["ingress"] = [
                {**rule, "originRequest": {
                    "access": {
                        "required":    True,
                        "teamName":    access_cfg["team"],
                        "audTag":      [],
                    }
                }} if "hostname" in rule else rule
                for rule in ingress
            ]

        conf_path = Path(cfg["config_path"]).expanduser()
        conf_path.parent.mkdir(parents=True, exist_ok=True)

        # write as YAML
        import yaml  # already a project dep
        with open(conf_path, "w") as f:
            yaml.safe_dump(config, f, default_flow_style=False)
        self.log.info("cloudflared config → %s", conf_path)

    # ── CF tunnel management commands ─────────────────────────────────────────

    def cf_login(self) -> None:
        """Open browser OAuth to authenticate with Cloudflare (run once)."""
        if not shutil.which("cloudflared"):
            self._print_cf_install_hint()
            return
        self.log.info("Opening Cloudflare login — follow browser prompt…")
        subprocess.run(["cloudflared", "tunnel", "login"], check=True)

    def cf_create(self, name: str) -> str:
        """Create a named tunnel and store its ID in config."""
        result = subprocess.run(
            ["cloudflared", "tunnel", "create", name],
            capture_output=True, text=True, check=True
        )
        # parse tunnel ID from output
        # line: "Created tunnel <name> with id <uuid>"
        for line in result.stdout.splitlines():
            if "with id" in line:
                tid = line.split("with id")[-1].strip()
                self._config["cloudflare"]["tunnel_name"] = name
                self._config["cloudflare"]["tunnel_id"]   = tid
                self._config["cloudflare"]["credentials_file"] = \
                    str(Path.home() / ".cloudflared" / f"{tid}.json")
                self._persist("cloudflare")
                self.log.info("Tunnel '%s' created — ID: %s", name, tid)
                return tid
        raise RuntimeError(f"Could not parse tunnel ID from:\n{result.stdout}")

    def cf_dns(self, subdomain: str) -> None:
        """
        Create a CNAME DNS record pointing subdomain → tunnel.
        (Requires domain on Cloudflare DNS)
        """
        cfg = self._config["cloudflare"]
        tunnel_id = cfg.get("tunnel_id")
        if not tunnel_id:
            raise RuntimeError("No tunnel_id. Run cf-create first.")
        subprocess.run(
            ["cloudflared", "tunnel", "route", "dns", tunnel_id, subdomain],
            check=True
        )
        self._config["cloudflare"]["domain"] = subdomain
        self._persist("cloudflare")
        self.log.info("DNS route set: %s → tunnel", subdomain)

    def cf_list(self) -> list[dict]:
        """List all Cloudflare tunnels for this account."""
        result = subprocess.run(
            ["cloudflared", "tunnel", "list", "--output", "json"],
            capture_output=True, text=True, check=True
        )
        return json.loads(result.stdout)

    def cf_delete(self, name_or_id: str) -> None:
        subprocess.run(
            ["cloudflared", "tunnel", "delete", name_or_id],
            check=True
        )
        self.log.info("Tunnel '%s' deleted", name_or_id)

    # ── route management ──────────────────────────────────────────────────────

    @staticmethod
    def _check_route(service, path, port) -> None:
        if not str(service or "").strip():
            raise ValueError("Zadej název služby")
        if path and not re.fullmatch(r"/\S*", str(path)):
            raise ValueError("Cesta musí začínat lomítkem a být bez mezer")
        check_num(port, "Port", 1, 65535)

    def add_route(self, service: str, path: str, port: int) -> None:
        service, path = str(service or "").strip(), str(path or "").strip()
        self._check_route(service, path, port)
        routes = self._config["cloudflare"]["routes"]
        if any(r["service"] == service for r in routes):            # they are removed by the name
            raise ValueError("Služba s tímhle názvem už v seznamu je")
        port = int(float(port))
        if self._reloads():
            self._check_login(port)                                 # or the tunnel wouldn't come up again
        self._config["cloudflare"]["routes"] = [
            *routes, {"service": service, "path": path.rstrip("/") or "/", "port": port}]
        self._persist("cloudflare")
        self.log.info("Route added: %s → localhost:%d", path or "/", port)
        self._reload_if_running()

    def remove_route(self, service: str) -> None:
        self._config["cloudflare"]["routes"] = [
            r for r in self._config["cloudflare"]["routes"]
            if r["service"] != service
        ]
        self._persist("cloudflare")
        self._reload_if_running()

    def list_routes(self) -> list[dict]:
        return list(self._config["cloudflare"]["routes"])

    def _reloads(self) -> bool:
        return bool(self._status == ModuleStatus.RUNNING and self._config["backend"] == "cloudflare"
                    and self._config["cloudflare"].get("tunnel_id"))

    def _reload_if_running(self) -> None:
        if self._reloads():
            self.restart()                                          # writes the settings of cloudflared too

    # ── ngrok ─────────────────────────────────────────────────────────────────

    def _start_ngrok(self) -> None:
        if not shutil.which("ngrok"):
            self.log.error(
                "ngrok not found.\n"
                "  ARM install: wget https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm.tgz\n"
                "               tar xzf ngrok-v3-stable-linux-arm.tgz -C /usr/local/bin"
            )
            raise RuntimeError("Chybí program ngrok, návod k instalaci je v logu")

        cfg = self._config["ngrok"]
        port = self._way_to(cfg["port"])
        if cfg.get("authtoken"):
            subprocess.run(
                ["ngrok", "config", "add-authtoken", cfg["authtoken"]],
                check=True, capture_output=True
            )

        args = ["ngrok", "http", str(port),
                "--region", cfg.get("region", "eu"),
                "--log", "stdout"]
        if cfg.get("subdomain"):
            args += ["--subdomain", cfg["subdomain"]]

        self._proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True)
        # its output has to be read, or ngrok stops working once the pipe is full
        for run, args in ((self._watch_ngrok_url, ()), (self._drain, (self._proc,))):
            t = threading.Thread(target=run, args=args, daemon=True, name="ngrok")
            t.start()
            self._threads.append(t)

    def _watch_ngrok_url(self) -> None:
        """Poll ngrok local API to get the public URL."""
        for _ in range(20):
            if self._stop_event.is_set():
                return
            try:
                import urllib.request
                with urllib.request.urlopen(
                    "http://localhost:4040/api/tunnels", timeout=2
                ) as resp:
                    data = json.loads(resp.read())
                    tunnels = data.get("tunnels", [])
                    https = [t for t in tunnels
                             if t.get("proto") == "https"]
                    if https:
                        self._public_url = https[0]["public_url"]
                        self.log.info("ngrok public URL: %s", self._public_url)
                        self._bus.emit("tunnel.started", {
                            "backend": "ngrok",
                            "url": self._public_url,
                        })
                        return
            except Exception:
                pass
            self._stop_event.wait(1)
        self.log.warning("Could not retrieve ngrok URL from local API")

    # ── bore ──────────────────────────────────────────────────────────────────

    def _start_bore(self) -> None:
        if not shutil.which("bore"):
            self.log.error(
                "bore not found.\n"
                "  Install: cargo install bore-cli\n"
                "  OR download ARM binary from https://github.com/ekzhang/bore/releases"
            )
            raise RuntimeError("Chybí program bore, návod k instalaci je v logu")

        cfg = self._config["bore"]
        args = ["bore", "local", str(self._way_to(cfg["port"], anonymous=True)),
                "--to", cfg["server"]]
        if cfg.get("secret"):
            args += ["--secret", cfg["secret"]]

        self._proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True)
        t = threading.Thread(target=self._watch_output, daemon=True, name="bore")
        t.start()
        self._threads.append(t)
        self.log.info("bore tunnel started to %s", cfg["server"])

    # ── output watcher ────────────────────────────────────────────────────────

    def _watch_output(self) -> None:
        proc = self._proc
        if not proc:
            return
        last: deque[str] = deque(maxlen=3)
        for line in proc.stdout:
            line = line.rstrip()
            last.append(line)
            self.log.debug("[tunnel] %s", line)
            # Cloudflare logs the URL
            if "trycloudflare.com" in line or "https://" in line:
                for word in line.split():
                    if word.startswith("https://"):
                        if not self._public_url:
                            self._public_url = word
                            self._bus.emit("tunnel.started",
                                           {"backend": "cloudflare", "url": word})
        self._ended(proc, last)

    def _ended(self, proc, last) -> None:
        """The tunnel program went away by itself. *last* are the lines it said before."""
        if proc is self._proc and not self._stop_event.is_set():
            self._proc, self._public_url = None, ""
            self.log.error("The tunnel has ended (exit code %s): %s", proc.wait(), " | ".join(last))
            self._set_status(ModuleStatus.ERROR)

    # ── install hints ─────────────────────────────────────────────────────────

    def _print_cf_install_hint(self) -> None:
        self.log.error(
            "cloudflared not found. Install on Pi Zero 2 W (ARM64):\n\n"
            "  # Option A — apt (recommended)\n"
            "  curl -L https://pkg.cloudflare.com/cloudflare-main.gpg \\\n"
            "    | sudo tee /usr/share/keyrings/cloudflare-main.gpg > /dev/null\n"
            "  echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] "
            "https://pkg.cloudflare.com/cloudflared bookworm main' \\\n"
            "    | sudo tee /etc/apt/sources.list.d/cloudflared.list\n"
            "  sudo apt update && sudo apt install cloudflared\n\n"
            "  # Option B — direct binary (ARM64)\n"
            "  wget -O /usr/local/bin/cloudflared \\\n"
            "    https://github.com/cloudflare/cloudflared/releases/latest/"
            "download/cloudflared-linux-arm64\n"
            "  chmod +x /usr/local/bin/cloudflared"
        )

    # ── quick-start: trycloudflare (no account) ───────────────────────────────

    def quick_tunnel(self, port: int = 8000) -> str:
        """
        Instant public URL with NO account via trycloudflare.com.
        URL is random and temporary (lost on restart). Good for testing.
        The module counts as running then, so it can be stopped like any other tunnel.
        """
        if not shutil.which("cloudflared"):
            self._print_cf_install_hint()
            raise RuntimeError("Chybí program cloudflared, návod k instalaci je v logu")

        port = int(port)
        self._check_login(port)
        # replace a previous quick tunnel instead of leaking it
        old, self._proc, self._public_url = self._proc, None, ""
        if old and old.poll() is None:
            old.terminate()
        self._close_doors()
        self._stop_event.clear()
        self.log.info("Starting quick tunnel (no account) on port %d…", port)
        self._proc = proc = subprocess.Popen(
            ["cloudflared", "tunnel", "--no-autoupdate", "--url", f"http://localhost:{self._way_to(port)}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        found: queue.Queue = queue.Queue()
        threading.Thread(target=self._drain, args=(proc, found), daemon=True).start()
        try:
            url = found.get(timeout=40)
        except queue.Empty:
            url = ""
        if self._proc is not proc:                      # stopped or replaced in the meantime
            raise RuntimeError("Rychlý tunel byl zastaven")
        if not url:
            self._proc = None
            proc.kill()
            raise RuntimeError("Rychlý tunel se nepodařilo spustit (je RPi připojené k internetu?)")
        self.log.info("Quick tunnel URL: %s", url)
        self._public_url = url
        self._set_status(ModuleStatus.RUNNING)
        self._bus.emit("tunnel.started", {"backend": "quick", "url": url})
        return url

    def _drain(self, proc, found: "queue.Queue | None" = None) -> None:
        """Read everything the program writes, or it would stop at a full pipe. *found* gets the address
        of a quick tunnel, "" = it ended without one."""
        last: deque[str] = deque(maxlen=3)
        for line in proc.stdout:
            last.append(line.rstrip())
            self.log.debug("[tunnel] %s", line.rstrip())
            for word in line.split() if found else ():
                if "trycloudflare.com" in word and word.startswith("https://"):
                    found.put(word.strip("|").strip())
                    found = None
                    break
        if found:
            if not self._stop_event.is_set():
                self.log.error("The quick tunnel has ended without an address: %s", " | ".join(last))
            found.put("")
        else:
            self._ended(proc, last)

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["backend"]    = self._config["backend"]
        base["public_url"] = self._public_url or "(not yet connected)"
        base["running"]    = self._proc is not None and self._proc.poll() is None
        base["routes"]     = self.list_routes()
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "cf-login":                   "Authenticate with Cloudflare (once)",
            "cf-create <name>":           "Create named Cloudflare Tunnel",
            "cf-dns <subdomain>":         "Set DNS CNAME for tunnel",
            "cf-list":                    "List all Cloudflare tunnels",
            "quick <port>":               "Instant public URL, no account needed",
            "route add <svc> <path> <port>": "Expose service via tunnel",
            "route list":                 "List tunnel routes",
            "domain <host>":              "Set public domain",
        }
