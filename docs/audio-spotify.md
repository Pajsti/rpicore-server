# Audio and Spotify

## How sound flows

```
MPD (library, radio, queue) ──┐
Spotify Connect engine ───────┼──► PipeWire ──► default sink ──► USB DAC  (or Bluetooth speaker)
Google Cast receiver ─────────┘
```

- **MPD** plays the library (`~/Music`), internet radio and the queue.
- **Spotify Connect** makes the Pi appear as a speaker called *RPIcore* in the Spotify app.
- **PipeWire** (as the desktop user) mixes everything and sends it to the default output.
- The media module picks the output on start: a Bluetooth speaker when one is configured, otherwise
  the USB DAC when `usb_dac.enabled` is on, otherwise the default card. *Hraje do:* in the player shows
  the real output.

## Volume

The dashboard volume (0–100 %) is stored in `media.volume` and applied in two places:

1. MPD's volume, and
2. the **USB DAC's own hardware mixer** (for the Unitek adapter the control is called `Speaker`), so
   Spotify and Cast follow the same slider.

After a restart the DAC can come up at an older, lower level, and WirePlumber may restore its own saved
level a moment later. The media module therefore writes the saved volume to the DAC again 2, 17 and
62 seconds after it starts. If the sound is still too quiet, move the slider once.

Bluetooth speakers keep their own volume (`bluetooth.volume`), restored when the speaker connects.

## Spotify Connect engines

Choose the engine in **Média › Nastavení přehrávání › Program pro Spotify Connect**. Switching restarts
only Spotify (about 5 s); in the Spotify app pick *RPIcore* again afterwards.

| Engine | What it is | Notes |
|---|---|---|
| **librespot** (official) | open-source Spotify Connect client, installed by the raspotify package | Bitrate 96 / 160 / 320 kbps in *Datový tok (librespot)*. No crossfade or Mix transitions. |
| **Mix** (unofficial) | a librespot fork with Spotify Mix transitions (`extras/librespot-mix`) | Experimental. On a Pi Zero 2 W the time-stretching struggles: the first transition plays, later ones stutter. Transition mode: mixed playlists only / all / none. |
| **Spotify Soloist** | Spotify's own headless client | Needs Premium and a personal API key. Quality is chosen in the Spotify app (up to Lossless). Recommended. |

### Setting up Spotify Soloist

1. On a computer, open developer.spotify.com › Dashboard › **Spotify Soloist API Key** (Premium
   account) and create a key.
2. In the dashboard, under **Program pro Spotify Connect**, click **Stáhnout Soloist** (downloads the
   current build onto the Pi) and paste the key into **Uložit klíč**.
3. Select **Spotify Soloist** and click **Přepnout**.
4. In the Spotify app pick *RPIcore*.

Things to know:

- The key is stored by Soloist itself in its data folder (readable only by root). It is never on the
  command line and not in `config.yaml`.
- **Soloist builds expire after 90 days.** The dashboard shows the remaining days; when a build
  expires RPIcore stops restarting it and says so. **Aktualizovat Soloist** downloads a fresh build.
- Soloist would start at 40 % volume; RPIcore remembers its last volume and starts it with that.
- What is playing (title, artists, album, cover, position) is read from Soloist's local WebSocket and
  shown in the dashboard, the apps and the watch. The cover comes from Spotify's image server
  (`https://i.scdn.co/…`).
- **Remote control (Soloist only):** while Soloist plays, the dashboard, the phone app (screen, widget,
  and the notification if *Zobrazovat i při Spotify Connect* is on) and the watch control it like the
  Spotify app: play/pause, previous/next, seek, shuffle, repeat (off → playlist → track) and the
  Spotify queue (read-only). Commands go through the same local WebSocket
  (`rpicore call media spotify_control next`, actions `play|pause|toggle|next|prev|seek <s>|shuffle
  <bool>|repeat off|context|track|volume <0–100>`). Soloist must be logged in, i.e. picked in the
  Spotify app at least once since it started. librespot has no such API, so with it the controls stay
  in the Spotify app.
