# Web dashboard guide

The dashboard runs on port **8888**: `http://<pi-ip>:8888/rpicore`. It speaks Czech and English: the **CZ/EN** button at
the top right switches the language, and the choice is remembered in each browser. This guide uses the English labels.
All pictures show made-up data.

![Overview page with load, climate, feeder, camera and music](images/overview.webp)

**Contents:** [Signing in](#signing-in) · [Finding your way](#finding-your-way) · [Overview](#overview) ·
[Feeder](#feeder) · [Camera](#camera) · [Media](#media) · [Smart home](#smart-home) · [Automation](#automation) ·
[Google Cast](#google-cast) · [Network](#network) · [Storage](#storage) · [Tunnel](#tunnel) · [Monitor](#monitor) ·
[Development, Logs and Terminal](#development-logs-and-terminal) · [System](#system) · [Access](#access) ·
[Start page](#start-page)

Prefer the terminal? The [command line guide](cli.md) covers the same functions.

## Signing in

The first page asks for the dashboard password. It is `rpicore` after installing; change it right away under
**System › Security**. **Remember this device (30 days)** keeps you signed in on that browser, also after RPIcore
restarts. Changing the password signs out all the others.

Five wrong passwords lock the address for a minute. Other people can get their own access with limited rights, see
[Access](#access).

## Finding your way

- **Menu** on the left, in groups. The dot next to a module is green when it runs, grey when it is stopped and red when
  it failed to start.
- **Top bar**: a heartbeat dot with the Pi's time (green = the server answers), language, theme (system, light, dark) and
  sign-out.
- **Card at the top of a module page**: **Start / Stop / Restart**, and **Autostart**, which decides if the module starts
  together with RPIcore. A stopped module keeps its settings.
- **Show more** at the bottom of a card opens a list that was shortened to the height of its neighbours.

| Colour | Meaning |
|---|---|
| Green | running, in order |
| Amber | a warning, such as a high processor temperature |
| Red | an error |
| Blue | actions and the selected item |

On a phone the menu slides in from the left and the most used pages are in a bar at the bottom (at the left edge when
the phone is turned sideways). **System › Install as an app** puts the dashboard on the home screen.

<img src="images/phone-overview.webp" width="260" alt="Overview on a phone"> <img src="images/phone-camera.webp" width="260" alt="Camera on a phone">

## Overview

- **CPU, Temperature, RAM, Disk**: the present load of the Pi. The bars turn amber and red as values rise.
- **Climate**: temperature, humidity and pressure from a BME280 sensor, with the change over the last hour.
- **Feeder**: state, next and last feeding, **Feed now** (asks first).
- **Camera**: the latest picture, or the reason why there is none.
- **Media**: what is playing, with controls.

Cards of modules that don't run are hidden.

### Climate graphs

**Graphs** in the header of the Climate card shows three charts for the last **6 h**, **24 h** or **Other**, which is any
part of the stored history. Hover over a chart, or drag a finger along it, to read all three values at that moment.

![Climate graphs with the values of one moment and the two sliders](images/climate.webp)

With **Other** two sliders appear. The upper one moves the visible part in time and the arrows above it jump by half of
the visible part. **Length of the range** goes from 3 hours to everything. Long ranges show averages; a gap means that
nothing was measured then.

A point is saved every 5 minutes to `~/.local/share/rpicore/climate.csv` and kept for up to three years.

## Feeder

Closes a relay that turns the motor of a fish feeder. Wiring is in the [hardware guide](hardware.md).

![Feeder page with the status, the plan and the relay timing](images/feeder.webp)

- **Status card**: next and last feeding, how long one feeding takes, and **Feed now**.
- **Feeding plan**: automatic feeding on or off, and either
  - **The same every day**: a list of times, or
  - **Cycle of days**: every day of the cycle has its own times. A day without times means no feeding.
    **Set today as day 1** starts the cycle again today.
- **Feeding cycle**: how many times the relay closes in one feeding, for how long, and the pauses in between. The card
  computes how long it all takes.
- **Hardware**: the relay's pin (BCM 17 by default) and **Relay test (0.5 s)**.
- **Feeding history** and **Console**, the module's log.

A planned feeding runs at most once, even when RPIcore restarts in that minute. A feeding that was due while RPIcore
didn't run is not made up for: the history shows it as *missed* and the app sends a notification.

## Camera

Works with a USB webcam. The Pi Zero 2 W handles 640×480 comfortably.

![Live view with its buttons and motion detection](images/camera-live.webp)

### Live view

- **Away / Home**: *Away* means the camera watches. *Home* is privacy: the camera is off and sends no picture.
- **Full screen**, and zoom with **+** in the picture, a double click, two fingers or Ctrl + the mouse wheel. Drag to move
  around.
- **Listen** plays the camera's microphone. **Talk** is an intercom: hold the button and talk, or click it and talk until
  the next click. Your voice plays from a speaker connected to the Pi. Browsers only allow the microphone over `https`
  and on `localhost`, so at home talk from the app.
- **Snapshot**, **Save clip** (includes the seconds before you clicked) and **Record** (until you stop it).
- **Time in the picture** shows the date and time in the live picture, for everybody who watches. Admin only.

### Motion detection

- **Save a video clip on motion**: a clip starts some seconds before the motion and grows while it goes on.
- **Sensitivity**: higher reacts to smaller changes.
- **Delay between alerts**: the shortest time between two notifications.

**Detection zones › Edit** opens the picture. Choose **Watch** or **Ignore** and draw around a place in one stroke. Without
a *Watch* zone the whole picture is watched except the ignored places. Ignoring a TV or a window saves you from false
alarms.

![Drawing an ignored zone over the picture](images/zones.webp)

### Sound and picture

![Microphone, intercom speaker, focus, exposure and brightness](images/camera-sound.webp)

- **Camera microphone** and its sensitivity. Turn it down when the sound rattles.
- **Intercom speaker**: where the voice from **Talk** plays. It is independent of the output for music. *Automatic* prefers
  a connected Bluetooth speaker, then a USB sound card. **Test** plays a chime.
- **Picture**: focus and exposure (automatic or by hand), brightness, contrast, and the mains frequency (50 Hz in Europe),
  which prevents flicker under lamps. The camera reacts while you drag a slider.
- **Date and time in recordings** prints a small label into snapshots, clips and recordings. Motion detection still sees
  what is under it. Admin only.

### Recordings

![Day line, the player with motion marked in the picture, and a list of clips](images/camera-recordings.webp)

Pick a day, then a clip in the list or on the line of the day. Blue bars are recordings, dots below are snapshots. Zoom the
line with **+**, Ctrl + the mouse wheel or two fingers, and drag it.

- A clip plays with sound while it still downloads. When it ends, the next one starts. Going to an older clip twice in a
  row turns the direction round.
- **Show motion** marks what moved, with the zones and sensitivity set now. The bars under the slider show when.
- Click the picture to pause, press the arrows to skip 5 seconds, double-click to zoom. **Full screen** works too.
- **Download** offers the original or a smaller file. Both are MKV, which VLC plays. The Android app can make an MP4.
- **Delete** also deletes the clip's snapshot. It needs the right to delete recordings.

### Files and settings

![List of recordings with download and delete](images/camera-files.webp)

**Files** lists recordings and snapshots to download or delete. **Camera settings** below has the device, resolution, frame
rates, folders, automatic deletion after a number of days, and continuous recording.

> A resolution above 640×480 can freeze a Pi with little memory, so try it only when you can unplug the Pi. If the Pi
> restarts by itself within the first hour, or memory runs out, the camera goes back to 640×480 and says so.

## Media

Plays your own music, internet radio, Spotify and sound from a phone. Outputs and Spotify programs are explained in
[Audio and Spotify](audio-spotify.md).

![Player, queue, radio and library](images/media.webp)

- **Player**: controls, progress and volume. *Plays to* shows where the sound really goes. You can upload your own cover
  for a song from the library.
- **Queue**: songs that play next. Adding a song doesn't start playing, ▶ does.
- **Internet radio**: add a name and the address of the stream.
- **Library**: folders of the music on the Pi, with search. ▶ plays a song or a folder, **+** adds it to the queue.
  **Continue with the library** goes on when the queue ends, **Shuffle** mixes the order.

**Playback settings** unfolds the rest:

![Sound output, Bluetooth receiver and Spotify Connect](images/media-settings.webp)

- **Sound output**: a USB sound card (DAC), a Bluetooth speaker, or the system default.
- **Bluetooth receiver**: a phone plays to the Pi like to a Bluetooth speaker. **Pair a new phone** opens pairing for a while.
- **Spotify Connect**: the Pi appears as a device in the Spotify app. Its name, quality and the program that plays it.
- **MPD library**: the music folder. **Rescan** finds new songs.

## Smart home

![Sensor values, Home Assistant, MQTT and rules](images/smarthome.webp)

- **Home Assistant**: enter its address and a long-lived token, then the entities you want to see, one per line.
- **Local sensors**: DHT22 and BMP280 connected to the Pi.
- **MQTT**: publishes the values for other programs.
- **Rules**: an action when a value crosses a limit, such as a fan above 28 °C. It runs once when the condition starts to
  hold, and again only after it has stopped holding.

## Automation

### Rules

A rule says: **when** something happens, **then** do something.

![Editing a rule with two conditions, choosing an action from the list](images/rules.webp)

1. Give the rule a name, or start from one of the **Presets**.
2. **When**: pick a condition. **Add condition** adds more, and you choose if **All must be true** or **One is enough**.
3. **Then**: pick what to do. **Add action** adds more, they run one after another.

You don't have to remember any commands. Type a word, such as `radio`, and pick from the list, or open the whole list with
the arrow. The line under a field says in plain words what it means. An example value in the command is marked, so just
type your own over it.

The rule in the picture saves a clip only when something moves between 22:00 and 6:00. Click the pencil to change a rule.
A rule planned by time doesn't run again just because RPIcore restarted.

### Physical buttons

![A button by the door with several actions](images/buttons.webp)

A button wired to a pin can do something else on one, two and three presses and when held. Several buttons and rules may
share a pin if they are wired the same way.

**GPIO pins** at the top of the page sets which pins are outputs and inputs, and **GPIO test** switches one by hand. The pin
of the feeder's relay is refused everywhere here, so a mistake can't feed the fish.

## Google Cast

![Cast devices found on the network](images/cast.webp)

**Search** finds Chromecasts, TVs and Google speakers in your network. Each has volume, play and stop, and you can send it
an address of a video, music or radio.

## Network

![Pi-hole, WireGuard, hotspot and Wake-on-LAN](images/network.webp)

- **Pi-hole**: statistics, upstream DNS servers, **Update lists**, and **Pause 5 min** when a page doesn't work because of
  blocking. It needs the password of Pi-hole for the numbers.
- **WireGuard VPN**: reach your home network from outside. **New client** creates a configuration for a phone or a laptop.
  Its key is shown only once.
- **Wi-Fi hotspot**: needs a second network interface. RPIcore refuses to turn it on when it would cut the Pi off.
- **Wake-on-LAN**: save a computer's MAC address and wake it with one click.

## Storage

![Samba, shared folders and USB disks](images/storage.webp)

- **Samba**: shares folders with computers in your network. In Windows open `\\<pi-ip>`.
- **Samba users**: a folder that isn't public needs a user with a password.
- **Shared folders**: a public folder needs no password. Without **Allow writing** it is read only.
- **USB disks**: **Search**, then **Connect**. A disk is remembered by its own ID, so it comes back in any port. Use
  **Disconnect** before you unplug it.

## Tunnel

![Quick tunnel, sign-in, Cloudflare Tunnel and paths](images/tunnel.webp)

Publishes the dashboard or another service on the internet without touching the router. A **quick tunnel** needs no account,
but its address changes every time. A **Cloudflare Tunnel** uses your own domain. See
[Tunnel without router access](tunnel-no-router.md).

**Sign-in**: the tunnel asks for this name and password, in the browser's own window, before it lets anybody to a service
that has no sign-in of its own. The dashboard and the file server from *Development* ask by themselves. Without a name and
password the tunnel doesn't publish such a service and says why.

## Monitor

![Load limits, climate sensor and planned jobs](images/monitor.webp)

- **Smart throttle**: warns when the processor, memory or temperature goes over the limit. **Stop modules automatically**
  also turns off the most demanding ones; the feeder and the dashboard never.
- **Climate sensor**: address and the altitude used to convert the pressure to sea level.
- **Scheduled jobs**: a command every day at a time (`03:30`), every so many seconds (`*/300`), or once after the Pi starts
  (`boot`).

## Development, Logs and Terminal

- **Development**: a simple file server, scripts from `~/scripts`, and processes that keep running in the background.
  The browser asks for a name and password before it shows anything from the server, then the site works as without it.
  Set them in the same card. Until then the server shows only a message. The switch turns the sign-in off.
- **Logs**: what RPIcore writes, live. Filter by a word or show only errors.
- **Terminal**: runs a command on the Pi with administrator rights and prints the result. A command may take up to 60 s.

![Terminal with a command and its result](images/terminal.webp)

![Development page with the file server and scripts](images/development.webp)

## System

![Power controls, passwords, start page, fan and Tailscale](images/system.webp)

- **Controls**: restart or stop RPIcore, restart or power off the Pi. Each asks first. After **Power off** the Pi only
  starts when you unplug it and plug it back in.
- **Security**: change the password. When the [gateway](operations.md#opening-the-dashboard-to-the-internet-tailscale-funnel-tunnels)
  is on, **Which password** also offers *Access from the internet*, for the start page, Pi-hole and WLED.
- **Start page**: the address of your WLED strip. See [below](#start-page).
- **Fan** and **Tailscale** use the helper commands `rpifan` and `mytail`. Risky changes warn you first.
- **USB / DAC**: the state of a USB sound card and **Repair**. See
  [The DAC disappeared](audio-spotify.md#the-dac-disappeared).
- **Appearance** and **Information**: theme, address, uptime, versions.

## Access

Every device that opens the dashboard or the app is listed by its address. Give it a name and a role.

![Devices with their names and roles](images/devices.webp)

| Role | What it may do |
|---|---|
| **Viewer** | sees modules, the camera and recordings; changes and starts nothing |
| **Editor** | also changes settings and reads the logs, but starts, turns off and records nothing |
| **Admin** | everything, without a password at home and over Tailscale |
| **Default** | devices without a role yet; until you allow more, they only get the overview |
| **Custom** | permissions for this one device |

You can change what a role may do:

![Permissions of a role for every module](images/access.webp)

The table has a row for every module. **See** shows it, **Settings** allows changing its settings and **Control** allows
using it. So a *Viewer* can, for example, also change the settings of the camera only. Special permissions are below the
table. Changes apply right away, and **Restore defaults** takes them back.

- *Settings* doesn't include folders, pins, commands, VPN, the hotspot, Samba, the tunnel and development. Those run with
  administrator rights, so they need **Terminal and commands**.
- What a device may not do is grey with a *Read only* badge. Modules it may not see are missing from the menu.
- Set your own device as Admin first. Until somebody is, everybody who signs in may do everything. The last Admin can't
  lose the role.

## Start page

`http://<pi-ip>/` is a signpost to everything on the Pi:

![Start page with RPIcore, Pi-hole and WLED](images/start-page.webp)

It only shows what you have:

| Tile | Shown when |
|---|---|
| **RPIcore** | always |
| **Pi-hole** | Pi-hole is installed on the Pi |
| **WLED** | an address is set under **System › Start page** |

![Start page card in System](images/start-page-card.webp)

Type the address of the WLED controller, such as `192.168.1.60`, and **Save**. An empty field removes the tile. The Android
app uses the same address. From the terminal it is `rpicore portal wled 192.168.1.60`.

- The page is a file in `/var/www/html`, served by Pi-hole's web server. Without Pi-hole install any other one, such as
  `sudo apt install lighttpd`, and restart RPIcore.
- The links follow the address you opened the page with (IP, name or Tailscale).
- Pi-hole's own certificate is issued for `pi.hole`, so the browser warns once about HTTPS.
- **Create the page again** repairs a damaged page. When RPIcore starts, it updates only its own page, never one you wrote
  yourself.
- From the internet the page is at `https://<name>.<tailnet>.ts.net` when the gateway is on, and asks for a password first.
  See [operations](operations.md#opening-the-dashboard-to-the-internet-tailscale-funnel-tunnels).
