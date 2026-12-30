"""`rpicore config` as a menu: choose a module, a section, a setting; everything is saved at once at the end."""
from __future__ import annotations

import re
from typing import Any

import click

from rpicore.cli import fields, ui
from rpicore.cli.client import CliError, Client

_SECRET = "•••"
_NONE = object()


def flatten(d: Any, prefix: str = "") -> dict[str, Any]:
    """{"motion": {"enabled": True}} → {"motion.enabled": True}"""
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        out.update(flatten(v, key + ".") if isinstance(v, dict) and v else {key: v})
    return out


def show(value: Any, field: fields.Field) -> str:
    for v, name in field.choices:
        if v == value and type(v) is type(value):
            return name
    if value is True or value is False:
        return "ano" if value else "ne"
    if value is None or value == "":
        return "—"
    if isinstance(value, dict):
        return f"{len(value)} položek" if value else "—"
    if isinstance(value, list):
        if any(isinstance(x, (dict, list)) for x in value):
            return f"počet: {len(value)}"
        return ", ".join(map(str, value)) or "—"
    return str(value)


def parse(text: str, old: Any) -> Any:
    """What the user typed, as the same kind of value as *old*. ValueError with a text for people."""
    text = text.strip()
    if isinstance(old, list):
        if len(old) == 2 and all(type(x) is int for x in old) and (m := re.fullmatch(r"(\d+)\s*[x×,; ]\s*(\d+)", text)):
            return [int(m[1]), int(m[2])]
        parts = [p for p in re.split(r"[,;\s]+", text) if p]
        return [int(p) for p in parts] if parts and all(p.isdecimal() for p in parts) else parts
    if isinstance(old, (int, float)):
        try:
            n = float(text.replace(",", "."))
        except ValueError:
            raise ValueError("Zadej číslo") from None
        if n != n or abs(n) == float("inf"):
            raise ValueError("Zadej číslo")
        return int(n) if n == int(n) else n
    return text


# ── saving ────────────────────────────────────────────────────────────────────
# Some settings have to be handed over to other programs, the panel does the same after saving.
_AFTER = {("utility", "climate."): ("climate_apply",), ("storage", "smb."): ("apply_smb",), ("camera", "controls."): ("apply_controls",),
          ("network", "pihole.upstream_dns"): ("pihole_set_upstream", "pihole.upstream_dns")}


def save(c: Client, module: str, values: dict[str, Any], running: bool | None = None) -> None:
    c.set_config(module, values)
    if running is None:
        running = (c.status().get("modules", {}).get(module) or {}).get("status") == "running"
    for (mod, start), (method, *keys) in _AFTER.items():
        if running and mod == module and any(k.startswith(start) for k in values):
            c.call(module, method, *(values[k] for k in keys), timeout=120)


# ── the menu ──────────────────────────────────────────────────────────────────

