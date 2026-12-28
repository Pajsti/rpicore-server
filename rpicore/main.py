#!/usr/bin/env python3
"""
rpicore — entry point.

`rpicore serve` je samotná služba (systemd). Všechny ostatní příkazy jsou klient běžící služby
(rpicore.cli.client) – nepotřebují sudo a nikdy nespouštějí druhou kopii modulů.
"""
import os
import signal
import sys
import threading

STOP_DEADLINE = 25      # s; the unit has TimeoutStopSec=40


def _sudo_check() -> None:
    if os.geteuid() != 0:
        RED = "\033[0;31m"
        N   = "\033[0m"
        for _ in range(3):
            print(f"{RED}Nemáš sudo ty blbečku!{N}")
        sys.exit(1)


def _build_context() -> dict:
    from rpicore.core.config import ConfigLoader
    from rpicore.core.eventbus import EventBus
    from rpicore.core.manager import ModuleManager
    config = ConfigLoader()
    config.load_all()
    bus = EventBus()
    manager = ModuleManager(config=config, bus=bus)
    return {"manager": manager, "config": config, "bus": bus}


def _is_serve(argv: list[str]) -> bool:
    """První skutečný příkaz (přeskočí volby jako --url X, -v)."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--url":
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a == "serve"
    return False


def install_shutdown(manager, deadline: float = STOP_DEADLINE) -> None:
    """Stop the modules on SIGTERM / SIGINT, once, and never hang longer than *deadline*."""
    import logging
    log = logging.getLogger("rpicore")
    started = []

    def _give_up():
        import faulthandler
        log.error("Shutdown is stuck after %s s, exiting. Where it hangs:", deadline)
        try:
            faulthandler.dump_traceback(file=sys.__stderr__, all_threads=True)
        finally:
            os._exit(0)

    def _shutdown(*_):
        # A second signal must not run stop_all() again inside the first one: the handler
        # interrupts the main thread wherever it is, even while it stops a module.
        if started:
            return
        started.append(True)
        log.info("Shutting down…")
        t = threading.Timer(deadline, _give_up)
        t.daemon = True
        t.start()
        manager.stop_all()
        sys.exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _shutdown)


def main() -> None:
    from rpicore.cli.parser import cli

    if not _is_serve(sys.argv[1:]):
        cli(prog_name="rpicore", obj={})
        return

    _sudo_check()
    from rpicore.core.logger import setup as setup_logging
    setup_logging(verbose="--verbose" in sys.argv or "-v" in sys.argv)
    ctx = _build_context()
    manager = ctx["manager"]
    manager.autostart(skip=("webui",) if "--no-web" in sys.argv else ())

    install_shutdown(manager)

    cli(prog_name="rpicore", obj=ctx)


if __name__ == "__main__":
    main()
