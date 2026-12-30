"""Menus for the terminal: arrows, Enter, Esc, typing to filter. Without a terminal nothing here may be used."""
from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from typing import NamedTuple, Sequence

import click

_KEYS = {"\x1b[A": "up", "\x1bOA": "up", "\xe0H": "up", "\x00H": "up", "\x1b[B": "down", "\x1bOB": "down", "\xe0P": "down", "\x00P": "down",
         "\x1b[C": "right", "\x1bOC": "right", "\xe0M": "right", "\x00M": "right", "\x1b[D": "left", "\x1bOD": "left", "\xe0K": "left", "\x00K": "left",
         "\x1b[5~": "pgup", "\xe0I": "pgup", "\x1b[6~": "pgdn", "\xe0Q": "pgdn", "\x1b[H": "home", "\x1b[1~": "home", "\xe0G": "home",
         "\x1b[F": "end", "\x1b[4~": "end", "\xe0O": "end", "\r": "enter", "\n": "enter", "\x1b": "esc", "\x7f": "back", "\x08": "back"}


class Row(NamedTuple):
    text: str
    value: str = ""
    hint: str = ""
    color: str | None = None          # of the value
    dim: bool = False                 # can't be changed here


def possible() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"


def plain(s: str) -> str:
    """For searching: lower case, without diacritics."""
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if not unicodedata.combining(c))


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[:max(0, n - 1)] + "…"


def _key() -> str:
    c = click.getchar()
    return _KEYS.get(c, c)          # Ctrl+C ends the whole command


class screen:
    """A page of its own, the text that was in the terminal comes back afterwards."""

    def __enter__(self):
        click.echo("\033[?1049h\033[?25l", nl=False)

    def __exit__(self, *_):
        click.echo("\033[?25h\033[?1049l", nl=False)


def _draw(title: str, rows: Sequence[Row], shown: list[int], at: int, query: str | None, help_: str, note: str) -> None:
    cols, lines = shutil.get_terminal_size((80, 24))
    cols = max(30, cols - 1)
    room = max(3, lines - 6 - (query is not None) - bool(note))
    top = max(0, min(at - room // 2, len(shown) - room))
    w1 = min(max((len(r.text) for r in rows), default=0), 38, cols - 8)
    w2 = min(max((len(r.value) for r in rows), default=0), max(0, min(34, cols - w1 - 7)))
    out = ["\033[H" + click.style(_cut(title, cols), bold=True), ""]
    if query is not None:
        out.append(click.style(" Hledat: ", fg="cyan") + _cut(query, cols - 12) + "▏")
    for n in range(top, min(top + room, len(shown))):
        r, on = rows[shown[n]], n == at
        text, value = _cut(r.text, w1).ljust(w1), _cut(r.value, w2).ljust(w2)
        hint = _cut(r.hint, cols - w1 - w2 - 7) if cols - w1 - w2 > 16 else ""
        out.append(click.style(" ❯ " if on else "   ", fg="cyan", bold=True)
                   + click.style(text, bold=on, fg="cyan" if on else "bright_black" if r.dim else None) + "  "
                   + click.style(value, fg="bright_black" if r.dim else r.color) + "  " + click.style(hint, fg="bright_black"))
    if not shown:
        out.append(click.style("   nic neodpovídá", fg="bright_black"))
    if len(shown) > room:
        out.append(click.style(f"   {at + 1} z {len(shown)}", fg="bright_black"))
    out.append("")
    if note:
        out.append(_cut(note, cols * 2))
    out.append(click.style(_cut(help_, cols), fg="bright_black"))
    click.echo("\033[K\n".join(out) + "\033[K\033[J", nl=False)


def menu(title: str, rows: Sequence[Row], at: int = 0, actions: dict[str, str] | None = None, search: bool = False,
         note: str = "") -> tuple[str, int]:
    """Let the user choose. Returns ("enter" | "back" | a key of *actions*, number of the row, -1 = none).
    With *search* the letters filter the rows, so *actions* have to be other keys then."""
    actions, query = actions or {}, ""
    help_ = "  ".join(["↑↓ výběr", "Enter potvrdit", *(f"{k} {v}" for k, v in actions.items()),
                       *(["psaní hledá"] if search else []), "Esc zpět"])
    while True:
        want = plain(query).split()
        shown = [i for i, r in enumerate(rows) if all(w in plain(f"{r.text} {r.value} {r.hint}") for w in want)]
        if query:
            at = max(0, min(at, len(shown) - 1))
        at = max(0, min(at, len(shown) - 1))
        _draw(title, rows, shown, at, query if search else None, help_, note)
        k = _key()
        page = max(3, shutil.get_terminal_size((80, 24)).lines - 8)
        here = shown[at] if shown else -1
        if k in ("up", "down"):
            at = (at + (1 if k == "down" else -1)) % max(1, len(shown))
        elif k in ("pgup", "pgdn"):
            at += page if k == "pgdn" else -page
        elif k in ("home", "end"):
            at = 0 if k == "home" else len(shown) - 1
        elif k in actions:
            return k, here
        elif k in ("enter", "right") or k == " " and not search:
            if here >= 0:
                return "enter", here
        elif search and k == "back" and query:
            query = query[:-1]
        elif k in ("esc", "left", "back") or k == "q" and not search:
            if search and query and k == "esc":
                query = ""
            else:
                return "back", here
        elif search and k.isprintable():
            query, at = query + k, 0


def choose(title: str, options: Sequence[tuple], at: int = 0, search: bool = False, note: str = ""):
    """*options* = (value, name[, hint]); returns the value, None = the user went back."""
    act, i = menu(title, [Row(str(o[1]), "", str(o[2]) if len(o) > 2 else "") for o in options], at, search=search, note=note)
    return options[i][0] if act == "enter" else None


def ask(title: str, label: str, info: Sequence[str] = (), secret: bool = False) -> str | None:
    """One line of text on a page of its own. "" = the user only pressed Enter, None = went back."""
    text = ""
    while True:
        cols = max(30, shutil.get_terminal_size((80, 24)).columns - 1)
        seen = "•" * len(text) if secret else text
        room = max(5, cols - len(label) - 5)
        lines = [click.style(_cut(title, cols), bold=True), "", *("  " + x for x in info), "",
                 "  " + label + ": " + click.style(seen[-room:], fg="cyan") + "▏", "",
                 click.style("Enter potvrdit  Esc zpět", fg="bright_black")]
        click.echo("\033[H" + "\033[K\n".join(lines) + "\033[K\033[J", nl=False)
        k = _key()
        if k == "enter":
            return text
        if k == "esc":
            return None
        if k == "back":
            text = text[:-1]
        elif k == "\x15":                   # Ctrl+U
            text = ""
        elif k.rstrip("\r\n").isprintable() and k not in _KEYS.values():       # a pasted text comes at once
            text += k.rstrip("\r\n")
