"""
RPIcore CLI.

Všechny příkazy kromě `serve` ovládají BĚŽÍCÍ službu přes její HTTP API (rpicore.cli.client) –
nespouštějí druhou kopii modulů. `serve` je samotná služba (spouští ji systemd).

    rpicore                      přehled (= rpicore status)
    rpicore status [MODUL]       stav serveru / modulu
    rpicore start|stop|restart MODUL
    rpicore config [MODUL [KLÍČ [HODNOTA]]]     bez klíče otevře nabídku
    rpicore feed | camera | media | climate | rule | button | gpio | job | home | storage | network | cast
            tunnel | tailscale | access | password | dev | system | portal | events     (rpicore.cli.commands)
    rpicore call MODUL [METODA [ARGUMENTY…]]
    rpicore logs [-f] [-n 100] [-m MODUL]
    rpicore shell                interaktivní režim s doplňováním (Tab)
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from typing import Any

import click

from rpicore.cli.client import CliError, Client

VERSION = "0.4.0"

STATUS_TXT = {"running": "běží", "stopped": "zastaven", "error": "chyba", "disabled": "vypnutý",
              "not_loaded": "nenačtený", "loading": "načítá se", "starting": "startuje", "stopping": "zastavuje se"}
STATUS_COLOR = {"running": "green", "stopped": "yellow", "error": "red", "starting": "cyan", "stopping": "cyan"}
SECRET_WORDS = ("password", "token", "secret", "apikey", "api_key", "psk", "private")


# ── výstup ─────────────────────────────────────────────────────────────────────

def _ok(msg: str) -> None:
    click.echo(click.style("✔ ", fg="green") + msg)


def _err(msg: str) -> None:
    click.echo(click.style("✘ ", fg="red") + msg, err=True)


def _dim(s: str) -> str:
    return click.style(s, fg="bright_black")


def _bar(pct: float | None, width: int = 16) -> str:
    p = max(0.0, min(100.0, float(pct or 0)))
    n = int(round(p / 100 * width))
    col = "red" if p >= 90 else "yellow" if p >= 70 else "green"
    return click.style("█" * n, fg=col) + _dim("░" * (width - n))


def _dur(s: float | None) -> str:
    s = int(s or 0)
    d, h, m = s // 86400, s // 3600 % 24, s // 60 % 60
    return f"{d} d {h} h" if d else f"{h} h {m} min" if h else f"{m} min"


def _mmss(s: Any) -> str:
    try:
        s = int(float(s))
    except (TypeError, ValueError):
        return "—"
    return f"{s // 60}:{s % 60:02d}"


def _num(v: Any, d: int = 1) -> str:
    try:
        return f"{float(v):.{d}f}".replace(".", ",")
    except (TypeError, ValueError):
        return "—"


def _when(v: Any) -> str:
    """ISO čas → „dnes 07:15“ / „zítra 07:15“ / „6. 12. 07:15“."""
    if not v:
        return "—"
    from datetime import date, datetime, timedelta
    try:
        dt = datetime.fromisoformat(str(v)) if not isinstance(v, (int, float)) else datetime.fromtimestamp(v)
    except ValueError:
        return str(v)
    d = dt.date()
    day = "dnes" if d == date.today() else "zítra" if d == date.today() + timedelta(days=1)         else "včera" if d == date.today() - timedelta(days=1) else f"{d.day}. {d.month}."
    return f"{day} {dt:%H:%M}"


def _redact(obj: Any, key: str = "") -> Any:
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if obj and isinstance(obj, str) and any(w in key.lower() for w in SECRET_WORDS):
        return "•••"
    return obj


def _flatten(d: Any, prefix: str = "") -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(d, dict) and d:
        for k, v in d.items():
            out += _flatten(v, f"{prefix}.{k}" if prefix else str(k))
    else:
        out.append((prefix, d))
    return out


def _fmt_val(v: Any) -> str:
    if isinstance(v, bool):
        return click.style("ano", fg="green") if v else click.style("ne", fg="yellow")
    if v is None:
        return _dim("—")
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _print_tree(d: Any) -> None:
    rows = _flatten(_redact(d))
    w = min(36, max((len(k) for k, _ in rows), default=0))
    for k, v in rows:
        click.echo(f"  {click.style(k.ljust(w), fg='cyan')}  {_fmt_val(v)}")


def _print_result(r: Any, as_json: bool = False) -> None:
    if as_json:
        click.echo(json.dumps(r, indent=2, ensure_ascii=False))
    elif r is None:
        _ok("hotovo")
    elif isinstance(r, (dict, list)) and r:
        if isinstance(r, list) and all(not isinstance(x, (dict, list)) for x in r):
            for x in r:
                click.echo(f"  {x}")
        elif isinstance(r, list) and all(isinstance(x, dict) for x in r):
            for i, x in enumerate(r):
                if i:
                    click.echo(_dim("  ─"))
                _print_tree(x)
        else:
            _print_tree(r)
    else:
        click.echo(_fmt_val(r))


def _parse_value(text: str) -> Any:
    """Hodnota z příkazové řádky: 7, 3.5, true, null, [1,2], {a: 1} (YAML), jinak text."""
    import yaml
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return text


# ── kontext ────────────────────────────────────────────────────────────────────

def _client(ctx: click.Context) -> Client:
    root = ctx.find_root()
    root.ensure_object(dict)
    if "client" not in root.obj:
        root.obj["client"] = Client(root.params.get("url"), timeout=30)
    return root.obj["client"]


def _module_names(st: dict) -> list[str]:
    return sorted(set(st.get("available", [])) | set(st.get("modules", {})))


def _check_module(st: dict, name: str) -> None:
    if name not in _module_names(st):
        raise CliError(f"Modul '{name}' neexistuje. Dostupné: {', '.join(_module_names(st))}")


class Group(click.Group):
    """Chyby klienta jako jedna červená řádka, ne traceback; prefix příkazu stačí (`rpicore stat`)."""

    def get_command(self, ctx, name):
        cmd = super().get_command(ctx, name)
        if cmd is not None:
            return cmd
        hits = [c for c in self.list_commands(ctx) if c.startswith(name) and not self.commands[c].hidden]
        return super().get_command(ctx, hits[0]) if len(hits) == 1 else None

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except CliError as e:
            _err(str(e))
            ctx.exit(1)


class Root(Group):
    """Všechny příkazy: nápověda po skupinách, moduly jdou napsat i svým jménem."""

    ALIASES = {"smarthome": "home", "automation": "rule", "googlecast": "cast", "fishfeeder": "feed"}
    SECTIONS = (
        ("Server a moduly", "status list monitor start stop restart enable disable autostart config logs events service"),
        ("Části RPIcore", "feed camera media climate rule button gpio job home storage network cast"),
        ("Přístup a zařízení", "tunnel tailscale access password portal system"),
        ("Pro pokročilé", "call run dev shell serve"),
    )

    def get_command(self, ctx, name):
        return super().get_command(ctx, name if name in self.commands else self.ALIASES.get(name, name))

    def format_commands(self, ctx, formatter):
        left = {n: c for n, c in self.commands.items() if not c.hidden}
        for title, names in (*self.SECTIONS, ("Další", None)):
            rows = [(n, left.pop(n).get_short_help_str(72)) for n in (names.split() if names else sorted(left)) if n in left]
            if rows:
                with formatter.section(title):
                    formatter.write_dl(rows)


# ── kořen ──────────────────────────────────────────────────────────────────────

@click.group(cls=Root, invoke_without_command=True,
             context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100})
@click.version_option(VERSION, prog_name="rpicore")
@click.option("--url", envvar="RPICORE_URL", default=None, metavar="URL",
              help="Adresa serveru (výchozí: místní služba). Mimo Pi se zeptá na heslo (nebo RPICORE_PASSWORD).")
@click.option("--verbose", "-v", is_flag=True, hidden=True)
@click.pass_context
def cli(ctx, url, verbose):
    """RPIcore — ovládání domácího serveru z příkazové řádky.

    \b
    Příklady:
      rpicore                         přehled serveru
      rpicore restart camera          restart modulu
      rpicore config                  nastavení v nabídce se šipkami
      rpicore config utility climate.altitude_m 250
      rpicore media radio play 1      pustí první rádio
      rpicore call media set_volume 40
      rpicore logs -f -m camera       živý log kamery
      rpicore shell                   interaktivní režim (Tab doplňuje)
    """
    ctx.ensure_object(dict)
    if ctx.invoked_subcommand is None:
        ctx.invoke(status)


# ── přehled ────────────────────────────────────────────────────────────────────

def _render_overview(st: dict) -> list[str]:
    L: list[str] = []
    h, s = st.get("host", {}), st.get("stats", {})
    L.append(click.style("⬡ RPIcore", fg="cyan", bold=True) + "  " + click.style(h.get("hostname", "?"), bold=True)
             + _dim(f"  {h.get('ip', '')}  ·  běží {_dur(h.get('uptime_s'))}  ·  {time.strftime('%H:%M:%S')}"))
    L.append("")
    temp = s.get("cpu_temp")
    tcol = "red" if (temp or 0) >= 80 else "yellow" if (temp or 0) >= 65 else "green"
    L.append(f"  CPU     {_bar(s.get('cpu_percent'))} {_num(s.get('cpu_percent'), 0):>4} %   "
             + _dim(f"{int(s.get('cpu_freq_mhz') or 0)} MHz") + "   teplota " + click.style(f"{_num(temp)} °C", fg=tcol))
    L.append(f"  RAM     {_bar(s.get('ram_percent'))} {_num(s.get('ram_percent'), 0):>4} %   "
             + _dim(f"{int(s.get('ram_used_mb') or 0)} / {int(s.get('ram_total_mb') or 0)} MB"))
    L.append(f"  Disk    {_bar(s.get('disk_percent'))} {_num(s.get('disk_percent'), 0):>4} %   "
             + _dim(f"{_num(s.get('disk_free_gb'))} GB volno"))
    adv = st.get("advice") or {}
    if adv.get("issues"):
        L.append(click.style("  ⚠ Vysoká zátěž: " + ", ".join(adv["issues"]), fg="yellow"))
    L.append("")

    c = st.get("climate")
    if c:
        if c.get("ts"):
            sea = f" (u moře {_num(c['pressure_sea'], 0)})" if c.get("pressure_sea") is not None else ""
            stale = click.style("  data nejsou aktuální", fg="red") if c.get("stale") or c.get("error") else ""
            L.append(f"  Klima   {_num(c.get('temperature'))} °C  ·  {_num(c.get('humidity'), 0)} %  ·  "
                     f"{_num(c.get('pressure'), 0)} hPa{sea}" + stale)
        elif c.get("error"):
            L.append("  Klima   " + click.style("čidlo neodpovídá: " + c["error"], fg="red"))
    f = st.get("feeder")
    if f:
        if f.get("feeding"):
            pr = f.get("progress") or [0, 0]
            L.append("  Krmítko " + click.style(f"krmím… cyklus {pr[0]}/{pr[1]}", fg="cyan"))
        else:
            nxt = _when(f.get("next_feed"))
            L.append(f"  Krmítko připraveno  ·  další {nxt}" + (_dim("  (rozvrh vypnutý)") if not f.get("schedule_enabled") else ""))
    m = st.get("media")
    if m and m.get("state") not in (None, "offline"):
        icon = {"play": "▶", "pause": "⏸", "stop": "■"}.get(m.get("state"), "?")
        if m.get("state") == "stop":
            L.append(f"  Média   {icon} zastaveno" + _dim(f"  ·  hlasitost {_num(m.get('volume'), 0)} %"))
        else:
            who = f" – {m['artist']}" if m.get("artist") and m.get("artist") != m.get("title") else ""
            pos = f"{_mmss(m.get('elapsed'))} / {_mmss(m.get('duration'))}" if m.get("duration") else ("rádio" if m.get("radio") else "")
            L.append(f"  Média   {icon} {m.get('title', '')}{who}" + _dim(f"  {pos}  ·  hlasitost {_num(m.get('volume'), 0)} %"))
    if c or f or m:
        L.append("")

    mods, auto = st.get("modules", {}), st.get("autostart", {})
    names = [n for n in _module_names(st) if n != "tailscale"]
    L.append(_dim(f"  {'MODUL':14s} {'STAV':12s} AUTOSTART"))
    for n in sorted(names, key=lambda n: (mods.get(n, {}).get("status") != "running", n)):
        info = mods.get(n)
        stt = info.get("status", "?") if info else "not_loaded"
        a = (info or {}).get("config", {}).get("auto_start") if info else auto.get(n)
        dot = click.style("●", fg=STATUS_COLOR.get(stt, "bright_black"))
        L.append(f"  {n:14s} {dot} {STATUS_TXT.get(stt, stt):10s} {click.style('★', fg='yellow') if a else ''}")
    return L


@cli.command("status")
@click.argument("module", required=False)
@click.option("--json", "as_json", is_flag=True, help="Výstup jako JSON.")
@click.pass_context
def status(ctx, module, as_json):
    """Přehled serveru, nebo podrobný stav MODULU."""
    c = _client(ctx)
    st = c.status()
    if not module:
        if as_json:
            click.echo(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            click.echo("\n".join(_render_overview(st)))
        return
    _check_module(st, module)
    if module not in st.get("modules", {}):
        raise CliError(f"Modul '{module}' není načtený – spusť ho: rpicore start {module}")
    info = c.call(module, "get_status_info", timeout=60)
    if isinstance(info, dict):
        info.pop("config", None)          # konfigurace: rpicore config MODUL
    if as_json:
        click.echo(json.dumps(_redact(info), indent=2, ensure_ascii=False))
    else:
        click.echo(click.style(f"  {module}", bold=True) + _dim("  (konfigurace: rpicore config " + module + ")"))
        _print_tree(info)


@cli.command("list")
@click.pass_context
def list_modules(ctx):
    """Seznam modulů se stavem a popisem."""
    st = _client(ctx).status()
    mods, auto = st.get("modules", {}), st.get("autostart", {})
    for n in _module_names(st):
        info = mods.get(n)
        stt = info.get("status", "?") if info else "not_loaded"
        a = info.get("config", {}).get("auto_start") if info else auto.get(n)
        dot = click.style("●", fg=STATUS_COLOR.get(stt, "bright_black"))
        desc = (info or {}).get("description", "")
        click.echo(f"  {n:14s} {dot} {STATUS_TXT.get(stt, stt):10s} {click.style('★', fg='yellow') if a else ' '}  {_dim(desc)}")
    click.echo(_dim("\n  ★ = spouští se po startu  ·  rpicore start|stop|restart MODUL  ·  rpicore autostart MODUL on|off"))


@cli.command("monitor")
@click.option("--interval", "-i", default=2.0, show_default=True, help="Obnovení v sekundách.")
@click.pass_context
def monitor(ctx, interval):
    """Živý přehled (Ctrl+C ukončí)."""
    c = _client(ctx)
    tty = sys.stdout.isatty()
    try:
        while True:
            try:
                lines = _render_overview(c.status())
            except CliError as e:
                lines = [click.style(f"✘ {e}", fg="red")]
            if tty:
                click.echo("\033[H\033[J", nl=False)
            click.echo("\n".join(lines) + _dim("\n\n  Ctrl+C = konec"))
            time.sleep(max(0.5, interval))
    except KeyboardInterrupt:
        click.echo()


# ── moduly ─────────────────────────────────────────────────────────────────────

def _module_cmd(action: str, verb: str, help_text: str):
    @click.argument("modules", nargs=-1, required=True)
    @click.pass_context
    def cmd(ctx, modules):
        c = _client(ctx)
        st = c.status()
        for m in modules:
            _check_module(st, m)
        bad = False
        for m in modules:
            if m == "webui" and action in ("stop", "disable"):
                raise CliError("WebUI nejde zastavit – přes něj CLI se službou mluví. Zastav celou službu: rpicore service stop")
            try:
                c.module_action(m, action)
                _ok(f"{m}: {verb}")
            except CliError as e:
                if len(modules) == 1:
                    raise
                bad = True
                _err(f"{m}: {e}")
        if bad:
            ctx.exit(1)
    cmd.__doc__ = help_text
    return cmd


cli.command("start")(_module_cmd("start", "spuštěn", "Spustí MODUL(y)."))
cli.command("stop")(_module_cmd("stop", "zastaven", "Zastaví MODUL(y)."))
cli.command("restart")(_module_cmd("restart", "restartován", "Restartuje MODUL(y)."))
cli.command("enable")(_module_cmd("enable", "spuštěn a zapnutý po startu", "Spustí MODUL a zapne mu autostart."))
cli.command("disable")(_module_cmd("disable", "zastaven a vypnutý po startu", "Zastaví MODUL a vypne mu autostart."))
cli.command("install", hidden=True)(_module_cmd("enable", "spuštěn a zapnutý po startu", "Starý název pro enable."))
cli.command("remove", hidden=True)(_module_cmd("disable", "zastaven a vypnutý po startu", "Starý název pro disable."))


@cli.command("autostart")
@click.argument("module")
@click.argument("state", type=click.Choice(["on", "off"]))
@click.pass_context
def autostart(ctx, module, state):
    """Zapne/vypne spouštění MODULU po startu (nespouští ani nezastavuje)."""
    c = _client(ctx)
    _check_module(c.status(), module)
    c.module_action(module, "autostart_on" if state == "on" else "autostart_off")
    _ok(f"{module}: autostart {'zapnutý' if state == 'on' else 'vypnutý'}")


# ── konfigurace ────────────────────────────────────────────────────────────────

@cli.command("config")
@click.argument("module", required=False)
@click.argument("key", required=False)
@click.argument("value", required=False)
@click.option("--json", "as_json", is_flag=True, help="Výstup jako JSON.")
@click.option("-l", "--list", "as_list", is_flag=True, help="Jen vypsat, bez nabídky.")
@click.pass_context
def config(ctx, module, key, value, as_json, as_list):
    """Nastavení modulů: nabídka se šipkami, výpis, nebo změna jedné hodnoty.

    \b
    rpicore config                           nabídka všech modulů
    rpicore config media                     nabídka nastavení modulu
    rpicore config media --list              jen vypíše všechno
    rpicore config media spotify             vypíše jen část
    rpicore config media volume 60           nastaví hodnotu
    rpicore config utility climate.enabled false
    Hodnota se čte jako YAML: 7, 3.5, true, null, [07:15, "19:00"].
    """
    from rpicore.cli import configure, fields, ui
    c = _client(ctx)
    st = c.status()
    menu = ui.possible() and not as_json and not as_list
    if not module:
        if not menu:
            raise CliError(f"Napiš, který modul: rpicore config MODUL. Moduly: {', '.join(_module_names(st))}")
        while True:
            state = {n: (STATUS_TXT.get(i.get("status", ""), ""), STATUS_COLOR.get(i.get("status", ""), "")) for n, i in st.get("modules", {}).items()}
            name = configure.pick_module(_module_names(st), state)
            if name is None:
                return
            _edit_config(c, st, name)
            st = c.status()
    _check_module(st, module)
    if value is not None:
        v = _parse_value(value)
        running = (st.get("modules", {}).get(module) or {}).get("status") == "running"
        configure.save(c, module, {key: v}, running)
        _ok(f"{module}.{key} = {json.dumps(_redact(v, key), ensure_ascii=False)}")
        if fields.needs_restart(module, [key]) and (running or module == "webui"):
            click.echo(_dim("  Projeví se až po: rpicore " + ("service restart" if module == "webui" else "restart " + module)))
        return
    if not key and menu:
        return _edit_config(c, st, module)
    cfg = c.config(module)
    if key:
        cur: Any = cfg
        for part in key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                raise CliError(f"Klíč '{key}' v konfiguraci modulu {module} není.")
            cur = cur[part]
        cfg = cur
    if as_json:
        click.echo(json.dumps(_redact(cfg, key or ""), indent=2, ensure_ascii=False))
    elif isinstance(cfg, dict):
        rows = _flatten(_redact(cfg, key or ""), key or "")
        w = min(40, max((len(k) for k, _ in rows), default=0))
        for k, v in rows:
            click.echo(f"  {click.style(k.ljust(w), fg='cyan')}  {_fmt_val(v)}")
    else:
        click.echo(_fmt_val(_redact(cfg, key or "")))


def _edit_config(c: Client, st: dict, module: str) -> None:
    from rpicore.cli import configure
    running = (st.get("modules", {}).get(module) or {}).get("status") == "running"
    if configure.Editor(c, module, running, SECRET_WORDS).run():
        _ok(f"{module}: nastavení uloženo")


# ── volání metod ───────────────────────────────────────────────────────────────

@cli.command("call", context_settings={"ignore_unknown_options": True})
@click.argument("module")
@click.argument("method", required=False)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.option("--json", "as_json", is_flag=True, help="Výstup jako JSON.")
@click.pass_context
def call(ctx, module, method, args, as_json):
    """Zavolá METODU modulu; bez metody vypíše, co modul umí.

    \b
    rpicore call camera                      seznam metod
    rpicore call camera set_mode away
    rpicore call media set_volume 40
    rpicore call fishfeeder set_schedule "[07:15]" enabled=true
    Argumenty se čtou jako YAML; tvar klíč=hodnota je pojmenovaný argument.
    """
    c = _client(ctx)
    if not method:
        ms = c.methods(module)
        w = max((len(m["name"]) for m in ms), default=0)
        for m in ms:
            click.echo(f"  {click.style(m['name'].ljust(w), fg='cyan')} {_dim(m['sig'])}" + (f"\n  {' ' * w} {m['doc']}" if m.get("doc") else ""))
        return
    pos, kw = [], {}
    for a in args:
        k, eq, v = a.partition("=")
        if eq and k.isidentifier():
            kw[k] = _parse_value(v)
        else:
            pos.append(_parse_value(a))
    _print_result(c.call(module, method, *pos, timeout=120, **kw), as_json)


# ── logy ───────────────────────────────────────────────────────────────────────

def _color_log(line: str) -> str:
    for word, col in (("ERROR", "red"), ("CRITICAL", "red"), ("WARNING", "yellow"), ("DEBUG", "bright_black")):
        if f" {word} " in line[:60]:
            return click.style(line, fg=col)
    return line


@cli.command("logs")
@click.option("-n", "lines", default=50, show_default=True, help="Počet řádků.")
@click.option("-f", "--follow", is_flag=True, help="Sledovat živě (Ctrl+C ukončí).")
@click.option("-m", "--module", "mod", default="", help="Jen řádky obsahující tento text (např. název modulu).")
@click.pass_context
def logs(ctx, lines, follow, mod):
    """Log služby (stejný jako stránka Logy ve WebUI)."""
    c = _client(ctx)
    for line in c.logs(lines, mod):
        click.echo(_color_log(line))
    if not follow:
        return
    try:
        while True:
            try:
                for line in c.follow_logs():
                    if not mod or mod.lower() in line.lower():
                        click.echo(_color_log(line))
            except CliError as e:
                _err(f"{e} – zkouším znovu…")
            except OSError:
                pass
            time.sleep(2)
    except KeyboardInterrupt:
        click.echo()


@cli.command("service")
@click.argument("action", type=click.Choice(["status", "restart", "stop", "start"]), default="status", required=False)
def service(action):
    """Celá služba RPIcore přes systemd: status | restart | stop | start."""
    import subprocess
    cmd = ["systemctl", action, "rpicore"] + (["--no-pager"] if action == "status" else [])
    if action != "status" and os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    sys.exit(subprocess.run(cmd).returncode)


@cli.command("run")
@click.argument("script", type=click.Path(exists=True, dir_okay=False))
@click.argument("args", nargs=-1)
@click.pass_context
def run(ctx, script, args):
    """Spustí Python SKRIPT s proměnnou `rpicore` (klient běžící služby).

    \b
    Ve skriptu např.:  rpicore.call("media", "set_volume", 30)
                       print(rpicore.status()["climate"])
    """
    import runpy
    sys.argv = [script, *args]
    try:
        runpy.run_path(script, init_globals={"rpicore": _client(ctx)}, run_name="__main__")
    except SystemExit:
        pass


# ── interaktivní shell ─────────────────────────────────────────────────────────

def _next_words(words: list[str]) -> list[str]:
    """What can follow these words: commands of a group, or the choices of the next argument."""
    cmd: Any = cli
    while words and isinstance(cmd, click.Group):
        cmd, words = cmd.commands.get(Root.ALIASES.get(words[0], words[0]) if cmd is cli else words[0]), words[1:]
    if isinstance(cmd, click.Group):
        return sorted(n for n, sub in cmd.commands.items() if not sub.hidden)
    args = [p for p in cmd.params if isinstance(p, click.Argument)] if cmd else []
    at = args[len(words)].type if len(words) < len(args) else None
    return list(at.choices) if isinstance(at, click.Choice) else []


@cli.command("shell")
@click.pass_context
def shell(ctx):
    """Interaktivní režim: příkazy bez „rpicore“, Tab doplňuje, šipky = historie."""
    c = _client(ctx)
    try:
        st = c.status()
    except CliError as e:
        raise CliError(str(e))
    mods = _module_names(st)
    cmds = sorted(n for n, cm in cli.commands.items() if not cm.hidden and n not in ("shell", "serve"))
    methods_cache: dict[str, list[str]] = {}
    hist = os.path.expanduser("~/.rpicore_history")
    try:
        import readline

        def complete(text, state):
            buf = readline.get_line_buffer()
            parts = shlex.split(buf) if buf.count('"') % 2 == 0 else buf.split()
            if buf.endswith(" "):
                parts.append("")
            n = len(parts)
            opts: list[str] = []
            if n <= 1:
                opts = cmds + ["help", "exit"]
            elif n == 2 and parts[0] in ("start", "stop", "restart", "enable", "disable", "status", "config", "call", "autostart"):
                opts = mods
            elif n == 3 and parts[0] == "call":
                if parts[1] not in methods_cache:
                    try:
                        methods_cache[parts[1]] = [m["name"] for m in c.methods(parts[1])]
                    except CliError:
                        methods_cache[parts[1]] = []
                opts = methods_cache[parts[1]]
            elif n == 3 and parts[0] == "config":
                try:
                    opts = [k for k, _ in _flatten(c.config(parts[1]))]
                except CliError:
                    opts = []
            elif n == 3 and parts[0] == "autostart":
                opts = ["on", "off"]
            else:
                opts = _next_words(parts[:-1])
            hits = [o for o in opts if o.startswith(text)]
            return hits[state] + " " if state < len(hits) else None

        readline.set_completer(complete)
        readline.set_completer_delims(" ")
        readline.parse_and_bind("tab: complete")
        try:
            readline.read_history_file(hist)
        except OSError:
            pass
    except ImportError:
        readline = None  # type: ignore

    # barva v promptu: readline potřebuje … kolem neviditelných znaků, jinak rozhodí kurzor
    prompt = "\001\033[36m\002rpicore\001\033[0m\002 › " if sys.stdin.isatty() and sys.stdout.isatty() else "rpicore › "
    click.echo(click.style("⬡ RPIcore shell", fg="cyan", bold=True)
               + _dim(f"  {st.get('host', {}).get('hostname', '')}  ·  help = nápověda, Tab doplňuje, exit = konec"))
    try:
        while True:
            try:
                line = input(prompt).strip()
            except EOFError:
                click.echo()
                break
            except KeyboardInterrupt:
                click.echo()
                continue
            if not line:
                continue
            if line in ("exit", "quit", "q"):
                break
            try:
                argv = shlex.split(line)
            except ValueError as e:
                _err(f"Špatné uvozovky: {e}")
                continue
            if argv[0] == "rpicore":
                argv = argv[1:]
            if argv and argv[0] == "help":
                argv = argv[1:] + ["--help"]
            if argv and argv[0] in ("shell", "serve"):
                _err(f"'{argv[0]}' v shellu nejde.")
                continue
            try:
                cli.main(args=argv, obj=ctx.find_root().obj, prog_name="rpicore", standalone_mode=False)
            except click.exceptions.Abort:
                click.echo()
            except click.ClickException as e:
                e.show()
            except CliError as e:
                _err(str(e))
            except SystemExit:
                pass
            except KeyboardInterrupt:
                click.echo()
    finally:
        if readline:
            try:
                readline.set_history_length(1000)
                readline.write_history_file(hist)
            except OSError:
                pass


# ── služba samotná ─────────────────────────────────────────────────────────────

@cli.command("serve")
@click.option("--no-web", is_flag=True, help="Bez webového panelu.")
@click.pass_context
def serve(ctx, no_web):
    """Spustí samotnou službu (tohle dělá systemd – ručně jen pro ladění).

    \b
    Normálně:  sudo systemctl start rpicore
    """
    import socket

    mgr = ctx.obj["manager"]
    bus = ctx.obj["bus"]
    if "utility" not in mgr._loaded:
        try:
            mgr.load("utility")
            mgr.start("utility")
        except Exception as exc:
            _err(f"Could not start utility module: {exc}")
    if not no_web and "webui" not in mgr._loaded:
        try:
            mgr.load("webui")
            mgr.start("webui")
        except Exception as exc:
            _err(f"Could not start webui: {exc}")
    time.sleep(0.5)
    bus.emit("_core.manager_ready", {"manager": mgr})
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = "localhost"
    port = mgr._loaded.get("webui") and mgr._loaded["webui"]._config.get("port", 8888) or 8888
    click.echo("")
    click.echo(click.style("  ⬡  RPIcore running", fg="cyan", bold=True))
    click.echo(f"  Web dashboard : {click.style(f'http://{local_ip}:{port}', fg='green')}")
    click.echo(f"  Loaded modules: {click.style(str(list(mgr._loaded.keys())), fg='white')}")
    click.echo(click.style("  Press Ctrl+C to stop.\n", fg="bright_black"))
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        click.echo("\n  Shutting down…")
        mgr.stop_all()


from rpicore.cli import commands  # noqa: E402,F401  (the groups of commands register themselves in cli)
