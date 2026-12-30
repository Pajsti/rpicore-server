# HTTP API

Everything the dashboard and the apps do goes through this API on port **8888**. Requests and
responses are JSON; responses carry `"ok": true|false` and, on failure, `"error"`.

## Authentication

| Method | How |
|---|---|
| Session cookie | `POST /api/login` with `{"password": "…", "remember": true}` sets the `rpicore_sess` cookie (30 days with `remember`, otherwise for the browser session). `POST /api/logout` ends it. Failed logins are rate-limited. |
| Access list (ACL) | In ACL mode a device has the permissions of its role, looked up by its IP address; an *Admin* on the LAN or Tailscale needs no password. Managed on the **Access** page / `/api/acl*`. |
| Local CLI token | On the Pi, the service writes a token to `/run/rpicore/cli.json` (readable by root and the service group). Send it as the `X-RPIcore-CLI` header; it has every permission. The `rpicore` command uses this. |

Without a valid session, API calls answer `401 {"ok": false, "error": "unauthorized"}`; a missing
permission answers `403` with `"perm"` naming it.

### Permissions

| Permission | Allows |
|---|---|
| `read` | see modules, their state, history and settings (passwords and keys stay hidden) |
| `config` | change settings, automation rules and saved Wake-on-LAN devices |
| `modules` | control modules: start and stop them, play music, pause Pi-hole, wake a device, … |
| `view_stream`, `talk`, `recording`, `snapshot`, `motion` | camera: picture and sound, intercom, recording and clips, snapshots, *Home / Away* |
| `files_view`, `files` | view and download recordings and snapshots; delete them |
| `feeder`, `cast` | feeding and the feeding plan; Google Cast |
| `logs` | logs |
| `system` | restart or stop RPIcore and the Pi, fan, Tailscale switches, USB sound card |
| `console` | terminal and everything that can run a command as root |
| `admin` | access list, passwords, settings of the dashboard, the date and time in the camera's picture |

`read`, `config` and `modules` can also be given for one module: `config:camera`. Some permissions contain others:
`config` and `modules` include `read`, `files` includes `files_view`, `console` includes `logs` and `system`.
`GET /api/status` lists what the client has in `perms` (with the included ones) and its `role`.

`config` doesn't cover settings that decide what the Pi does as root or what it opens to the network: folders, GPIO
pins, programs and commands, VPN, hotspot, shares, tunnels and the `dev` module need `console`, and so does every
setting missing from `_KEYS` in `webui/rights.py`. A field sent back unchanged needs nothing. A rule may only contain
actions that its author may do by hand.

| Role | Permissions until an admin changes them |
|---|---|
| `admin` | all; `admin` can't be taken away |
| `editor` | `read`, `config`, `view_stream`, `files_view`, `logs` |
| `read` | `read`, `view_stream`, `files_view` |
| `default` | none, only the overview; for devices nobody has given a role |
| `custom` | a list of the device's own |

Until the first device gets the *Admin* role, everybody who signs in has all permissions. In the mode *Password only*
(`login_only`) it is always so.

## Public endpoints (no sign-in)

| Path | Returns |
|---|---|
| `GET /login` | sign-in page |
| `GET /favicon.ico`, `/icon-192.png`, `/icon-512.png`, `/apple-touch-icon.png` | app icons (PNG) |
| `GET /manifest.webmanifest`, `/sw.js` | installable-app manifest and service worker |

## Status and events

| Path | Description |
|---|---|
| `GET /api/status` | host info, system stats, module states, media now-playing, feeder and camera summary – what the overview polls. Times in the API are the server's local time; `host.tz` and `host.utc_offset` (seconds) say which zone that is. `camera.problem` says why there is no picture, `null` = all right. `wled_url` is the address of the LED strip (empty = none), `pihole` says if Pi-hole is installed, `portal` says if RPIcore's own start page is in place |
| `GET /api/events/stream` | Server-Sent Events: feeding, motion, module and media events. Resume with `Last-Event-ID` or `?since=` (numbers keep growing over restarts); filter with `?types=a,b` |
| `GET /api/logs`, `GET /api/logs/stream` | recent log lines, live log stream (`logs`) |

