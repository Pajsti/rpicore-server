"""Name and password asked for by the browser itself (HTTP Basic), for the web server of the dev module and for
what a tunnel publishes. Also how every password of RPIcore is stored."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from typing import Callable

ROUNDS = 100_000             # ~0.3 s on a Pi Zero 2 W
MIN_PASSWORD = 10
WRONG_DELAY = 0.5            # s after a wrong password; they are checked one at a time

# Ports where RPIcore itself serves something with this login → does it ask now? A tunnel doesn't ask there again:
# two of these logins in a row can't work in a browser.
OWN_LOGIN: dict[int, Callable[[], bool]] = {}


def hash_password(pw: str, rounds: int = 0) -> str:
    salt = secrets.token_bytes(16)
    return f"pbkdf2${salt.hex()}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, rounds or ROUNDS).hex()}"


def verify_password(pw: str, stored: str, rounds: int = 0) -> bool:
    if stored.startswith("pbkdf2$"):
        try:
            _, salt, dk = stored.split("$", 2)
            calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), rounds or ROUNDS)
            return hmac.compare_digest(calc.hex(), dk)
        except ValueError:
            return False
    return hmac.compare_digest(hashlib.sha256(pw.encode()).hexdigest(), stored)      # legacy unsalted sha256


def new_login(username: str, password: str) -> dict:
    """{username, password_hash} for the settings; ValueError with a text for the user."""
    name = str(username or "").strip()
    if not name or ":" in name or not name.isprintable():
        raise ValueError("Zadej jméno, dvojtečka v něm být nesmí")
    if len(str(password or "")) < MIN_PASSWORD:
        raise ValueError("Heslo musí mít aspoň 10 znaků")
    return {"username": name, "password_hash": hash_password(str(password))}


class BasicAuth:
    """*users* gives the current [{username, password_hash}], so that a change holds at once."""

    def __init__(self, users: Callable[[], list]):
        self._users = users
        self._key = secrets.token_bytes(32)
        self._good: dict[str, tuple[bytes, str]] = {}     # name → (mark of what the browser sends, hash it fits)
        self._lock = threading.Lock()

    def users(self) -> dict[str, str]:
        return {str(u["username"]): str(u["password_hash"]) for u in self._users() or []
                if isinstance(u, dict) and u.get("username") and u.get("password_hash")}

    def ok(self, header: str | None) -> bool:
        kind, _, data = (header or "").partition(" ")
        if kind.lower() != "basic":
            return False
        try:
            name, sep, pw = base64.b64decode(data.strip(), validate=True).decode("utf-8").partition(":")
        except ValueError:
            return False
        users = self.users()
        if not sep or not users:
            return False
        stored = users.get(name)
        mark = hmac.digest(self._key, f"{name}:{pw}".encode(), "sha256")

        def known() -> bool:                              # the browser sends it with every picture on the page
            m, h = self._good.get(name, (b"", ""))
            return h == stored and hmac.compare_digest(m, mark)
        if known():
            return True
        if not self._lock.acquire(timeout=10):
            return False
        try:
            if known():
                return True
            # an unknown name takes as long as a wrong password
            if verify_password(pw, stored or next(iter(users.values()))) and stored:
                self._good[name] = (mark, stored)
                return True
            time.sleep(WRONG_DELAY)
            return False
        finally:
            self._lock.release()


def read_short_body(handler) -> None:
    """Before an answer that doesn't need the body, or the client may see a reset instead of it."""
    size = handler.headers.get("Content-Length", "")
    if size.isascii() and size.isdigit() and int(size) <= 65536:
        handler.rfile.read(int(size))


def say(handler, code: int, text: str, **headers: str) -> None:
    body = f"{text}\n".encode()
    handler.send_response(code)
    for k, v in headers.items():
        handler.send_header(k.replace("_", "-"), v)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def let_in(handler, auth: BasicAuth) -> bool:
    """True = the right name and password came; else the browser has been told to ask for them."""
    if auth.ok(handler.headers.get("Authorization")):
        return True
    read_short_body(handler)
    if auth.users():
        say(handler, 401, "Zadej jméno a heslo. / Enter the name and password.",
            WWW_Authenticate='Basic realm="RPIcore", charset="UTF-8"')
    else:
        say(handler, 403, "Přihlášení ještě nemá jméno a heslo, nastav je v panelu RPIcore. / "
                          "The login has no name and password yet, set them in the RPIcore dashboard.")
    return False
