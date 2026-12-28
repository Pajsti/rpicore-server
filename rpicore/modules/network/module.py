"""
Network Module v0.4.0
=====================
- Pi-hole DNS ad-blocking (replaces dnsmasq homebrew)
- WireGuard VPN server
- WiFi hotspot (own hostapd + dnsmasq for DHCP, Pi-hole as DNS)
"""
from __future__ import annotations
import ipaddress, re, shutil, subprocess, threading, time
from pathlib import Path
from typing import Any
from rpicore.core.files import write_atomic
from rpicore.modules.base import BaseModule, ModuleInfo, ModuleStatus, deep_merge

DEFAULTS: dict[str, Any] = {
    "pihole": {
        "enabled":         False,
        "web_password":    "",        # set via webui or pihole -a -p
        "upstream_dns":    ["8.8.8.8", "1.1.1.1"],
        "blocklist_url":   "",        # extra blocklist (optional, pihole manages its own)
        "interface":       "eth0",
    },
    "vpn": {
        "enabled":      False,
        "interface":    "wg0",
        "port":         51820,
        "subnet":       "10.8.0.0/24",
        "server_ip":    "10.8.0.1",
        "endpoint":     "",        # public IP / DDNS name written into peer configs
        "config_dir":   "/etc/wireguard",
        "peers":        [],
    },
    "hotspot": {
        "enabled":      False,
        "interface":    "wlan0",
        "ssid":         "rpicore-hotspot",
        "password":     "changeme123",
        "channel":      6,
        "ip":           "192.168.50.1",
        "dhcp_range":   "192.168.50.10,192.168.50.100,12h",
        "dns":          "",   # empty = use Pi-hole (127.0.0.1) or 8.8.8.8
    },
}


