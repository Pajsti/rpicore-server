"""
Dev / Test Module
=================
Features:
  - Embedded HTTP file server (static files + simple API)
  - Python script runner with output capture
  - Process manager (run/stop/monitor named processes)
  - Simple key-value store for scripts to share state
  - Webhook receiver (POST → EventBus)
  - Environment variable sandbox per script
"""

from __future__ import annotations

import io
import os
import runpy
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, parse_qs

from rpicore.core.basic_auth import OWN_LOGIN, BasicAuth, let_in, new_login
from rpicore.modules.base import BaseModule, ModuleInfo, deep_merge

# same icon as the dashboard, inlined — this server has no /favicon.ico route
_FAVICON_LINK = (
    '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,'
    'PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAzMiAzMiI+PGRlZnM+PGxpbmVhckdyYWRpZW50IGlkPSJnIiB4MT0iMCIgeTE9IjAiIHgyPSIxIiB5Mj0iMSI+PHN0b3Agb2Zmc2V0PSIwIiBzdG9wLWNvbG9yPSIjN2M2ZGZhIi8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMjJkM2E1Ii8+PC9saW5lYXJHcmFkaWVudD48L2RlZnM+PHJlY3Qgd2lkdGg9IjMyIiBoZWlnaHQ9IjMyIiByeD0iOCIgZmlsbD0idXJsKCNnKSIvPjxwYXRoIGQ9Ik0xNiA2bDguNyA1djEwTDE2IDI2bC04LjctNVYxMXoiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2ZmZiIgc3Ryb2tlLXdpZHRoPSIyLjQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiLz48L3N2Zz4=">'
)

DEFAULTS: dict[str, Any] = {
    "http": {
        "enabled":  True,
        "host":     "0.0.0.0",
        "port":     8000,
        "root_dir": "~/www",
        # the browser asks for it; without a password set nothing is served
        "auth": {"enabled": True, "username": "", "password_hash": ""},
    },
    "webhook": {
        "enabled":  False,
        "path":     "/webhook",
        "secret":   "",          # HMAC-SHA256 secret, empty = the login of the web server
    },
    "scripts_dir":  "~/scripts",
    "kv_store":     {},          # in-memory key-value store
    "processes":    {},          # name → {cmd, pid, started_at}
}


# ── HTTP handler (static + webhook) ──────────────────────────────────────────

