# Web dashboard guide

The dashboard runs on port **8888**: `http://<pi-ip>:8888/rpicore`. The interface is
available in Czech and English: the CZ/EN button at the top right switches it, and the default follows
your browser's language. The choice is remembered in each browser, separately for the dashboard and
the start page. This guide quotes the Czech labels; switch to CZ to see them exactly as written here.

## Signing in

The first page asks for the dashboard password (default `rpicore`; change it under **Systém ›
Zabezpečení** right after installing). **Zapamatovat zařízení (30 dní)** keeps you signed in on that
browser for 30 days, also after RPIcore restarts. Changing the password signs out all the others.

Other people can get their own access with limited rights; see **Přístup** below.

## Layout

- **Menu** on the left, grouped into *Domácnost*, *Síť a služby*, *Nástroje*, *Správa* and *Server*.
  A dot next to a module shows its state: green = running, grey = stopped.
- **Top bar**: page name, a heartbeat dot with the Pi's time (green when the server answers),
  the theme switch (system / light / dark) and sign-out.
- **Bottom-left corner**: how long the Pi has been running (*Běží 3 h 12 min*).
- **On a phone** the menu slides in from the left and the most used pages sit in a bottom bar
  (at the left edge when the phone is turned sideways).
  Use "Add to home screen" (or *Instalovat aplikaci* in Chrome) to open the dashboard like an app.

### Colours and states

The colour scheme is *Grafit*: neutral grey with one blue accent. Colour always carries meaning:

| Colour | Meaning |
|---|---|
| Green | running / in order (values, bars, module title of a running module) |
| Amber | warning, e.g. high CPU temperature |
| Red | an error, e.g. a module that failed to start |
| Blue | actions and the selected item |

On a module page the **module name** is green while the module runs, in the normal text colour when it
is stopped or was never started, and red only when it failed.

### Cards

Cards in one row share a height. When one card has much more content than its neighbours (a long
feeding plan, a long history), it is shortened to their height and shows **Zobrazit více**; **Zobrazit
méně** folds it back. Lists that scroll on their own (the music library) and the console fill their
card instead. On a narrow screen (one column) nothing is shortened.

## Přehled (overview)

1. **CPU, Teplota, RAM, Disk** – current load, clock speed, processor temperature, memory and SD card
   use. Bars turn amber and red as values rise; a bar under the heading explains high load with a tip.
2. **Klima** – the BME280 sensor: temperature, humidity (with comfort note) and pressure (also
   converted to sea level). The **Hodnoty / Grafy** switch in the card header shows either the
   current values or three charts (temperature, humidity, pressure) over **6 h**,
   **24 h** or **Jiné** (any other part of the stored history). Hover over a chart to read all three
   values for that moment. With **Jiné** the slider under the charts moves the visible part in time
   and **Délka úseku** changes how much is visible, from 3 hours to everything. A point is saved every
   5 minutes to `~/.local/share/rpicore/climate.csv` and kept for up to three years; long ranges show
   averages.
3. **Krmítko** – state, next and last feeding, **Nakrmit teď** (asks for confirmation).
4. **Kamera** – the latest snapshot, or a note when the camera sends no picture (e.g. in *Doma* mode).
5. **Média** – what is playing, with the cover. With Spotify Connect the cover comes from Spotify;
   playback is then controlled in the Spotify app.

## Domácnost

### Krmítko (fish feeder)
- **Status card**: state, next feeding, current day of the cycle, last feeding, duration, Pi time,
  **Nakrmit teď**.
- **Plán krmení**: automatic feeding on/off, and either *Každý den stejně* (same times every day) or
  *Cyklus dnů* (each day of an N-day cycle has its own times; an empty day = no feeding).
  **Dnešek nastavit jako den 1** restarts the cycle today. **Uložit plán** saves it.
- **Krmící cyklus**: how many relay pulses per feeding, pulse length, gap between pulses and pause
  after the cycle. The card computes how long one feeding takes.