- **Two volume sliders:** *DAC* is the RPIcore volume (USB DAC hardware mixer, same as for MPD);
  *Spotify* is Soloist's own volume, the one the Spotify app's slider moves.
- **Lossless on a Pi Zero 2 W**: lossless tracks are 25–40 MB and Soloist caches them on the SD card.
  On a slow card this stalls playback when changing songs. Use a fast A1/A2 card, or choose
  *Velmi vysoká* (320 kbps) in the Spotify app.

## The DAC disappeared

Symptoms: no sound, *Hraje do:* names another device, or the dashboard says the DAC is missing.

**From the dashboard**: **Systém › USB / DAC** shows one of these states:

| State | Meaning | What to do |
|---|---|---|
| *DAC je připojený a funguje* | everything is fine | nothing |
| *chybí zvuková karta* | the DAC is on USB but its sound card is gone | click **Opravit** – reloads the driver and restarts the media module, no Pi restart |
| *na USB není žádný DAC* | the Pi does not see the device at all | unplug the connector and push it back in firmly; if that does not help, restart the Pi |
| *probíhá krmení* | a feeding is running | try again in a minute |

**From SSH**: `reset_usb` (asks for sudo itself).

```bash
reset_usb            # check and fix what can be fixed; restarts the Pi only after you confirm
reset_usb --check    # print the state only (exit 0 ok, 1 card missing, 2 no device, 3 feeding)
reset_usb --yes      # restart the Pi without asking when it is the only fix
```

Why a Pi restart is sometimes the only fix: on the Pi Zero 2 W, when the kernel gives up on the USB
port (`error -71`, "disabled by hub (EMI?)" – typically a contact jittering while plugging in), no
software reset brings it back. Plug the connector in with one firm push.

## Bluetooth speaker

**Média › Nastavení přehrávání › Bluetooth**: scan, pair, connect, disconnect. With PipeWire the music
goes to the speaker while it is connected and back to the DAC when it disconnects.

## Bluetooth receiver (phone → Pi)

The Pi can also act as a Bluetooth speaker itself: a phone connects to it and plays through the USB DAC,
next to Spotify Connect. **Média › Nastavení přehrávání › Bluetooth přijímač** (also in the app):

1. Turn on *Telefon → RPIcore přes Bluetooth*. The name phones see is *Název pro telefony*
   (default `RPIcore`, set as the Bluetooth adapter's alias).
2. Click *Spárovat nový telefon*: the Pi is visible and pairable for 3 minutes. Pick it in the
   phone's Bluetooth settings and confirm the code. The phone is trusted and reconnects later by itself.
3. Play anything on the phone. MPD pauses when the phone starts; the dashboard shows the phone's
   track (AVRCP) and the phone controls playback and volume.

**The speaker has priority.** The Pi Zero 2 W has one radio for Wi-Fi and Bluetooth, so receiving
from a phone and sending to a speaker at once would stutter. While the paired speaker is connected
the receiver is off: phones are disconnected and blocked (so they stop retrying), and unblocked when
the speaker disconnects. Pairing a new phone is refused while the speaker is connected.

How it works: WirePlumber registers the A2DP sink (config fragment
`~/.config/wireplumber/wireplumber.conf.d/60-rpicore-bluetooth.conf`, written by the media module:
A2DP roles only, so phone calls are never routed to the Pi; the phone's stream is a playback stream
linked to the default sink). The pairing agent is a `bluetoothctl --agent DisplayYesNo` session that
rpicore keeps on a pseudo-terminal and answers itself: it confirms pairing only while the window is
open. (`bt-agent -d` from bluez-tools does not work for this: its daemon never answers BlueZ.)
CLI: `rpicore call media bt_receiver_set true`, `bt_receiver_pair`, `bt_receiver_status`,
`bt_receiver_forget AA:BB:…`.
