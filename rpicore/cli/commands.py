"""
Příkazy pro jednotlivé části RPIcore (krmítko, kamera, hudba, disky, síť…).

Každý příkaz jen zavolá běžící službu, stejně jako panel a appka. Skupina bez dalšího příkazu
vypíše stav (`rpicore media`), `-h` u kterékoli úrovně vypíše, co umí.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.parse
from pathlib import Path

import click

from rpicore.cli.client import CliError
from rpicore.cli.parser import (Group, _client, _dim, _dur, _err, _mmss, _num, _ok, _parse_value, _print_result, _redact,
                                _render_overview, _when, cli)

_yes = click.option("-y", "--yes", is_flag=True, help="Neptat se na potvrzení.")
_json = click.option("--json", "as_json", is_flag=True, help="Výstup jako JSON.")
_ctx = click.pass_context
ON_OFF = click.Choice(["on", "off"])


# ── společné ──────────────────────────────────────────────────────────────────

def _group(parent, name: str, help_: str, default=None):
    """A group of commands; without a command it runs *default*(ctx), or shows the help."""
    @parent.group(name, cls=Group, invoke_without_command=default is not None, help=help_)
    @_ctx
    def grp(ctx):
        if ctx.invoked_subcommand is None and default:
            default(ctx)
    return grp


def _simple(group, name: str, module: str, method: str, said: str, help_: str, ask: str = "", timeout: float = 120):
    """A command without arguments that calls one method."""
    def run(ctx, yes=False):
        if ask and not yes and not click.confirm(ask):
            return
        _client(ctx).call(module, method, timeout=timeout)
        _ok(said)
    group.command(name, help=help_)(_ctx(_yes(run) if ask else run))


def _sure(question: str, yes: bool) -> None:
    if not yes:
        click.confirm(question, abort=True)


def _table(rows: list[list], heads: list[str] | None = None, empty: str = "Nic tu není.") -> None:
    if not rows:
        click.echo(f"  {empty}")
        return
    cells = [[click.unstyle(str(c if c not in (None, "") else "—")) for c in r] for r in rows]
    width = [min(90, max(len(r[i]) for r in cells + ([heads] if heads else []))) for i in range(len(cells[0]))]
    if heads:
        click.echo(_dim("  " + "  ".join(h.upper().ljust(w) for h, w in zip(heads, width)).rstrip()))
    for raw, r in zip(rows, cells):
        line = "  ".join(str(c if c not in (None, "") else "—") + " " * max(0, w - len(p)) for c, p, w in zip(raw, r, width))
        click.echo("  " + line.rstrip())


def _onoff(v) -> str:
    return click.style("zapnuto", fg="green") if v else click.style("vypnuto", fg="yellow")


def _size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "kB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "kB") else f"{_num(n)} {unit}"
        n /= 1000
    return ""


def _find(items: list[dict], what: str, *keys: str, kind: str = "Položka") -> dict:
    """One item by its number in the listing (1 = first), id or name."""
    if what.isdigit() and 1 <= int(what) <= len(items):
        return items[int(what) - 1]
    for test in (lambda v: v == what, lambda v: v.lower() == what.lower(), lambda v: v.lower().startswith(what.lower())):
        hits = [i for i in items if any(test(str(i.get(k, ""))) for k in keys)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise CliError(f"„{what}“ odpovídá víc položkám, zadej číslo ze seznamu.")
    raise CliError(f"{kind} „{what}“ tu není.")


def _post(ctx, path: str, body: dict, timeout: float = 60) -> dict:
    c = _client(ctx)
    return c._ok(c.post(path, body, timeout=timeout), path)


def _system(ctx, action: str, **more) -> dict:
    return _post(ctx, "/api/system", {"action": action, **more}, timeout=90)


def _new_password(text: str) -> str:
    return click.prompt(text, hide_input=True, confirmation_prompt="Ještě jednou")


# ── krmítko ───────────────────────────────────────────────────────────────────

def _feed_status(ctx) -> None:
    s = _client(ctx).call("fishfeeder", "get_state")
    click.echo(f"  Stav        {'krmí' if s.get('feeding') else 'připraveno'}")
    click.echo(f"  Další       {_when(s.get('next_feed'))}")
    lf = s.get("last_feed") or {}
    if isinstance(lf, dict) and lf.get("ts"):
        click.echo(f"  Naposledy   {_when(lf['ts'])}" + _dim(f"  ({lf.get('source', '')}, {lf.get('result', '')})"))
    else:
        click.echo(f"  Naposledy   {_when(lf) if lf else '—'}")
    if s.get("schedule_mode") == "cycle":
        plan = "cyklus dnů: " + " | ".join(", ".join(d) or "nekrmí" for d in s.get("cycle_days") or [])
    else:
        plan = ", ".join(s.get("feed_times") or []) or "—"
    click.echo(f"  Rozvrh      {'zapnutý' if s.get('schedule_enabled') else 'vypnutý'}  ·  {plan}")


feed = _group(cli, "feed", "Krmítko: stav, krmení, rozvrh a historie.", _feed_status)
feed.command("status", help="Stav a příští krmení.")(_ctx(_feed_status))
_simple(feed, "now", "fishfeeder", "feed_now", "Krmím…", "Nakrmí teď.", "Opravdu nakrmit teď?")
_simple(feed, "stop", "fishfeeder", "stop_feeding", "Krmení přerušeno", "Přeruší krmení.")


@feed.command("times")
@click.argument("times", nargs=-1)
@_yes
@_ctx
def feed_times(ctx, times, yes):
    """Časy krmení: vypíše je, nebo nastaví nové (rpicore feed times 07:15 19:00)."""
    c = _client(ctx)
    if times:
        s = c.call("fishfeeder", "get_state")
        if s.get("schedule_mode") == "cycle":
            _sure("Krmítko teď jede podle cyklu dnů. Přepnout na stejné časy každý den?", yes)
        times = [t for part in times for t in part.split(",") if t]
        c.call("fishfeeder", "set_schedule", list(times), bool(s.get("schedule_enabled")), "daily")
        _ok("Každý den v " + ", ".join(c.call("fishfeeder", "get_state").get("feed_times") or []))
    else:
        click.echo("  " + (", ".join(c.call("fishfeeder", "get_state").get("feed_times") or []) or "—"))


@feed.command("schedule")
@click.argument("state", type=ON_OFF)
@_ctx
def feed_schedule(ctx, state):
    """Zapne nebo vypne automatické krmení."""
    _client(ctx).set_config("fishfeeder", {"schedule_enabled": state == "on"})
    _ok("Automatické krmení " + ("zapnuto" if state == "on" else "vypnuto"))


@feed.command("history")
@click.option("-n", "count", default=20, show_default=True, help="Kolik krmení.")
@_json
@_ctx
def feed_history(ctx, count, as_json):
    """Poslední krmení."""
    h = _client(ctx).call("fishfeeder", "get_history", count) or []
    if as_json:
        return _print_result(h, True)
    _table([[_when(i.get("ts")), i.get("source"), i.get("result")] for i in h], ["kdy", "kdo", "výsledek"], "Zatím žádné krmení.")


@feed.command("test")
@click.option("--ms", default=500, show_default=True, type=click.IntRange(50, 5000), help="Délka sepnutí.")
@_yes
@_ctx
def feed_test(ctx, ms, yes):
    """Krátce sepne relé, na kontrolu zapojení."""
    _sure("Sepnout na chvíli relé krmítka?", yes)
    _client(ctx).call("fishfeeder", "test_relay", ms)
    _ok(f"Relé sepnuto na {ms} ms")


# ── kamera ────────────────────────────────────────────────────────────────────

def _camera_status(ctx) -> None:
    c = _client(ctx)
    mode, info = c.call("camera", "get_mode"), c.call("camera", "live_state") or {}
    cfg = c.config("camera")
    click.echo(f"  Režim        {'Doma (kamera vypnutá)' if mode == 'home' else 'Pryč (hlídá)'}")
    click.echo(f"  Nahrává      {'ano' if c.call('camera', 'is_recording') else 'ne'}")
    click.echo(f"  Pohyb        {_onoff((cfg.get('motion') or {}).get('enabled'))}")
    click.echo(f"  Mikrofon     {_onoff((cfg.get('audio') or {}).get('enabled'))}")
    if info.get("error"):
        click.echo("  " + click.style(str(info["error"]), fg="red"))


camera = _group(cli, "camera", "Kamera: režim, snímky, klipy, nahrávky a obraz.", _camera_status)
camera.command("status", help="Režim a co je zapnuté.")(_ctx(_camera_status))


def _camera_mode(name: str, mode: str, text: str, help_: str) -> None:
    @camera.command(name, help=help_)
    @_ctx
    def cmd(ctx):
        _client(ctx).call("camera", "set_mode", mode)
        _ok(f"Režim kamery: {text}")


_camera_mode("home", "home", "Doma", "Režim Doma, kamera je vypnutá.")
_camera_mode("away", "away", "Pryč", "Režim Pryč, kamera hlídá.")


@camera.command("toggle")
@_ctx
def camera_toggle(ctx):
    """Přepne Doma / Pryč."""
    m = _client(ctx).call("camera", "toggle_mode")
    _ok(f"Režim kamery: {'Doma' if m == 'home' else 'Pryč'}")


@camera.command("clip")
@_ctx
def camera_clip(ctx):
    """Uloží klip i s tím, co bylo před chvílí."""
    _ok(f"Klip: {_client(ctx).call('camera', 'save_clip', timeout=120)}")


@camera.command("snapshot")
@click.option("-o", "--output", type=click.Path(dir_okay=False), help="Uložit i sem na tento počítač.")
@_ctx
def camera_snapshot(ctx, output):
    """Vyfotí snímek."""
    path = _client(ctx).call("camera", "take_snapshot", timeout=60)
    _ok(f"Snímek: {path}")
    if output:
        _download(ctx, str(path), Path(output))


@camera.command("record")
@click.argument("action", type=click.Choice(["start", "stop"]))
@_ctx
def camera_record(ctx, action):
    """Ruční nahrávání: start | stop."""
    if action == "start":
        _ok(f"Nahrávám: {_client(ctx).call('camera', 'start_recording', timeout=60)}")
    else:
        path = _client(ctx).call("camera", "stop_recording", timeout=120)
        _ok(f"Uloženo: {path}" if path else "Nic se nenahrávalo")


@camera.command("motion")
@click.argument("state", type=ON_OFF)
@_ctx
def camera_motion(ctx, state):
    """Zapne nebo vypne detekci pohybu."""
    _client(ctx).set_config("camera", {"motion.enabled": state == "on"})
    _ok("Detekce pohybu " + ("zapnuta" if state == "on" else "vypnuta"))


def _speakers(ctx) -> None:
    s = _client(ctx).call("camera", "speakers", timeout=60)
    chosen = s.get("device") or ""
    rows = [["●" if not chosen else " ", "auto", "Automaticky" + (f" ({s['automatic']})" if s.get("automatic") else "")]]
    rows += [["●" if x["id"] == chosen else " ", x["id"], x["name"] + ("" if x.get("connected", True) else " (odpojený)")] for x in s.get("speakers") or []]
    _table(rows, ["", "id", "reproduktor"])


speakers = _group(camera, "speakers", "Reproduktor pro interkom (tlačítko Mluvit).", _speakers)


@speakers.command("use")
@click.argument("speaker")
@_ctx
def speakers_use(ctx, speaker):
    """Vybere reproduktor podle ID nebo názvu (auto = automaticky)."""
    c = _client(ctx)
    if speaker == "auto":
        c.set_config("camera", {"intercom.device": ""})
        return _ok("Reproduktor se vybírá sám")
    s = _find(c.call("camera", "speakers", timeout=60).get("speakers") or [], speaker, "id", "name", kind="Reproduktor")
    c.set_config("camera", {"intercom.device": s["id"]})
    _ok(f"Interkom hraje přes {s['name']}")


@speakers.command("test")
@_ctx
def speakers_test(ctx):
    """Zahraje znělku."""
    _ok(f"Hraje: {_client(ctx).call('camera', 'speaker_test', timeout=60)}")


@camera.command("picture")
@click.argument("name", required=False)
@click.argument("value", required=False)
@click.option("--try", "only_now", is_flag=True, help="Neukládat, platí do restartu kamery.")
@_ctx
def camera_picture(ctx, name, value, only_now):
    """Obraz: vypíše hodnoty, nebo jednu změní (rpicore camera picture brightness 20)."""
    c = _client(ctx)
    d = c.call("camera", "camera_controls", timeout=60)
    cfg = d.get("config") or {}
    if name is None:
        if d.get("error"):
            _err(str(d["error"]))
        return _table([[k, json.dumps(v)] for k, v in cfg.items()], ["název", "hodnota"])
    if name not in cfg:
        raise CliError(f"„{name}“ neznám. Jde nastavit: {', '.join(cfg)}")
    if value is None:
        return click.echo(f"  {json.dumps(cfg[name])}")
    r = c.call("camera", "set_controls", {name: _parse_value(value)}, not only_now, timeout=60) or {}
    if isinstance(r, dict) and r.get("errors"):
        raise CliError(str(r["errors"]))
    _ok(f"{name} = {value}")


def _files(ctx, folder: str) -> list[dict]:
    return _client(ctx).get("/api/files?folder=" + folder).get("files") or []


def _download(ctx, path: str, target: Path) -> None:
    if target.exists():
        click.confirm(f"{target} už existuje, přepsat?", abort=True)
    part = target.with_name(target.name + ".part")
    try:
        with _client(ctx)._request("GET", "/api/files/download?path=" + urllib.parse.quote(path), timeout=120, stream=True) as r, \
                open(part, "wb") as f:
            shutil.copyfileobj(r, f, 256 * 1024)
        os.replace(part, target)
    except OSError as e:
        raise CliError(f"{target}: {e}") from None
    finally:
        part.unlink(missing_ok=True)
    _ok(f"Staženo: {target} ({_size(target.stat().st_size)})")


def _files_list(ctx, count=20, snapshots=False) -> None:
    files = _files(ctx, "snapshots" if snapshots else "recordings")
    _table([[n, f["name"], f.get("size_str"), _when(f.get("mtime"))] for n, f in enumerate(files[:count], 1)],
           ["č.", "soubor", "velikost", "kdy"], "Žádné soubory.")
    if len(files) > count:
        click.echo(_dim(f"  … a dalších {len(files) - count} (-n {len(files)} vypíše všechny)"))


files = _group(camera, "files", "Záznamy a snímky: list | get | rm.", _files_list)
_snaps = click.option("-s", "--snapshots", is_flag=True, help="Snímky místo záznamů.")


@files.command("list")
@click.option("-n", "count", default=20, show_default=True, help="Kolik souborů.")
@_snaps
@_ctx
def files_list(ctx, count, snapshots):
    """Vypíše nejnovější soubory."""
    _files_list(ctx, count, snapshots)


@files.command("get")
@click.argument("name")
@click.option("-o", "--output", type=click.Path(), help="Kam uložit (výchozí: tato složka).")
@_snaps
@_ctx
def files_get(ctx, name, output, snapshots):
    """Stáhne soubor podle názvu nebo čísla ze seznamu."""
    f = _find(_files(ctx, "snapshots" if snapshots else "recordings"), name, "name", kind="Soubor")
    target = Path(output) if output else Path(f["name"])
    _download(ctx, f["path"], target / f["name"] if target.is_dir() else target)


@files.command("rm")
@click.argument("names", nargs=-1, required=True)
@_snaps
@_yes
@_ctx
def files_rm(ctx, names, snapshots, yes):
    """Smaže soubory."""
    have = _files(ctx, "snapshots" if snapshots else "recordings")
    chosen = {f["path"]: f for f in (_find(have, n, "name", kind="Soubor") for n in names)}
    _sure("Smazat " + ", ".join(f["name"] for f in chosen.values()) + "? Nejde to vrátit.", yes)
    for path, f in chosen.items():
        _post(ctx, "/api/files/delete", {"path": path})
        _ok(f"Smazáno: {f['name']}")


# ── hudba ─────────────────────────────────────────────────────────────────────

def _media_status(ctx) -> None:
    m = _client(ctx).status().get("media")
    if not m:
        raise CliError("Modul media neběží.")
    click.echo("\n".join(x for x in _render_overview({"media": m}) if x.strip().startswith("Média")) or "  Přehrávač neodpovídá.")


media = _group(cli, "media", "Hudba: přehrávač, knihovna, rádia, Spotify a Bluetooth.", _media_status)
media.command("status", help="Co hraje.")(_ctx(_media_status))
_simple(media, "pause", "media", "pause", "Pauza / pokračování", "Pozastaví, nebo pokračuje.")
_simple(media, "stop", "media", "stop_playback", "Zastaveno", "Zastaví přehrávání.")
_simple(media, "next", "media", "next_track", "Další", "Další skladba.")
_simple(media, "prev", "media", "prev_track", "Předchozí", "Předchozí skladba.")
_simple(media, "update", "media", "update_library", "Knihovna se načítá znovu", "Najde nové skladby ve složce s hudbou.")


@media.command("play")
@click.argument("path", required=False)
@_ctx
def media_play(ctx, path):
    """Pokračuje v přehrávání, nebo pustí skladbu či složku z knihovny (/ = všechno)."""
    if path is None:
        _client(ctx).call("media", "play")
    else:
        _client(ctx).call("media", "play_file", path.strip("/"), timeout=60)
    _ok("Hraje")


@media.command("vol")
@click.argument("value", required=False, type=int)
@_ctx
def media_vol(ctx, value):
    """Hlasitost 0–100."""
    c = _client(ctx)
    if value is None:
        return click.echo(f"  Hlasitost {c.call('media', 'get_volume')} %")
    value = max(0, min(100, value))
    c.call("media", "set_volume", value)
    _ok(f"Hlasitost {value} %")


@media.command("seek")
@click.argument("position")
@_ctx
def media_seek(ctx, position):
    """Přesune přehrávání na čas (90 nebo 1:30)."""
    try:
        s = 0.0
        for part in position.split(":"):
            s = s * 60 + float(part)
    except ValueError:
        raise CliError("Čas zadej v sekundách nebo jako 1:30") from None
    _client(ctx).call("media", "seek", s)
    _ok(_mmss(s))


def _media_switch(name: str, method: str, text: str, help_: str) -> None:
    @media.command(name, help=help_)
    @click.argument("state", type=ON_OFF)
    @_ctx
    def cmd(ctx, state):
        _client(ctx).call("media", method, state == "on")
        _ok(f"{text}: {'zapnuto' if state == 'on' else 'vypnuto'}")


_media_switch("repeat", "set_repeat", "Opakování", "Opakování fronty: on | off.")
_media_switch("random", "set_random", "Náhodné pořadí", "Náhodné pořadí: on | off.")
_media_switch("autoplay", "set_autoplay", "Pokračování knihovnou", "Po konci fronty hrát dál z knihovny: on | off.")


@media.command("browse")
@click.argument("path", default="")
@_ctx
def media_browse(ctx, path):
    """Vypíše složku knihovny."""
    rows = []
    for i in _client(ctx).call("media", "browse", path.strip("/"), timeout=60) or []:
        if i.get("directory"):
            rows.append([click.style(i["directory"] + "/", fg="cyan"), " "])
        elif i.get("file"):
            rows.append([i["file"], _mmss(i.get("duration") or i.get("time"))])
    _table(rows, empty="Složka je prázdná.")


@media.command("playlists")
@click.argument("name", required=False)
@_ctx
def media_playlists(ctx, name):
    """Vypíše playlisty, s názvem jeden pustí."""
    c = _client(ctx)
    if name:
        c.call("media", "load_playlist", name)
        return _ok(f"Hraje playlist {name}")
    _table([[p.get("playlist") if isinstance(p, dict) else p] for p in c.call("media", "list_playlists") or []], empty="Žádné playlisty.")


def _queue_list(ctx) -> None:
    q = _client(ctx).call("media", "queue_list") or {}
    items = q.get("items") or []
    if not items:
        click.echo("  Fronta je prázdná.")
    for i in items:
        name = i.get("title") or i.get("name") or (i.get("file") or "").rsplit("/", 1)[-1]
        click.echo(("▶ " if i.get("pos") == q.get("current") else "  ") + f"{i.get('pos', 0) + 1:3d}. {name}" + _dim(f"  {_mmss(i.get('duration'))}"))


queue = _group(media, "queue", "Fronta skladeb.", _queue_list)
_simple(queue, "clear", "media", "queue_clear", "Fronta je prázdná", "Vyprázdní frontu.")


@queue.command("add")
@click.argument("path")
@_ctx
def queue_add(ctx, path):
    """Přidá skladbu nebo složku z knihovny na konec."""
    _client(ctx).call("media", "queue_add", path.strip("/"), timeout=60)
    _ok("Přidáno do fronty")


@queue.command("play")
@click.argument("number", type=click.IntRange(1))
@_ctx
def queue_play(ctx, number):
    """Pustí skladbu podle čísla ve frontě."""
    _client(ctx).call("media", "queue_play", number - 1)
    _ok("Hraje")


@queue.command("rm")
@click.argument("number", type=click.IntRange(1))
@_ctx
def queue_rm(ctx, number):
    """Odebere skladbu podle čísla ve frontě."""
    _client(ctx).call("media", "queue_remove", number - 1)
    _ok("Odebráno")


def _radio_list(ctx) -> None:
    _table([[n, r.get("name"), r.get("url")] for n, r in enumerate(_client(ctx).call("media", "list_radio") or [], 1)],
           ["č.", "stanice", "adresa"], "Žádné stanice.")


radio = _group(media, "radio", "Internetová rádia: list | play | add | rm.", _radio_list)
radio.command("list", help="Vypíše stanice.")(_ctx(_radio_list))


@radio.command("play")
@click.argument("station")
@_ctx
def radio_play(ctx, station):
    """Pustí stanici podle názvu, čísla nebo adresy."""
    c = _client(ctx)
    if not station.startswith(("http://", "https://")):
        station = _find(c.call("media", "list_radio") or [], station, "name", kind="Stanice")["name"]
    c.call("media", "play_radio", station, timeout=60)
    _ok(f"Hraje {station}")


@radio.command("add")
@click.argument("name")
@click.argument("url")
@_ctx
def radio_add(ctx, name, url):
    """Přidá stanici."""
    _client(ctx).call("media", "add_radio", name, url)
    _ok(f"Přidáno: {name}")


@radio.command("rm")
@click.argument("station")
@_yes
@_ctx
def radio_rm(ctx, station, yes):
    """Odebere stanici."""
    c = _client(ctx)
    name = _find(c.call("media", "list_radio") or [], station, "name", kind="Stanice")["name"]
    _sure(f"Odebrat stanici {name}?", yes)
    c.call("media", "remove_radio", name)
    _ok(f"Odebráno: {name}")


def _bt_status(ctx) -> None:
    s = _client(ctx).call("media", "bt_status", timeout=60)
    click.echo(f"  Reproduktor  {s.get('name') or s.get('mac') or 'žádný (rpicore media bt scan)'}")
    click.echo(f"  Spojení      {click.style('připojený', fg='green') if s.get('connected') else 'odpojený'}")
    click.echo(f"  Hrát přes něj {_onoff(s.get('enabled'))}")


bt = _group(media, "bt", "Bluetooth reproduktor: scan | pair | connect | disconnect.", _bt_status)
bt.command("status", help="Vybraný reproduktor.")(_ctx(_bt_status))
_simple(bt, "disconnect", "media", "bt_disconnect", "Odpojeno", "Odpojí reproduktor.")


@bt.command("scan")
@click.option("-t", "--time", "seconds", default=8, show_default=True, type=click.IntRange(3, 60), help="Jak dlouho hledat (s).")
@_ctx
def bt_scan(ctx, seconds):
    """Najde zařízení v okolí."""
    click.echo(_dim(f"  Hledám {seconds} s…"))
    _table([[d.get("mac"), d.get("name")] for d in _client(ctx).call("media", "bt_scan", seconds, timeout=seconds + 60) or []],
           ["adresa", "název"], "Nic v okolí.")


@bt.command("pair")
@click.argument("mac")
@_ctx
def bt_pair(ctx, mac):
    """Spáruje reproduktor (adresu najde scan)."""
    r = _client(ctx).call("media", "bt_pair", mac, timeout=180) or {}
    for s in r.get("steps") or []:
        click.echo("  " + (click.style("✔", fg="green") if s.get("ok") else click.style("✘", fg="red")) + f" {s.get('step')}")
    if not r.get("ok"):
        raise CliError("Spárovat se nepodařilo. Je reproduktor v párovacím režimu?")
    _ok("Spárováno")


@bt.command("connect")
@click.argument("mac", required=False)
@_ctx
def bt_connect(ctx, mac):
    """Připojí spárovaný reproduktor."""
    if not _client(ctx).call("media", "bt_connect", *([mac] if mac else []), timeout=90):
        raise CliError("Připojit se nepodařilo. Je reproduktor zapnutý?")
    _ok("Připojeno")


@media.command("cards")
@_ctx
def media_cards(ctx):
    """Zvukové karty na Pi."""
    _table([[c.get("index"), c.get("short"), c.get("name"), "USB" if c.get("usb") else " "] for c in _client(ctx).call("media", "list_audio_cards") or []],
           ["č.", "karta", "název", ""], "Žádná zvuková karta.")


@media.command("output")
@click.argument("where", required=False, type=click.Choice(["dac", "bluetooth", "default"]))
@_ctx
def media_output(ctx, where):
    """Kam hudba hraje: vypíše, nebo přepne (dac | bluetooth | default)."""
    c = _client(ctx)
    if where is None:
        s = c.call("media", "current_sink", timeout=60) or {}
        return click.echo(f"  {s.get('name') or 'žádný výstup'}" + _dim(f"  ({s.get('kind')})"))
    c.set_config("media", {"usb_dac.enabled": where == "dac", "bluetooth.enabled": where == "bluetooth"})
    _ok("Uloženo, projeví se po: rpicore restart media")


def _spotify_status(ctx) -> None:
    c = _client(ctx)
    e, s = c.call("media", "spotify_engines"), c.call("media", "spotify_state") or {}
    click.echo(f"  Spotify Connect  {_onoff(e.get('enabled'))}" + _dim(f"  program: {e.get('running') or e.get('engine')}"))
    if s:
        click.echo(f"  {'▶' if s.get('state') == 'play' else '⏸'} {s.get('title', '')} – {s.get('artist', '')}")


spotify = _group(media, "spotify", "Spotify Connect: stav, ovládání, program.", _spotify_status)


@spotify.command("control")
@click.argument("action", type=click.Choice(["play", "pause", "toggle", "next", "prev", "seek", "shuffle", "repeat", "volume"]))
@click.argument("value", required=False)
@_ctx
def spotify_control(ctx, action, value):
    """Ovládá přehrávání (jen program Spotify Soloist)."""
    if action in ("seek", "shuffle", "repeat", "volume") and value is None:
        raise CliError(f"Doplň hodnotu, třeba: rpicore media spotify control {action} "
                       + {"seek": "90", "shuffle": "on", "repeat": "off|context|track", "volume": "50"}[action])
    v = value if action == "repeat" else _parse_value(value) if value is not None else None
    _client(ctx).call("media", "spotify_control", action, *([v] if v is not None else []), timeout=60)
    _ok("Hotovo")


@spotify.command("engine")
@click.argument("name", required=False, type=click.Choice(["official", "mix", "soloist"]))
@click.option("--mix-mode", help="Přechody mezi skladbami, jen pro mix.")
@_ctx
def spotify_engine(ctx, name, mix_mode):
    """Který program hraje Spotify: vypíše, nebo přepne."""
    c = _client(ctx)
    if name is None:
        return _print_result(c.call("media", "spotify_engines"))
    c.call("media", "set_spotify_engine", name, *([mix_mode] if mix_mode else []), timeout=90)
    _ok(f"Spotify hraje přes: {name}")


# ── klima ─────────────────────────────────────────────────────────────────────

def _climate_now(ctx, as_json=False) -> None:
    c = _client(ctx).status().get("climate")
    if not c:
        raise CliError("Čidlo klimatu je vypnuté nebo neběží modul utility (rpicore config utility climate).")
    if as_json:
        return _print_result(c, True)
    if not c.get("ts"):
        raise CliError("Čidlo neodpovídá: " + str(c.get("error") or "zatím žádné měření"))
    tr = c.get("trend") or {}

    def t(k, unit):
        v = tr.get(k)
        return _dim(f"  ({'+' if v > 0 else ''}{_num(v)} {unit} za h)") if v else ""
    click.echo(f"  Teplota   {_num(c['temperature'])} °C{t('temperature', '°C')}"
               + (_dim(f"   {_num(c.get('span_h'), 0)} h: {_num(c.get('temp_min'))} – {_num(c.get('temp_max'))} °C") if (c.get('span_h') or 0) >= 1 else ""))
    click.echo(f"  Vlhkost   {_num(c.get('humidity'), 0)} %{t('humidity', '%')}")
    click.echo(f"  Tlak      {_num(c.get('pressure'))} hPa{t('pressure', 'hPa')}"
               + (f"   u moře {_num(c['pressure_sea'])} hPa" if c.get("pressure_sea") is not None else ""))
    click.echo(_dim(f"  {c.get('model', '')} · před {int(time.time() - c['ts'])} s"))


@cli.group("climate", cls=Group, invoke_without_command=True)
@_json
@_ctx
def climate(ctx, as_json):
    """Teplota, vlhkost a tlak z čidla BME280, i s historií."""
    if ctx.invoked_subcommand is None:
        _climate_now(ctx, as_json)


@climate.command("history")
@click.option("-H", "--hours", type=click.FloatRange(min=0, min_open=True), default=24, show_default=True, help="Kolik hodin zpátky.")
@click.option("--all", "everything", is_flag=True, help="Celá uložená historie.")
@click.option("-n", "points", default=24, show_default=True, type=click.IntRange(10, 1000), help="Na kolik řádků ji shrnout.")
@click.option("--csv", "as_csv", is_flag=True, help="Čárkami oddělené hodnoty, pro tabulkový program.")
@_ctx
def climate_history(ctx, hours, everything, points, as_csv):
    """Uložená měření."""
    now = time.time()
    r = _client(ctx).call("utility", "climate_range", *([None] if everything else [now - hours * 3600]), None, points, timeout=60)
    rows = r.get("points") or []
    if as_csv:
        click.echo("time,temperature,humidity,pressure")
        for p in rows:
            click.echo(",".join([time.strftime("%Y-%m-%d %H:%M", time.localtime(p[0])), *("" if v is None else str(v) for v in p[1:4])]))
        return
    _table([[_when(p[0]), f"{_num(p[1])} °C", f"{_num(p[2], 0)} %", f"{_num(p[3])} hPa"] for p in rows],
           ["kdy", "teplota", "vlhkost", "tlak"], "Zatím žádná měření.")


# ── automatizace ──────────────────────────────────────────────────────────────

def _rules(ctx) -> list[dict]:
    return _client(ctx).call("automation", "list_rules") or []


def _rule_list(ctx) -> None:
    rows = _rules(ctx)
    if not rows:
        click.echo("  Žádná pravidla. Nové: rpicore rule add NÁZEV --if PODMÍNKA --then PŘÍKAZ")
    for n, r in enumerate(rows, 1):
        click.echo(f"  {n}. {click.style(r['name'], bold=True)}  {_onoff(r.get('enabled'))}"
                   + _dim(f"  spuštěno {r.get('fire_count', 0)}×" + (f", naposledy {_when(r['last_fired'])}" if r.get("last_fired") else "")))
        click.echo("     když   " + (" a " if r.get("match") == "all" else " nebo ").join(r.get("triggers") or []))
        click.echo("     udělá  " + ", pak ".join(r.get("actions") or []))


rule = _group(cli, "rule", "Pravidla automatizace: když se něco stane, něco udělej.", _rule_list)
rule.command("list", help="Vypíše pravidla.")(_ctx(_rule_list))


@rule.command("commands")
@click.argument("search", default="")
@_ctx
def rule_commands(ctx, search):
    """Podmínky a příkazy, které jde v pravidlech použít (SEARCH je zúží)."""
    from rpicore.cli.ui import plain
    offer = _client(ctx).call("automation", "rule_commands")
    for key, head in (("conditions", "Podmínky (--if)"), ("actions", "Příkazy (--then)")):
        rows = [[click.style(i["cmd"], fg="cyan"), i["name"].replace("%s", str(i.get("value", "")))] for i in offer.get(key) or []
                if plain(search) in plain(i["cmd"] + " " + i["name"])]
        if rows:
            click.echo(click.style(f"  {head}", bold=True))
            _table(rows)


_if = click.option("--if", "triggers", multiple=True, help="Podmínka, jde zadat víckrát.")
_then = click.option("--then", "actions", multiple=True, help="Co udělat, jde zadat víckrát, spustí se po sobě.")


@rule.command("add")
@click.argument("name")
@_if
@_then
@click.option("--any", "any_", is_flag=True, help="Stačí jedna z podmínek (jinak musí platit všechny).")
@_ctx
def rule_add(ctx, name, triggers, actions, any_):
    """Přidá pravidlo.

    \b
    rpicore rule add "Noční klip" --if event:camera.motion --if between:22:00-06:00 --then camera:clip
    Podmínky a příkazy vypíše: rpicore rule commands
    """
    if not triggers or not actions:
        raise CliError("Zadej aspoň jednu podmínku (--if) a jeden příkaz (--then). Nabídku vypíše: rpicore rule commands")
    _client(ctx).call("automation", "add_rule", name, list(triggers), list(actions), "any" if any_ else "all")
    _ok(f"Pravidlo přidáno: {name}")


@rule.command("edit")
@click.argument("rule_", metavar="RULE")
@click.option("--name", help="Nový název.")
@_if
@_then
@click.option("--any/--all", "any_", default=None, help="Stačí jedna podmínka / musí platit všechny.")
@_ctx
def rule_edit(ctx, rule_, name, triggers, actions, any_):
    """Změní pravidlo, co nezadáš, zůstane."""
    r = _find(_rules(ctx), rule_, "id", "name", kind="Pravidlo")
    match = r.get("match", "all") if any_ is None else "any" if any_ else "all"
    _client(ctx).call("automation", "update_rule", r["id"], name or r["name"], list(triggers) or r["triggers"], list(actions) or r["actions"], match)
    _ok(f"Uloženo: {name or r['name']}")


def _toggles(group, kind: str, module: str, method: str, items, remove: str, said: str = "Odebráno") -> None:
    """on / off / rm for things with an id."""
    def switch(on: bool):
        def cmd(ctx, item):
            i = _find(items(ctx), item, "id", "name", kind=kind)
            _client(ctx).call(module, method, i["id"], on)
            _ok(f"{i['name']}: {'zapnuto' if on else 'vypnuto'}")
        return cmd
    for name, on, help_ in (("on", True, "Zapne podle čísla nebo názvu."), ("off", False, "Vypne podle čísla nebo názvu.")):
        if method:
            group.command(name, help=help_)(click.argument("item")(_ctx(switch(on))))

    @group.command("rm", help="Smaže podle čísla nebo názvu.")
    @click.argument("item")
    @_yes
    @_ctx
    def rm(ctx, item, yes):
        i = _find(items(ctx), item, "id", "name", kind=kind)
        _sure(f"Smazat „{i['name']}“?", yes)
        _client(ctx).call(module, remove, i["id"])
        _ok(f"{said}: {i['name']}")


_toggles(rule, "Pravidlo", "automation", "toggle_rule", _rules, "remove_rule")


def _buttons(ctx) -> list[dict]:
    return _client(ctx).call("automation", "list_switches") or []


def _button_list(ctx) -> None:
    rows = _buttons(ctx)
    if not rows:
        click.echo("  Žádná tlačítka. Nové: rpicore button add NÁZEV PIN --single PŘÍKAZ")
    for n, b in enumerate(rows, 1):
        click.echo(f"  {n}. {click.style(b['name'], bold=True)}  GPIO {b.get('pin')}  {_onoff(b.get('enabled'))}")
        for key, text in (("on_single", "1× stisk"), ("on_double", "2× stisk"), ("on_triple", "3× stisk"), ("on_hold", "podržení"), ("on_release", "puštění")):
            if b.get(key):
                click.echo(f"     {text:9s} {b[key]}")


button = _group(cli, "button", "Tlačítka zapojená na piny Pi.", _button_list)
button.command("list", help="Vypíše tlačítka.")(_ctx(_button_list))


@button.command("add")
@click.argument("name")
@click.argument("pin", type=click.IntRange(0, 27))
@click.option("--single", default="", help="Příkaz při jednom stisku.")
@click.option("--double", default="", help="Příkaz při dvojitém stisku.")
@click.option("--triple", default="", help="Příkaz při trojitém stisku.")
@click.option("--hold", default="", help="Příkaz při podržení.")
@click.option("--pull", type=click.Choice(["up", "down"]), default="up", show_default=True, help="up = tlačítko na zem, down = na 3,3 V.")
@click.option("--hold-ms", default=1000, show_default=True, type=click.IntRange(100, 20000), help="Jak dlouho je podržení.")
@_ctx
def button_add(ctx, name, pin, single, double, triple, hold, pull, hold_ms):
    """Přidá tlačítko na PIN (číslo BCM)."""
    _client(ctx).call("automation", "add_switch", name, pin, single, double, triple, hold, pull, hold_ms)
    _ok(f"Tlačítko přidáno: {name} na GPIO {pin}")


_toggles(button, "Tlačítko", "automation", "toggle_switch", _buttons, "remove_switch")


@cli.command("gpio")
@click.argument("pin", type=click.IntRange(0, 27))
@click.argument("state", required=False, type=ON_OFF)
@_ctx
def gpio(ctx, pin, state):
    """Přečte PIN (číslo BCM), nebo ho zapne / vypne."""
    c = _client(ctx)
    if state is None:
        return click.echo(f"  GPIO {pin}: {c.call('automation', 'gpio_read', pin)}")
    c.call("automation", "gpio_write", pin, state == "on")
    _ok(f"GPIO {pin}: {'zapnuto' if state == 'on' else 'vypnuto'}")


# ── naplánované úlohy ─────────────────────────────────────────────────────────

def _jobs(ctx) -> list[dict]:
    return _client(ctx).call("utility", "list_jobs") or []


def _job_list(ctx) -> None:
    _table([[n, j["name"], j.get("cron"), j.get("command"), _onoff(j.get("enabled")), _when(j.get("last_run"))] for n, j in enumerate(_jobs(ctx), 1)],
           ["č.", "název", "kdy", "příkaz", "stav", "naposledy"], "Žádné úlohy. Nová: rpicore job add NÁZEV KDY PŘÍKAZ")


job = _group(cli, "job", "Naplánované úlohy: příkaz v daný čas.", _job_list)
job.command("list", help="Vypíše úlohy.")(_ctx(_job_list))


@job.command("add")
@click.argument("name")
@click.argument("when")
@click.argument("command")
@_ctx
def job_add(ctx, name, when, command):
    """Přidá úlohu. WHEN je 07:30 (denně), */600 (každých 600 s) nebo boot (po startu)."""
    _client(ctx).call("utility", "add_job", name, when, command)
    _ok(f"Úloha přidána: {name}")


_toggles(job, "Úloha", "utility", "toggle_job", _jobs, "remove_job")


# ── chytrá domácnost ──────────────────────────────────────────────────────────

def _home_status(ctx) -> None:
    d = _client(ctx).call("smarthome", "get_overview") or {}
    _table([[k, f"{v.get('value')} {v.get('unit') or ''}".strip(), _when(v.get("ts"))] for k, v in d.items()],
           ["entita", "hodnota", "kdy"], "Žádné hodnoty. Nastavení: rpicore config smarthome")


home = _group(cli, "home", "Chytrá domácnost: Home Assistant, čidla, MQTT.", _home_status)
home.command("status", help="Poslední hodnoty sledovaných entit a čidel.")(_ctx(_home_status))


@home.command("list")
@click.argument("search", default="")
@_ctx
def home_list(ctx, search):
    """Všechny entity v Home Assistantu (SEARCH je zúží)."""
    rows = [[s.get("entity_id"), (s.get("attributes") or {}).get("friendly_name"), s.get("state")] for s in _client(ctx).call("smarthome", "ha_get_all_states", timeout=60) or []]
    _table([r for r in rows if search.lower() in f"{r[0]} {r[1]}".lower()], ["entita", "název", "stav"], "Nic neodpovídá.")


@home.command("state")
@click.argument("entity")
@_ctx
def home_state(ctx, entity):
    """Stav jedné entity."""
    s = _client(ctx).call("smarthome", "ha_get_state", entity) or {}
    click.echo(f"  {s.get('state')} {(s.get('attributes') or {}).get('unit_of_measurement', '')}".rstrip())


def _home_switch(name: str, method: str, said: str, help_: str) -> None:
    @home.command(name, help=help_)
    @click.argument("entity")
    @_ctx
    def cmd(ctx, entity):
        _client(ctx).call("smarthome", method, entity)
        _ok(f"{entity}: {said}")


_home_switch("on", "ha_turn_on", "zapnuto", "Zapne entitu.")
_home_switch("off", "ha_turn_off", "vypnuto", "Vypne entitu.")
_home_switch("toggle", "ha_toggle", "přepnuto", "Přepne entitu.")


@home.command("mqtt")
@click.argument("topic")
@click.argument("payload")
@click.option("--retain", is_flag=True, help="Server si zprávu nechá pro nové odběratele.")
@_ctx
def home_mqtt(ctx, topic, payload, retain):
    """Pošle zprávu MQTT."""
    _client(ctx).call("smarthome", "mqtt_publish", topic, payload, retain)
    _ok(f"Odesláno do {topic}")


def _home_rules(ctx) -> list[dict]:
    return _client(ctx).call("smarthome", "list_rules") or []


def _home_rule_list(ctx) -> None:
    _table([[n, r["name"], f"{r['entity']} {r['operator']} {r['value']}", r["action"]] for n, r in enumerate(_home_rules(ctx), 1)],
           ["č.", "název", "když", "udělá"], "Žádná pravidla.")


home_rule = _group(home, "rule", "Pravidla podle hodnot čidel.", _home_rule_list)


@home_rule.command("add")
@click.argument("name")
@click.argument("entity")
@click.argument("operator", type=click.Choice([">", "<", ">=", "<=", "==", "!=", "contains"]))
@click.argument("value")
@click.argument("action")
@_ctx
def home_rule_add(ctx, name, entity, operator, value, action):
    """Přidá pravidlo: rpicore home rule add Horko sensor.teplota ">" 28 ha:switch/turn_on/switch.vetrak"""
    _client(ctx).call("smarthome", "add_rule", name, entity, operator, _parse_value(value), action)
    _ok(f"Pravidlo přidáno: {name}")


_toggles(home_rule, "Pravidlo", "smarthome", "", _home_rules, "remove_rule")


# ── disky a sdílení ───────────────────────────────────────────────────────────

def _storage_status(ctx) -> None:
    c = _client(ctx)
    d = c.call("storage", "disk_usage")
    click.echo(f"  Karta      {_num(d.get('used_gb'))} z {_num(d.get('total_gb'))} GB  ({_num(d.get('percent'), 0)} %)")
    drives = c.call("storage", "scan_usb_drives", timeout=60) or []
    _table([[x["device"], x.get("label") or f"{x.get('vendor') or ''} {x.get('model') or ''}".strip(), x.get("size"), x.get("fstype"), x.get("mountpoint") or "nepřipojený"]
            for x in drives], ["disk", "název", "velikost", "typ", "připojený v"], "Žádný další disk.")


storage = _group(cli, "storage", "Disky a sdílení souborů (Samba).", _storage_status)
storage.command("disks", help="Místo na kartě a připojené disky.")(_ctx(_storage_status))


@storage.command("mount")
@click.argument("device")
@click.argument("path", required=False)
@click.option("--auto", is_flag=True, help="Připojovat i po startu.")
@_ctx
def storage_mount(ctx, device, path, auto):
    """Připojí disk (rpicore storage mount /dev/sda1)."""
    c = _client(ctx)
    where = c.call("storage", "mount_drive", device, *([path] if path else []), timeout=90)
    if auto:
        c.call("storage", "set_auto_mount", device, True)
    _ok(f"Připojeno v {where}")


@storage.command("unmount")
@click.argument("device")
@_ctx
def storage_unmount(ctx, device):
    """Odpojí disk, pak ho jde bezpečně vytáhnout."""
    _client(ctx).call("storage", "unmount", device, timeout=120)
    _ok("Odpojeno, disk můžeš vytáhnout")


@storage.command("automount")
@click.argument("device")
@click.argument("state", type=ON_OFF)
@_ctx
def storage_automount(ctx, device, state):
    """Připojovat disk po startu: on | off."""
    _client(ctx).call("storage", "set_auto_mount", device, state == "on")
    _ok(f"{device}: po startu {'připojovat' if state == 'on' else 'nepřipojovat'}")


def _share_list(ctx) -> None:
    _table([[s.get("name"), s.get("path"), "pro všechny" if s.get("public") else ", ".join(s.get("valid_users") or []) or "uživatelé Samby",
             "zápis" if s.get("writable", True) else "jen čtení"] for s in _client(ctx).call("storage", "list_shares") or []],
           ["název", "složka", "kdo", "práva"], "Nic se nesdílí.")


share = _group(storage, "share", "Sdílené složky.", _share_list)
share.command("list", help="Vypíše sdílené složky.")(_ctx(_share_list))


@share.command("add")
@click.argument("name")
@click.argument("path")
@click.option("--public", is_flag=True, help="Bez hesla, pro celou síť.")
@click.option("--read-only", is_flag=True, help="Jen číst.")
@click.option("-u", "--user", "users", multiple=True, help="Kdo smí dovnitř, jde zadat víckrát.")
@_ctx
def share_add(ctx, name, path, public, read_only, users):
    """Nasdílí složku na Pi."""
    _client(ctx).call("storage", "add_share", name, path, public, not read_only, list(users) or None, timeout=60)
    _ok(f"Sdílí se {path} jako {name}")


@share.command("rm")
@click.argument("name")
@_yes
@_ctx
def share_rm(ctx, name, yes):
    """Přestane složku sdílet, soubory zůstanou."""
    _sure(f"Přestat sdílet {name}?", yes)
    _client(ctx).call("storage", "remove_share", name, timeout=60)
    _ok(f"{name} se už nesdílí")


def _user_list(ctx) -> None:
    _table([[u["name"], ", ".join(u.get("shares") or [])] for u in _client(ctx).call("storage", "list_smb_users") or []],
           ["uživatel", "složky"], "Žádní uživatelé.")


user = _group(storage, "user", "Uživatelé sdílení.", _user_list)
user.command("list", help="Vypíše uživatele.")(_ctx(_user_list))


@user.command("add")
@click.argument("name")
@_ctx
def user_add(ctx, name):
    """Přidá uživatele, nebo mu změní heslo. Na heslo se zeptá."""
    _client(ctx).call("storage", "add_smb_user", name, _new_password(f"Heslo pro {name}"), timeout=60)
    _ok(f"Uživatel {name} je uložený")


@user.command("rm")
@click.argument("name")
@_yes
@_ctx
def user_rm(ctx, name, yes):
    """Odebere uživatele."""
    _sure(f"Odebrat uživatele {name}?", yes)
    r = _client(ctx).call("storage", "remove_smb_user", name, timeout=60) or {}
    _ok(f"Uživatel {name} odebrán")
    if r.get("shares_closed"):
        click.echo("  Do těchto složek se teď nikdo nedostane: " + ", ".join(r["shares_closed"]))


# ── síť ───────────────────────────────────────────────────────────────────────

network = _group(cli, "network", "Síť: Pi-hole, VPN a probouzení počítačů.")


def _pihole_status(ctx) -> None:
    s = _client(ctx).call("network", "pihole_status", timeout=60)
    if not s.get("installed"):
        return click.echo("  Pi-hole není nainstalovaný.")
    click.echo(f"  Pi-hole   {'běží' if s.get('ftl_active') else click.style('neběží', fg='red')}" + _dim(f"  {s.get('admin_url', '')}"))
    st = s.get("stats")
    if not isinstance(st, dict) or not st:
        return
    if st.get("error"):
        return click.echo("  Statistiky        " + ("chybí správné heslo do Pi-hole: rpicore config network pihole.web_password"
                                                    if st["error"] == "auth" else str(st["error"])))
    left = st.get("resumes_in")
    if st.get("status"):
        paused = "vypnuté" + (f", zapne se za {_mmss(left)}" if isinstance(left, (int, float)) else "")
        click.echo("  Blokování         " + (click.style("zapnuté", fg="green") if st["status"] == "enabled" else click.style(paused, fg="yellow")))
    for key, label in (("dns_queries", "Dotazů dnes"), ("ads_blocked", "Zablokováno"), ("domains_blocked", "Domén v seznamech")):
        if st.get(key) is not None:
            more = f" ({_num(st['ads_percent'])} %)" if key == "ads_blocked" and st.get("ads_percent") is not None else ""
            click.echo(f"  {label:<18}{st[key]}{more}")


pihole = _group(network, "pihole", "Pi-hole: stav, pauza a domény.", _pihole_status)
pihole.command("status", help="Stav a statistiky.")(_ctx(_pihole_status))
_simple(pihole, "enable", "network", "pihole_enable", "Blokování zapnuto", "Zapne blokování.")
_simple(pihole, "gravity", "network", "pihole_gravity_update", "Seznamy aktualizované", "Stáhne nové seznamy k blokování.", timeout=600)


@pihole.command("pause")
@click.argument("minutes", type=click.FloatRange(0), default=5)
@_ctx
def pihole_pause(ctx, minutes):
    """Vypne blokování na MINUTES minut (výchozí 5, 0 = dokud ho nezapneš)."""
    _client(ctx).call("network", "pihole_disable", int(minutes * 60), timeout=60)
    _ok("Blokování vypnuto" + (f" na {minutes:g} min" if minutes else ""))


@pihole.command("upstream")
@click.argument("servers", nargs=-1, required=True)
@_ctx
def pihole_upstream(ctx, servers):
    """Nastaví nadřazené DNS servery."""
    c = _client(ctx)
    c.set_config("network", {"pihole.upstream_dns": list(servers)})
    c.call("network", "pihole_set_upstream", list(servers), timeout=60)
    _ok("DNS servery: " + ", ".join(servers))


def _pihole_domain(name: str, method: str, said: str, help_: str) -> None:
    @pihole.command(name, help=help_)
    @click.argument("domain")
    @click.option("--remove", is_flag=True, help="Odebrat ze seznamu.")
    @_ctx
    def cmd(ctx, domain, remove):
        _client(ctx).call("network", method, domain, "remove" if remove else "add", timeout=60)
        _ok(f"{domain}: {'odebráno ze seznamu' if remove else said}")


_pihole_domain("allow", "pihole_whitelist", "povoleno", "Povolí doménu.")
_pihole_domain("block", "pihole_blacklist", "blokováno", "Zablokuje doménu.")


def _vpn_status(ctx) -> None:
    c = _client(ctx)
    s = c.call("network", "get_vpn_status")
    click.echo("  " + (s.get("wg_output") or "").strip().replace("\n", "\n  "))
    _table([[p.get("name"), p.get("ip")] for p in c.call("network", "list_vpn_peers") or []], ["klient", "adresa"], "Žádní klienti.")


vpn = _group(network, "vpn", "WireGuard VPN a její klienti.", _vpn_status)


@vpn.command("add")
@click.argument("name")
@click.option("-o", "--output", type=click.Path(dir_okay=False), help="Uložit nastavení do souboru.")
@_ctx
def vpn_add(ctx, name, output):
    """Vytvoří klienta a vypíše jeho nastavení. Klíč se ukáže jen jednou."""
    r = _client(ctx).call("network", "generate_vpn_peer", name)
    if output:
        try:
            fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(r["config"])
            _ok(f"Uloženo do {output}")
        except OSError as e:
            _err(f"{output}: {e.strerror}. Nastavení je tady, znovu už ho nezobrazím:")
            click.echo(r["config"])
    else:
        click.echo(r["config"])
    if r.get("warning"):
        click.echo(click.style(r["warning"], fg="yellow"), err=True)


@vpn.command("rm")
@click.argument("name")
@_yes
@_ctx
def vpn_rm(ctx, name, yes):
    """Odebere klienta."""
    _sure(f"Odebrat klienta {name}? Nepřipojí se už.", yes)
    _client(ctx).call("network", "remove_vpn_peer", name)
    _ok(f"Klient {name} odebrán")


def _wol(ctx) -> list[dict]:
    return _client(ctx).get("/api/wol/devices").get("devices") or []


def _wol_list(ctx) -> None:
    _table([[n, d.get("name"), d.get("mac")] for n, d in enumerate(_wol(ctx), 1)], ["č.", "počítač", "adresa"], "Žádné uložené počítače.")


wol = _group(network, "wol", "Probouzení počítačů po síti (Wake-on-LAN).", _wol_list)


@wol.command("wake")
@click.argument("device")
@_ctx
def wol_wake(ctx, device):
    """Probudí počítač podle názvu, čísla nebo MAC adresy."""
    is_mac = len(device.replace(":", "").replace("-", "")) == 12 and any(s in device for s in ":-")
    d = {"mac": device} if is_mac else _find(_wol(ctx), device, "name", kind="Počítač")
    _ok(_post(ctx, "/api/wol", {k: d[k] for k in ("mac", "broadcast") if d.get(k)}).get("message") or "Odesláno")


@wol.command("add")
@click.argument("name")
@click.argument("mac")
@click.option("--broadcast", help="Adresa vysílání sítě, třeba 192.168.1.255.")
@_ctx
def wol_add(ctx, name, mac, broadcast):
    """Uloží počítač."""
    _post(ctx, "/api/wol/devices", {"name": name, "mac": mac, **({"broadcast": broadcast} if broadcast else {})})
    _ok(f"Uloženo: {name}")


@wol.command("rm")
@click.argument("device")
@_ctx
def wol_rm(ctx, device):
    """Odebere uložený počítač."""
    d = _find(_wol(ctx), device, "name", "mac", kind="Počítač")
    _post(ctx, "/api/wol/devices", {"action": "delete", "mac": d["mac"]})
    _ok(f"Odebráno: {d['name']}")


# ── Google Cast ───────────────────────────────────────────────────────────────

def _cast_list(ctx) -> None:
    _table([[d.get("name"), d.get("model") or d.get("type"), d.get("app"), f"{d['volume']} %" if "volume" in d else ""]
            for d in _client(ctx).call("googlecast", "list_devices") or []], ["zařízení", "model", "hraje", "hlasitost"], "Nic nenalezeno, zkus: rpicore cast scan")


cast = _group(cli, "cast", "Google Cast: posílání zvuku a videa do televize a reproduktorů.", _cast_list)
cast.command("list", help="Nalezená zařízení.")(_ctx(_cast_list))


@cast.command("scan")
@_ctx
def cast_scan(ctx):
    """Najde zařízení v síti."""
    click.echo(_dim("  Hledám…"))
    _client(ctx).call("googlecast", "discover", timeout=90)
    _cast_list(ctx)


def _cast_simple(name: str, method: str, said: str, help_: str) -> None:
    @cast.command(name, help=help_)
    @click.argument("device")
    @_ctx
    def cmd(ctx, device):
        _client(ctx).call("googlecast", method, device, timeout=60)
        _ok(f"{device}: {said}")


_cast_simple("play", "play", "hraje", "Pokračuje v přehrávání.")
_cast_simple("pause", "pause", "pauza", "Pozastaví.")
_cast_simple("stop", "stop_playback", "zastaveno", "Zastaví.")
_cast_simple("quit", "quit_app", "aplikace zavřena", "Zavře aplikaci na zařízení.")
_cast_simple("camera", "cast_camera_stream", "ukazuje kameru", "Pustí živý obraz kamery.")


@cast.command("vol")
@click.argument("device")
@click.argument("value", type=click.IntRange(0, 100))
@_ctx
def cast_vol(ctx, device, value):
    """Hlasitost 0–100."""
    _client(ctx).call("googlecast", "set_volume", device, value)
    _ok(f"{device}: hlasitost {value} %")


@cast.command("url")
@click.argument("device")
@click.argument("url")
@click.option("--type", "kind", default="video/mp4", show_default=True, help="Typ, třeba audio/mpeg.")
@click.option("--title", default="RPIcore", help="Název na obrazovce.")
@_ctx
def cast_url(ctx, device, url, kind, title):
    """Pustí adresu s videem nebo zvukem."""
    _client(ctx).call("googlecast", "cast_url", device, url, kind, title, timeout=60)
    _ok(f"{device}: hraje {title}")


@cast.command("youtube")
@click.argument("device")
@click.argument("video")
@_ctx
def cast_youtube(ctx, device, video):
    """Pustí video z YouTube (adresa nebo ID)."""
    u = urllib.parse.urlparse(video)
    vid = urllib.parse.parse_qs(u.query).get("v", [""])[0] or (u.path.rsplit("/", 1)[-1] if u.scheme else video)
    _client(ctx).call("googlecast", "cast_youtube", device, vid, timeout=60)
    _ok(f"{device}: YouTube")


# ── přístup zvenku ────────────────────────────────────────────────────────────

def _tunnel_status(ctx) -> None:
    s = _client(ctx).call("tunnel", "get_status_info")
    click.echo(f"  Tunel     {'běží' if s.get('running') else 'neběží'}" + _dim(f"  ({s.get('backend')})"))
    if s.get("running"):
        click.echo(f"  Adresa    {s.get('public_url')}")
    _route_list(ctx)


def _route_list(ctx) -> None:
    _table([[r.get("service"), r.get("path"), r.get("port")] for r in _client(ctx).call("tunnel", "list_routes") or []],
           ["služba", "cesta", "port"], "Nic se nezveřejňuje.")


tunnel = _group(cli, "tunnel", "Tunel do internetu (Cloudflare, ngrok, bore).", _tunnel_status)
tunnel.command("status", help="Stav, adresa a zveřejněné služby.")(_ctx(_tunnel_status))


@tunnel.command("quick")
@click.argument("port", type=click.IntRange(1, 65535))
@_yes
@_ctx
def tunnel_quick(ctx, port, yes):
    """Zveřejní PORT na dočasné adrese, bez účtu. Zastaví ho: rpicore stop tunnel"""
    _sure(f"Port {port} uvidí kdokoli na internetu, kdo zná adresu. Zveřejnit?", yes)
    _ok(f"Adresa: {_client(ctx).call('tunnel', 'quick_tunnel', port, timeout=120)}")


@tunnel.command("login")
@click.argument("name")
@_ctx
def tunnel_login(ctx, name):
    """Nastaví jméno a heslo, na které se tunel zeptá u služeb bez vlastního přihlášení."""
    _client(ctx).call("tunnel", "set_login", name, _new_password("Heslo"))
    _ok("Přihlášení nastaveno, platí hned")


route = _group(tunnel, "route", "Zveřejněné služby.", _route_list)


@route.command("add")
@click.argument("service")
@click.argument("path")
@click.argument("port", type=click.IntRange(1, 65535))
@_ctx
def route_add(ctx, service, path, port):
    """Zveřejní službu (rpicore tunnel route add panel / 8888)."""
    _client(ctx).call("tunnel", "add_route", service, path, port, timeout=90)
    _ok(f"{service}: {path} → {port}")


@route.command("rm")
@click.argument("service")
@_ctx
def route_rm(ctx, service):
    """Přestane službu zveřejňovat."""
    _client(ctx).call("tunnel", "remove_route", service, timeout=90)
    _ok(f"{service} už není zveřejněná")


cf = _group(tunnel, "cloudflare", "Pojmenovaný tunel Cloudflare (potřebuje účet a doménu).")


@cf.command("list")
@_ctx
def cf_list(ctx):
    """Tunely na tvém účtu."""
    _table([[t.get("name"), t.get("id")] for t in _client(ctx).call("tunnel", "cf_list", timeout=60) or []], ["tunel", "id"], "Žádné tunely.")


@cf.command("login")
@_ctx
def cf_login(ctx):
    """Přihlásí Pi k účtu, odkaz k otevření je v logu."""
    _client(ctx).call("tunnel", "cf_login", timeout=300)
    _ok("Hotovo, odkaz k přihlášení ukáže: rpicore logs -m tunnel")


@cf.command("create")
@click.argument("name")
@_ctx
def cf_create(ctx, name):
    """Vytvoří tunel."""
    _ok(f"Tunel vytvořen: {_client(ctx).call('tunnel', 'cf_create', name, timeout=90)}")


@cf.command("dns")
@click.argument("host")
@_ctx
def cf_dns(ctx, host):
    """Nasměruje doménu na tunel."""
    _client(ctx).call("tunnel", "cf_dns", host, timeout=90)
    _ok(f"{host} vede na tunel")


@cf.command("delete")
@click.argument("name")
@_yes
@_ctx
def cf_delete(ctx, name, yes):
    """Smaže tunel z účtu."""
    _sure(f"Smazat tunel {name} z účtu Cloudflare?", yes)
    _client(ctx).call("tunnel", "cf_delete", name, timeout=90)
    _ok(f"Tunel {name} smazán")


def _tailscale_status(ctx) -> None:
    c = _client(ctx)
    st = c.status()
    if "tailscale" in st.get("modules", {}):
        s = c.call("tailscale", "get_status_info", timeout=60)
        click.echo(f"  Tailscale   {click.style('připojeno', fg='green') if s.get('connected') else 'odpojeno'}"
                   + _dim(f"  {s.get('ip', '')}  {s.get('hostname', '')}"))
    s = _system(ctx, "mytail")
    for key, text in (("funnel", "Z internetu"), ("lan", "Domácí síť"), ("exit", "Výstupní uzel")):
        click.echo(f"  {text:13s} {_onoff(s.get(key))}")


tailscale = _group(cli, "tailscale", "Tailscale: přístup z internetu, domácí síť a výstupní uzel.", _tailscale_status)
tailscale.command("status", help="Co je zapnuté.")(_ctx(_tailscale_status))


def _tailscale_switch(name: str, text: str, help_: str, ask: str = "") -> None:
    @tailscale.command(name, help=help_)
    @click.argument("state", type=ON_OFF)
    @_yes
    @_ctx
    def cmd(ctx, state, yes):
        if ask and state == "on":
            _sure(ask, yes)
        _system(ctx, "mytail_set", key=name, on=state == "on")
        _ok(f"{text}: {'zapnuto' if state == 'on' else 'vypnuto'}")


_tailscale_switch("funnel", "Přístup z internetu", "Přístup z internetu (Funnel): on | off.", "Přihlašovací stránku uvidí kdokoli na internetu. Zapnout?")
_tailscale_switch("lan", "Domácí síť", "Přístup k domácí síti přes Tailscale: on | off.")
_tailscale_switch("exit", "Výstupní uzel", "Internet přes Pi (exit node): on | off.")


# ── přístup a hesla ───────────────────────────────────────────────────────────

_ROLES = ("admin", "editor", "read", "custom", "default")


def _access(ctx) -> dict:
    return _client(ctx).get("/api/acl")


def _access_list(ctx) -> None:
    d = _access(ctx)
    modes = {"acl": "podle zařízení", "login_only": "stačí heslo", "open": "bez hesla"}
    meta = d.get("meta") or {}
    click.echo(f"  Přístup   {modes.get(meta.get('mode'), meta.get('mode') or '—')}")
    _table([[e.get("ip"), e.get("label"), e.get("role") or "default", str(e.get("last_seen") or "")[:16].replace("T", " ")] for e in d.get("entries") or []],
           ["adresa", "název", "role", "naposledy"], "Žádná zařízení.")


access = _group(cli, "access", "Kdo smí co: zařízení a role.", _access_list)
access.command("list", help="Vypíše zařízení a jejich role.")(_ctx(_access_list))


def _entry(ctx, device: str) -> dict:
    return _find(_access(ctx).get("entries") or [], device, "ip", "label", kind="Zařízení")


@access.command("set")
@click.argument("device")
@click.argument("role", type=click.Choice(["admin", "editor", "read", "default"]))
@_ctx
def access_set(ctx, device, role):
    """Dá zařízení (adresa nebo název) roli."""
    e = _entry(ctx, device)
    _post(ctx, "/api/acl/set", {"ip": e["ip"], "role": role})
    _ok(f"{e.get('label') or e['ip']}: {role}")


@access.command("label")
@click.argument("device")
@click.argument("name")
@_ctx
def access_label(ctx, device, name):
    """Pojmenuje zařízení."""
    _post(ctx, "/api/acl/label", {"ip": _entry(ctx, device)["ip"], "label": name})
    _ok(f"Uloženo: {name}")


@access.command("rm")
@click.argument("device")
@_yes
@_ctx
def access_rm(ctx, device, yes):
    """Zapomene zařízení, příště dostane výchozí oprávnění."""
    e = _entry(ctx, device)
    _sure(f"Zapomenout {e.get('label') or e['ip']}?", yes)
    _post(ctx, "/api/acl/delete", {"ip": e["ip"]})
    _ok("Zapomenuto")


@access.command("mode")
@click.argument("mode", type=click.Choice(["devices", "password", "open"]))
@_yes
@_ctx
def access_mode(ctx, mode, yes):
    """Jak se přístup hlídá: devices (podle rolí), password (stačí heslo), open (bez hesla)."""
    if mode == "open":
        _sure("Panel půjde ovládat bez hesla. Opravdu?", yes)
    _post(ctx, "/api/acl/meta", {"mode": {"devices": "acl", "password": "login_only"}.get(mode, mode)})
    _ok({"devices": "Přístup podle zařízení", "password": "Stačí heslo", "open": "Bez hesla"}[mode])


@access.command("roles")
@click.argument("role", required=False, type=click.Choice(["editor", "read", "default"]))
@click.option("--allow", multiple=True, help="Přidat oprávnění, třeba config:camera.")
@click.option("--deny", multiple=True, help="Odebrat oprávnění.")
@click.option("--reset", is_flag=True, help="Vrátit původní.")
@_ctx
def access_roles(ctx, role, allow, deny, reset):
    """Co která role smí: vypíše, nebo změní.

    \b
    rpicore access roles read --allow config:camera
    """
    d = _access(ctx)
    roles, known = d.get("roles") or {}, d.get("all_perms") or []
    if role and (allow or deny or reset):
        if bad := [p for p in (*allow, *deny) if p.partition(":")[0] not in known]:
            raise CliError(f"Oprávnění „{bad[0]}“ neznám. Známá: {', '.join(known)}")
        if reset and role == "default":
            raise CliError("Výchozí oprávnění nemá původní podobu, uprav ho přes --allow a --deny.")
        perms = None if reset else [p for p in dict.fromkeys([*roles[role]["perms"], *allow]) if p not in deny]
        _post(ctx, "/api/acl/role", {"role": role, "perms": perms})
        roles = _access(ctx).get("roles") or {}
        _ok(f"Role {role} uložena")
    for name, r in roles.items():
        if role in (None, name):
            click.echo(f"  {click.style(name.ljust(8), fg='cyan')} {', '.join(r.get('perms') or []) or '—'}" + (_dim("  (upravená)") if r.get("changed") else ""))


@cli.command("password")
@click.option("--gateway", is_flag=True, help="Heslo pro vstup z internetu místo hesla RPIcore.")
@_ctx
def password(ctx, gateway):
    """Změní heslo do panelu. Zeptá se na současné i nové."""
    old = click.prompt("Současné heslo RPIcore", hide_input=True)
    _post(ctx, "/api/password", {"old": old, "new": _new_password("Nové heslo"), "target": "gateway" if gateway else "rpicore"})
    _ok("Heslo pro vstup z internetu změněno" if gateway else "Heslo změněno, panel i aplikace se přihlásí znovu")


# ── vývoj ─────────────────────────────────────────────────────────────────────

dev = _group(cli, "dev", "Skripty, procesy a uložené hodnoty.")


@dev.command("login")
@click.argument("name")
@_ctx
def dev_login(ctx, name):
    """Nastaví jméno a heslo pro webový server."""
    _client(ctx).call("dev", "set_login", name, _new_password("Heslo"))
    _ok("Přihlášení nastaveno, platí hned")


@dev.command("scripts")
@_ctx
def dev_scripts(ctx):
    """Skripty ve složce na Pi."""
    _table([[s] for s in _client(ctx).call("dev", "list_scripts") or []], empty="Žádné skripty.")


@dev.command("script", context_settings={"ignore_unknown_options": True})
@click.argument("name")
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@_ctx
def dev_script(ctx, name, args):
    """Spustí na Pi skript ze složky a vypíše výstup."""
    r = _client(ctx).call("dev", "run_script", name, list(args), timeout=320)
    click.echo(r.get("stdout") or "", nl=False)
    click.echo(r.get("stderr") or "", nl=False, err=True)
    ctx.exit(int(r.get("exit_code") or 0))


@dev.command("ps")
@_ctx
def dev_ps(ctx):
    """Procesy, které RPIcore hlídá."""
    _table([[p["name"], "běží" if p.get("running") else "zastaven", p.get("pid"), p.get("cmd")] for p in _client(ctx).call("dev", "list_processes") or []],
           ["název", "stav", "pid", "příkaz"], "Žádné procesy.")


@dev.command("start")
@click.argument("name")
@click.argument("command")
@_ctx
def dev_start(ctx, name, command):
    """Spustí proces a hlídá ho."""
    _ok(f"{name}: PID {_client(ctx).call('dev', 'start_process', name, command)}")


@dev.command("stop")
@click.argument("name")
@_ctx
def dev_stop(ctx, name):
    """Zastaví proces."""
    _client(ctx).call("dev", "stop_process", name)
    _ok(f"{name}: zastaven")


@dev.command("output")
@click.argument("name")
@click.option("-n", "lines", default=50, show_default=True, help="Počet řádků.")
@_ctx
def dev_output(ctx, name, lines):
    """Výstup procesu."""
    for line in _client(ctx).call("dev", "get_process_output", name, lines) or []:
        click.echo(str(line).rstrip("\n"))


@dev.command("kv")
@click.argument("key", required=False)
@click.argument("value", required=False)
@click.option("--rm", "remove", is_flag=True, help="Smazat.")
@_ctx
def dev_kv(ctx, key, value, remove):
    """Uložené hodnoty: vypíše všechny, jednu, nebo ji uloží."""
    c = _client(ctx)
    if key is None:
        return _table([[k, json.dumps(v, ensure_ascii=False)] for k, v in (_redact(c.call("dev", "kv_list")) or {}).items()], ["klíč", "hodnota"], "Nic uloženého.")
    if remove:
        c.call("dev", "kv_delete", key)
        _ok(f"Smazáno: {key}")
    elif value is None:
        click.echo("  " + json.dumps(c.call("dev", "kv_get", key), ensure_ascii=False))
    else:
        c.call("dev", "kv_set", key, _parse_value(value))
        _ok(f"{key} = {value}")


# ── Pi a rozcestník ───────────────────────────────────────────────────────────

system = _group(cli, "system", "Raspberry Pi: restart, vypnutí, ventilátor, USB.")


def _power(name: str, ask: str, help_: str) -> None:
    @system.command(name, help=help_)
    @_yes
    @_ctx
    def cmd(ctx, yes):
        _sure(ask, yes)
        _ok(_system(ctx, name).get("message") or "Hotovo")


_power("reboot", "Restartovat celé Raspberry Pi?", "Restartuje Pi.")
_power("poweroff", "Vypnout Raspberry Pi? Zapneš ho jen odpojením a zapojením napájení.", "Vypne Pi.")


@system.command("fan")
@click.argument("state", required=False, type=ON_OFF)
@_ctx
def system_fan(ctx, state):
    """Ventilátor: stav, nebo on | off."""
    r = _system(ctx, "fan" + (f"_{state}" if state else ""))
    click.echo(f"  Ventilátor {_onoff(r.get('on'))}")


@system.command("usb")
@click.option("--reset", is_flag=True, help="Načíst zvukovou kartu znovu.")
@_ctx
def system_usb(ctx, reset):
    """Kontrola zvukové karty na USB."""
    r = _system(ctx, "usb_reset" if reset else "usb")
    click.echo((r.get("text") or r.get("state") or "").strip())


def _portal_status(ctx) -> None:
    s = _client(ctx).status()
    click.echo(f"  WLED      {s.get('wled_url') or '— (není na rozcestníku)'}")
    click.echo(f"  Pi-hole   {'nainstalovaný' if s.get('pihole') else '— (není na rozcestníku)'}")


portal = _group(cli, "portal", "Rozcestník: úvodní stránka Pi s odkazy.", _portal_status)


@portal.command("wled")
@click.argument("address")
@_ctx
def portal_wled(ctx, address):
    """Adresa WLED (none = bez WLED)."""
    c = _client(ctx)
    c.set_config("webui", {"wled_url": "" if address in ("none", "-", "") else address})
    _ok("WLED: " + (c.config("webui").get("wled_url") or "není nastavený"))


@portal.command("update")
@_ctx
def portal_update(ctx):
    """Vytvoří stránku znovu."""
    _ok(f"Rozcestník: {_post(ctx, '/api/portal/update', {}).get('path')}")


# ── události ──────────────────────────────────────────────────────────────────

@cli.command("events")
@click.argument("types", nargs=-1)
@_json
@_ctx
def events(ctx, types, as_json):
    """Živě vypisuje události (rpicore events camera feeder). Ctrl+C ukončí."""
    c, query = _client(ctx), urllib.parse.urlencode({"types": ",".join(types)}) if types else ""
    if not as_json and sys.stdout.isatty():
        click.echo(_dim("  Čekám na události, Ctrl+C = konec"))
    try:
        while True:
            try:
                name = ""
                with c._request("GET", "/api/events/stream" + (f"?{query}" if query else ""), timeout=60, stream=True) as r:
                    for raw in r:
                        line = raw.decode(errors="replace").rstrip("\n")
                        if line.startswith("event: "):
                            name = line[7:]
                        elif line.startswith("data: "):
                            click.echo(json.dumps({"event": name, "data": json.loads(line[6:])}, ensure_ascii=False) if as_json
                                       else f"{_dim(time.strftime('%H:%M:%S'))}  {click.style(name, fg='cyan')}  {line[6:]}")
            except CliError as e:
                _err(f"{e} Zkouším znovu…")
            except (OSError, ValueError):
                pass
            time.sleep(2)
    except KeyboardInterrupt:
        click.echo()
