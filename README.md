# RPIcore

> All-in-one CLI + web home server for Raspberry Pi – fish feeder, camera, music, Spotify Connect,
> Pi-hole portal, VPN, GPIO automation. One code base, two performance profiles.
>
> The dashboard, login and start page are available in **Czech and English**: switch with the CZ/EN button
> (the default follows your browser's language). The installer and the command line are in Czech; the
> [documentation](docs/README.md) is in English and explains every screen. Phone and watch apps: [rpicore-app](https://github.com/Pajsti/rpicore-app).

---

## Quick install

New to Raspberry Pi? Follow **[docs/getting-started.md](docs/getting-started.md)** – it starts
from an empty SD card.

```bash
tar xzf rpicore-*.tar.gz && cd rpicore      # or: unzip … / git clone …
bash install.sh                             # interactive, asks for sudo itself
```

Open `http://<pi-ip>:8888/rpicore` (default password `rpicore` – change it right away).

The installer is interactive:

| Choice | What it does |
|---|---|
| 1) Install / update | apt packages, Python venv, `rpicore`, `reset_usb`, `rpifan`, `mytail` commands, systemd service with autostart, profile |
| 2) Verify | checks packages, venv, commands, service and profile – changes nothing |
| 3) Dependencies only | apt + pip, no service |
| 4) Change profile | switches lite ↔ smooth and restarts the service |

Optional components (asked one by one): Pi-hole, cloudflared, WireGuard, MPD + audio,
Spotify Connect (raspotify; plus the experimental Spotify Mix librespot when `extras/librespot-mix` is present),
Google Cast (go2rtc), camera (ffmpeg).

Uninstall: `bash uninstall.sh` – removes the service, commands, venv and profile tweaks; asks separately
before deleting config, logs, camera recordings or Cloudflare credentials. apt packages are kept.

---

## Profiles: lite vs. smooth

The installer detects the board (`/proc/device-tree/model`, RAM) and recommends a profile.

|  | **lite** – Pi Zero 2 W, Pi 3, ≤ 1 GB RAM | **smooth** – Pi 4 / Pi 5 |
|---|---|---|
| Goal | stability, low RAM/CPU | smoothness, fast response |
| Camera | 640×480, preview 15 fps | 1280×720, preview 30 fps |
| Motion clip pre-buffer | 15 s | 20 s |
| WebUI status refresh | 4 s (camera snapshot 8 s) | 1.5 s (snapshot 3 s) |
| System monitor / climate sensor | every 10 s / 30 s | every 3 s / 10 s |
| GPIO polling | 0.5 s | 0.1 s |
| Service limits | MemoryMax 180 MB, CPUQuota 200 % (2 of 4 cores) | MemoryMax 1 GB, no CPU cap, Nice −5, CPU/IO weight 200 |
| System tweaks | journald ≤ 50 MB, vm.swappiness 150 with zram (10 without); offers GPU CMA 256 → 64 MB | optional CPU governor `performance` |

How it works: the service gets `RPICORE_PROFILE=lite|smooth` from
`/etc/systemd/system/rpicore.service.d/10-profile.conf`, and the config loader merges
`config/profiles/<profile>.yaml` between the defaults and your own config. Anything you set yourself
(in the WebUI or `~/.config/rpicore/config.yaml`) still wins. The user config now stores only what
differs from defaults + profile, so switching the profile later takes effect.

---

## Architecture

```
rpicore/
├── install.sh                  ← interactive installer (profiles, components)
├── uninstall.sh                ← interactive uninstaller
├── config/default.yaml         ← all defaults (don't edit)
├── config/profiles/            ← lite.yaml, smooth.yaml
├── scripts/reset_usb           ← USB DAC recovery command
└── rpicore/
    ├── main.py                 ← entry point
    ├── core/
    │   ├── manager.py          ← module lifecycle
    │   ├── eventbus.py         ← pub/sub event bus
    │   ├── config.py           ← layered YAML config
    │   └── logger.py           ← coloured log + file rotate
    ├── cli/                    ← command line: parser.py (basics), commands.py (parts), configure.py (settings menu)
    └── modules/
        ├── base.py             ← BaseModule ABC
        ├── webui/              ← Web dashboard (port 8888) + portal on port 80
        ├── utility/            ← System monitor + cron + throttle + climate sensor
        ├── fishfeeder/         ← Feeder schedule + motor control
        ├── network/            ← Pi-hole + WireGuard + hotspot
        ├── media/              ← MPD + BT speaker + USB DAC + radio + Spotify Connect
        ├── camera/             ← MJPEG stream + motion clips + recording
        ├── storage/            ← Samba NAS + disk mount
        ├── smarthome/          ← Home Assistant + sensors + MQTT
        ├── automation/         ← GPIO + IF/THEN rules
        ├── tailscale/          ← Tailscale funnel / exit node
        ├── tunnel/             ← Cloudflare Tunnel / ngrok
        └── dev/                ← HTTP server + script runner + shell
```