## Calling module methods

```http
POST /api/call
{"module": "fishfeeder", "method": "get_state", "args": [], "kwargs": {}}
→ {"ok": true, "result": …}
```

The permission depends on the method: reading needs `read` for the module, everyday control `modules`, rules and
other stored things `config`; the camera, feeder and Google Cast also have their own (`save_clip` → `recording`,
`feed_now` → `feeder`, …). Everything that can run a command, publish a port, mount a drive or create an account
(cron jobs, physical buttons, shares, tunnels, the whole `dev` module) needs `console`; so does any method missing
from the `_CALLS` table in `webui/rights.py`, so add new methods there. `GET /api/module/methods?module=<name>` lists a module's methods.

Frequently used methods:

| Module | Methods |
|---|---|
| `fishfeeder` | `get_state`, `feed_now`, `stop_feeding`, `get_history`, `get_log`, `set_schedule`, `set_params`, `test_relay` |
| `camera` | `get_status_info`, `get_mode`, `set_mode`, `toggle_mode`, `take_snapshot`, `save_clip`, `clip_status`, `start_recording`, `stop_recording`, `camera_controls`, `set_controls({"exposure": 200}, save)`, `apply_controls`, `speakers` (what the intercom can play on: `device` = the chosen one, empty for `automatic`, and `speakers` with `id`, `name`, `kind`, `connected`), `speaker_test` (plays a chime, returns the speaker's name) |
| `media` | `playback_status`, `current_song`, `current_sink`, `set_volume`, `play_radio`, `play_file`, `queue_list`, `queue_add`, `browse`, `update_library`, `spotify_state`, `spotify_control`, `spotify_queue`, `spotify_engines`, `set_spotify_engine`, `soloist_install`, `set_soloist_key`, `bt_scan`, `bt_connect`, `set_cover`, `remove_cover` |
| `utility` | `get_climate`, `get_climate_history` (24 h), `climate_range(start, end, points)` (any part of the stored history, times in Unix seconds), `get_stats`, `get_history`, `get_throttle_advice`, `list_jobs`, `add_job` |
| `storage` | `list_shares`, `add_share`, `list_smb_users`, `add_smb_user`, `scan_usb_drives`, `mount_drive` |
| `network` | `pihole_status`, `pihole_enable`, `pihole_disable`, `pihole_gravity_update`, `generate_vpn_peer` |
| `automation` | `list_rules`, `add_rule(name, trigger, action, match)`, `update_rule(id, name, trigger, action, match)`, `remove_rule`, `toggle_rule`, `rule_commands`, `list_switches`, `gpio_read`, `gpio_write` |

`trigger` and `action` of an automation rule are one text or a list of texts. With `match="all"` (the default) every
condition has to hold, `"any"` = one is enough; the actions run one after another. `rule_commands` returns what a rule
editor can offer: `{"conditions": [{"group", "cmd", "name", …}], "actions": […]}`. A part of `cmd` in braces
(`time:{7:00}`) is an example to replace.

## Modules and server

| Path | Body | Permission |
|---|---|---|
| `POST /api/module` | `{"module": "camera", "action": "start\|stop\|restart\|enable\|disable\|autostart_on\|autostart_off"}` | `modules` |
| `GET/POST /api/config/<module>` | read (`read`) / merge settings (`{"motion.sensitivity": 40}` style keys; motion zones: `{"motion.zones": [{"mode": "watch\|ignore", "points": [[x, y], …]}]}`, x/y 0–1). When one value can't work (a number out of its limits, a port the dashboard uses, …), it answers with an `error` and stores nothing. A module that never ran returns only what is stored; `?full=1` adds the defaults | `config` |
| `POST /api/server` | `{"action": "restart\|shutdown"}` – restart or stop RPIcore | `system` |
| `POST /api/password` | `{"old","new","target"}`: change the password; `target` is `rpicore` (default) or `gateway` (empty `new` = the same as RPIcore). `old` is always the RPIcore password | `admin` |
| `POST /api/portal/update` | rewrite the start page on port 80 | `config` |

## System actions: `POST /api/system`

Fixed commands only – no free shell. Permission: `system`.

| `action` | Effect |
|---|---|
| `reboot`, `poweroff` | restart / power off the Pi |
| `fan`, `fan_on`, `fan_off` | fan state, or switch it (`rpifan`) |
| `mytail`, `mytail_set` | Tailscale state, or set Funnel / LAN access / Exit node (`mytail`) |
| `usb` | USB DAC state via `reset_usb --check`: `state` is `ok`, `card_missing`, `no_device`, `feeding` or `error` |
| `usb_reset` | `reset_usb --no-reboot`: reload the DAC driver; `fixed: true` when it worked. Never restarts the Pi |

## Camera, files, media

| Path | Description |
|---|---|
| `GET /rpicore/videostream` | live stream page; `/rpicore/videostream/mjpeg` the MJPEG stream (`view_stream`); `?q=low` = about a quarter of the data |
| `GET /rpicore/snapshot` | the latest snapshot (`view_stream`) |
| `POST /api/camera/mode` | `{"mode": "home\|away\|toggle"}` (`motion`) |
| `POST /api/camera/snapshot`, `/api/camera/record/start`, `/record/stop` | snapshot (`snapshot`), manual recording (`recording`) |
| `POST /api/camera/talk?s=<id>` | intercom (`talk`): a piece of a voice for the speaker by the camera. The body is raw sound, signed 16-bit little-endian, 16 kHz, mono, at most 96,000 bytes; send the next piece when the answer to the previous one is here, and the last one with `&end=1`. `id` is new for every press of the button (8–64 letters, digits, `-`, `_`). `ready` in the answer says whether the speaker plays already; a Bluetooth one may need several seconds to connect. One voice plays at a time |
| `GET /api/files?folder=<folder>` | file list (`files_view`; a clip is named after the moment it was triggered and starts 15 s before it, any other time is in the name: `_pre30`); `GET /api/files/download?path=…` (`&inline=1` to view, `&q=low` sends a recording in lower quality, without `Content-Length` and ending with the bytes `EC 8B "rpicore-end"`), `POST /api/files/delete` (`files`) |
| `GET /api/media/cover?file=<path>` | the cover of a library song, uploaded or embedded (`read:media`) |
| `POST /api/wol`, `GET/POST /api/wol/devices` | Wake-on-LAN: wake a device (`modules:network`), read (`read:network`) or save (`config:network`) the list |

## Other

| Path | Description |
|---|---|
| `POST /api/shell` | `{"cmd": "…", "timeout": 60}` → `stdout`, `stderr`, `exit_code` (`console`) – the dashboard terminal. A command that runs longer than `timeout` seconds (1–900) is ended |
| `GET /api/acl` | devices (`entries`), `roles` with their permissions (`changed` = no longer the original ones), `scopes` (which of `read`, `config`, `modules` each module has), `meta` (mode, role for new devices) |
| `POST /api/acl/role` | `{"role": "read", "perms": ["read", "config:camera"]}`: what a role may do; `null` restores the original permissions |
| `POST /api/acl/set` | `{"ip": "…", "role": "editor"}`; with `"role": "custom"` also `perms`. The last admin can't lose the role |
| `POST /api/acl/label`, `/delete`, `/meta` | name a device, forget it, set the mode and the role for new devices. All of `/api/acl*` needs `admin` |

## Examples

```bash
# on the Pi, with the CLI token
T=$(sudo python3 -c 'import json;print(json.load(open("/run/rpicore/cli.json"))["token"])')
curl -s -H "X-RPIcore-CLI: $T" -H 'Content-Type: application/json' \
     -d '{"module":"utility","method":"get_climate"}' http://127.0.0.1:8888/api/call

# from another computer, with a session
curl -s -c jar -H 'Content-Type: application/json' -d '{"password":"…"}' http://<pi-ip>:8888/api/login
curl -s -b jar http://<pi-ip>:8888/api/status
```

Never put the password or the CLI token into scripts you share or commit.
