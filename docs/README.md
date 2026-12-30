# RPIcore documentation

RPIcore is a home server for a Raspberry Pi: a fish feeder, a camera with motion clips, music
(MPD, internet radio, Spotify Connect, Bluetooth, USB DAC), a climate sensor, Samba file sharing,
Pi-hole, tunnels and GPIO automation, all controlled from one web dashboard, a CLI and the
Android / Wear OS apps.

| Guide | Read it when you want to… |
|---|---|
| **[Getting started](getting-started.md)** | install RPIcore from an empty SD card, step by step |
| **[Web dashboard guide](user-guide.md)** | use the dashboard and the start page, page by page with pictures |
| **[Command line guide](cli.md)** | control everything from the terminal, change settings in a menu |
| [Audio and Spotify](audio-spotify.md) | set up sound outputs, Spotify Connect (librespot, Mix, Soloist), fix the USB DAC |
| [Hardware and wiring](hardware.md) | wire the relay, button, fan, climate sensor and DAC; see the `config.txt` lines |
| [HTTP API](api.md) | script the server or build another client |
| [Operations](operations.md) | install, update, back up, move to a new SD card, tune performance, troubleshoot |
| [Tunnel without router access](tunnel-no-router.md) | reach the Pi from the internet without port forwarding |

The phone and watch apps are documented in the
[rpicore-app](https://github.com/Pajsti/rpicore-app) repository (`docs/user-guide.en.md`, česky `docs/user-guide.md`).

## At a glance

| What | Where |
|---|---|
| Dashboard | `http://<pi-ip>:8888/rpicore` |
| Start page (portal) | `http://<pi-ip>/` (served by Pi-hole's or another web server from `/var/www/html`) |
| Pi-hole admin (when installed) | `https://<pi-ip>/admin/` |
| Camera stream | `http://<pi-ip>:8080/stream` (internal), via the dashboard on `/rpicore/videostream` |
| Your settings | `~/.config/rpicore/config.yaml` |
| Logs | `~/.local/share/rpicore/logs/rpicore.log`, or `journalctl -u rpicore` |
| Service | `sudo systemctl restart rpicore` |
| Helper commands | `rpicore`, `reset_usb`, `rpifan`, `mytail` |