### Config priority (highest wins)
```
ENV vars  RPICORE_<MODULE>_<KEY>=value   ← e.g. RPICORE_MEDIA_MPD_PORT=6600
  > ~/.config/rpicore/config.yaml        ← your settings
  > config/profiles/<lite|smooth>.yaml   ← hardware profile
  > config/modules/<name>.yaml
  > config/default.yaml                  ← defaults
```

### Find your Pi's IP
```bash
hostname -I
```

---

## Web Dashboard

![RPIcore dashboard: overview](docs/images/overview.webp)

Open `http://<pi-ip>:8888/rpicore`. The [dashboard guide](docs/user-guide.md) explains every page with pictures.
It works on a phone too and can be installed as an app. Pictures show made-up data.

| Page | What you can do |
|---|---|
| **Overview** | load of the Pi, room climate (values or graphs of any part of the stored history), feeder, camera, now playing |
| **Feeder** | feed now, daily or N-day feeding plan, pulse timing, relay test, history |
| **Camera** | live view, Away/Home mode, motion clips with detection zones, microphone and intercom, focus / exposure, player of recordings with a day line and marked motion |
| **Media** | player with covers, queue, radio, library, sound outputs, Spotify Connect, Bluetooth receiver (phone → Pi) |
| **Smart home** | Home Assistant, sensors, MQTT, rules on values |
| **Automation** | rules with several conditions and actions, physical buttons with multi-press, GPIO |
| **Google Cast** | send video, music or radio to TVs and speakers |
| **Network / Storage / Tunnel** | Pi-hole, WireGuard, hotspot, Wake-on-LAN, Samba, USB disks, Cloudflare Tunnel |
| **Monitor / Development / Logs / Terminal** | load limits, planned jobs, scripts, live log, shell |
| **System** | theme, restart / power off, passwords, start page, fan, Tailscale, USB sound card repair |
| **Access** | roles (Viewer, Editor, Admin) you can adjust for every module |

<img src="docs/images/camera-live.webp" width="49%" alt="Camera"> <img src="docs/images/rules.webp" width="49%" alt="Automation rules">

### Start page

`http://<pi-ip>/` links to what the Pi offers. Pi-hole appears only when it is installed and WLED only when you set its
address (**System › Start page**, in the app, or `rpicore portal wled 192.168.1.60`). The page is served by Pi-hole's web server; without Pi-hole any
web server with `/var/www/html` will do, such as `lighttpd`.

![Start page](docs/images/start-page.webp)

## Documentation

| Guide | |
|---|---|
| [Getting started](docs/getting-started.md) | from an empty SD card, step by step |
| [Web dashboard guide](docs/user-guide.md) | every page and the start page, with pictures |
| [Command line guide](docs/cli.md) | every `rpicore` command and the interactive settings |
| [Audio and Spotify](docs/audio-spotify.md) | outputs, volume, librespot / Mix / Soloist, DAC recovery |
| [Hardware and wiring](docs/hardware.md) | GPIO, sensor, fan, DAC, `config.txt`, SD cards |
| [HTTP API](docs/api.md) | authentication, permissions, endpoints, examples |
| [Operations](docs/operations.md) | install, profiles, update, backup, new SD card, performance, troubleshooting |

