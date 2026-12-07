#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Split orchestrator: the permanent systemd units, and the order web → monitor everywhere.

Both processes run init_db at import: the web must start first and the monitor after it, on every
path that (re)starts them — `app.process_split on|off`, the installer, `updater.restart_service`
(update, rollback, HA promotion). And the switch is TWO files that come and go together (monitor
unit + web drop-in): one without the other monitors twice, or not at all.

Offline: throwaway directories for /etc/systemd/system, `systemctl` and `Popen` stubbed and
recorded. No database.
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import types

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)
sys.path.insert(0, os.path.join(RACINE, "install"))

from app import process_split as PS                                         # noqa: E402
from app import builder, updater                                            # noqa: E402
import install as I                                                         # noqa: E402

ECHECS = []


def verifie(cond, msg):
    print(("  ok  " if cond else "  ÉCHEC  ") + msg)
    if not cond:
        ECHECS.append(msg)


def unit(path):
    """systemd unit → {section: {key: [values]}} (keys repeat in systemd)."""
    out, sec = {}, None
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            sec = out.setdefault(line.strip("[]"), {})
            continue
        k, _, v = line.partition("=")
        sec.setdefault(k.strip(), []).append(v.strip())
    return out


def index(cmds, cmd):
    return cmds.index(cmd) if cmd in cmds else -1


RESTART_WEB = ["systemctl", "restart", "bobistudio"]
START_MON = ["systemctl", "start", "bobistudio-monitor"]
ENABLE_MON = ["systemctl", "enable", "bobistudio-monitor"]
DISABLE_MON = ["systemctl", "disable", "--now", "bobistudio-monitor"]
RELOAD = ["systemctl", "daemon-reload"]

# ── 1. The unit files ─────────────────────────────────────────────────────────────────────
print("1. unit files")
web = unit(os.path.join(RACINE, "bobistudio.service"))
mon_path = os.path.join(RACINE, PS.MONITOR_UNIT)
verifie(os.path.isfile(mon_path), "bobistudio-monitor.service shipped at the root")
mon = unit(mon_path)
mu, ms, mi = mon.get("Unit", {}), mon.get("Service", {}), mon.get("Install", {})
verifie("bobistudio.service" in " ".join(mu.get("PartOf", [])),
        "monitor PartOf=bobistudio.service (a web restart restarts it)")
verifie("bobistudio.service" in " ".join(mu.get("After", [])).split(),
        "monitor After=bobistudio.service (starts after the web, stops before it)")
verifie(mi.get("WantedBy") == ["bobistudio.service"], "monitor WantedBy=bobistudio.service")
verifie(ms.get("WorkingDirectory") == web["Service"]["WorkingDirectory"],
        "same WorkingDirectory as the web unit")
py = web["Service"]["ExecStart"][0].split()[0]
verifie(ms.get("ExecStart", [""])[-1].split()[:3] == [py, "-m", "app.monitor_process"],
        "monitor ExecStart = the web's venv python -m app.monitor_process")
verifie(ms.get("ExecStartPre", [""])[-1].split()[:4] == [py, "-m", "app.process_split", "wait-web"],
        "monitor ExecStartPre waits for the web (init_db done)")
verifie("BOBI_PROCESS_ROLE=monitor" in ms.get("Environment", []), "monitor role in its unit")
tout = int(ms.get("TimeoutStartSec", ["90"])[-1])
verifie(tout > PS.WAIT_WEB_S, "TimeoutStartSec (%d) above the web wait (%d)" % (tout, PS.WAIT_WEB_S))
verifie(not any("BOBI_PROCESS_ROLE" in v for vs in web["Service"].values() for v in vs),
        "the web unit itself carries NO role (single process unless the drop-in is installed)")
verifie(PS.DROPIN_TEXT == I.SPLIT_DROPIN_TEXT, "installer and app/process_split drop-ins identical")
verifie("Environment=BOBI_PROCESS_ROLE=web" in PS.DROPIN_TEXT.splitlines(), "drop-in sets role web")
verifie(I.MONITOR_UNIT == PS.MONITOR_UNIT
        and I.SPLIT_DROPIN == PS.WEB_SERVICE + ".service.d/" + PS.DROPIN_NAME,
        "installer and app/process_split name the same files")

# ── 2. Builder ships the unit ─────────────────────────────────────────────────────────────
print("2. builder")
verifie(PS.MONITOR_UNIT in builder.CORE_FILES and not builder._excluded(PS.MONITOR_UNIT),
        "builder CORE_FILES ships bobistudio-monitor.service")

