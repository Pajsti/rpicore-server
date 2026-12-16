"""
Storage Module
==============
Features:
  - Mount / unmount external drives (USB, HDD)
  - Samba (SMB) share management
  - User & permission management for shares
  - Disk usage reporting
  - Auto-mount on boot
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from rpicore.modules.base import BaseModule, ModuleInfo, deep_merge

DEFAULTS: dict[str, Any] = {
    "smb": {
        "enabled": False,
        "workgroup": "RPICORE",
        "server_string": "RPIcore NAS",
        "config_path": "/etc/samba/smb.conf",
        "shares": [],
    },
    "mounts": [],
    "default_mount_base": "/mnt/rpicore",
}


class StorageModule(BaseModule):
    INFO = ModuleInfo(
        name="storage",
        version="0.3.0",
        description="Samba NAS + external disk mount + user management",
        requires_packages=["samba", "samba-common-bin", "util-linux"],
    )

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        Path(self._config["default_mount_base"]).mkdir(parents=True, exist_ok=True)

        for m in self._config.get("mounts", []):
            if m.get("auto", False):
                try:
                    self.mount(m["device"], m["path"],
                               fstype=m.get("fstype", "auto"),
                               options=m.get("options", "defaults"))
                except Exception as exc:
                    self.log.warning("Auto-mount %s failed: %s", m["device"], exc)

        if self._config["smb"]["enabled"]:
            self._write_smb_conf()
            self._restart_smb()

        self.log.info("Storage module started")

    def stop(self) -> None:
        if self._config["smb"]["enabled"]:
            self._run(["systemctl", "stop", "smbd"], check=False)
        self.log.info("Storage module stopped")

    # ── mount management ──────────────────────────────────────────────────────

    def mount(self, device: str, path: str,
              fstype: str = "auto", options: str = "defaults") -> None:
        """Mount a block device. Handles ntfs/exfat/vfat edge cases."""
        Path(path).mkdir(parents=True, exist_ok=True)

        # Check if already mounted
        mounts = self.list_mounts()
        if any(m["device"] == device or m["path"] == path for m in mounts):
            self.log.info("%s already mounted at %s", device, path)
            return

        # Build best mount command for filesystem type
        cmd = self._best_mount_cmd(device, path, fstype, options)
        result = self._run(cmd, check=False)

        if result.returncode != 0:
            err = result.stderr.strip()
            # common error hints
            if "ntfs" in err.lower() or "NTFS" in err:
                raise RuntimeError(f"NTFS mount failed - install: sudo apt install ntfs-3g{err}")
            if "exfat" in err.lower():
                raise RuntimeError(f"exFAT mount failed - install: sudo apt install exfatprogs exfat-fuse{err}")
            if "permission" in err.lower():
                raise RuntimeError(f"Permission denied - run rpicore as root (sudo){err}")
            raise RuntimeError(err or f"Mount failed (exit {result.returncode})")

        self.log.info("Mounted %s → %s (%s)", device, path, fstype)
        self._bus.emit("storage.mounted", {"device": device, "path": path})

        existing = [m["device"] for m in self._config.get("mounts", [])]
        if device not in existing:
            self._config.setdefault("mounts", []).append({
                "device": device, "path": path,
                "fstype": fstype, "options": options, "auto": False,
            })
            self._persist("mounts")

    def _best_mount_cmd(self, device: str, path: str,
                        fstype: str, options: str) -> list[str]:
        """Build the right mount command based on filesystem type."""
        import shutil

        # detect fstype if auto
        if fstype == "auto":
            fstype = self._detect_fstype(device)

        fstype_l = fstype.lower()

        if fstype_l in ("ntfs", "ntfs-3g"):
            if shutil.which("ntfs-3g"):
                return ["ntfs-3g", device, path, "-o", options]
            else:
                return ["mount", "-t", "ntfs-3g", "-o", options, device, path]

        elif fstype_l == "exfat":
            # prefer exfatprogs (kernel), fall back to fuse
            for mtype in ("exfat", "fuse.exfat"):
                return ["mount", "-t", mtype, "-o", options, device, path]

        elif fstype_l in ("vfat", "fat32", "fat"):
            return ["mount", "-t", "vfat", "-o",
                    f"{options},utf8,uid=1000,gid=1000", device, path]

        elif fstype_l == "auto":
            return ["mount", "-o", options, device, path]

        return ["mount", "-t", fstype, "-o", options, device, path]

    def _detect_fstype(self, device: str) -> str:
        """Try to detect filesystem type via blkid."""
        try:
            out = subprocess.check_output(
                ["blkid", "-o", "value", "-s", "TYPE", device],
                text=True, stderr=subprocess.DEVNULL
            ).strip()
            return out if out else "auto"
        except Exception:
            return "auto"

    def unmount(self, path_or_device: str, lazy: bool = False) -> None:
        args = ["umount"]
        if lazy:
            args.append("-l")
        args.append(path_or_device)
        result = self._run(args, check=False)
        if result.returncode != 0:
            # try lazy unmount as fallback
            self.log.warning("Normal unmount failed, trying lazy unmount")
            self._run(["umount", "-l", path_or_device], check=False)
        self.log.info("Unmounted %s", path_or_device)
        self._bus.emit("storage.unmounted", {"target": path_or_device})

    def list_mounts(self) -> list[dict]:
        result = []
        try:
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 4:
                        result.append({
                            "device": parts[0],
                            "path":   parts[1],
                            "fstype": parts[2],
                            "options": parts[3],
                        })
        except FileNotFoundError:
            pass
        return result

    def scan_usb_drives(self) -> list[dict]:
        """
        Scan for USB flash drives / external disks.
        Returns list of mountable partitions with size, label, fstype.
        Already-mounted devices are marked.
        """
        try:
            import json as _json
            out = subprocess.check_output(
                ["lsblk", "-J", "-o",
                 "NAME,SIZE,TYPE,MOUNTPOINT,LABEL,FSTYPE,HOTPLUG,VENDOR,MODEL,RM"],
                text=True
            )
            data = _json.loads(out)
        except Exception as e:
            self.log.warning("lsblk failed: %s", e)
            return []

        mounts = self.list_mounts()
        mounted_devs = {m["device"] for m in mounts}

        drives = []
        def _walk(devices, parent_rm=False):
            for dev in devices:
                rm   = dev.get("rm") in (True, "1", "true", 1) or parent_rm
                tp   = dev.get("type", "")
                name = dev.get("name", "")
                path = f"/dev/{name}"

                if tp == "part" and dev.get("fstype"):
                    # Skip system partitions
                    mnt = dev.get("mountpoint") or ""
                    if mnt in ("/", "/boot", "/boot/firmware", "/home"):
                        pass
                    else:
                        drives.append({
                            "device":     path,
                            "name":       name,
                            "size":       dev.get("size", "?"),
                            "fstype":     dev.get("fstype", "unknown"),
                            "label":      dev.get("label") or "",
                            "mountpoint": mnt,
                            "mounted":    path in mounted_devs or bool(mnt),
                            "removable":  rm,
                            "vendor":     dev.get("vendor", "").strip(),
                            "model":      dev.get("model", "").strip(),
                            "suggest_path": f"/mnt/rpicore/{dev.get('label') or name}",
                        })
                # recurse into children
                for child in dev.get("children", []):
                    _walk([child], rm or dev.get("rm") in (True,"1",1))

        _walk(data.get("blockdevices", []))

        # Sort: removable first, then by name
        drives.sort(key=lambda d: (not d["removable"], d["name"]))
        return drives

    def mount_drive(self, device: str, path: str | None = None,
                    fstype: str = "auto") -> str:
        """Mount a drive detected by scan_usb_drives. Returns mount path."""
        # auto-suggest path from device name if not given
        if not path:
            name = device.split("/")[-1]
            path = f"/mnt/rpicore/{name}"
        self.mount(device, path, fstype=fstype)
        return path

    def list_block_devices(self) -> list[dict]:
        try:
            out = subprocess.check_output(
                ["lsblk", "-J", "-o", "NAME,SIZE,TYPE,MOUNTPOINT,LABEL,FSTYPE"],
                text=True
            )
            return json.loads(out).get("blockdevices", [])
        except Exception as exc:
            self.log.warning("lsblk failed: %s", exc)
            return []

    def disk_usage(self, path: str = "/") -> dict:
        usage = shutil.disk_usage(path)
        return {
            "path":      path,
            "total_gb":  round(usage.total / 1e9, 2),
            "used_gb":   round(usage.used  / 1e9, 2),
            "free_gb":   round(usage.free  / 1e9, 2),
            "percent":   round(usage.used / usage.total * 100, 1),
        }

    def set_auto_mount(self, device: str, enable: bool) -> None:
        for m in self._config.get("mounts", []):
            if m["device"] == device:
                m["auto"] = bool(enable)
                self._persist("mounts")
                return
        raise KeyError(f"Device '{device}' not in config mounts")

    # ── Samba shares ──────────────────────────────────────────────────────────

    def add_share(self, name: str, path: str,
                  public: bool = False, writable: bool = True,
                  valid_users: list[str] | None = None) -> None:
        import re
        if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", name or ""):
            raise ValueError("Název sdílení: jen písmena, čísla, _ . - (max 32)")
        if not path or not path.startswith("/") or "\n" in path:
            raise ValueError("Cesta musí být absolutní (např. /mnt/rpicore/media)")
        Path(path).mkdir(parents=True, exist_ok=True)
        share = {
            "name": name, "path": path,
            "public": public, "writable": writable,
            "valid_users": valid_users or [],
        }
        shares = [s for s in self._config["smb"]["shares"] if s["name"] != name]
        shares.append(share)
        self._config["smb"]["shares"] = shares
        self._persist("smb")
        self.log.info("Share '%s' configured → %s", name, path)
        if self._config["smb"]["enabled"]:
            self._write_smb_conf()
            self._reload_smb()

    def remove_share(self, name: str) -> None:
        self._config["smb"]["shares"] = [
            s for s in self._config["smb"]["shares"] if s["name"] != name
        ]
        self._persist("smb")
        self.log.info("Share '%s' removed", name)
        if self._config["smb"]["enabled"]:
            self._write_smb_conf()
            self._reload_smb()

    def list_shares(self) -> list[dict]:
        return list(self._config["smb"]["shares"])

    # ── Samba user management ─────────────────────────────────────────────────

    def add_smb_user(self, username: str, password: str) -> None:
        import pwd, re
        if not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", username or ""):
            raise ValueError("Neplatné uživatelské jméno")
        if not password:
            raise ValueError("Zadej heslo")
        try:
            pwd.getpwnam(username)
        except KeyError:
            self._run(["useradd", "-M", "-s", "/usr/sbin/nologin", username])
            self.log.info("System user '%s' created", username)

        proc = subprocess.run(
            ["smbpasswd", "-a", "-s", username],
            input=f"{password}\n{password}\n",
            text=True, capture_output=True
        )
        if proc.returncode != 0:
            raise RuntimeError(f"smbpasswd failed: {proc.stderr.strip()}")
        self.log.info("Samba user '%s' set", username)

    def list_smb_users(self) -> list[dict]:
        """Uživatelé Samby (pdbedit) + jestli mají systémový účet a ve kterých sdíleních jsou."""
        import pwd
        proc = subprocess.run(["pdbedit", "-L"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "pdbedit selhal")
        out = []
        for line in proc.stdout.splitlines():
            name = line.split(":", 1)[0].strip()
            if not name:
                continue
            try:
                pw = pwd.getpwnam(name)
                system, nologin = True, pw.pw_shell.endswith(("nologin", "false"))
            except KeyError:
                system, nologin = False, False
            shares = [sh["name"] for sh in self._config["smb"]["shares"] if name in (sh.get("valid_users") or [])]
            out.append({"name": name, "system": system, "nologin": nologin, "shares": shares})
        return sorted(out, key=lambda u: u["name"].lower())

    def remove_smb_user(self, username: str, delete_system: bool = False) -> dict:
        """Smaže uživatele Samby a odebere ho ze sdílení. Systémový účet smaže jen na přání a jen
        když je to účet bez přihlášení (nologin) – tedy ten, který vytvořil add_smb_user."""
        import pwd, re
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$", username or ""):
            raise ValueError("Neplatné uživatelské jméno")
        if username not in [u["name"] for u in self.list_smb_users()]:
            raise ValueError(f"Uživatel '{username}' v Sambě není")
        self._run(["smbpasswd", "-x", username])
        self.log.info("Samba user '%s' removed", username)
        changed = False
        for sh in self._config["smb"]["shares"]:
            if username in (sh.get("valid_users") or []):
                sh["valid_users"] = [u for u in sh["valid_users"] if u != username]
                changed = True
        if changed:
            self._persist("smb")
            if self._config["smb"]["enabled"]:
                self._write_smb_conf()
                self._reload_smb()
        system_removed = False
        if delete_system:
            try:
                pw = pwd.getpwnam(username)
            except KeyError:
                pw = None
            if pw and pw.pw_uid >= 1000 and pw.pw_shell.endswith(("nologin", "false")):
                self._run(["userdel", username], check=False)
                system_removed = True
                self.log.info("System user '%s' removed", username)
        return {"removed": username, "system_removed": system_removed, "shares_updated": changed}

    # ── smb.conf generation ───────────────────────────────────────────────────

    def _write_smb_conf(self) -> None:
        cfg = self._config["smb"]
        lines = [
            "[global]",
            f"   workgroup = {cfg['workgroup']}",
            f"   server string = {cfg.get('server_string', 'RPIcore')}",
            "   server role = standalone server",
            "   log file = /var/log/samba/log.%m",
            "   max log size = 1000",
            "   dns proxy = no",
            "   map to guest = bad user",
            "",
        ]
        for share in cfg.get("shares", []):
            lines += [
                f"[{share['name']}]",
                f"   path = {share['path']}",
                "   browseable = yes",
                f"   read only = {'no' if share.get('writable', True) else 'yes'}",
                f"   guest ok = {'yes' if share.get('public', False) else 'no'}",
            ]
            if share.get("valid_users"):
                lines.append(f"   valid users = {' '.join(share['valid_users'])}")
            lines.append("")

        conf_path = Path(cfg["config_path"])
        try:
            conf_path.parent.mkdir(parents=True, exist_ok=True)
            conf_path.write_text("\n".join(lines))
            self.log.info("smb.conf written to %s", conf_path)
        except PermissionError:
            self.log.warning("No permission to write %s (dry run)", conf_path)

    def apply_smb(self) -> str:
        """Write smb.conf from current config and (re)start or stop smbd."""
        if self._config["smb"]["enabled"]:
            self._write_smb_conf()
            self._restart_smb()
            return "Samba zapnuta"
        self._run(["systemctl", "stop", "smbd"], check=False)
        return "Samba vypnuta"

    def _restart_smb(self) -> None:
        self._run(["systemctl", "restart", "smbd"], check=False)

    def _reload_smb(self) -> None:
        self._run(["systemctl", "reload", "smbd"], check=False)

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        base["shares"] = len(self._config["smb"]["shares"])
        base["smb_enabled"] = self._config["smb"]["enabled"]
        try:
            base["disk_usage"] = self.disk_usage(self._config["default_mount_base"])
        except Exception:
            base["disk_usage"] = {}
        try:
            r = subprocess.run(["systemctl", "is-active", "smbd"],
                               capture_output=True, text=True)
            base["smbd"] = r.stdout.strip()
        except Exception:
            base["smbd"] = "unknown"
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "mount <dev> <path>":             "Mount a device",
            "unmount <path>":                 "Unmount a device",
            "mounts":                         "List current mounts",
            "devices":                        "List block devices",
            "usage [path]":                   "Show disk usage",
            "share add <n> <path>":           "Add Samba share",
            "share remove <n>":               "Remove Samba share",
            "share list":                     "List shares",
            "user add <username> <password>": "Add Samba user",
            "user remove <username>":         "Remove Samba user",
        }

    def _run(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, check=check, capture_output=True, text=True)
        except FileNotFoundError:
            self.log.warning("Command not found: %s", args[0])
            return subprocess.CompletedProcess(args, 127, stdout="",
                                               stderr=f"{args[0]}: command not found")
        except subprocess.CalledProcessError as exc:
            self.log.error("Command failed %s: %s", args, exc.stderr.strip())
            raise