Phone and watch apps: [rpicore-app](https://github.com/Pajsti/rpicore-app).

---

## CLI Reference

Every function of the dashboard has a command. The [command line guide](docs/cli.md) lists them all.

```bash
rpicore                      # overview
rpicore config               # settings of all modules in a menu: arrows, Enter, type to search
rpicore start|stop|restart|enable|disable <module>
rpicore logs -f              # live log
rpicore shell                # interactive mode, Tab completes

rpicore feed now             # feeder
rpicore camera snapshot      # camera: home / away, clips, recordings
rpicore media vol 40         # music: library, queue, radio, Bluetooth, Spotify
rpicore climate history      # stored temperature, humidity and pressure
rpicore rule add "Clip at night" --if event:camera.motion --if between:22:00-06:00 --then camera:clip
rpicore storage disks        # disks, shared folders, Samba users
rpicore network pihole       # Pi-hole, VPN, Wake-on-LAN
rpicore access               # devices and their roles
rpicore portal wled 192.168.1.60     # LED strip on the start page
```

`rpicore <command> -h` explains any of them. For scripts, `rpicore config <module> <key> <value>` sets one value without
the menu, `--json` prints data for other programs and `-y` skips the questions.

---

## Modules

### fishfeeder (auto-start: OFF)
Fish feeder relay on a GPIO pin (port of the standalone `fishfeeder` project).
- Relay on BCM **17** (physical pin 11), active HIGH — both configurable
- Relay is switched OFF in `load()`, after every cycle (also on error), on abort and on module stop
- Feeding cycle, repeated `cycles`×: ON `pulse_on_ms` → OFF `gap_ms` → ON `pulse_on_ms` → OFF `pause_ms`
- Schedule: `feed_times: ["07:01", "18:30"]` (RPi clock / NTP), `schedule_enabled`
- History survives restarts (`~/.local/share/rpicore/fishfeeder.json`)
- Emits `fishfeeder.fed`, or `fishfeeder.missed` for a planned feeding that RPIcore wasn't running for; automation can trigger it with `module:fishfeeder:feed_now`
- Uses gpiozero (apt `python3-gpiozero`), falls back to RPi.GPIO, otherwise simulates the relay
- Never auto-stopped by the throttle advisor

```bash
rpicore enable fishfeeder
```

> If the old standalone feeder still runs, stop it first — both would drive GPIO17:
> `sudo systemctl disable --now fishfeeder`

### utility (auto-start: ON)
System monitor + smart throttle advisor + cron scheduler.
- Reads CPU%, temp, RAM, disk every 10s
- Emits alerts on `system.alert.cpu/ram/temp`
- When thresholds exceeded: warns (or auto-stops) most expensive modules
- Protected modules: `utility`, `webui`, `fishfeeder` — never stopped

### webui (auto-start: ON)
Web dashboard on port 8888.
- All modules configurable from browser
- Live log streaming (SSE)
- Shell terminal

### network (auto-start: OFF)
```bash
rpicore enable network
rpicore config network dns.enabled true
rpicore config network dns.blacklist '["ads.example.com"]'
```

### media (auto-start: OFF)
```bash
rpicore enable media

# Bluetooth speaker
rpicore media bt scan
rpicore media bt pair AA:BB:CC:DD:EE:FF

# USB DAC: turn it on and choose the card in the menu
rpicore config media
rpicore restart media

# Radio and volume
rpicore media radio play "Radio Paradise"
rpicore media vol 70
```

### camera (auto-start: OFF)
```bash
rpicore enable camera
# Stream: http://<pi-ip>:8080/stream
```

### storage (auto-start: OFF)
```bash
rpicore enable storage
rpicore config storage smb.enabled true
rpicore storage user add anna                       # asks for the password
rpicore storage share add media /mnt/rpicore/media -u anna
# Connect from Windows: \\<pi-ip>\media
```

### tunnel (auto-start: OFF)
```bash
# Quick tunnel — no account needed
rpicore tunnel quick 8888
# → https://random.trycloudflare.com

# Cloudflare Tunnel with No-IP CNAME:
# 1. cloudflared tunnel login
# 2. cloudflared tunnel create mujpi  → get tunnel ID
# 3. In No-IP: set record type=CNAME, value=<id>.cfargotunnel.com
# 4. rpicore config tunnel cloudflare.tunnel_id <id>
# 5. rpicore config tunnel cloudflare.domain mujpi.ddns.net
# 6. rpicore enable tunnel
```

### smarthome (auto-start: OFF)
```bash
rpicore config smarthome ha.url "http://homeassistant.local:8123"
rpicore config smarthome ha.token "your-long-lived-token"
rpicore config smarthome ha.enabled true
rpicore enable smarthome
```

---

## Autostart on boot

```bash
sudo systemctl enable --now rpicore
sudo systemctl status rpicore
sudo journalctl -u rpicore -f      # live logs
```

---

## Update

```bash
# 1. uninstall old
cd ~/rpicore && bash uninstall.sh

# 2. install new
cd ~ && unzip -o rpicore_full.zip
cd rpicore && bash install.sh
```

---

## Troubleshooting

### Dashboard not loading
```bash
# Check if rpicore is running
rpicore serve

# Check port
sudo ss -tlnp | grep 8888

# Test from Pi
curl http://localhost:8888

# Firewall?
sudo ufw allow 8888/tcp
```

### Module won't start (verbose)
```bash
rpicore --verbose start <module>
rpicore logs -f
```

### Python/import errors
```bash
# Reinstall venv
bash ~/rpicore/install.sh
```

### Check Pi temperature
```bash
cat /sys/class/thermal/thermal_zone0/temp
# divide by 1000 = °C
```

---

## Adding a custom module

```python
# rpicore/modules/mymod/module.py
from rpicore.modules.base import BaseModule, ModuleInfo

class MymodModule(BaseModule):
    INFO = ModuleInfo(name="mymod", version="0.1.0",
                      description="My custom module")

    def start(self):
        self.log.info("started")
        self._bus.on("system.stats", self._on_stats)

    def stop(self):
        self.log.info("stopped")

    def _on_stats(self, data):
        if data["cpu_temp"] > 70:
            self.log.warning("Hot!")
```

Then: `rpicore enable mymod`

---

## All apt dependencies

```bash
sudo apt update && sudo apt install -y \
  alsa-utils bluez bluez-tools dnsmasq ffmpeg hostapd mpd \
  python3-full python3-venv python3-opencv python3-psutil \
  python3-rpi.gpio python3-smbus2 samba samba-common-bin \
  util-linux wireguard pipewire wireplumber libspa-0.2-bluetooth \
  unzip dnsutils
```

## Python dependencies

```bash
# Installed automatically by install.sh into ~/.rpicore-venv
click pyyaml psutil "passlib[bcrypt]" paho-mqtt
```

## License

[MIT](LICENSE). Spotify Soloist and other third-party programs the installer downloads keep their own licenses.