class NetworkModule(BaseModule):
    INFO = ModuleInfo(
        name="network",
        version="0.4.0",
        description="Pi-hole DNS + WireGuard VPN + WiFi hotspot",
        requires_packages=["wireguard", "hostapd", "dnsmasq"],
    )
    LIMITS = {
        "vpn.port":        ("Port VPN", 1, 65535),
        "hotspot.channel": ("Kanál hotspotu", 1, 13),
    }

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)
        self._ph_sid: str = ""      # Pi-hole v6 API session
        # What this module has started; a VPN or hotspot of somebody else is left alone
        self._vpn_up = ""           # name of the interface
        self._hotspot: list[subprocess.Popen] = []
        self._hotspot_undo: list[list[str]] = []
        self._hotspot_error = self._vpn_error = ""      # why it doesn't run although it's turned on

    # ── settings ───────────────────────────────────────────────────────────────

    def check_config(self, changed: dict) -> None:
        if "pihole.upstream_dns" in changed and (changed["pihole.upstream_dns"] or self._pihole_installed()):
            self._check_dns(changed["pihole.upstream_dns"])
        vpn = {**self._config["vpn"], **{k[4:]: v for k, v in changed.items() if k.startswith("vpn.")}}
        if any(k.startswith("vpn.") for k in changed):
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,15}", str(vpn["interface"])):       # a file name too
                raise ValueError("Rozhraní VPN zadej třeba jako wg0")
            try:
                net = ipaddress.IPv4Network(vpn["subnet"])
            except ValueError:
                raise ValueError("Podsíť VPN zadej třeba jako 10.8.0.0/24") from None
            if not self._is_ip(vpn["server_ip"]) or ipaddress.ip_address(vpn["server_ip"]) not in net:
                raise ValueError("IP serveru musí patřit do podsítě VPN, třeba 10.8.0.1")
            if vpn.get("endpoint") and not re.fullmatch(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]", str(vpn["endpoint"])):
                raise ValueError("Veřejnou adresu zadej bez portu a https, třeba doma.example.net")
        if "hotspot.ip" in changed and not self._is_ip(changed["hotspot.ip"]):
            raise ValueError("IP hotspotu zadej třeba jako 192.168.50.1")
        if "hotspot.ssid" in changed:
            self._check_ssid(str(changed["hotspot.ssid"] or ""))
        if changed.get("hotspot.password"):
            self._check_wifi_password(str(changed["hotspot.password"]))

    @staticmethod
    def _is_ip(text) -> bool:
        try:
            return bool(ipaddress.IPv4Address(str(text)))
        except ValueError:
            return False

    @staticmethod
    def _check_dns(servers) -> list[str]:
        servers = [str(s).strip() for s in servers or [] if str(s).strip()]
        if not servers:
            raise ValueError("Zadej aspoň jeden DNS server")
        for s in servers:
            ip, sep, port = s.partition("#")
            try:
                ipaddress.ip_address(ip)
                if sep and not 1 <= int(port) <= 65535:
                    raise ValueError
            except ValueError:
                raise ValueError("DNS server zadej jako IP adresu, třeba 1.1.1.1") from None
        return servers

    @staticmethod
    def _check_ssid(ssid: str) -> None:
        if not 1 <= len(ssid.encode()) <= 32 or re.search(r"[\x00-\x1f]", ssid):
            raise ValueError("Název Wi-Fi hotspotu musí mít 1–32 znaků")

    @staticmethod
    def _check_wifi_password(pw: str) -> None:
        if not re.fullmatch(r"[\x20-\x7e]{8,63}", pw):
            raise ValueError("Heslo hotspotu musí mít 8–63 znaků bez diakritiky")

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._config["pihole"]["enabled"]:
            self._start_pihole()
        if self._config["vpn"]["enabled"]:
            self._start_vpn()
        if self._config["hotspot"]["enabled"]:
            self._start_hotspot()
        self.log.info("Network module started")

    def stop(self) -> None:
        self._stop_hotspot()
        self._stop_vpn()
        self.log.info("Network module stopped")

    # ── Pi-hole ────────────────────────────────────────────────────────────────

    def _pihole_installed(self) -> bool:
        return shutil.which("pihole") is not None

    def _start_pihole(self) -> None:
        if not self._pihole_installed():
            self.log.error(
                "Pi-hole not installed. Run:\n"
                "  curl -sSL https://install.pi-hole.net | bash\n"
                "or use the install button in the webui."
            )
            return
        # Ensure FTL daemon is running
        r = subprocess.run(["systemctl", "is-active", "pihole-FTL"],
                           capture_output=True, text=True)
        if r.stdout.strip() != "active":
            self._run(["systemctl", "start", "pihole-FTL"])
            self.log.info("Pi-hole FTL started")
        else:
            self.log.info("Pi-hole FTL already running")

        # The upstream DNS can be set in Pi-hole itself too, so ours is written only after it was changed here
        cfg = self._config["pihole"]
        dns = cfg.get("upstream_dns")
        if dns and dns != cfg.get("upstream_applied", DEFAULTS["pihole"]["upstream_dns"]):
            self._pihole_set_upstream(dns)
            cfg["upstream_applied"] = list(dns)
            self._persist("pihole")

    def pihole_set_upstream(self, servers: list[str]) -> str:
        """Set upstream DNS servers (Pi-hole v5 and v6)."""
        servers = self._check_dns(servers)
        self._config["pihole"]["upstream_dns"] = servers
        if not self._pihole_installed():
            self._persist("pihole")
            return "Uloženo (Pi-hole není nainstalovaný)"
        self._pihole_set_upstream(servers)
        self._config["pihole"]["upstream_applied"] = list(servers)
        self._persist("pihole")
        return "Upstream DNS nastaveny"

    def _pihole_v6(self) -> bool:
        return Path("/etc/pihole/pihole.toml").exists()

    def _pihole_set_upstream(self, servers: list[str]) -> None:
        """Write custom upstream DNS to Pi-hole config."""
        if self._pihole_v6():
            import json as _json
            self._run(["pihole-FTL", "--config", "dns.upstreams", _json.dumps(servers)],
                      check=False)
            return
        pihole_cfg = Path("/etc/pihole/setupVars.conf")
        if not pihole_cfg.exists():
            return
        try:
            lines = pihole_cfg.read_text().splitlines()
            # Remove existing PIHOLE_DNS_ lines
            lines = [l for l in lines if not l.startswith("PIHOLE_DNS_")]
            for i, srv in enumerate(servers[:2], 1):
                lines.append(f"PIHOLE_DNS_{i}={srv}")
            pihole_cfg.write_text("\n".join(lines) + "\n")
            self._run(["pihole", "restartdns"], check=False)
        except PermissionError:
            self.log.warning("No root to update Pi-hole DNS config")

    def pihole_enable(self) -> str:
        self._pihole_blocking("enable")
        return "Blokování reklam je zapnuté"

    def pihole_disable(self, seconds: int = 0) -> str:
        self._pihole_blocking("disable", *([f"{int(seconds)}s"] if int(seconds) > 0 else []))
        return "Blokování reklam je pozastavené"

    def _pihole_blocking(self, *args: str) -> None:
        if not self._pihole_installed():
            raise RuntimeError("Pi-hole není nainstalovaný")
        r = subprocess.run(["pihole", *args], capture_output=True, text=True)
        if r.returncode != 0:
            self.log.error("pihole %s: %s", args[0], (r.stderr or r.stdout).strip())
            raise RuntimeError("Pi-hole příkaz odmítl, důvod je v logu")

    def pihole_status(self) -> dict:
        if not self._pihole_installed():
            return {"installed": False}
        # Check FTL service
        ftl = subprocess.run(["systemctl", "is-active", "pihole-FTL"],
                              capture_output=True, text=True)
        # Get stats via pihole-FTL API (localhost:4711 or /admin/api.php)
        stats = self._pihole_api_stats()
        return {
            "installed":  True,
            "ftl_active": ftl.stdout.strip() == "active",
            "stats":      stats,
            "admin_url":  f"https://{self._get_local_ip()}/admin/",
        }

    def _on_config_change(self, changed: dict) -> None:
        if "pihole" in changed:
            self._ph_sid = ""           # sign in with the new password

    def _pihole_api_stats(self) -> dict:
        """Fetch basic stats from the Pi-hole API (v6 REST, then legacy v5)."""
        import urllib.request, json
        if self._pihole_v6():
            try:
                return self._pihole_v6_stats()
            except Exception as exc:
                self.log.debug("Pi-hole v6 stats failed: %s", exc)
                return {"error": "offline"}
        try:
            url = "http://localhost/admin/api.php?summary"
            resp = urllib.request.urlopen(url, timeout=3)
            data = json.loads(resp.read())
            return {
                "domains_blocked":  data.get("domains_being_blocked", 0),
                "dns_queries":      data.get("dns_queries_today", 0),
                "ads_blocked":      data.get("ads_blocked_today", 0),
                "ads_percent":      data.get("ads_percentage_today", 0),
                "status":           data.get("status", "unknown"),
            }
        except Exception:
            return {"error": "offline"}

    def _pihole_v6_stats(self) -> dict:
        import urllib.request, urllib.error, json

        def _get(sid: str, what: str = "stats/summary"):
            req = urllib.request.Request(f"http://localhost/api/{what}", headers={"sid": sid} if sid else {})
            return json.loads(urllib.request.urlopen(req, timeout=3).read())

        try:
            data = _get(self._ph_sid)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            # log in with the configured web/app password, then retry once
            body = json.dumps({"password": self._config["pihole"].get("web_password", "")}).encode()
            req = urllib.request.Request("http://localhost/api/auth", data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                auth = json.loads(urllib.request.urlopen(req, timeout=3).read())
            except urllib.error.HTTPError as refused:
                if refused.code in (400, 401):          # no password or a wrong one
                    return {"error": "auth"}
                raise
            self._ph_sid = (auth.get("session") or {}).get("sid") or ""
            if not self._ph_sid:
                return {"error": "auth"}
            data = _get(self._ph_sid)
        try:
            blocking = _get(self._ph_sid, "dns/blocking")
        except Exception:                               # the numbers are worth showing without it
            blocking = {}
        q = data.get("queries", {})
        return {
            "domains_blocked": (data.get("gravity") or {}).get("domains_being_blocked", 0),
            "dns_queries":     q.get("total", 0),
            "ads_blocked":     q.get("blocked", 0),
            "ads_percent":     q.get("percent_blocked", 0),
            "status":          blocking.get("blocking", "enabled"),
            "resumes_in":      blocking.get("timer"),           # seconds, None = not paused or without an end
        }

    def pihole_gravity_update(self) -> str:
        """Update Pi-hole gravity (blocklists)."""
        if not self._pihole_installed():
            raise RuntimeError("Pi-hole není nainstalovaný")
        proc = subprocess.Popen(["pihole", "-g"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        out: list[str] = []
        t = threading.Thread(target=lambda: out.append(proc.communicate()[0]), daemon=True, name="pihole-gravity")
        t.start()
        t.join(100)                          # big lists take longer, that isn't a reason to stop it
        if t.is_alive():
            return "Seznamy se ještě stahují, doběhne to na pozadí."
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[^\n]*\r(?!\n)", "", out[0] if out else "").strip()
        if proc.returncode:
            raise RuntimeError(f"Aktualizace seznamů se nepovedla: {(text.splitlines() or [''])[-1][:200]}")
        return text[-500:] or "Hotovo"

    def pihole_whitelist(self, domain: str, action: str = "add") -> str:
        """Add or remove from Pi-hole whitelist."""
        if not self._pihole_installed():
            raise RuntimeError("Pi-hole není nainstalovaný")
        return self._pihole_list("allow", "-w", domain, action)

    def pihole_blacklist(self, domain: str, action: str = "add") -> str:
        """Add or remove from Pi-hole blacklist."""
        if not self._pihole_installed():
            raise RuntimeError("Pi-hole není nainstalovaný")
        return self._pihole_list("deny", "-b", domain, action)

    def _pihole_list(self, v6: str, v5: str, domain: str, action: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,252}", domain or ""):
            raise ValueError(f"Neplatná doména: {domain}")
        if action not in ("add", "remove"):
            raise ValueError("Akce musí být add nebo remove")
        args = ["pihole", v6 if self._pihole_v6() else v5, *(["-d"] if action == "remove" else []), domain]
        r = subprocess.run(args, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip() or f"pihole: {r.returncode}")
        return r.stdout.strip()

    def pihole_list_blocked(self) -> list[str]:
        """Return custom blacklist."""
        bl = Path("/etc/pihole/custom.list")
        if bl.exists():
            return [l.strip() for l in bl.read_text().splitlines() if l.strip()]
        return []

    def get_dns_status(self) -> dict:
        return self.pihole_status()

    # ── hotspot with Pi-hole DNS ──────────────────────────────────────────────

    _RUN = Path("/run/rpicore")
    _HOSTAPD_CONF = Path("/etc/hostapd/rpicore.conf")
    _OLD_DNSMASQ_CONF = Path("/etc/dnsmasq.d/rpicore-hotspot.conf")      # versions before 12/2026

    @staticmethod
    def _uplinks() -> list[str]:
        """Interfaces through which the Pi is connected to the rest of the network."""
        out = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout
        return re.findall(r"\bdev (\S+)", out)

    @staticmethod
    def _hotspot_files(cfg: dict, dns: str, run: Path) -> tuple[str, str]:
        """Configuration of hostapd and dnsmasq; raises when it couldn't work."""
        ssid, pw = str(cfg.get("ssid") or ""), str(cfg.get("password") or "")
        NetworkModule._check_ssid(ssid)
        NetworkModule._check_wifi_password(pw)
        net = ipaddress.ip_interface(f"{cfg['ip']}/24").network
        first, last, lease = (str(cfg.get("dhcp_range") or "").split(",") + ["", "", ""])[:3]
        try:
            own = ipaddress.ip_address(first) in net and ipaddress.ip_address(last) in net
        except ValueError:
            own = False
        if not own:                      # the address of the hotspot was changed, the range has to follow
            first, last = str(net[10]), str(net[100])
        hostapd = (
            f"interface={cfg['interface']}\n"
            "driver=nl80211\n"
            f"ssid={ssid}\n"
            "hw_mode=g\n"
            f"channel={int(cfg['channel'])}\n"
            "wmm_enabled=1\n"
            "auth_algs=1\n"
            "wpa=2\n"
            f"wpa_passphrase={pw}\n"
            "wpa_key_mgmt=WPA-PSK\n"
            "rsn_pairwise=CCMP\n"
        )
        # port=0: only DHCP, so it doesn't get in the way of Pi-hole or another DNS server
        dnsmasq = (
            "port=0\n"
            f"interface={cfg['interface']}\n"
            "except-interface=lo\n"
            "bind-interfaces\n"
            "dhcp-authoritative\n"
            f"dhcp-range={first},{last},{lease or '12h'}\n"
            f"dhcp-option=6,{dns}\n"                    # DNS server
            f"dhcp-leasefile={(run / 'hotspot.leases').as_posix()}\n"
        )
        return hostapd, dnsmasq

    def _start_hotspot(self) -> None:
        cfg = self._config["hotspot"]
        iface = cfg["interface"]
        self._hotspot_error = ""
        for tool in ("hostapd", "dnsmasq"):
            if not shutil.which(tool):
                self.log.error("%s not found — install: sudo apt install %s", tool, tool)
                self._hotspot_error = f"Chybí program {tool}, nainstaluj ho příkazem sudo apt install {tool}."
                return
        uplinks = self._uplinks()
        if uplinks and set(uplinks) == {iface}:
            self.log.error("Hotspot not started: %s is the only connection of this Pi to the network and the hotspot "
                           "would cut it off. Connect a cable or choose another interface.", iface)
            self._hotspot_error = "Wi-Fi je jediné připojení RPi k síti a hotspot by ho odřízl. Připoj síťový kabel."
            return
        # Clients use Pi-hole when it runs (it answers on the address of the hotspot too)
        pihole = self._pihole_installed() and self._run(["systemctl", "is-active", "pihole-FTL"], check=False).stdout.strip() == "active"
        dns = cfg.get("dns") or (cfg["ip"] if pihole else "8.8.8.8")
        dhcp_conf = self._RUN / "hotspot-dnsmasq.conf"
        try:
            hostapd, dnsmasq = self._hotspot_files(cfg, dns, self._RUN)
            self._remove_old_dnsmasq_conf()
            write_atomic(self._HOSTAPD_CONF, hostapd, mode=0o600)          # has the password
            write_atomic(dhcp_conf, dnsmasq)
            # NetworkManager would keep trying to connect the interface somewhere
            if shutil.which("nmcli"):
                self._hotspot_do(["nmcli", "device", "set", iface, "managed", "no"], ["nmcli", "device", "set", iface, "managed", "yes"])
            self._run(["ip", "addr", "flush", "dev", iface], check=False)
            self._hotspot_do(["ip", "addr", "add", f"{cfg['ip']}/24", "dev", iface], ["ip", "addr", "flush", "dev", iface])
            self._run(["ip", "link", "set", iface, "up"], check=False)
            self._run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=False)
            rule = ["POSTROUTING", "-o", next((u for u in uplinks if u != iface), "eth0"), "-j", "MASQUERADE"]
            if self._run(["iptables", "-t", "nat", "-C", *rule], check=False).returncode != 0:
                self._hotspot_do(["iptables", "-t", "nat", "-A", *rule], ["iptables", "-t", "nat", "-D", *rule])
            for args in (["hostapd", str(self._HOSTAPD_CONF)], ["dnsmasq", "--keep-in-foreground", f"--conf-file={dhcp_conf}"]):
                self._hotspot_run(args)
            self.log.info("Hotspot started: SSID=%s (DNS: %s)", cfg["ssid"], dns)
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as e:
            self.log.error("Hotspot start failed: %s", e)
            self._hotspot_error = str(e) if isinstance(e, ValueError) else "Hotspot se nespustil, důvod je v logu."
            self._stop_hotspot()

    def _hotspot_do(self, args: list[str], undo: list[str]) -> None:
        self._run(args)
        self._hotspot_undo.insert(0, undo)

    def _hotspot_run(self, args: list[str]) -> None:
        """Run as our own program: the system services use other files and may belong to somebody else."""
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self._hotspot.append(proc)
        lines: list[str] = []

        def read():
            for line in proc.stdout:
                lines.append(line.strip()); del lines[:-5]
                self.log.debug("[%s] %s", args[0], line.strip())
            if proc in self._hotspot:
                self.log.error("%s has ended: %s", args[0], " | ".join(lines))
        t = threading.Thread(target=read, daemon=True, name=f"hotspot-{args[0]}")
        t.start()
        try:
            proc.wait(timeout=2)            # a mistake in the settings or a missing interface shows at once
        except subprocess.TimeoutExpired:
            return
        self._hotspot.remove(proc)
        t.join(1)
        raise RuntimeError(f"{args[0]}: {' | '.join(lines) or proc.returncode}")

    def _stop_hotspot(self) -> None:
        """Only what _start_hotspot() did: there may be another hotspot or DHCP server on the Pi."""
        procs, self._hotspot = self._hotspot, []
        for proc in procs:
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        undo, self._hotspot_undo = self._hotspot_undo, []
        for args in undo:
            self._run(args, check=False)

    def _remove_old_dnsmasq_conf(self) -> None:
        if self._OLD_DNSMASQ_CONF.exists():
            self._OLD_DNSMASQ_CONF.unlink()
            for service in ("pihole-FTL", "dnsmasq"):
                self._run(["systemctl", "try-restart", service], check=False)

    # ── WireGuard VPN ─────────────────────────────────────────────────────────

    def _start_vpn(self) -> None:
        self._vpn_error = ""
        if not shutil.which("wg-quick"):
            self.log.error("WireGuard not found — install: sudo apt install wireguard")
            self._vpn_error = "Chybí WireGuard, nainstaluj ho příkazem sudo apt install wireguard."
            return
        cfg = self._config["vpn"]
        iface = cfg["interface"]
        try:
            self._server_key()
            self._write_wg_conf()
            if self._wg_is_up():            # RPIcore ended without stopping it
                self._wg_sync()
            else:
                self._run(["wg-quick", "up", iface])
            self._vpn_up = iface
            self.log.info("WireGuard up on %s:%s", iface, cfg["port"])
        except (OSError, subprocess.CalledProcessError) as e:
            self.log.error("WireGuard start failed: %s", e)
            self._vpn_error = "WireGuard se nespustil, důvod je v logu."

    def _server_key(self) -> str:
        """The server's public key; both keys are made when there are none yet."""
        cfg = self._config["vpn"]
        key_path, pub_path = (Path(cfg["config_dir"]) / f"{cfg['interface']}.{ext}" for ext in ("key", "pub"))
        if not key_path.exists():
            key_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(key_path, subprocess.check_output(["wg", "genkey"], text=True).strip(), mode=0o600)
            pub_path.unlink(missing_ok=True)
            self.log.info("Generated WireGuard server keys")
        if not pub_path.exists():
            write_atomic(pub_path, subprocess.check_output(["wg", "pubkey"], input=key_path.read_text(), text=True).strip())
        return pub_path.read_text().strip()

    def _write_wg_conf(self) -> None:
        cfg   = self._config["vpn"]
        iface = cfg["interface"]
        key_path = Path(cfg["config_dir"]) / f"{iface}.key"
        try:
            priv_key = key_path.read_text().strip()
        except Exception:
            self.log.warning("No server private key — start VPN first"); return
        peers_conf = ""
        for peer in cfg.get("peers", []):
            peers_conf += (f"\n[Peer]\nPublicKey = {peer.get('public_key','')}\n"
                           f"AllowedIPs = {peer.get('ip','')}/32\n")
        conf = (
            "[Interface]\n"
            f"PrivateKey = {priv_key}\n"
            f"Address = {cfg['server_ip']}/24\n"
            f"ListenPort = {cfg['port']}\n"
            "PostUp = iptables -A FORWARD -i %i -j ACCEPT; iptables -t nat -A POSTROUTING -o eth0 -j MASQUERADE\n"
            "PostDown = iptables -D FORWARD -i %i -j ACCEPT; iptables -t nat -D POSTROUTING -o eth0 -j MASQUERADE\n"
            f"{peers_conf}"
        )
        conf_path = Path(cfg["config_dir"]) / f"{iface}.conf"
        try:
            conf_path.parent.mkdir(parents=True, exist_ok=True)
            conf_path.write_text(conf); conf_path.chmod(0o600)
        except PermissionError:
            self.log.warning("No permission to write WireGuard config")

    def _wg_is_up(self) -> bool:
        return self._run(["wg", "show", self._config["vpn"]["interface"]], check=False).returncode == 0

    def _wg_sync(self) -> None:
        """Make the running server use the new list of clients right away."""
        iface = self._config["vpn"]["interface"]
        if shutil.which("wg") and shutil.which("wg-quick") and self._wg_is_up():
            self._run(["bash", "-c", 'wg syncconf "$0" <(wg-quick strip "$0")', iface], check=False)

    def _stop_vpn(self) -> None:
        if self._vpn_up:                    # not a WireGuard that somebody else runs here
            self._run(["wg-quick", "down", self._vpn_up], check=False)
            self._vpn_up = ""

    def generate_vpn_peer(self, name: str) -> dict:
        cfg = self._config["vpn"]
        name = " ".join(str(name or "").split())[:64]        # one line, it goes into wg0.conf
        if not name:
            raise ValueError("Zadej název klienta")
        if any(p.get("name", "").lower() == name.lower() for p in cfg.get("peers", [])):   # removed by name
            raise ValueError("Klient s tímhle názvem už je")
        try:
            srv_pub = self._server_key()
            priv = subprocess.check_output(["wg", "genkey"]).decode().strip()
            pub  = subprocess.check_output(["wg", "pubkey"], input=priv.encode()).decode().strip()
        except FileNotFoundError:
            raise RuntimeError("Chybí WireGuard, nainstaluj ho příkazem sudo apt install wireguard.") from None
        network  = ipaddress.ip_network(cfg["subnet"])
        used_ips = {p["ip"] for p in cfg.get("peers", [])}
        peer_ip  = next((str(h) for h in network.hosts()
                         if str(h) != cfg["server_ip"] and str(h) not in used_ips), None)
        if not peer_ip:
            raise RuntimeError("V podsíti VPN už není volná adresa")
        # the private key belongs to the client only — it is shown once and not stored
        peer = {"name": name, "public_key": pub, "ip": peer_ip}
        cfg.setdefault("peers", []).append(peer)
        self._persist("vpn")
        self._write_wg_conf()
        self._wg_sync()
        endpoint = cfg.get("endpoint") or "<VEREJNA_IP_NEBO_DDNS>"
        client_conf = (
            "[Interface]\n"
            f"PrivateKey = {priv}\n"
            f"Address = {peer_ip}/32\n"
            "DNS = 1.1.1.1\n\n"
            "[Peer]\n"
            f"PublicKey = {srv_pub}\n"
            f"Endpoint = {endpoint}:{cfg['port']}\n"
            f"AllowedIPs = {cfg['subnet']}\n"
            "PersistentKeepalive = 25\n"
        )
        self.log.info("Generated VPN peer '%s' → %s", name, peer_ip)
        warning = ("Doplň veřejnou adresu (endpoint) a vytvoř klienta znovu, bez ní se nepřipojí." if not cfg.get("endpoint")
                   else "" if self._vpn_up else "VPN server teď neběží. Zapni ho a restartuj modul Síť.")
        return {"config": client_conf, "ip": peer_ip, "name": name, "warning": warning}

    def list_vpn_peers(self) -> list:
        return [{k: v for k, v in p.items() if k != "private_key"}
                for p in self._config["vpn"].get("peers", [])]

    def remove_vpn_peer(self, name: str) -> None:
        cfg = self._config["vpn"]
        cfg["peers"] = [p for p in cfg.get("peers", []) if p.get("name") != name]
        self._persist("vpn")
        self._write_wg_conf()
        self._wg_sync()

    def get_vpn_status(self) -> dict:
        r = subprocess.run(["wg", "show"], capture_output=True, text=True)
        return {"wg_output": r.stdout or "WireGuard not running",
                "peers_count": len(self._config["vpn"].get("peers", [])),
                "port": self._config["vpn"]["port"],
                "interface": self._config["vpn"]["interface"],
                "server_ip": self._config["vpn"]["server_ip"]}

    # ── helpers ────────────────────────────────────────────────────────────────

    def _get_local_ip(self) -> str:
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close()
            return ip
        except Exception:
            return "localhost"

    def _run(self, args: list, check=True) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, check=check, capture_output=True, text=True)
        except FileNotFoundError:
            self.log.warning("Command not found: %s", args[0])
            return subprocess.CompletedProcess(args, 127, stdout="", stderr="")
        except subprocess.CalledProcessError as exc:
            self.log.error("Command failed %s: %s", args, exc.stderr.strip()); raise

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["pihole_installed"] = self._pihole_installed()
        if self._pihole_installed():
            r = subprocess.run(["systemctl", "is-active", "pihole-FTL"],
                               capture_output=True, text=True)
            base["pihole_active"] = r.stdout.strip() == "active"
        else:
            base["pihole_active"] = False
        base["hotspot_running"], base["hotspot_error"] = bool(self._hotspot), self._hotspot_error
        base["vpn_running"], base["vpn_error"] = bool(self._vpn_up), self._vpn_error
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "pihole enable":          "Enable Pi-hole",
            "pihole disable [secs]":  "Disable Pi-hole",
            "pihole update":          "Update Pi-hole gravity",
            "vpn-peer add <n>":       "Generate WireGuard peer config",
            "vpn-status":             "Show WireGuard status",
        }
