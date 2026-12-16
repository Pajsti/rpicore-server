"""
Tailscale Module
================
Manages Tailscale VPN — private network access without port forwarding.

How it works:
  - Pi joins your Tailscale network (tailnet)
  - Gets a private IP + MagicDNS hostname (e.g. raspberrypi)
  - Access dashboard at http://raspberrypi:8888 from your phone
  - Only devices in YOUR tailnet can access it
  - No router config, no public exposure
"""

from __future__ import annotations
import shutil, subprocess, threading, time, re
from typing import Any
from rpicore.modules.base import BaseModule, ModuleInfo

DEFAULTS: dict[str, Any] = {
    "auto_start":     False,
    "advertise_exit": False,    # share Pi's internet with other devices
    "accept_dns":     True,     # use Tailscale MagicDNS
    "ssh":            False,    # enable Tailscale SSH
}


class TailscaleModule(BaseModule):
    INFO = ModuleInfo(
        name="tailscale",
        version="0.1.0",
        description="Tailscale VPN — private access, no port forwarding",
    )

    def __init__(self, config, event_bus):
        super().__init__({**DEFAULTS, **config}, event_bus)
        self._status_cache: dict = {}

    def start(self) -> None:
        if not shutil.which("tailscale"):
            self.log.error(
                "Tailscale not installed.\n"
                "Install: curl -fsSL https://tailscale.com/install.sh | sh"
            )
            return
        r = subprocess.run(["tailscale", "status", "--json"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            self.log.info("Tailscale already running")
        else:
            self.log.info("Tailscale installed but not connected — run: sudo tailscale up")
        self._refresh_status()
        self.log.info("Tailscale module started")

    def stop(self) -> None:
        self.log.info("Tailscale module stopped (daemon still running)")

    def _refresh_status(self) -> dict:
        try:
            r = subprocess.run(["tailscale", "status", "--json"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                import json
                self._status_cache = json.loads(r.stdout)
        except Exception:
            pass
        return self._status_cache

    def get_ip(self) -> str:
        s = self._refresh_status()
        ips = s.get("TailscaleIPs", [])
        return ips[0] if ips else ""

    def get_hostname(self) -> str:
        s = self._refresh_status()
        return s.get("Self", {}).get("HostName", "")

    def is_connected(self) -> bool:
        s = self._refresh_status()
        return s.get("BackendState", "") == "Running"

    def connect(self) -> str:
        args = ["tailscale", "up"]
        if self._config.get("advertise_exit"):
            args += ["--advertise-exit-node"]
        if not self._config.get("accept_dns", True):
            args += ["--accept-dns=false"]
        if self._config.get("ssh"):
            args += ["--ssh"]
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
        return r.stdout + r.stderr

    def disconnect(self) -> str:
        r = subprocess.run(["tailscale", "down"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout + r.stderr

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        s = self._refresh_status()
        base["connected"]  = self.is_connected()
        base["ip"]         = self.get_ip()
        base["hostname"]   = self.get_hostname()
        base["peers"]      = len(s.get("Peer", {}))
        return base
