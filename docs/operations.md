# Operations

## Install

```bash
git clone https://github.com/Pajsti/rpicore-server.git rpicore && cd rpicore
bash install.sh
```

The installer asks for sudo itself and offers four modes:

1. **Install / update** – apt packages, Python venv (`~/.rpicore-venv`), the `rpicore` and
   `reset_usb` commands, the systemd service with autostart, and the performance profile.
2. **Verify** – checks everything and changes nothing.
3. **Dependencies only** – apt and pip, no service.
4. **Change profile** – switch lite ↔ smooth and restart the service.

It then asks about each optional component (Pi-hole, cloudflared, WireGuard, MPD and audio, Spotify
Connect, Google Cast, camera). When your `config.yaml` overrides values a profile sets, it lists them
and asks whether to use the profile's values.

Install Tailscale from its apt repository (it stays updated with `apt upgrade`):

```bash
curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.tailscale-keyring.list | sudo tee /etc/apt/sources.list.d/tailscale.list
sudo apt update && sudo apt install tailscale
```

A subnet router / exit node also needs IP forwarding (`/etc/sysctl.d/99-tailscale.conf`:
`net.ipv4.ip_forward = 1`, `net.ipv6.conf.all.forwarding = 1`).

## Profiles

| | **lite** (Pi Zero 2 W, Pi 3) | **smooth** (Pi 4 / 5) |
|---|---|---|
| Camera | 640×480, preview 15 fps | 1280×720, preview 30 fps |
| Dashboard refresh | 4 s | 1.5 s |
| System monitor / climate | every 10 s / 30 s | every 3 s / 10 s |
| GPIO response | 0.5 s | 0.1 s |
| Service limits | max 180 MB RAM, CPU quota 200 % (2 cores) | no CPU cap, Nice −5 |
| System | journal capped at 50 MB, swappiness 150 with zram (10 with swap on the SD card), offers GPU memory 64 MB | offers keeping the CPU at full speed |

Anything you set yourself in the dashboard or `config.yaml` beats the profile. Settings are saved as
your changes only, so a profile switch still takes effect.

A typo in `config.yaml` doesn't lose anything. RPIcore goes on with the last settings it could read
(`config.yaml.good`), keeps your version as `config.yaml.broken-<date>` and shows a warning on the overview. Fix
that file, copy it back to `config.yaml` and restart RPIcore. For the default settings delete `config.yaml`.

## Configuration

```
ENV  RPICORE_<MODULE>_<KEY>=value         ← e.g. RPICORE_MEDIA_MPD_PORT=6600 for media: mpd: port
  > ~/.config/rpicore/config.yaml          ← your settings
  > config/profiles/<lite|smooth>.yaml
  > config/default.yaml                    ← defaults, do not edit
```

```bash
rpicore config media volume 70
rpicore status
rpicore call utility get_climate
```

## Update

```bash
cd ~/rpicore && git pull
sudo systemctl restart rpicore
```

Run `bash install.sh` (mode 1) when `install.sh`, dependencies or the profile files changed. A restart
interrupts music for a few seconds; Spotify needs *RPIcore* picked again in the app.

## Logs and service

```bash
systemctl status rpicore
journalctl -u rpicore -f
tail -f ~/.local/share/rpicore/logs/rpicore.log
sudo systemctl restart rpicore
```

## Backup

What to keep:

| Data | Path |
|---|---|
| RPIcore settings | `~/.config/rpicore/` |
| Remembered browsers, feeding history, last runs of jobs and rules | `~/.local/share/rpicore/*.json` |
| Recordings, snapshots | `~/recordings`, `~/snapshots` |
| Music | `~/Music` |
| Shared files | `~/File_storage_PUBLIC`, `~/File_storage_PERSONAL` |
| Pi-hole | `pihole-FTL --teleporter` export, or `/etc/pihole/` |
| Tailscale identity | `/var/lib/tailscale/` (keeps the same device after a reinstall) |
| cloudflared | `~/.cloudflared/` or `/etc/cloudflared/` |
| Samba, sudo, boot | `/etc/samba/`, `/etc/sudoers.d/`, `/boot/firmware/config.txt` |
| Soloist data (signed-in state) | `~/.local/share/rpicore/soloist/` |

Backups contain passwords and keys (Wi-Fi, Tailscale, cloudflared) – keep them private.

## Moving to a new SD card

What worked when moving a Pi Zero 2 W to a faster card:

1. Back up the data above from the running Pi (over SSH, or read the old card directly on a Linux
   machine or in WSL via `usbipd-win` – Windows WSL cannot mount card readers without it).
2. Flash Raspberry Pi OS Lite 64-bit with Raspberry Pi Imager: the same hostname and user as
   before, Wi-Fi, SSH on.
3. Before the first real boot, write onto the card: the home folder, the SSH host keys (so clients do
   not warn), `authorized_keys`, `/etc/sudoers.d/010_pi-nopasswd`, the hostname, `config.txt`, the
   Tailscale state and `/usr/local/bin` helpers. Disable cloud-init so it does not reset the hostname.
4. Boot, then run `install.sh` with the lite profile and restore Pi-hole (teleporter), Samba
   (`sudo smbpasswd -a <user>` – Samba passwords are not in `/etc/samba`), MPD and cloudflared.