# ── 3. process_split on / off / sync ─────────────────────────────────────────────────────
print("3. process_split")
with tempfile.TemporaryDirectory() as sd:
    cmds = []
    PS.enable(systemd_dir=sd, run=cmds.append)
    verifie(PS.is_enabled(sd), "on: both halves installed")
    verifie(open(os.path.join(sd, PS.MONITOR_UNIT)).read() == open(mon_path).read(),
            "on: installed unit = shipped unit")
    verifie(0 <= index(cmds, RELOAD) < index(cmds, ENABLE_MON) < index(cmds, RESTART_WEB)
            < index(cmds, START_MON), "on: reload, enable, restart web, THEN start monitor")

    verifie(PS.sync_installed_unit(systemd_dir=sd, run=cmds.append) is False,
            "sync: identical unit → nothing rewritten")
    with open(os.path.join(sd, PS.MONITOR_UNIT), "a") as f:
        f.write("# old\n")
    cmds.clear()
    verifie(PS.sync_installed_unit(systemd_dir=sd, run=cmds.append) is True and cmds == [RELOAD],
            "sync: changed unit → rewritten + daemon-reload")

    cmds.clear()
    PS.disable(systemd_dir=sd, run=cmds.append)
    p = PS.paths(sd)
    verifie(not os.path.exists(p["monitor_unit"]) and not os.path.exists(p["dropin"]),
            "off: both halves removed")
    verifie(cmds and cmds[0] == DISABLE_MON and cmds[-1] == RESTART_WEB,
            "off: monitor stopped FIRST, web restarted last")
    verifie(PS.sync_installed_unit(systemd_dir=sd, run=cmds.append) is False,
            "sync: split off → an update never installs the monitor unit")

    # Half installed (drop-in alone) is not "on".
    os.makedirs(os.path.dirname(p["dropin"]), exist_ok=True)
    open(p["dropin"], "w").write(PS.DROPIN_TEXT)
    verifie(not PS.is_enabled(sd) and PS.restart_commands(sd) == [RESTART_WEB],
            "drop-in alone: not on, restart = web only")

# ── 4. updater.restart_service: web, then monitor ────────────────────────────────────────
print("4. updater.restart_service")
_popen, _ps_run = subprocess.Popen, PS._run
launched = []
try:
    PS._run = lambda cmd: launched.append(["sync"] + cmd)     # never a real systemctl
    subprocess.Popen = lambda cmd, **k: launched.append(cmd)
    with tempfile.TemporaryDirectory() as sd:
        PS.SYSTEMD_DIR = sd
        updater.restart_service()
        verifie(launched and launched[-1][-1] == "systemctl restart bobistudio",
                "single process: only `systemctl restart bobistudio`")
        PS.enable(systemd_dir=sd, run=lambda c: None)
        launched.clear()
        updater.restart_service()
        verifie(launched and launched[-1][-1]
                == "systemctl restart bobistudio; systemctl start bobistudio-monitor",
                "split: restart web, THEN start monitor")
        verifie(launched[-1][0] == "systemd-run", "still detached through systemd-run")
finally:
    subprocess.Popen, PS._run = _popen, _ps_run
    PS.SYSTEMD_DIR = "/etc/systemd/system"

# ── 5. Installer ─────────────────────────────────────────────────────────────────────────
print("5. installer")
I.time = types.SimpleNamespace(sleep=lambda s: None)
for f in ("_hdr", "ok", "warn"):
    setattr(I, f, lambda *a, **k: None)


def install(sd, answer):
    cmds = []

    def run(cmd, check=True, capture=False, input_data=None):
        cmds.append(list(cmd))
        return 0, ("active" if capture else "")
    I.run = run
    I.SYSTEMD_DIR = sd
    I.ANSWERS.clear()
    if answer:
        I.ANSWERS["split_processes"] = answer
    I.install_service_bare(RACINE)
    return cmds


with tempfile.TemporaryDirectory() as sd:
    cmds = install(sd, None)
    verifie(not os.path.exists(os.path.join(sd, I.MONITOR_UNIT)) and START_MON not in cmds,
            "new install without the option: single process (default off)")
    cmds = install(sd, "yes")
    verifie(PS.is_enabled(sd), "--split-processes yes: both halves installed")
    verifie(0 <= index(cmds, ENABLE_MON) < index(cmds, RESTART_WEB) < index(cmds, START_MON),
            "--split-processes yes: enable monitor, restart web, THEN start monitor")
    cmds = install(sd, None)
    verifie(PS.is_enabled(sd) and index(cmds, RESTART_WEB) < index(cmds, START_MON),
            "update without the option: the split stays, same order")
    cmds = install(sd, "no")
    verifie(not os.path.exists(os.path.join(sd, I.MONITOR_UNIT))
            and not os.path.exists(os.path.join(sd, I.SPLIT_DROPIN)),
            "--split-processes no: both halves removed")
    verifie(0 <= index(cmds, DISABLE_MON) < index(cmds, RESTART_WEB),
            "--split-processes no: monitor stopped BEFORE the web restarts")

# ── 6. Uninstaller removes the monitor first ─────────────────────────────────────────────
print("6. uninstaller")
sh = open(os.path.join(RACINE, "node_agent", "uninstall-controller.sh"), encoding="utf-8").read()
a = sh.find('systemctl disable --now "$SERVICE-monitor"')
b = sh.find('systemctl disable --now "$SERVICE" ')
verifie(0 <= a < b and "process-split.conf" in sh, "uninstall: monitor + drop-in removed, before the web")

# ── 7. wait-web ──────────────────────────────────────────────────────────────────────────
print("7. wait-web")
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
t0 = time.monotonic()
verifie(PS.wait_web(port=port, timeout_s=5) and time.monotonic() - t0 < 1.0,
        "returns at once when the web listens")
srv.close()
t0 = time.monotonic()
verifie(PS.wait_web(port=port, timeout_s=0.6) and 0.5 < time.monotonic() - t0 < 3.0,
        "web down: gives up after the timeout and lets the monitor start")

print()
if ECHECS:
    print("%d ÉCHEC(S)" % len(ECHECS))
    sys.exit(1)
print("OK")