class Editor:
    def __init__(self, c: Client, module: str, running: bool, secret_words: tuple[str, ...]):
        self.c, self.module, self.running, self.words = c, module, running, secret_words
        self.now = flatten(c.config(module, full=True))
        self.new: dict[str, Any] = {}
        known = list(fields.FIELDS.get(module, {}))
        self.keys = sorted(self.now, key=lambda k: (k != "auto_start", known.index(k) if k in known else len(known)))
        self.said = ""

    def value(self, key: str) -> Any:
        return self.new.get(key, self.now.get(key))

    def secret(self, key: str) -> bool:
        return isinstance(self.now.get(key), (str, type(None))) and any(w in key.lower() for w in self.words)

    def put(self, key: str, value: Any) -> None:
        self.new.pop(key, None)
        if value != self.now.get(key) or type(value) is not type(self.now.get(key)):
            self.new[key] = value

    def title(self, *parts: str) -> str:
        return " › ".join(["⬡ Nastavení", self.module, *parts])

    # rows of one page: settings right in *prefix* and the sections under it

    def page(self, prefix: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        sections: list[tuple[str, str]] = []
        for key in self.keys:
            if not key.startswith(prefix):
                continue
            head, dot, _ = key[len(prefix):].partition(".")
            item = ("section" if dot else "field", prefix + head)
            if item not in out and item not in sections:
                (sections if dot else out).append(item)
        return out + sections

    def row(self, kind: str, key: str) -> ui.Row:
        if kind == "section":
            inside = [k for k in self.keys if k.startswith(key + ".")]
            on = self.value(key + ".enabled")
            value = "" if on is None else "zapnuto" if on else "vypnuto"
            changed = sum(k in self.new for k in inside)
            return ui.Row(fields.SECTIONS.get(self.module, {}).get(key, key) + " ›", value, f"změn: {changed}" if changed else "",
                          "green" if on else None)
        f, v = fields.of(self.module, key), self.value(key)
        text = ("nastaveno" if v else "—") if self.secret(key) else show(v, f)
        hint = "● změněno" if key in self.new else f.hint
        return ui.Row(f.label, text, hint if not f.use else f"mění to: {f.use}", "yellow" if key in self.new else "green" if v is True else None, bool(f.use))

    def run(self) -> bool:
        """True = something was saved."""
        saved = False
        with ui.screen():
            while True:
                self.browse("")
                if not self.new:
                    return saved
                what = ui.choose(self.title(), [("save", f"Uložit změny ({len(self.new)})"), ("on", "Pokračovat v úpravách"),
                                                ("drop", "Zahodit změny")], note=self.said)
                if what == "drop":
                    return saved
                if what == "save" and self.store():
                    saved = True

    def browse(self, prefix: str) -> None:
        at = 0
        name = [fields.SECTIONS.get(self.module, {}).get(prefix[:-1], prefix[:-1])] if prefix else []
        while True:
            items = self.page(prefix)
            act, i = ui.menu(self.title(*name), [self.row(*x) for x in items], at, {"s": "uložit"} if self.new else {}, note=self.said)
            self.said = ""
            if act == "back":
                return
            at = max(0, i)
            if act == "s":
                self.store()
                continue
            kind, key = items[i]
            if kind == "section":
                self.browse(key + ".")
            else:
                self.edit(key)

    def edit(self, key: str) -> None:
        f, old = fields.of(self.module, key), self.value(key)
        if f.use:
            self.said = click.style(f"„{f.label}“ se mění jinde: {f.use}", fg="yellow")
        elif isinstance(old, bool):
            self.put(key, not old)
        elif f.choices:
            options = [*f.choices, *([(_NONE, "Jiné…")] if f.free or old not in [v for v, _ in f.choices] else [])]
            now = next((n for n, (v, _) in enumerate(options) if v == old), len(options) - 1)
            got = ui.choose(self.title(f.label), options, now, note=f.hint)
            if got is _NONE:
                self.type_in(key, f, old)
            elif got is not None:
                self.put(key, got)
        elif isinstance(old, dict) or isinstance(old, list) and any(isinstance(x, (dict, list)) for x in old):
            self.said = click.style("Tohle se upravuje v souboru ~/.config/rpicore/config.yaml", fg="yellow")
        else:
            self.type_in(key, f, old)

    def type_in(self, key: str, f: fields.Field, old: Any) -> None:
        secret, problem = self.secret(key), ""
        text = isinstance(old, (str, list)) or old is None
        while True:
            info = [click.style(problem, fg="red")] if problem else []
            info += [f.hint] if f.hint else []
            info += [] if secret else ["Teď: " + click.style(show(old, f), fg="green")]
            info += [click.style("Enter = beze změny" + (", - = prázdné" if text else "")
                                 + (", víc hodnot odděl čárkou" if isinstance(old, list) else ""), fg="bright_black")]
            got = ui.ask(self.title(f.label), "Nová hodnota", info, secret)
            if not (got or "").strip():
                return
            try:
                self.put(key, ([] if isinstance(old, list) else "") if text and got.strip() == "-" else parse(got, old))
                return
            except ValueError as e:
                problem = str(e)

    def store(self) -> bool:
        try:
            save(self.c, self.module, self.new, self.running)
        except CliError as e:
            self.said = click.style("Neuloženo: ", fg="red") + str(e)
            return False
        done, self.new = self.new, {}
        self.now = flatten(self.c.config(self.module, full=True))
        self.keys += [k for k in self.now if k not in self.keys]
        self.said = click.style(f"✔ Uloženo ({len(done)})", fg="green")
        if fields.needs_restart(self.module, done):
            if self.module == "webui":
                self.said += "  Projeví se po restartu: rpicore service restart"
            elif self.running and ui.choose(self.title(), [(False, "Teď ne", f"později: rpicore restart {self.module}"), (True, "Restartovat modul")],
                                            note="Uloženo. Změna se projeví až po restartu modulu."):
                try:
                    self.c.module_action(self.module, "restart")
                    self.said += "  Modul restartován"
                except CliError as e:
                    self.said = click.style("Uloženo, ale modul nejde restartovat: ", fg="red") + str(e)
        return True


def pick_module(names: list[str], state: dict[str, tuple[str, str]]) -> str | None:
    """*state* = {module: (text, color)}"""
    with ui.screen():
        act, i = ui.menu("⬡ Nastavení modulů", [ui.Row(n, *state.get(n, ("", ""))[:1], color=state.get(n, ("", ""))[1] or None) for n in names], search=True)
    return names[i] if act == "enter" else None
