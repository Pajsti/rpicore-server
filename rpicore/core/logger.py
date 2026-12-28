"""
Logging setup — coloured CLI output + rotating file log.
"""

import copy
import logging
import logging.handlers
from pathlib import Path

LOG_DIR = Path.home() / ".local" / "share" / "rpicore" / "logs"
LOG_FILE = LOG_DIR / "rpicore.log"

# ANSI colours
_RESET  = "\x1b[0m"
_COLOURS = {
    logging.DEBUG:    "\x1b[36m",   # cyan
    logging.INFO:     "\x1b[32m",   # green
    logging.WARNING:  "\x1b[33m",   # yellow
    logging.ERROR:    "\x1b[31m",   # red
    logging.CRITICAL: "\x1b[35m",   # magenta
}


class _ColouredFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record = copy.copy(record)      # the log file gets the same record and must stay without colours
        colour = _COLOURS.get(record.levelno, _RESET)
        record.levelname = f"{colour}{record.levelname:<8}{_RESET}"
        return super().format(record)


def setup(verbose: bool = False) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("rpicore")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)

    # ── CLI handler ────────────────────────────────────────────────────────────
    sh = logging.StreamHandler()
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(_ColouredFormatter(
        fmt="%(levelname)s %(name)s: %(message)s"
    ))
    root.addHandler(sh)

    # ── file handler (5 MB × 3 rotated files) ─────────────────────────────────
    fh = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(
        fmt="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root.addHandler(fh)
