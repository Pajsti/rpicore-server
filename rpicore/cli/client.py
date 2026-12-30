"""
Klient běžící služby RPIcore pro příkaz `rpicore`.

CLI nespouští vlastní moduly – mluví s běžící službou přes její HTTP API (stejné jako WebUI a appka).
Na Pi se ověřuje tokenem, který služba zapisuje do /run/rpicore/cli.json (čte root a skupina
uživatele, pod kterým služba běží). Odjinud (`--url`) se přihlásí heslem k panelu.
"""

from __future__ import annotations

import getpass
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Iterator

TOKEN_FILE = Path("/run/rpicore/cli.json")
CLI_HEADER = "X-RPIcore-CLI"


class CliError(Exception):
    """Chyba, kterou CLI vypíše uživateli (bez tracebacku)."""


class Client:
    def __init__(self, url: str | None = None, password: str | None = None, timeout: float = 30) -> None:
        self.timeout = timeout
        self.token: str | None = None
        self.token_problem: str | None = None
        self.cookie: str | None = None
        self.password = password or os.environ.get("RPICORE_PASSWORD")
        url = url or os.environ.get("RPICORE_URL")
        port = 8888
        if not url:
            try:
                d = json.loads(TOKEN_FILE.read_text())
                self.token, port = d.get("token"), int(d.get("port", 8888))
            except FileNotFoundError:
                self.token_problem = f"{TOKEN_FILE} neexistuje (služba neběží, nebo je starší verze)"
            except PermissionError:
                self.token_problem = (f"nemám právo číst {TOKEN_FILE} – spusť příkaz se sudo, "
                                      f"nebo přidej uživatele do skupiny uživatele služby")
            except (ValueError, OSError) as e:
                self.token_problem = f"{TOKEN_FILE}: {e}"
            url = f"http://127.0.0.1:{port}"
        self.base = url.rstrip("/")

    # ── HTTP ───────────────────────────────────────────────────────────────────

    def _request(self, method: str, path: str, body: Any = None, timeout: float | None = None,
                 stream: bool = False, _retry: bool = True):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header(CLI_HEADER, self.token)
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            if e.code == 401 and _retry and self._login():
                return self._request(method, path, body, timeout, stream, _retry=False)
            try:
                payload = json.loads(e.read() or b"{}")
            except ValueError:
                payload = {}
            if e.code == 401:
                hint = f" ({self.token_problem})" if self.token_problem else ""
                raise CliError(f"Server odmítl přístup – nejsem přihlášený{hint}.") from None
            raise CliError(payload.get("error") or f"HTTP {e.code} {e.reason}") from None
        except urllib.error.URLError as e:
            raise CliError(f"RPIcore neodpovídá na {self.base} ({e.reason}). "
                           f"Běží služba? Zkus: sudo systemctl status rpicore") from None
        except (TimeoutError, OSError) as e:
            raise CliError(f"{self.base}: {e}") from None
        if stream:
            return resp
        with resp:
            raw = resp.read()
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise CliError(f"Neplatná odpověď serveru na {path}") from None

    def _login(self) -> bool:
        """Mimo Pi (nebo bez tokenu): přihlásit se heslem panelu, session cookie jen v paměti."""
        pw = self.password
        if pw is None:
            if not os.isatty(0):
                return False
            try:
                pw = getpass.getpass(f"Heslo k RPIcore ({self.base}): ")
            except (EOFError, KeyboardInterrupt):
                return False
        req = urllib.request.Request(self.base + "/api/login", method="POST",
                                     data=json.dumps({"password": pw}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                ok = json.loads(r.read() or b"{}").get("ok")
                c = SimpleCookie(r.headers.get("Set-Cookie", ""))
        except (urllib.error.URLError, ValueError, OSError):
            return False
        if not ok:
            raise CliError("Špatné heslo.")
        self.password = pw
        self.cookie = "; ".join(f"{k}={m.value}" for k, m in c.items())
        return bool(self.cookie)

    def get(self, path: str, **kw):
        return self._request("GET", path, **kw)

    def post(self, path: str, body: Any = None, **kw):
        return self._request("POST", path, body if body is not None else {}, **kw)

    @staticmethod
    def _ok(r: dict, what: str = "") -> Any:
        if isinstance(r, dict) and r.get("ok") is False:
            raise CliError(r.get("error") or f"{what} selhalo")
        return r

    # ── API ────────────────────────────────────────────────────────────────────

    def status(self) -> dict:
        return self.get("/api/status")

    def call(self, module: str, method: str, *args, timeout: float | None = None, **kwargs) -> Any:
        body = {"module": module, "method": method, "args": list(args)}
        if kwargs:
            body["kwargs"] = kwargs
        try:
            return self._ok(self.post("/api/call", body, timeout=timeout), f"{module}.{method}").get("result")
        except CliError as e:
            if "není načtený" in str(e):
                raise CliError(f"Modul {module} neběží, spustíš ho: rpicore start {module}") from None
            raise

    def module_action(self, module: str, action: str) -> None:
        self._ok(self.post("/api/module", {"module": module, "action": action}, timeout=90), action)

    def methods(self, module: str) -> list[dict]:
        r = self._ok(self.get("/api/module/methods?module=" + urllib.parse.quote(module)), "methods")
        return r.get("methods", [])

    def config(self, module: str, full: bool = False) -> dict:
        """*full* = with the defaults of a module that doesn't run."""
        return self.get("/api/config/" + urllib.parse.quote(module) + ("?full=1" if full else ""))

    def set_config(self, module: str, values: dict) -> None:
        self._ok(self.post("/api/config/" + urllib.parse.quote(module), values), "Uložení")

    def logs(self, n: int = 50, mod: str = "") -> list[str]:
        q = f"/api/logs?n={int(n)}" + ("&mod=" + urllib.parse.quote(mod) if mod else "")
        return self.get(q).get("lines", [])

    def follow_logs(self) -> Iterator[str]:
        resp = self._request("GET", "/api/logs/stream", timeout=60, stream=True)
        with resp:
            for raw in resp:
                line = raw.decode(errors="replace").rstrip("\n")
                if line.startswith("data: "):
                    try:
                        yield json.loads(line[6:]).get("line", "")
                    except ValueError:
                        pass
