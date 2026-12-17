# Getting started – from an empty SD card to a running dashboard

This guide assumes nothing except a Raspberry Pi and a computer. It takes about 30–60 minutes,
most of it waiting for downloads.

> **Language:** the dashboard is available in Czech and English (CZ/EN button at the top right; the
> default follows your browser's language). The installer speaks Czech. This guide quotes the Czech
> labels and explains them, so you can follow along without knowing Czech.

## 1. What you need

| Item | Notes |
|---|---|
| Raspberry Pi | Zero 2 W, 3, 4 or 5. A Zero 2 W works (that is what RPIcore was built on); a Pi 4/5 runs everything more smoothly. |
| microSD card | 16 GB or more, **A1 or A2** class (e.g. SanDisk Ultra, Samsung EVO Plus). Slow cards make music stutter. |
| Power supply | the official one for your model |
| Network | Wi-Fi or Ethernet with internet access |
| A computer | to flash the card and open the dashboard |

Optional, depending on what you want to use:

- a relay module for a fish feeder (or any device switched by a relay);
- a BME280 sensor (temperature, humidity, pressure);
- a 5 V fan, a push button;
- a USB webcam;
- a USB sound card (DAC) or a Bluetooth speaker;
- Spotify Premium (for Spotify Connect).

## 2. Flash the operating system

1. Install **Raspberry Pi Imager** from raspberrypi.com/software on your computer.
2. Choose your **device**, then **Raspberry Pi OS (other) › Raspberry Pi OS Lite (64-bit)**, then the
   SD card.
3. In the settings (*Edit settings* / *Customisation*), set:
   - a **hostname**, e.g. `raspberrypi`;
   - a **username and password** – remember them;
   - your **Wi-Fi** name and password, and your country;
   - **enable SSH** (password authentication is fine to start with).
4. Write the card, put it in the Pi and power it on. The first boot takes a few minutes.

## 3. Connect to the Pi

Find the Pi's IP address in your router's list of devices, or try the hostname:

```bash
ssh <user>@raspberrypi.local      # or: ssh <user>@<pi-ip>
```

Update the system once:

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git
```

## 4. Download RPIcore

```bash
cd ~
git clone https://github.com/Pajsti/rpicore-server.git rpicore
cd rpicore
```

(Alternatively download the release archive from the repository's *Releases* page and unpack it with
`tar xzf rpicore-*.tar.gz`.)

## 5. Run the installer

```bash
bash install.sh
```

The installer asks for your password (sudo) by itself. Answer the questions; `[Y/n]` means Enter =
yes, `[y/N]` means Enter = no.

1. **Co chceš udělat?** (what do you want to do) – press **1** (*Instalovat / aktualizovat*).
2. **Profile** – it recommends one from your board: **lite** for a Zero 2 W or Pi 3, **smooth** for a
   Pi 4 or 5. Press Enter to accept.
3. On a lite system it may offer to shrink GPU memory to 64 MB (*Zmenšit na 64 MB*) – say yes; it
   gives programs more RAM and takes effect after a reboot.
4. **Components** – say yes to what you want:

   | Question | Installs | Say yes if… |
   |---|---|---|
   | *Pi-hole (blokování reklam v DNS)* | Pi-hole ad blocker and the start page on port 80 | you want network-wide ad blocking |
   | *cloudflared (Cloudflare tunel)* | Cloudflare Tunnel client | you want access from the internet without opening ports |
   | *WireGuard VPN* | WireGuard tools | you want your own VPN |
   | *MPD + zvuk (USB DAC / Bluetooth)* | music player and audio stack | you want music |
   | *Spotify Connect (librespot / raspotify)* | Spotify Connect speaker | you have Spotify Premium |
   | *+ Spotify Soloist* | Spotify's own client (recommended for Spotify) | you have Premium and will create an API key |
   | *+ neoficiální librespot se Spotify Mix přechody* | experimental Mix transitions – only offered when `extras/librespot-mix` exists | (not included in this repository) |
   | *Google Home / Cast* | Cast control and receiver | you use Chromecast / Google Home |
   | *Kamera (ffmpeg, v4l-utils)* | camera tools | you have a USB webcam |

The installer creates the `rpicore` service, starts it and enables it at boot. It also installs the
helper commands `rpicore`, `reset_usb`, `rpifan` and `mytail`.

Check the result at any time with `bash install.sh` → **2** (*Ověřit*), which changes nothing.

## 6. Open the dashboard

On any device in the same network open:

```
http://<pi-ip>:8888/rpicore
```

Sign in with the default password **`rpicore`**, then change it right away: **Systém ›
Zabezpečení** (*Současné heslo* = current, *Nové heslo* = new, then *Změnit heslo*).

## 7. Turn on what you use

Most modules are off by default. Open each one in the menu and press **Spustit** (start) and
**Autostart** so it starts at boot:

| Menu item | Module | Typical first steps |
|---|---|---|
| Krmítko | fish feeder | set the relay pin under *Hardware*, try *Test relé*, set a plan under *Plán krmení* |
| Kamera | camera | plug in the webcam, start the module, check *Živý obraz* |
| Média | music | start the module; under *Nastavení přehrávání* enable the USB DAC or pair a Bluetooth speaker |
| Síť | Pi-hole, VPN | only if you installed them |
| Úložiště | Samba file sharing | enable Samba, add a share and a Samba user |
| Automatizace | GPIO, rules, buttons | add a physical button or an IF → THEN rule |

The *Přehled* (overview) page always shows CPU, temperature, memory and disk.

## 8. Optional hardware

Wiring and `config.txt` lines are in [hardware.md](hardware.md). In short, add to
`/boot/firmware/config.txt` under `[all]` and reboot:

```ini
dtoverlay=gpio-fan,gpiopin=3,temp=50000                                       # fan on GPIO 3, on above 50 °C
dtoverlay=i2c-gpio,bus=3,i2c_gpio_sda=23,i2c_gpio_scl=24,i2c_gpio_delay_us=2  # BME280 on GPIO 23/24
```

For the BME280 also run `echo i2c-dev | sudo tee /etc/modules-load.d/i2c-dev.conf`, then enable the
sensor in the *Přehled* climate card or with:

```bash
rpicore config utility climate.enabled true
rpicore config utility climate.altitude_m 250     # your altitude in metres
```

## 9. Spotify

See [audio-spotify.md](audio-spotify.md). Short version for Spotify Soloist: create an API key at
developer.spotify.com (Dashboard › *Spotify Soloist API Key*), then in **Média › Nastavení přehrávání
› Program pro Spotify Connect** click *Stáhnout Soloist*, paste the key (*Uložit klíč*), select
*Spotify Soloist* and *Přepnout*. In the Spotify app pick the device *RPIcore*.

## 10. Phone and watch

The Android and Wear OS apps are in the
[rpicore-app](https://github.com/Pajsti/rpicore-app) repository. Install the APK, enter
`http://<pi-ip>:8888` and your dashboard password.

## 11. Access from outside your home (optional)

- **Tailscale** (easiest, private): install it as in [operations.md](operations.md#install), run
  `sudo tailscale up`, and install Tailscale on your phone. The dashboard is then at
  `http://<tailscale-ip>:8888`. The *Tailscale (mytail)* card in *Systém* switches LAN access, exit
  node and Funnel.
- **Cloudflare Tunnel**: see [tunnel-no-router.md](tunnel-no-router.md).

Do not forward port 8888 on your router to the internet.

## Next

- [Web dashboard guide](user-guide.md) – every page explained.
- [Operations](operations.md) – updates, backups, troubleshooting.
