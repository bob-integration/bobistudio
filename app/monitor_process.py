"""The monitoring process of the split orchestrator (step D, 2026-12-05).

    BOBI_PROCESS_ROLE=monitor python -m app.monitor_process

Runs the background monitoring OUT of the web process: the surveillance tick (fleet statuses,
metrics of every container, node health, membw, GPU, CPU pressure, probes, backups), the PTP
sampler, the TX format watch, the 2110 scope relay and the pre-wiring re-check. Measured on
2026-12-05: that work was ~55 % of the orchestrator's CPU, and a mixer command through the web
waited behind it for the GIL (13 ms median, up to 300 ms).

What the web process still reads of it comes through app/live_state.py (published snapshots),
what it asks of it through the same module (request files), and the per-vmid lifecycle locks
are taken across both processes (app/vmlocks.py). The web process, started with
BOBI_PROCESS_ROLE=web, does not start these loops (main.py).

Like the web process, it only drives on the ACTIVE controller: on a standby it idles.
"""
import os
import signal
import sys
import threading

# The role must be known BEFORE any app module is imported: live_state.share() decides at import
# whether a module publishes (here) or reads (web).
os.environ["BOBI_PROCESS_ROLE"] = "monitor"

import logging                                                                 # noqa: E402

from app import logsetup                                                       # noqa: E402
from app.config import LOG_PATH                                                # noqa: E402

LOG_PATH_MONITOR = os.path.join(os.path.dirname(LOG_PATH) or ".", "bobistudio-monitor.log")
log = logging.getLogger("app.monitor_process")


def _setup_logging():
    # Its own file: two processes rotating the same file would cut each other's lines.
    handlers = [logsetup.make_handler(LOG_PATH_MONITOR)]
    try:
        if sys.stderr is not None and sys.stderr.isatty():
            handlers.append(logging.StreamHandler())
    except (AttributeError, ValueError):
        pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s", handlers=handlers)


def start_loops():
    """Starts the monitoring loops. Separate from main() for the guard."""
    import main as _main                     # surveillance() and its helpers; starts nothing
    from app import ptp, node_health, cpu_pressure, tx_format_watch, scope_2110
    from app import wire_format_watch
    threading.Thread(target=_main.surveillance, daemon=True, name="surveillance").start()
    ptp.start_sampler()
    node_health.load_persisted()
    cpu_pressure.load_persisted()
    tx_format_watch.start()
    scope_2110.start()
    wire_format_watch.start()


# Modules whose @runs_in_monitor handlers the web may call. Imported FIRST: the request server
# starts with the first shared module, and a request queued while this process restarted must
# find its handler (it otherwise waits in the queue, app/live_state.py:REQUEST_UNHANDLED_S).
HANDLER_MODULES = ("app.metrics", "app.gpu", "app.membw", "app.node_health",
                   "app.wire_format_watch", "app.deadlines")


def main():
    _setup_logging()
    import importlib
    for m in HANDLER_MODULES:
        importlib.import_module(m)
    from app import ha, liveness, live_state
    liveness.set_role("active" if ha.is_active() else "standby")
    liveness.start_watchdog()
    live_state.start_publisher()
    live_state.start_request_server()
    if ha.is_active():
        start_loops()
        log.info("monitor process started (pid %d)", os.getpid())
    else:
        log.warning("monitor process on a STANDBY controller: no monitoring loop started")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    stop.wait()
    log.info("monitor process stopping")


if __name__ == "__main__":
    main()
