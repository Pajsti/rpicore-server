# Command line guide

Everything the dashboard can do also works from the terminal: over SSH, in scripts and in cron. The commands talk
to the running service, so they need no `sudo` and changes show up in the dashboard and the app right away.

```bash
rpicore                      # overview: load, climate, feeder, music, modules
rpicore -h                   # all commands in groups
rpicore camera -h            # what one part can do; -h works at every level
rpicore media                # a group without a command prints its state
```

> The command line speaks Czech. This guide explains every command in English; command names and options are the
> same words you type.

- [Changing settings](#changing-settings) · [Server and modules](#server-and-modules)
- [Feeder](#feeder) · [Camera](#camera) · [Music](#music) · [Climate](#climate)
- [Rules, buttons, pins and jobs](#rules-buttons-pins-and-jobs) · [Smart home](#smart-home) · [Google Cast](#google-cast)
- [Disks and shared folders](#disks-and-shared-folders) · [Pi-hole, VPN and Wake-on-LAN](#pi-hole-vpn-and-wake-on-lan) ·
  [Access from the internet](#access-from-the-internet)
- [Devices, passwords and the start page](#devices-passwords-and-the-start-page) · [Raspberry Pi](#raspberry-pi) ·
  [Scripts and development](#scripts-and-development) · [Tips](#tips)

## Changing settings

`rpicore config` opens a menu of all modules and their settings. Move with the arrows, Enter opens or changes an item,
start typing to search, Esc goes back.

```text
$ rpicore config
⬡ Nastavení modulů

 Hledat: ▏
 ❯ automation  běží
   camera      běží
   fishfeeder  běží
   media       běží
   network     běží
   tunnel
   webui       běží

↑↓ výběr  Enter potvrdit  psaní hledá  Esc zpět
```

Each setting has a description and shows its present value. Yes/no settings and settings with a fixed set of values
are picked from a list, the rest is typed. A wrong value is refused with an explanation.

```text
⬡ Nastavení › camera › Snímků za sekundu v záznamu

  Teď: 30
  Enter = beze změny

  Nová hodnota: ▏

Enter potvrdit  Esc zpět
```

Nothing is saved until you leave the module and confirm. If a change needs a restart of the module, the menu offers it.
Passwords and keys are shown as dots. Lists that have their own command (rules, buttons, shares, jobs…) show its name.

Without the menu, for scripts:

| Command | What it does |
|---|---|
| `rpicore config camera` | menu of one module |
| `rpicore config camera --list` | print its settings, `--json` for other programs |
| `rpicore config camera fps` | print one value |
| `rpicore config camera fps 25` | change it |
| `rpicore config utility climate.altitude_m 250` | nested settings use dots |

## Server and modules

| Command | What it does |
|---|---|
| `rpicore status [MODULE]` | overview, or the details of one module; `--json` |
| `rpicore list` | modules with their state and description |
| `rpicore monitor` | live overview, Ctrl+C ends it |
| `rpicore start\|stop\|restart MODULE…` | one or more modules at once |
| `rpicore enable\|disable MODULE…` | start and turn autostart on / stop and turn it off |
| `rpicore autostart MODULE on\|off` | autostart only, without starting or stopping |
| `rpicore logs [-f] [-n 100] [-m camera]` | log; `-f` follows it, `-m` shows one module |
| `rpicore events [camera feeder…]` | events as they happen (motion, feeding, music); `--json` |
| `rpicore service [status\|restart\|stop\|start]` | the whole RPIcore service through systemd |

## Feeder

| Command | What it does |
|---|---|
| `rpicore feed` | state, next and last feeding, plan |
| `rpicore feed now` | feed now (asks first), `rpicore feed stop` interrupts it |
| `rpicore feed times 07:15 19:00` | set the times for every day; without times prints them |
| `rpicore feed schedule on\|off` | automatic feeding |
| `rpicore feed history [-n 20]` | past feedings |
| `rpicore feed test [--ms 500]` | close the relay briefly to check the wiring |

A cycle of several days is set in the dashboard. `feed times` warns before it replaces one.

## Camera

| Command | What it does |
|---|---|
| `rpicore camera` | mode, recording, motion detection, microphone |
| `rpicore camera home\|away\|toggle` | *home* = privacy, no picture; *away* = the camera watches |
| `rpicore camera snapshot [-o photo.jpg]` | take a picture, `-o` also saves it here |
| `rpicore camera clip` | save a clip including the last seconds before |
| `rpicore camera record start\|stop` | manual recording |
| `rpicore camera motion on\|off` | motion detection |
| `rpicore camera picture` | brightness, contrast, focus…; `picture brightness 20` changes one, `--try` doesn't save it |
| `rpicore camera files list [-s]` | newest recordings, `-s` snapshots |
| `rpicore camera files get 1` | download by number or name; `rm` deletes |
| `rpicore camera speakers` | speakers for the intercom; `speakers use auto`, `speakers test` |

## Music

| Command | What it does |
|---|---|
| `rpicore media` | what is playing |
| `rpicore media play\|pause\|stop\|next\|prev` | controls |
| `rpicore media play "Evening Harbour"` | play a song or a folder of the library, `/` = everything |
| `rpicore media vol 40` | volume; `seek 1:30` jumps in the song |
| `rpicore media repeat\|random\|autoplay on\|off` | *autoplay* goes on with the library after the queue |
| `rpicore media browse [FOLDER]` | look into the library, `update` finds new songs |
| `rpicore media playlists [NAME]` | list playlists or play one |
| `rpicore media queue` | the queue; `add PATH`, `play NUMBER`, `rm NUMBER`, `clear` |
| `rpicore media radio` | stations; `play NAME`, `add NAME URL`, `rm NAME` |
| `rpicore media output [dac\|bluetooth\|default]` | where the music plays, `cards` lists the sound cards |
| `rpicore media bt scan` | find Bluetooth speakers; `pair MAC`, `connect`, `disconnect`, `status` |
| `rpicore media spotify` | state of Spotify Connect; `engine [official\|mix\|soloist]`, `control pause` |

## Climate

```text
$ rpicore climate history -H 3 -n 10
  KDY         TEPLOTA  VLHKOST  TLAK
  dnes 20:09  21,5 °C  38 %     972,9 hPa
  dnes 20:29  21,4 °C  38 %     972,9 hPa
  …
```

| Command | What it does |
|---|---|
| `rpicore climate [--json]` | temperature, humidity and pressure now |
| `rpicore climate history` | the last 24 hours; `-H 72` changes the length, `--all` is everything stored |
| `rpicore climate history --all --csv > climate.csv` | for a spreadsheet |

## Rules, buttons, pins and jobs

`rpicore rule commands [WORD]` lists the conditions and actions that rules, buttons and jobs understand:

```bash
rpicore rule commands klip                        # search by a Czech word or by a part of the command (camera)
rpicore rule add "Clip at night" --if event:camera.motion --if between:22:00-06:00 --then camera:clip
rpicore rule add "Morning radio" --if time:07:00 --if day:mon-fri \
                 --then "module:media:play_radio:Radio Paradise"
```

| Command | What it does |
|---|---|
| `rpicore rule` | list; `on`, `off`, `rm` take the number or the name |
| `rpicore rule add NAME --if … --then …` | several `--if` must all hold, with `--any` one is enough; `--then` run one after another |
| `rpicore rule edit NAME …` | change only what you give |
| `rpicore button add "Door" 21 --single camera:toggle --hold camera:clip` | a button on a pin: `--single`, `--double`, `--triple`, `--hold` |
| `rpicore gpio 24 [on\|off]` | read or switch a pin (BCM number). The feeder's pin is refused |
| `rpicore job add "Backup" 03:30 "bash ~/scripts/backup.sh"` | a planned command: `07:30` daily, `*/600` every 600 s, `boot` after start |
| `rpicore job` | list; `on`, `off`, `rm` |

## Smart home

| Command | What it does |
|---|---|
| `rpicore home` | the latest values of sensors and watched entities |
| `rpicore home list [WORD]` | entities in Home Assistant; `state ENTITY` prints one |
| `rpicore home on\|off\|toggle light.living_room` | switch an entity |
| `rpicore home mqtt TOPIC PAYLOAD [--retain]` | send an MQTT message |
| `rpicore home rule add "Too hot" sensor.temperature ">" 28 ha:switch/turn_on/switch.fan` | a rule on a value; `rule`, `rule rm` |

## Google Cast

`rpicore cast` lists devices and `cast scan` searches again. Then `cast play|pause|stop|quit DEVICE`,
`cast vol DEVICE 30`, `cast url DEVICE https://… [--type audio/mpeg]`, `cast youtube DEVICE ADDRESS`
and `cast camera DEVICE`.

## Disks and shared folders

| Command | What it does |
|---|---|
| `rpicore storage` | space on the card and connected disks |
| `rpicore storage mount /dev/sda1 [--auto]` | connect a disk, `--auto` also after every start; `unmount` before unplugging |
| `rpicore storage automount /dev/sda1 on\|off` | connect that disk after every start |
| `rpicore storage share add movies /mnt/rpicore/sda1 -u anna` | share a folder; `--read-only`, `--public` (no password) |
| `rpicore storage share` / `share rm NAME` | list / stop sharing, files stay |
| `rpicore storage user add anna` | a user, or a new password for one; the password is asked for, never typed in the command |

## Pi-hole, VPN and Wake-on-LAN

| Command | What it does |
|---|---|
| `rpicore network pihole` | state and today's numbers |
| `rpicore network pihole pause 5` | stop blocking for 5 minutes, `0` = until `enable` |
| `rpicore network pihole block\|allow example.com [--remove]` | one domain; `gravity` updates the lists |
| `rpicore network pihole upstream 1.1.1.1 9.9.9.9` | upstream DNS servers |
| `rpicore network vpn add Laptop -o laptop.conf` | a WireGuard client; its key is shown only once |
| `rpicore network wol add "Gaming PC" AA:BB:CC:DD:EE:FF` | remember a computer, `wol wake "Gaming PC"` wakes it |

## Access from the internet

| Command | What it does |
|---|---|
| `rpicore tailscale` | what is on; `funnel`, `lan`, `exit` take `on\|off` |
| `rpicore tunnel quick 8888` | a temporary public address without an account; `rpicore stop tunnel` ends it |
| `rpicore tunnel login NAME` | name and password the tunnel asks for in front of services without a login of their own |
| `rpicore tunnel cloudflare login` | then `create NAME`, `dns HOST`, `list`, `delete NAME` |
| `rpicore tunnel route add panel / 8888` | publish a service through your Cloudflare tunnel |

Read [Opening the dashboard to the internet](operations.md#opening-the-dashboard-to-the-internet-tailscale-funnel-tunnels)
first. The commands ask before they make anything public.

## Devices, passwords and the start page

| Command | What it does |
|---|---|
| `rpicore access` | devices with their role |
| `rpicore access set 192.168.1.20 editor` | role: `admin`, `editor`, `read`, `default`; `label` names a device, `rm` forgets it |
| `rpicore access roles read --allow config:camera` | what a role may do; `--deny`, `--reset` |
| `rpicore access mode devices\|password\|open` | roles by device / the password is enough / no password |
| `rpicore password [--gateway]` | change the RPIcore password, or the one for access from the internet |
| `rpicore portal` | what the start page shows and why |
| `rpicore portal wled 192.168.1.60` | address of the LED strip, `none` removes it |
| `rpicore portal update` | create the start page again |

## Raspberry Pi

`rpicore system` shows the state, `system fan [on|off]` the fan, `system usb [--reset]` checks the USB sound card and
loads it again. `system reboot` and `system poweroff` ask first. After `poweroff` the Pi only starts when you unplug it
and plug it back in.

## Scripts and development

| Command | What it does |
|---|---|
| `rpicore shell` | interactive mode: commands without `rpicore`, Tab completes, arrows = history |
| `rpicore call MODULE` | methods of a module; `rpicore call media set_volume 40` calls one |
| `rpicore run script.py` | run a Python script with a ready `rpicore` client |
| `rpicore dev login NAME` | name and password for the web server of the `dev` module |
| `rpicore dev scripts` / `dev script backup.py` | scripts in the folder on the Pi |
| `rpicore dev start NAME "COMMAND"` | run a process in the background; `ps`, `output NAME`, `stop NAME` |
| `rpicore dev kv KEY VALUE` | remember a value between scripts |

## Tips

- **Risky commands ask first** (feeding, deleting, power, publishing). In a script add `-y`.
- **From another computer**: `rpicore --url http://192.168.1.50:8888 status`. It asks for the password, or reads it from
  the variable `RPICORE_PASSWORD`.
- **For other programs**: `status`, `config`, `climate`, `events` and `feed history` print JSON with `--json`.
- **"Modul … neběží"** means the module isn't running; the message says how to start it.
- A command that fails ends with a code other than 0, so `rpicore … && …` works as you'd expect.
