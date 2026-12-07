#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Deadline witness across the split orchestrator (web + monitor processes, 2026-12-06).

Measured on 2026-12-06 after the split went live at 14:16: the Murs page said « sans témoin » for
every wall and shard while shard #1524 published 0 missed and an 18.6 ms margin. The witness cache
(`deadlines._last`) is filled by the metrics poll in the MONITOR process and was never shared, so
the web process read an empty dict. The reverse gap: `mark_starting`, called by deploy/restart in
the WEB process, never reached the counter, so a redeployed wall's startup was counted.

Two real child processes on a temporary run directory (no database: recording is stubbed):
  1. the monitor notes a witness → the web process reads it with `deadlines.state`;
  2. the web process marks a startup → the monitor process sees `is_starting`, with the time of
     the call (not of the delivery);
  3. app.deadlines is among the monitor's handler modules (a request queued during a restart
     finds its handler).
Overridable: DEADLINES_PY (mutation testing, a copy of app/deadlines.py).
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []


def check(ok, msg, detail=""):
    print((" ok    " if ok else " FAIL  ") + msg + ("" if ok else "  [%s]" % (detail,)))
    if not ok:
        fails.append(msg)


RUN = tempfile.mkdtemp(prefix="deadlines_split_")
PRELUDE = textwrap.dedent("""
    import os, sys, time, importlib.util
    sys.path.insert(0, %r)
    # A `python -c` child is not seen as a test run: point the database at the run directory
    # BEFORE app.database binds the path, or it opens the production one.
    from app import config
    config.DB_PATH = os.path.join(os.environ["BOBI_LIVE_DIR"], "t.db")
    from app import database
    database.DB_PATH = config.DB_PATH
    src = os.environ.get("DEADLINES_PY")
    if src:                                   # mutation testing: load the copy as app.deadlines
        import app
        spec = importlib.util.spec_from_file_location("app.deadlines", src)
        d = importlib.util.module_from_spec(spec)
        sys.modules["app.deadlines"] = d
        spec.loader.exec_module(d)
    else:
        from app import deadlines as d
    d._record = lambda *a, **k: None          # no database
    d._transition = lambda *a, **k: None
    d._excused = lambda vmid: False
    def wait(pred, t=8.0):
        end = time.monotonic() + t
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.02)
        return False
""") % str(ROOT)

MONITOR = PRELUDE + textwrap.dedent("""
    blk = {"period_ms": 20.0, "window_s": 60, "cycles": 3000, "missed": 0, "missed_total": 7,
           "late_p999_ms": -18.6, "late_max_ms": -16.0, "starting": False, "age_s": 100.0}
    d.note(1524, {"instance_uuid": "u-1524"}, {"fps": 50.0, "deadline": blk})
    print("NOTED", flush=True)
    ok = wait(lambda: d.is_starting(1513))
    at = d._starting.get(1513)
    print("STARTING", ok, repr(at), flush=True)
""")

WEB = PRELUDE + textwrap.dedent("""
    ok = wait(lambda: d.state(1524) is not None)
    s = d.state(1524) or {}
    print("STATE", ok, s.get("missed"), s.get("late_p999_ms"), flush=True)
    t0 = time.time()
    d.mark_starting(1513)
    print("MARKED", repr(t0), flush=True)
""")


def env(role):
    e = dict(os.environ, BOBI_LIVE_DIR=RUN, BOBI_PROCESS_ROLE=role)
    return e


mon = subprocess.Popen([sys.executable, "-c", MONITOR], env=env("monitor"), cwd=str(ROOT),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
web = subprocess.run([sys.executable, "-c", WEB], env=env("web"), cwd=str(ROOT),
                     capture_output=True, text=True, timeout=30)
try:
    mout, merr = mon.communicate(timeout=30)
except subprocess.TimeoutExpired:
    mon.kill()
    mout, merr = mon.communicate()

lines = {ln.split(" ", 1)[0]: ln.split(" ")[1:] for ln in (web.stdout + mout).splitlines() if ln.strip()}
st = lines.get("STATE") or []
check(st[:3] == ["True", "0", "-18.6"], "1. the web process reads the witness the monitor noted",
      (st, web.stderr[-400:]))
sm = lines.get("STARTING") or []
check(sm[:1] == ["True"], "2. a startup marked in the web process is seen by the monitor process",
      (sm, merr[-400:]))
try:
    at, t0 = float(sm[1]), float((lines.get("MARKED") or ["nan"])[0])
    check(abs(at - t0) < 0.5, "2b. the mark carries the time of the call", (at, t0))
except (IndexError, ValueError) as e:
    check(False, "2b. the mark carries the time of the call", e)
mp = (ROOT / "app" / "monitor_process.py").read_text()
check('"app.deadlines"' in mp.split("HANDLER_MODULES", 1)[1].split(")", 1)[0],
      "3. app.deadlines is a monitor handler module")

print("\n%d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