5. Load `i2c-dev` at boot, unblock Bluetooth (`rfkill unblock bluetooth`), and remove a serial
   console that Imager may add to `cmdline.txt` when the UART is used for other things.
6. Compare running services with the old system; keep the old card untouched as a backup.

## Performance notes (Pi Zero 2 W)

- **Swap**: Raspberry Pi OS swaps to compressed RAM (zram). Keep `vm.swappiness` high (150); a low
  value made the kernel evict program code instead and re-read it from the SD card, which stalled
  Spotify for 20 s on song changes. Remove large swap files on the SD card.
- **GPU memory**: `dtoverlay=vc4-kms-v3d,cma-64` frees about 190 MB for programs.
- **CPU quota**: the lite profile allows 200 % (two cores); 75 % throttled the service ~90 times a
  minute and made audio stutter.
- **Overclock**: 1.2 GHz with `over_voltage=2` is stable with active cooling (see
  [hardware](hardware.md)).
- **File handles**: a failing sensor must never leak handles – a past bug opened `/dev/i2c-3` on every
  retry until the 1024-handle limit blocked the web server. Check with
  `sudo ls /proc/$(systemctl show -p MainPID --value rpicore)/fd | wc -l` (normal: a few dozen).

## Troubleshooting

| Symptom | Check / fix |
|---|---|
| Dashboard does not load, music still plays | `systemctl status rpicore`; open file handles (above); `journalctl -u rpicore -n 50` |
| "The server isn't responding" in the dashboard | the Pi is down or the service restarting; wait 15 s, then check SSH |
| Climate shows *the sensor isn't responding* | wiring of the BME280 (power, GND); `sudo i2cdetect -y -r 3 0x76 0x77` |
| No sound from the DAC | **System › USB / DAC**, or `reset_usb` – see [audio](audio-spotify.md) |
| Sound too quiet after a restart | move the volume slider once; RPIcore re-applies the DAC level during the first minute |
| Spotify device missing | **Media › Program for Spotify Connect** – is the engine running? Soloist build expired? |
| Spotify stutters | SD card speed, swap settings, CPU quota (see above) |
| Camera has no picture | camera mode *Home* means no picture by design; check the USB webcam with `ls /dev/video*` |
| Pi-hole not used by devices | the router must hand out the Pi as DNS; devices pick it up when they reconnect; a fixed DNS on a PC bypasses it |
| SSH warns that the host key changed | after a reinstall – restore the old host keys, or remove the old entry from `known_hosts` |

## Opening the dashboard to the internet (Tailscale Funnel, tunnels)

- `mytail funnel on` publishes the RPIcore panel (`https://<name>.<tailnet>.ts.net:8443`). With the gateway on
  (`webui.gateway: true`, then restart RPIcore) it also publishes the start page with Pi-hole
  (`https://<name>.<tailnet>.ts.net`) and, when `webui.wled_url` is set, WLED (port 10000).
- The gateway asks for a password before it shows the start page, Pi-hole or WLED. It is the RPIcore password until
  you set a separate one (**System › Security › Which password**: *Access from the internet*). RPIcore asks for its own
  login again, and Pi-hole keeps its own password. WLED has none, so the gateway is its only protection.
  RPIcore forwards WLED from the home network; nothing on the controller has to be changed.
- Devices on the LAN and Tailscale never see the gateway login. Pi-hole and WLED are never published directly.
- The internet always needs the password. Admin devices skip the login only from a LAN or Tailscale
  address, never from a public or loopback one, whatever role the address has in the access list.
- A login from an unknown address gets only the permissions of the *Default* role. Give the address another role on
  the *Access* page for more.
- Under your own local domain, add it to `webui.trusted_domains` (e.g. `["home.example"]`), otherwise admin
  devices are asked for the password there (protection against DNS rebinding).
- A damaged access list (`ip_acl.json`, e.g. after a power cut) is replaced by the copy from the last change of the
  rules. Without a copy nobody gets any rights; delete the file and restart RPIcore to set them again.
- 5 wrong passwords lock an address for a minute, 30 from the whole internet lock public logins for up to
  5 minutes. Home devices are not affected. The default password never works from the internet.
  A gateway with its own password counts separately.
- Forgotten passwords, on the Pi: `rpicore call webui set_password '<new>'` for RPIcore,
  `rpicore call webui set_gateway_password '<new>'` for the gateway (without a value = the same as RPIcore).
- Tests: `python -m unittest discover tests`.

## Stopping and the camera watchdog

- **System › Stop RPIcore** ends the service with an error code on purpose: systemd then starts it again after
  10 s. `sudo systemctl stop rpicore` stops it for good.
- `systemctl stop|restart rpicore` stops the modules in order. If one hangs, the service exits by itself after
  25 s and the log shows where each thread was (`journalctl -u rpicore`, "Shutdown is stuck").
- No picture from the camera for `camera.stall_timeout` seconds (10; 20 for the first picture) restarts ffmpeg,
  with growing pauses up to 60 s when it doesn't help. `stall_restarts` in the camera status counts it; 0 turns it off.
