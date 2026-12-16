"""
Network Module v0.4.0
=====================
- Pi-hole DNS ad-blocking (replaces dnsmasq homebrew)
- WireGuard VPN server
- WiFi hotspot (hostapd + dnsmasq DHCP, Pi-hole as DNS)
"""
from __future__ import annotations
import ipaddress, shutil, subprocess, threading
from pathlib import Path
from typing import Any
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

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)
        self._ph_sid: str = ""      # Pi-hole v6 API session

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

        # Set upstream DNS from our config
        cfg = self._config["pihole"]
        if cfg.get("upstream_dns"):
            self._pihole_set_upstream(cfg["upstream_dns"])

    def pihole_set_upstream(self, servers: list[str]) -> str:
        """Set upstream DNS servers (Pi-hole v5 and v6)."""
        servers = [s.strip() for s in servers if s and s.strip()]
        for s in servers:
            ipaddress.ip_address(s.split("#")[0])   # raises ValueError on garbage
        self._config["pihole"]["upstream_dns"] = servers
        self._persist("pihole")
        if not self._pihole_installed():
            return "Uloženo (Pi-hole není nainstalovaný)"
        self._pihole_set_upstream(servers)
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
        if not self._pihole_installed():
            return "Pi-hole not installed"
        r = subprocess.run(["pihole", "enable"], capture_output=True, text=True)
        return r.stdout.strip() or "Pi-hole enabled"

    def pihole_disable(self, seconds: int = 0) -> str:
        if not self._pihole_installed():
            return "Pi-hole not installed"
        args = ["pihole", "disable"]
        if seconds > 0:
            args.append(str(seconds) + "s")
        r = subprocess.run(args, capture_output=True, text=True)
        return r.stdout.strip() or "Pi-hole disabled"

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

    def _pihole_api_stats(self) -> dict:
        """Fetch basic stats from the Pi-hole API (v6 REST, then legacy v5)."""
        import urllib.request, json
        if self._pihole_v6():
            try:
                return self._pihole_v6_stats()
            except Exception as exc:
                self.log.debug("Pi-hole v6 stats failed: %s", exc)
                return {}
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
            return {}

    def _pihole_v6_stats(self) -> dict:
        import urllib.request, urllib.error, json

        def _get(sid: str):
            req = urllib.request.Request("http://localhost/api/stats/summary",
                                         headers={"sid": sid} if sid else {})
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
            auth = json.loads(urllib.request.urlopen(req, timeout=3).read())
            self._ph_sid = (auth.get("session") or {}).get("sid") or ""
            if not self._ph_sid:
                return {"error": "auth"}
            data = _get(self._ph_sid)
        q = data.get("queries", {})
        return {
            "domains_blocked": (data.get("gravity") or {}).get("domains_being_blocked", 0),
            "dns_queries":     q.get("total", 0),
            "ads_blocked":     q.get("blocked", 0),
            "ads_percent":     q.get("percent_blocked", 0),
            "status":          "enabled",
        }

    def pihole_gravity_update(self) -> str:
        """Update Pi-hole gravity (blocklists)."""
        if not self._pihole_installed():
            return "Pi-hole not installed"
        try:
            r = subprocess.run(["pihole", "-g"], capture_output=True, text=True, timeout=120)
            return r.stdout[-500:] if r.stdout else "Gravity update triggered"
        except subprocess.TimeoutExpired:
            return "Gravity update started (running in background)"

    def pihole_whitelist(self, domain: str, action: str = "add") -> str:
        """Add or remove from Pi-hole whitelist."""
        if not self._pihole_installed():
            return "Pi-hole not installed"
        flag = "-w" if action == "add" else "-w --delmode"
        r = subprocess.run(["pihole", "-w", domain], capture_output=True, text=True)
        return r.stdout.strip()

    def pihole_blacklist(self, domain: str, action: str = "add") -> str:
        """Add or remove from Pi-hole blacklist."""
        if not self._pihole_installed():
            return "Pi-hole not installed"
        if action == "add":
            r = subprocess.run(["pihole", "-b", domain], capture_output=True, text=True)
        else:
            r = subprocess.run(["pihole", "-b", "--delmode", domain], capture_output=True, text=True)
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

    def _start_hotspot(self) -> None:
        if not shutil.which("hostapd"):
            self.log.error("hostapd not found — install: sudo apt install hostapd")
            return
        cfg = self._config["hotspot"]

        # Decide DNS for hotspot clients:
        # If Pi-hole is running, point to Pi-hole (127.0.0.1 on the hotspot IP)
        # Otherwise fall back to 8.8.8.8
        pihole_running = False
        if self._pihole_installed():
            r = subprocess.run(["systemctl", "is-active", "pihole-FTL"],
                               capture_output=True, text=True)
            pihole_running = (r.stdout.strip() == "active")

        dns_server = cfg.get("dns") or (cfg["ip"] if pihole_running else "8.8.8.8")

        # Write hostapd config
        hostapd_conf = (
            f"interface={cfg['interface']}\n"
            "driver=nl80211\n"
            f"ssid={cfg['ssid']}\n"
            "hw_mode=g\n"
            f"channel={cfg['channel']}\n"
            "wmm_enabled=0\n"
            "macaddr_acl=0\n"
            "auth_algs=1\n"
            "ignore_broadcast_ssid=0\n"
            "wpa=2\n"
            f"wpa_passphrase={cfg['password']}\n"
            "wpa_key_mgmt=WPA-PSK\n"
            "rsn_pairwise=CCMP\n"
        )
        # Write dnsmasq config for hotspot DHCP
        # Important: scope to hotspot interface only so we don't conflict with Pi-hole
        dnsmasq_conf = (
            f"interface={cfg['interface']}\n"
            f"bind-interfaces\n"
            f"dhcp-range={cfg['dhcp_range']}\n"
            f"dhcp-option=6,{dns_server}\n"   # option 6 = DNS server
            f"server=8.8.8.8\n"
            "no-resolv\n"
            "domain-needed\n"
        )
        try:
            Path("/etc/hostapd/rpicore.conf").parent.mkdir(parents=True, exist_ok=True)
            Path("/etc/hostapd/rpicore.conf").write_text(hostapd_conf)
            Path("/etc/dnsmasq.d/rpicore-hotspot.conf").parent.mkdir(parents=True, exist_ok=True)
            Path("/etc/dnsmasq.d/rpicore-hotspot.conf").write_text(dnsmasq_conf)
            # Set static IP on hotspot interface
            subprocess.run(["ip", "addr", "flush", "dev", cfg["interface"]],
                           capture_output=True, check=False)
            subprocess.run(["ip", "addr", "add", f"{cfg['ip']}/24", "dev", cfg["interface"]],
                           capture_output=True, check=False)
            subprocess.run(["ip", "link", "set", cfg["interface"], "up"],
                           capture_output=True, check=False)
            # Enable IP forwarding
            subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], capture_output=True)
            # NAT for internet sharing (-C first so restarts don't stack duplicate rules)
            rule = ["POSTROUTING", "-o", "eth0", "-j", "MASQUERADE"]
            chk = subprocess.run(["iptables", "-t", "nat", "-C", *rule],
                                 capture_output=True, check=False)
            if chk.returncode != 0:
                subprocess.run(["iptables", "-t", "nat", "-A", *rule],
                               capture_output=True, check=False)
            self._run(["systemctl", "restart", "hostapd"])
            if pihole_running:
                # Pi-hole's FTL *is* a dnsmasq and owns port 53 — a second
                # dnsmasq would block it. Let FTL load our DHCP snippet instead.
                self._run(["pihole-FTL", "--config", "misc.etc_dnsmasq_d", "true"], check=False)
                self._run(["systemctl", "restart", "pihole-FTL"], check=False)
            else:
                self._run(["systemctl", "restart", "dnsmasq"])
            dns_note = f"(Pi-hole DNS at {dns_server})" if pihole_running else f"(DNS: {dns_server})"
            self.log.info("Hotspot started: SSID=%s %s", cfg["ssid"], dns_note)
        except PermissionError:
            self.log.warning("No root — cannot start hotspot")
        except subprocess.CalledProcessError as e:
            self.log.error("Hotspot start failed: %s", e)

    def _stop_hotspot(self) -> None:
        self._run(["systemctl", "stop", "hostapd"], check=False)
        # remove hotspot dnsmasq conf
        try:
            conf = Path("/etc/dnsmasq.d/rpicore-hotspot.conf")
            had_conf = conf.exists()
            conf.unlink(missing_ok=True)
            if self._pihole_installed():
                if had_conf:
                    self._run(["systemctl", "restart", "pihole-FTL"], check=False)
            else:
                self._run(["systemctl", "stop", "dnsmasq"], check=False)
        except Exception:
            pass

    # ── WireGuard VPN ─────────────────────────────────────────────────────────

    def _start_vpn(self) -> None:
        if not shutil.which("wg-quick"):
            self.log.error("WireGuard not found — install: sudo apt install wireguard")
            return
        cfg = self._config["vpn"]
        iface = cfg["interface"]
        key_path = Path(cfg["config_dir"]) / f"{iface}.key"
        pub_path  = Path(cfg["config_dir"]) / f"{iface}.pub"
        try:
            if not key_path.exists():
                key_path.parent.mkdir(parents=True, exist_ok=True)
                priv = subprocess.check_output(["wg", "genkey"]).decode().strip()
                pub  = subprocess.check_output(["wg", "pubkey"], input=priv.encode()).decode().strip()
                key_path.write_text(priv); pub_path.write_text(pub)
                key_path.chmod(0o600)
                self.log.info("Generated WireGuard server keys")
            self._write_wg_conf()
            self._run(["wg-quick", "up", iface])
            self.log.info("WireGuard up on %s:%s", iface, cfg["port"])
        except PermissionError:
            self.log.warning("No root — cannot start WireGuard")
        except subprocess.CalledProcessError as e:
            self.log.error("WireGuard start failed: %s", e)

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

    def _stop_vpn(self) -> None:
        cfg = self._config["vpn"]
        subprocess.run(["wg-quick", "down", cfg["interface"]], capture_output=True, check=False)

    def generate_vpn_peer(self, name: str) -> dict:
        cfg = self._config["vpn"]
        try:
            priv = subprocess.check_output(["wg", "genkey"]).decode().strip()
            pub  = subprocess.check_output(["wg", "pubkey"], input=priv.encode()).decode().strip()
        except FileNotFoundError:
            raise RuntimeError("wg command not found — install wireguard")
        network  = ipaddress.ip_network(cfg["subnet"])
        used_ips = {p["ip"] for p in cfg.get("peers", [])}
        peer_ip  = next((str(h) for h in network.hosts()
                         if str(h) != cfg["server_ip"] and str(h) not in used_ips), None)
        if not peer_ip:
            raise RuntimeError("No IPs left in VPN subnet")
        iface    = cfg["interface"]
        pub_path = Path(cfg["config_dir"]) / f"{iface}.pub"
        srv_pub  = pub_path.read_text().strip() if pub_path.exists() else "<SERVER_PUBLIC_KEY>"
        # the private key belongs to the client only — it is shown once and not stored
        peer = {"name": name, "public_key": pub, "ip": peer_ip}
        cfg.setdefault("peers", []).append(peer)
        self._persist("vpn")
        # make the running server accept the new peer right away
        self._write_wg_conf()
        if shutil.which("wg") and shutil.which("wg-quick"):
            iface = cfg["interface"]
            if subprocess.run(["wg", "show", iface], capture_output=True).returncode == 0:
                subprocess.run(["bash", "-c", f"wg syncconf {iface} <(wg-quick strip {iface})"],
                               capture_output=True, check=False)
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
        return {"config": client_conf, "ip": peer_ip, "name": name}

    def list_vpn_peers(self) -> list:
        return [{k: v for k, v in p.items() if k != "private_key"}
                for p in self._config["vpn"].get("peers", [])]

    def remove_vpn_peer(self, name: str) -> None:
        cfg = self._config["vpn"]
        cfg["peers"] = [p for p in cfg.get("peers", []) if p.get("name") != name]
        self._persist("vpn")
        self._write_wg_conf()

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
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "pihole enable":          "Enable Pi-hole",
            "pihole disable [secs]":  "Disable Pi-hole",
            "pihole update":          "Update Pi-hole gravity",
            "vpn-peer add <n>":       "Generate WireGuard peer config",
            "vpn-status":             "Show WireGuard status",
        }