class _DevHTTPHandler(BaseHTTPRequestHandler):
    dev_module: "DevModule" = None

    def log_message(self, *args):
        pass

    def _let_in(self) -> bool:
        return not self.dev_module.asks_login() or let_in(self, self.dev_module.auth)

    def do_GET(self):
        if not self._let_in():
            return
        from urllib.parse import unquote
        root = Path(self.dev_module._config["http"]["root_dir"]).expanduser().resolve()
        path = unquote(urlparse(self.path).path).lstrip("/")
        target = (root / path).resolve()
        if not path and (root / "index.html").is_file():
            target = (root / "index.html").resolve()   # "/" → index.html, else a folder listing
        # block ../ traversal — rpicore runs as root, so this would expose the whole disk
        try:
            target.relative_to(root)
        except ValueError:
            self.send_error(403)
            return

        if target.is_file():
            content = target.read_bytes()
            ctype = self._guess_type(str(target))
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == "/_kv":
            import json
            body = json.dumps(self.dev_module._kv).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/_procs":
            import json
            info = {k: {"cmd": v["cmd"], "pid": v.get("pid"),
                        "running": self.dev_module._is_running(v)}
                    for k, v in self.dev_module._procs.items()}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(info).encode())
        else:
            # directory listing
            if target.is_dir():
                import html as _html
                from urllib.parse import quote
                entries = sorted(target.iterdir())
                links = "".join(
                    f'<li><a href="/{quote(e.relative_to(root).as_posix())}">{_html.escape(e.name)}</a></li>'
                    for e in entries
                )
                html = (f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
                        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
                        f"<title>{_html.escape('/' + path)}</title>{_FAVICON_LINK}</head>"
                        f"<body><ul>{links}</ul></body></html>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            else:
                self.send_error(404)

    def do_POST(self):
        import json, hmac, hashlib
        cfg_wh = self.dev_module._config["webhook"]
        signed = self.path == cfg_wh.get("path", "/webhook") and cfg_wh.get("enabled") and cfg_wh.get("secret")
        if not signed and not self._let_in():        # a signature is a login of its own
            return
        if self.path == cfg_wh.get("path", "/webhook") and cfg_wh.get("enabled"):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            # HMAC verification
            secret = cfg_wh.get("secret", "")
            if secret:
                sig = self.headers.get("X-Hub-Signature-256", "")
                expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(sig, expected):
                    self.send_error(403, "Invalid signature")
                    return
            try:
                data = json.loads(body)
            except Exception:
                data = {"raw": body.decode(errors="replace")}
            self.dev_module._bus.emit("dev.webhook", {"data": data})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
        else:
            self.send_error(404)

    @staticmethod
    def _guess_type(path: str) -> str:
        import mimetypes
        t, _ = mimetypes.guess_type(path)
        return t or "application/octet-stream"


class DevModule(BaseModule):
    INFO = ModuleInfo(
        name="dev",
        version="0.3.0",
        description="HTTP file server + script runner + process manager + webhook",
    )
    LIMITS = {"http.port": ("Port", 1, 65535)}

    def check_config(self, changed: dict) -> None:
        self._check_port(changed.get("http.port"))
        root = changed.get("http.root_dir")
        if root is not None and (not str(root).strip() or len(Path(str(root)).expanduser().resolve().parts) < 2):
            raise ValueError("Zadej složku, celý disk sdílet nejde")

    def __init__(self, config: dict, event_bus) -> None:
        super().__init__(deep_merge(DEFAULTS, config), event_bus)

        self._kv: dict[str, Any] = dict(self._config.get("kv_store", {}))
        self._procs: dict[str, dict] = {}   # name → {cmd, proc, started_at, output}
        self._http_server: HTTPServer | None = None
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._script_results: dict[str, dict] = {}
        self.auth = BasicAuth(lambda: [self._config["http"].get("auth") or {}])

        # ensure dirs
        Path(self._config["http"]["root_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
        Path(self._config["scripts_dir"]).expanduser().mkdir(parents=True, exist_ok=True)

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._stop_event.clear()

        if self._config["http"]["enabled"]:
            self._start_http()

        self.log.info("Dev module started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._http_server:
            OWN_LOGIN.pop(self._http_server.server_address[1], None)
            self._http_server.shutdown()
            self._http_server.server_close()
            self._http_server = None
        # stop managed processes
        for name in list(self._procs):
            self.stop_process(name)
        for t in self._threads:
            t.join(timeout=2)
        self._threads.clear()
        self.log.info("Dev module stopped")

    # ── HTTP server ───────────────────────────────────────────────────────────

    def _start_http(self) -> None:
        handler = type("Handler", (_DevHTTPHandler,), {"dev_module": self})
        h = self._config["http"]["host"]
        p = int(self._config["http"]["port"])
        Path(self._config["http"]["root_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
        try:
            self._http_server = ThreadingHTTPServer((h, p), handler)
        except OSError as exc:
            self.log.error("HTTP server can't use port %s: %s", p, exc)
            raise RuntimeError("Port souborového serveru už používá jiný program") from exc
        self._http_server.daemon_threads = True
        OWN_LOGIN[self._http_server.server_address[1]] = self.asks_login
        t = threading.Thread(target=self._http_server.serve_forever,
                             daemon=True, name="dev-http")
        t.start()
        self._threads.append(t)
        self.log.info("HTTP server at http://%s:%s", h, p)

    def asks_login(self) -> bool:
        return bool((self._config["http"].get("auth") or {}).get("enabled", True))

    def set_login(self, username: str, password: str) -> None:
        """Name and password for the web server. They hold at once, also for who is signed in with the old ones."""
        self._config["http"]["auth"] = {"enabled": self.asks_login(), **new_login(username, password)}
        self._persist("http")

    def set_http_root(self, path: str) -> None:
        Path(path).expanduser().mkdir(parents=True, exist_ok=True)
        self._config["http"]["root_dir"] = path
        self.log.info("HTTP root set to %s", path)

    # ── script runner ─────────────────────────────────────────────────────────

    def run_script(self, path_or_name: str,
                   args: list[str] | None = None,
                   capture: bool = True,
                   env: dict[str, str] | None = None) -> dict:
        """
        Run a Python script (by path or name in scripts_dir).
        Returns {stdout, stderr, exit_code, duration_ms}.
        """
        script_path = Path(path_or_name).expanduser()
        if not script_path.exists():
            # look in scripts_dir
            candidate = Path(self._config["scripts_dir"]).expanduser() / path_or_name
            if candidate.exists():
                script_path = candidate
            elif (candidate.with_suffix(".py")).exists():
                script_path = candidate.with_suffix(".py")
            else:
                raise RuntimeError("Tenhle skript už ve složce není")

        self.log.info("Running script: %s %s", script_path, args or [])
        merged_env = {**os.environ, **(env or {})}

        t0 = time.time()
        try:
            proc = subprocess.run(
                [sys.executable, str(script_path)] + (args or []),
                capture_output=capture,
                text=True,
                env=merged_env,
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Skript běžel déle než 5 minut, proto byl ukončen") from None
        elapsed_ms = round((time.time() - t0) * 1000)

        result = {
            "script":      str(script_path),
            "stdout":      proc.stdout or "",
            "stderr":      proc.stderr or "",
            "exit_code":   proc.returncode,
            "duration_ms": elapsed_ms,
        }
        self._script_results[str(script_path)] = result
        self._bus.emit("dev.script_run", result)
        self.log.info("Script done in %dms, exit=%d", elapsed_ms, proc.returncode)
        return result

    def run_shell(self, cmd: str, capture: bool = True,
                  env: dict[str, str] | None = None) -> dict:
        """Run an arbitrary shell command."""
        merged_env = {**os.environ, **(env or {})}
        t0 = time.time()
        proc = subprocess.run(cmd, shell=True, capture_output=capture,
                              text=True, env=merged_env)
        elapsed_ms = round((time.time() - t0) * 1000)
        result = {
            "cmd":         cmd,
            "stdout":      proc.stdout or "",
            "stderr":      proc.stderr or "",
            "exit_code":   proc.returncode,
            "duration_ms": elapsed_ms,
        }
        self._bus.emit("dev.shell_run", result)
        return result

    def list_scripts(self) -> list[str]:
        d = Path(self._config["scripts_dir"]).expanduser()
        return [str(f.relative_to(d)) for f in sorted(d.rglob("*.py"))]

    # ── process manager ───────────────────────────────────────────────────────

    def start_process(self, name: str, cmd: str,
                      env: dict[str, str] | None = None) -> int:
        """Start a long-running process and track it."""
        name, cmd = str(name or "").strip(), str(cmd or "").strip()
        if not name or not cmd:
            raise ValueError("Vyplň název i příkaz")
        if name in self._procs and self._is_running(self._procs[name]):
            raise RuntimeError("Proces s tímhle názvem už běží")

        merged_env = {**os.environ, **(env or {})}
        proc = subprocess.Popen(
            cmd, shell=True, env=merged_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
            start_new_session=True          # a group of its own, so that everything it starts can be stopped
        )
        self._procs[name] = info = {
            "cmd":        cmd,
            "proc":       proc,
            "pid":        proc.pid,
            "started_at": time.time(),
            "output":     [],
            "ended":      threading.Event(),
        }

        # log output in background
        def _reader():
            for line in proc.stdout:
                info["output"] = [*info["output"], line.rstrip()][-500:]
            info["ended"].set()             # nobody has the output open any more

        threading.Thread(target=_reader, daemon=True, name=f"proc-{name}").start()
        self.log.info("Process '%s' started (pid=%d): %s", name, proc.pid, cmd)
        self._bus.emit("dev.process_started", {"name": name, "pid": proc.pid})
        return proc.pid

    def stop_process(self, name: str) -> None:
        if name not in self._procs:
            raise RuntimeError("Takový proces tu není")
        info = self._procs[name]
        if self._is_running(info):
            # not only the shell, also the programs it has started
            self._signal(info["proc"], "SIGTERM")
            deadline = time.monotonic() + 5
            while self._is_running(info) and time.monotonic() < deadline:
                time.sleep(0.05)
            if self._is_running(info):
                self._signal(info["proc"], "SIGKILL")
        self.log.info("Process '%s' stopped", name)
        self._bus.emit("dev.process_stopped", {"name": name})

    @staticmethod
    def _is_running(info: dict) -> bool:
        """The shell can be over while a program it started in the background still runs."""
        return info["proc"].poll() is None or not info["ended"].is_set()

    @staticmethod
    def _signal(proc: subprocess.Popen, name: str) -> None:
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, getattr(signal, name))
            else:
                proc.kill()
        except ProcessLookupError:
            pass

    def get_process_output(self, name: str, lines: int = 50) -> list[str]:
        if name not in self._procs:
            raise RuntimeError("Takový proces tu není")
        return self._procs[name]["output"][-lines:]

    def list_processes(self) -> list[dict]:
        result = []
        for name, info in self._procs.items():
            result.append({
                "name":       name,
                "cmd":        info["cmd"],
                "pid":        info.get("pid"),
                "running":    self._is_running(info),
                "started_at": info.get("started_at"),
            })
        return result

    # ── key-value store ───────────────────────────────────────────────────────

    def kv_set(self, key: str, value: Any) -> None:
        self._kv[key] = value
        self._bus.emit("dev.kv_set", {"key": key, "value": value})

    def kv_get(self, key: str, default: Any = None) -> Any:
        return self._kv.get(key, default)

    def kv_delete(self, key: str) -> None:
        self._kv.pop(key, None)

    def kv_list(self) -> dict:
        return dict(self._kv)

    # ── status ─────────────────────────────────────────────────────────────────

    def get_status_info(self) -> dict:
        base = super().get_status_info()
        cfg = self._config["http"]
        base["http_url"] = f"http://localhost:{cfg['port']}" if cfg["enabled"] else None
        base["scripts"] = len(self.list_scripts())
        base["processes"] = len(self._procs)
        base["kv_keys"] = len(self._kv)
        return base

    def get_commands(self) -> dict[str, str]:
        return {
            "run <script> [args…]":         "Run Python script",
            "shell <cmd>":                  "Run shell command",
            "scripts":                      "List available scripts",
            "proc start <n> <cmd>":         "Start managed process",
            "proc stop <n>":                "Stop managed process",
            "proc list":                    "List processes",
            "proc logs <n>":                "Show process output",
            "kv set <key> <value>":         "Set KV store entry",
            "kv get <key>":                 "Get KV store entry",
            "kv list":                      "List KV store",
            "http root <path>":             "Set HTTP server root",
        }
