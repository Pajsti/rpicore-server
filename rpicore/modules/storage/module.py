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

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from rpicore.core.files import system_dir, write_atomic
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

        for m in list(self._config.get("mounts", [])):
            if m.get("auto", False):
                try:
                    device = self._current_device(m)
                    if not device:
                        self.log.info("Disk %s for %s isn't connected", m["uuid"], m["path"])
                        continue
                    if not self._is_mounted(device, m["path"]):
                        self._mount(device, m["path"],
                                    fstype=m.get("fstype", "auto"),
                                    options=m.get("options", "defaults"))
                except Exception as exc:
                    self.log.warning("Auto-mount %s failed: %s", m["device"], exc)

        if self._config["smb"]["enabled"]:
            self._write_smb_conf()
            if self._restart_smb().returncode != 0:
                self.log.error("Samba didn't start")

        self.log.info("Storage module started")

    def stop(self) -> None:
        if self._config["smb"]["enabled"]:
            self._run(["systemctl", "stop", "smbd"], check=False)
        self.log.info("Storage module stopped")

    # ── settings ──────────────────────────────────────────────────────────────

    def check_config(self, changed: dict) -> None:
        if "smb.workgroup" in changed and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,14}", str(changed["smb.workgroup"])):
            raise ValueError("Pracovní skupina: jen písmena, čísla, tečka a pomlčka (max 15)")
        if "smb.server_string" in changed and re.search(r"[\x00-\x1f]", str(changed["smb.server_string"])):
            raise ValueError("Popis serveru musí být na jednom řádku")

    # ── mount management ──────────────────────────────────────────────────────

    def mount(self, device: str, path: str,
              fstype: str = "auto", options: str = "defaults") -> None:
        """Mount a disk to a new or an empty folder; raises with a reason for the user."""
        device, path = str(device or "").strip(), str(path or "").strip()
        if not device or device.startswith("-"):
            raise ValueError("Zadej zařízení, třeba /dev/sda1")
        if not (path.startswith("/") or os.path.isabs(path)) or system_dir(path):
            raise ValueError("Disk připoj do složky mimo systém, třeba /mnt/rpicore/usb")
        path = path.rstrip("/")
        if self._is_mounted(device, path):
            return
        folder, known = Path(path), self._saved_mount(device)
        # Files that are there would disappear under the disk. The place where the disk was before is fine:
        # something could have been saved there while it wasn't connected.
        if folder.exists() and not (known and known["path"] == path) and (not folder.is_dir() or any(folder.iterdir())):
            raise ValueError("Tahle složka není prázdná, vyber novou nebo prázdnou")
        self._mount(device, path, fstype, options)

    def _is_mounted(self, device: str, path: str) -> bool:
        """Raises when the disk or the folder is taken by something else."""
        mounts = self.list_mounts()
        if any(m["device"] == device and m["path"] == path for m in mounts):
            self.log.info("%s already mounted at %s", device, path)
            return True
        if other := next((m for m in mounts if m["device"] == device), None):
            raise RuntimeError(f"Disk už je připojený jinde: {other['path']}")
        if any(m["path"] == path for m in mounts):
            raise RuntimeError("Do téhle složky už je připojený jiný disk")
        return False

    @staticmethod
    def _mount_error(err: str) -> str:
        """The reason for the user; the original goes to the log."""
        low = err.lower()
        if "permission" in low or "superuser" in low or "only root" in low:
            return "RPIcore nemá právo připojovat disky, musí běžet jako root"
        if "hibernat" in low or "unclean" in low:
            return "Disk nebyl ve Windows bezpečně odebraný. Připoj ho k počítači a odeber ho tam."
        if "unknown filesystem" in low or "command not found" in low:
            for name, package in (("ntfs", "ntfs-3g"), ("exfat", "exfatprogs")):
                if name in low:
                    return f"Chybí podpora disku, nainstaluj ji: sudo apt install {package}"
            return "RPi tenhle souborový systém neumí"
        if any(s in low for s in ("does not exist", "no such file", "can't find", "no medium")):
            return "Takový disk není připojený, zkus Hledat"
        if "wrong fs type" in low or "superblock" in low:
            return "Souborový systém nesedí, nebo je disk poškozený"
        return f"Disk se nepodařilo připojit: {err}" if err else "Disk se nepodařilo připojit"

    def _mount(self, device: str, path: str, fstype: str, options: str) -> None:
        new = not os.path.isdir(path)
        Path(path).mkdir(parents=True, exist_ok=True)
        result = self._run(self._best_mount_cmd(device, path, fstype, options), check=False)
        if result.returncode != 0:
            err = result.stderr.strip()
            self.log.error("Mounting %s to %s failed: %s", device, path, err or result.returncode)
            if new:
                with contextlib.suppress(OSError):
                    os.rmdir(path)
            raise RuntimeError(self._mount_error(err))

        self.log.info("Mounted %s → %s (%s)", device, path, fstype)
        self._bus.emit("storage.mounted", {"device": device, "path": path})

        entry, uuid = self._saved_mount(device), self._uuid(device)
        if entry is None:
            entry = {"device": device, "path": path, "fstype": fstype, "options": options, "auto": False}
            self._config.setdefault("mounts", []).append(entry)
        elif (entry["device"], entry.get("uuid", "")) == (device, uuid):
            return
        entry["device"] = device
        if uuid:
            entry["uuid"] = uuid
        self._persist("mounts")

    # /dev/sda1 is only a place in the order in which the disks were found; after a restart another disk can be
    # there. The UUID belongs to the disk.

    def _uuid(self, device: str) -> str:
        return self._run(["blkid", "-o", "value", "-s", "UUID", device], check=False).stdout.strip()

    def _current_device(self, m: dict) -> str | None:
        """Where the remembered disk is now; None = it isn't connected."""
        if not m.get("uuid"):
            return m["device"]              # remembered by an older version
        link = Path("/dev/disk/by-uuid") / m["uuid"]
        return os.path.realpath(link) if link.exists() else None

    def _saved_mount(self, device: str) -> dict | None:
        mounts, uuid = self._config.get("mounts", []), self._uuid(device)
        return next((m for m in mounts if uuid and m.get("uuid") == uuid),
                    next((m for m in mounts if m["device"] == device and not (uuid and m.get("uuid"))), None))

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
        """Raises when the disk can't be unmounted, so nobody pulls it out in the middle of a write.
        *lazy* only hides it and finishes once nobody uses it: it isn't safe to disconnect then."""
        result = self._run(["umount", *(["-l"] if lazy else []), path_or_device], check=False)
        if result.returncode != 0:
            err = result.stderr.strip()
            self.log.warning("Unmounting %s failed: %s", path_or_device, err)
            if "busy" in err:
                raise RuntimeError("Disk se právě používá, odpojit nejde. Zavři soubory, které jsou na něm otevřené "
                                   "(i z jiných zařízení v síti), a zkus to znovu.")
            if "not mounted" in err or "no mount point" in err:
                raise RuntimeError("Tenhle disk už připojený není")
            raise RuntimeError(f"Disk se nepodařilo odpojit: {err or result.returncode}")
        self.log.info("Unmounted %s", path_or_device)
        self._bus.emit("storage.unmounted", {"target": path_or_device})

    def list_mounts(self) -> list[dict]:
        result = []
        try:
            with open("/proc/mounts") as f:
                for line in f:
                    # a space in the path is written as \040
                    parts = [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), p) for p in line.split()]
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
        def _walk(devices, parent_rm=False, maker=("", "")):
            for dev in devices:
                # lsblk knows the maker of the disk only, and of an SD card not even that (null)
                own = tuple((dev.get(k) or "").strip() for k in ("vendor", "model"))
                own = own if any(own) else maker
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
                        folder = re.sub(r"[^\w.-]+", "_", dev.get("label") or "").strip("._") or name
                        drives.append({
                            "device":     path,
                            "name":       name,
                            "size":       dev.get("size", "?"),
                            "fstype":     dev.get("fstype", "unknown"),
                            "label":      dev.get("label") or "",
                            "mountpoint": mnt,
                            "mounted":    path in mounted_devs or bool(mnt),
                            "removable":  rm,
                            "vendor":     own[0],
                            "model":      own[1],
                            "suggest_path": f"/mnt/rpicore/{folder}",
                        })
                # recurse into children
                for child in dev.get("children", []):
                    _walk([child], rm, own)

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
        m = self._saved_mount(device)
        if m is None:
            raise RuntimeError("Tenhle disk RPIcore nezná, nejdřív ho připoj")
        m["auto"] = bool(enable)
        self._persist("mounts")

    # ── Samba shares ──────────────────────────────────────────────────────────

    def add_share(self, name: str, path: str,
                  public: bool = False, writable: bool = True,
                  valid_users: list[str] | None = None) -> None:
        name, path = str(name or "").strip(), str(path or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", name):
            raise ValueError("Název sdílení: jen písmena, čísla, _ . - (max 32)")
        if name.lower() in ("global", "homes", "printers"):
            raise ValueError("Tenhle název má v Sambě zvláštní význam, vyber jiný")
        if any(s["name"].lower() == name.lower() for s in self._config["smb"]["shares"]):
            raise ValueError("Sdílení s tímhle názvem už je")
        if not (path.startswith("/") or os.path.isabs(path)) or re.search(r"[\x00-\x1f]", path):
            raise ValueError("Cesta musí být absolutní (např. /mnt/rpicore/media)")
        if len(Path(os.path.realpath(path)).parts) < 2:
            raise ValueError("Celý disk sdílet nejde, vyber složku")
        folder = Path(path)
        if not folder.exists():
            try:
                folder.mkdir(parents=True)
            except OSError as exc:
                raise ValueError("Složku nejde vytvořit, zkontroluj cestu") from exc
            if writable:            # Samba works as the signed-in user, who couldn't write to root's new folder
                folder.chmod(0o777)
        elif not folder.is_dir():
            raise ValueError("Tahle cesta není složka")
        share = {
            "name": name, "path": path,
            "public": public, "writable": writable,
            "valid_users": valid_users or [],
        }
        self._config["smb"]["shares"] = [*self._config["smb"]["shares"], share]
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
        import pwd
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", username or ""):
            raise ValueError("Jméno uživatele: malá písmena bez diakritiky, čísla, _ a -")
        if not password or re.search(r"[\x00-\x1f]", password):
            raise ValueError("Zadej heslo")
        self._need_samba()
        try:
            pwd.getpwnam(username)
        except KeyError:
            if self._run(["useradd", "-M", "-s", "/usr/sbin/nologin", username], check=False).returncode != 0:
                raise RuntimeError("Účet se nepodařilo vytvořit, důvod je v logu") from None
            self.log.info("System user '%s' created", username)

        proc = subprocess.run(
            ["smbpasswd", "-a", "-s", username],
            input=f"{password}\n{password}\n",
            text=True, capture_output=True
        )
        if proc.returncode != 0:
            self.log.error("smbpasswd failed: %s", proc.stderr.strip())
            raise RuntimeError("Heslo se nepodařilo uložit, důvod je v logu")
        self.log.info("Samba user '%s' set", username)

    @staticmethod
    def _need_samba() -> None:
        if not shutil.which("smbpasswd"):
            raise RuntimeError("Samba není nainstalovaná: sudo apt install samba")

    def list_smb_users(self) -> list[dict]:
        """Uživatelé Samby (pdbedit) + jestli mají systémový účet a ve kterých sdíleních jsou."""
        import pwd
        self._need_samba()
        proc = subprocess.run(["pdbedit", "-L"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            self.log.error("pdbedit failed: %s", proc.stderr.strip())
            raise RuntimeError("Uživatele Samby se nepodařilo načíst, důvod je v logu")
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
        import pwd
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$", username or ""):
            raise ValueError("Neplatné uživatelské jméno")
        if username not in [u["name"] for u in self.list_smb_users()]:
            raise ValueError(f"Uživatel '{username}' v Sambě není")
        self._run(["smbpasswd", "-x", username])
        self.log.info("Samba user '%s' removed", username)
        changed, closed = False, []
        for sh in self._config["smb"]["shares"]:
            if username in (sh.get("valid_users") or []):
                if rest := [u for u in sh["valid_users"] if u != username]:
                    sh["valid_users"], changed = rest, True
                else:                   # an empty list would let in every user of Samba, so the name stays
                    closed.append(sh["name"])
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
        return {"removed": username, "system_removed": system_removed, "shares_updated": changed,
                "shares_closed": closed}            # nobody can open these now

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

        conf_path, body = Path(cfg["config_path"]), "\n".join(lines)
        try:
            self._keep_foreign_conf(conf_path)
            write_atomic(conf_path, f"{self._SMB_HEAD}{hashlib.md5(body.encode()).hexdigest()}\n{body}")
            self.log.info("smb.conf written to %s", conf_path)
        except PermissionError:
            self.log.warning("No permission to write %s (dry run)", conf_path)

    _SMB_HEAD = "# Written by RPIcore, changes made here are replaced (a copy is kept). "

    def _keep_foreign_conf(self, path: Path) -> None:
        """A smb.conf that RPIcore didn't write, or that somebody changed since, is copied aside first."""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return
        head, _, body = text.partition("\n")
        own = (head == f"{self._SMB_HEAD}{hashlib.md5(body.encode()).hexdigest()}"
               or text.startswith("[global]\n   workgroup = "))          # written by an older version
        if not own:
            aside = path.with_name(time.strftime(f"{path.name}.before-rpicore-%Y%m%d-%H%M%S"))
            shutil.copy2(path, aside)
            self.log.warning("%s was changed outside RPIcore, its copy is %s", path, aside)

    def apply_smb(self) -> str:
        """Write smb.conf from current config and (re)start or stop smbd."""
        if self._config["smb"]["enabled"]:
            self._need_samba()
            self._write_smb_conf()
            if self._restart_smb().returncode != 0:
                raise RuntimeError("Samba se nespustila, důvod je v logu")
            return "Samba zapnuta"
        self._run(["systemctl", "stop", "smbd"], check=False)
        return "Samba vypnuta"

    def _restart_smb(self) -> subprocess.CompletedProcess:
        r = self._run(["systemctl", "restart", "smbd"], check=False)
        if r.returncode != 0:
            self.log.error("systemctl restart smbd: %s", r.stderr.strip())
        return r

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
            return subprocess.run(args, check=check, capture_output=True, text=True,
                                  env={**os.environ, "LC_ALL": "C.UTF-8"})      # messages in one language
        except FileNotFoundError:
            self.log.warning("Command not found: %s", args[0])
            return subprocess.CompletedProcess(args, 127, stdout="",
                                               stderr=f"{args[0]}: command not found")
        except subprocess.CalledProcessError as exc:
            self.log.error("Command failed %s: %s", args, exc.stderr.strip())
            raise