- **Hardware**: relay GPIO (default BCM 17 = physical pin 11), active-high, **Test relé (0,5 s)**.
- **Historie krmení** and **Konzole** (the module's log).
- A planned feeding runs at most once, even when RPIcore restarts in that minute. One that was due while RPIcore
  didn't run is not made up for: the history shows it as *vynecháno* and the app sends a notification.

### Kamera
- **Živý obraz**: live picture, *Pryč / Doma* mode (Doma = privacy, no picture), full screen, listen
  (microphone), talk, snapshot, save clip, start/stop recording. Zoom in with the **+** in the picture, a double
  click, two fingers or Ctrl + the mouse wheel, and drag to move. **Čas v obraze** (Admin only) switches the date and
  time label of the live picture on or off, for everybody who watches.
- **Mluvit** (intercom): hold the button and talk, or tap it and talk until the next tap. Your voice plays from a
  speaker connected to the Pi, not from the camera. Browsers only allow the microphone over `https` (and on
  `localhost`), so on the home `http` address talk from the app. Listening is muted while you talk.
- **Detekce pohybu**: on/off, save a clip on motion, sensitivity, pause between alerts, seconds kept
  before and after the motion. **Oblasti detekce → Upravit** draws zones over the camera picture: pick
  *Hlídat* (watch) or *Nehlídat* (ignore) and draw around a place in one stroke. Without a *Hlídat* zone the
  whole picture is watched except the ignored places. With zones the pixels inside them are compared
  (about 10 % of one Pi Zero core); without zones the cheaper whole-picture check is used.
- **Zvuk**: camera microphone on/off and its sensitivity, and **Reproduktor pro interkom**: the speaker for *Mluvit*,
  independent of the output for music in *Média*. *Automaticky* prefers a connected Bluetooth speaker, then a USB
  sound card. A paired Bluetooth speaker is connected when you start talking; pair a new one in *Média*.
  **Vyzkoušet** plays a chime.
- **Obraz** (full width): autofocus or manual focus, auto or manual exposure, brightness, contrast and
  mains frequency (50 Hz in Europe – prevents flicker under LED/fluorescent light). Changes apply to
  the camera immediately, already while dragging a slider, and again every time it starts. **Výchozí** resets them.
  **Datum a čas v záznamech** (Admin only) puts the date and time in a small label at the bottom left of the picture
  itself, in snapshots, clips and recordings. Motion detection still sees what is under it.
- **Soubory**: recordings and snapshots, with download and delete.
- **Nastavení kamery**: device, stream port, resolution, recording and preview frame rate, segment
  length, auto-delete after N days, folders, continuous recording. A resolution above 640×480 can
  freeze a Pi with little memory (Pi Zero 2 W), so try it only when you can unplug the Pi. If the Pi
  restarts by itself within the first hour, or memory runs out, the camera goes back to 640×480 and
  says so under the live picture.

### Média
See [Audio and Spotify](audio-spotify.md) for outputs and Spotify engines.
- **Player**: song, artist, cover (click it to set your own cover for a library song), progress,
  controls, volume. *Hraje do:* shows where the sound really goes.
- **Fronta** (queue), **Internetová rádia** (add your own stream URL), **Knihovna** (the MPD music
  library with search; *Pokračovat knihovnou* keeps playing after the queue ends, *Náhodně* = shuffle).
  Adding a song to the queue doesn't start playing, ▶ does.
  **Další** on the last song of the queue goes on with the next song of the library.
- **Nastavení přehrávání** (fold-out): output (USB DAC, Bluetooth speaker), Bluetooth receiver (a phone
  plays to the Pi like to a Bluetooth speaker, see [audio-spotify.md](audio-spotify.md)), Spotify
  Connect and its engine, MPD, Google Cast receiver.

### Chytrá domácnost, Automatizace, Google Cast
- **Automatizace**: GPIO pins, IF → THEN rules and physical **pin switches** with single / double / triple
  press and hold actions. More rules and switches can use the same pin; switches on one pin must be wired
  the same way. The pin of the feeder's relay is refused here.
  - A rule can have several conditions (**Přidat podmínku**) and several actions (**Přidat akci**), which run one
    after another. Choose if all conditions have to hold, or one is enough. Example: `event:camera.motion` +
    `between:22:00-6:00` → `camera:clip:60` saves a clip only when something moves at night.
  - Commands don't have to be remembered: start typing (`pohyb`, `klip`…) and pick from the list under the
    field, or open the whole list with ▼. Replace the marked example value with yours.
  - Tap a rule to edit it. A rule planned by time or interval doesn't run again just because RPIcore restarted.
- **Chytrá domácnost**: Home Assistant, MQTT and rules on the values of sensors and entities. The action of a rule
  runs once when the condition starts to hold, and again only after it has stopped holding.
- **Google Cast**: find Cast devices and send a URL, the camera or radio to them.

## Síť a služby

- **Síť**: Pi-hole (status, pause, upstream DNS, gravity update) and WireGuard peers.
- **Úložiště**: Samba on/off, shared folders, Samba users (**Přidat / změnit heslo**), USB disks and
  manual mounting to a new or an empty folder. Mounted disks are remembered by their UUID, so they come
  back in any USB port.
- **Tunel**: Cloudflare Tunnel routes and a quick tunnel.

## Nástroje

- **Monitor** – processor, memory and temperature history; **planned jobs**: a command run every day at a
  time (`07:30`), every N seconds (`*/300`) or once per start of the Pi (`boot`).
- **Vývoj** – script runner and processes.
- **Logy** – live log with a filter.
- **Terminál** – run commands on the Pi.

## Správa

### Systém
- **Vzhled** – theme; how to install the dashboard as an app.
- **Informace** – hostname, IP, uptime, Pi time, temperature, RAM; **Podrobnosti**.
- **Ovládání** – restart or stop RPIcore, restart or power off the Pi (each asks first). Needs the
  *Restart a systém* permission.
- **Zabezpečení** – change the dashboard password; **Přegenerovat portál** rewrites the start page. With the
  gateway on, **Které heslo** chooses between RPIcore and *Vstup z internetu* (start page, Pi-hole and WLED).
- **Ventilátor (rpifan)** – switch the fan on or off by hand. Above 50 °C the fan returns to
  automatic mode on its own.
- **Tailscale (mytail)** – Funnel, LAN access and Exit node switches, with warnings before risky
  changes.
- **USB / DAC** – the state of the USB sound card, and **Opravit** when the card is missing. See
  [Audio and Spotify › The DAC disappeared](audio-spotify.md#the-dac-disappeared).

### Přístup
Every device that opens the dashboard or the app is listed here by its IP address. Give it a name and a role:

- **Čtení** – sees modules, the camera and recordings; changes nothing and starts nothing.
- **Editor** – also changes settings and reads the logs, but doesn't start, turn off or record anything.
- **Admin** – everything, without a password at home and over Tailscale.
- **Výchozí** – devices nobody has given a role yet. Until you allow more, they only get the overview.
- **Vlastní** – permissions for this one device.

**Role** says what each role may do. The table has a row for every module and the columns *Vidět*, *Nastavení* and
*Ovládat*, the first row is for all modules at once. So *Čtení* can, for example, also change the settings of the
camera only. Below are the special permissions: camera, feeder, Google Cast, logs, restart, terminal and access.
Changes apply right away to every device with that role; **Obnovit výchozí** puts the original permissions back.

*Nastavení* doesn't include folders, pins, commands, VPN, the hotspot, Samba, the tunnel and development: those run with
administrator rights, so only a device with *Terminál a příkazy* changes them. What a device may not do is greyed out
with a *Jen čtení* badge, and modules it may not see are missing from the menu. The last Admin can't lose the role,
because without one everybody who signs in would have full access.

## Start page (portal)

`http://<pi-ip>/` shows three tiles: **RPIcore** (this dashboard), **Pi-hole** (admin over HTTPS) and
**WLED** (the LED strip, when `webui.wled_url` is set). The links follow whatever address you used to
open the page (LAN IP, hostname or Tailscale IP). Pi-hole's own certificate is issued for `pi.hole`, so
the browser warns once about HTTPS – confirm it.

From the internet the page is at `https://<name>.<tailnet>.ts.net` when the gateway is on. It asks for the
password first – see [operations](operations.md#opening-the-dashboard-to-the-internet-tailscale-funnel-tunnels).

The page is regenerated on start when it is an older RPIcore version, or on demand with **Systém ›
Přegenerovat portál**. A page you wrote yourself is never overwritten.
