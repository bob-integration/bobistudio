# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Split orchestrator: install, remove and keep up to date the two systemd units.

    ./venv/bin/python -m app.process_split on       # web + monitor in two processes
    ./venv/bin/python -m app.process_split off      # back to the single process (rollback)
    ./venv/bin/python -m app.process_split status

THE SWITCH is the presence of two files, installed and removed together:

  * /etc/systemd/system/bobistudio-monitor.service — the monitoring process
    (app/monitor_process.py), shipped at the repository root;
  * /etc/systemd/system/bobistudio.service.d/process-split.conf — a drop-in giving the web unit
    BOBI_PROCESS_ROLE=web, so that it no longer starts the monitoring loops itself.

One without the other is wrong both ways: a monitor unit without the drop-in monitors twice, a
drop-in without the monitor unit monitors nothing. `on` and `off` therefore always handle both.
Default: OFF (single process, role "all") — the installer only turns it on when asked.

ORDER. Both processes run init_db at import, and two schema migrations at once must not happen:
the web starts first, the monitor after it. The monitor unit carries `After=` and `PartOf=` the
web unit, so `systemctl restart bobistudio` (update, rollback, HA promotion) restarts both in
that order, and its ExecStartPre (`wait-web`) waits until the web listens — `After=` alone only
waits for the web's process to EXIST.

Nothing heavy is imported here: `wait-web` runs before every start of the monitor.
"""
import os
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYSTEMD_DIR = "/etc/systemd/system"
WEB_SERVICE = "bobistudio"
MONITOR_SERVICE = "bobistudio-monitor"
MONITOR_UNIT = MONITOR_SERVICE + ".service"
DROPIN_NAME = "process-split.conf"
# ⚠ Same text in install/install.py (the installer runs before the venv exists and imports
# nothing from app/). tests/verif_process_split.py checks that both copies are identical.
DROPIN_TEXT = ("# Split orchestrator: the monitoring runs in bobistudio-monitor.service.\n"
               "# Installed and removed with it: python -m app.process_split on|off\n"
               "[Service]\n"
               "Environment=BOBI_PROCESS_ROLE=web\n")

WEB_PORT = 5000             # main.py always listens there, after init_db
WAIT_WEB_S = 180            # below the monitor unit's TimeoutStartSec


def _run(cmd):
    try:
        return subprocess.run(cmd, check=False, capture_output=True, text=True).returncode
    except FileNotFoundError:
        return 127


def paths(systemd_dir=None):
    systemd_dir = systemd_dir or SYSTEMD_DIR
    return {
        "monitor_unit": os.path.join(systemd_dir, MONITOR_UNIT),
        "dropin": os.path.join(systemd_dir, WEB_SERVICE + ".service.d", DROPIN_NAME),
    }


def is_enabled(systemd_dir=None):
    """True when both halves are installed (see the module docstring)."""
    p = paths(systemd_dir)
    return os.path.isfile(p["monitor_unit"]) and os.path.isfile(p["dropin"])


def restart_commands(systemd_dir=None):
    """The commands that restart the orchestrator, in order: web, THEN monitor.

    `restart bobistudio` already restarts the monitor (PartOf + WantedBy); the explicit `start`
    brings back a monitor that had stopped (start limit hit), and does nothing otherwise."""
    cmds = [["systemctl", "restart", WEB_SERVICE]]
    if is_enabled(systemd_dir):
        cmds.append(["systemctl", "start", MONITOR_SERVICE])
    return cmds


def enable(root=None, systemd_dir=None, run=None):
    """Installs both halves and restarts: web first (now role "web"), then the monitor."""
    run = run or _run
    p = paths(systemd_dir)
    src = os.path.join(root or ROOT, MONITOR_UNIT)
    if not os.path.isfile(src):
        raise FileNotFoundError(src)
    shutil.copyfile(src, p["monitor_unit"])
    os.makedirs(os.path.dirname(p["dropin"]), exist_ok=True)
    with open(p["dropin"], "w") as f:
        f.write(DROPIN_TEXT)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", MONITOR_SERVICE])
    for cmd in restart_commands(systemd_dir):
        run(cmd)


def disable(systemd_dir=None, run=None):
    """Rollback to the single process: the monitor stops FIRST (never two monitoring loops),
    then both halves go and the web restarts in role "all"."""
    run = run or _run
    p = paths(systemd_dir)
    run(["systemctl", "disable", "--now", MONITOR_SERVICE])
    for f in (p["dropin"], p["monitor_unit"]):
        try:
            os.remove(f)
        except FileNotFoundError:
            pass
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "restart", WEB_SERVICE])


def sync_installed_unit(root=None, systemd_dir=None, run=None):
    """After an update or a rollback, the INSTALLED monitor unit follows the shipped one.

    Only when the split is on (an update never turns it on) and only when the text differs:
    `daemon-reload` is not free on a controller that is also a node (it re-applies the device
    policy of running containers, cf. app/mtl.py). Returns True when the unit was rewritten."""
    run = run or _run
    if not is_enabled(systemd_dir):
        return False
    dst = paths(systemd_dir)["monitor_unit"]
    src = os.path.join(root or ROOT, MONITOR_UNIT)
    try:
        with open(src) as f:
            new = f.read()
        with open(dst) as f:
            old = f.read()
    except OSError:
        return False
    if new == old:
        return False
    with open(dst, "w") as f:
        f.write(new)
    run(["systemctl", "daemon-reload"])
    return True


def wait_web(port=WEB_PORT, timeout_s=WAIT_WEB_S, host="127.0.0.1"):
    """Monitor's ExecStartPre: returns once the web listens (it has run init_db by then).

    Always returns True in the end: a web that never comes up must not keep the monitoring
    down as well — past the timeout, the monitor starts anyway."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            print("process_split: web not listening on :%d after %g s, starting anyway"
                  % (port, timeout_s), file=sys.stderr)
            return True
        time.sleep(0.5)


def main(argv):
    cmd = argv[0] if argv else "status"
    if cmd == "wait-web":
        wait_web()
        return 0
    if cmd == "status":
        print("split" if is_enabled() else "single")
        return 0
    if cmd in ("on", "off") and os.geteuid() != 0:
        print("process_split: must run as root", file=sys.stderr)
        return 1
    if cmd == "on":
        enable()
        print("split: bobistudio (web) + bobistudio-monitor")
        return 0
    if cmd == "off":
        disable()
        print("single process: bobistudio")
        return 0
    print("usage: python -m app.process_split on|off|status|wait-web", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
