#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Per-vmid locks across processes (app/vmlocks.py, step B of the process split, 2026-12-05).

Once the monitoring runs in its own process, a repair there and a deploy from the web must still
exclude each other. Checked here with REAL processes (throwaway lock dir, alerts stubbed — no
database):
  1. single process (no role): no lock file, re-entrancy as before;
  2. split mode: a vmid held by ANOTHER process is not acquired before the timeout, and
     est_verrouille() sees it; once released, it is acquired at once;
  3. nested acquisitions in one thread: the file lock is released only by the outermost one;
  4. another vmid stays free (no global lock); verrou_vmids takes several.

    ./venv/bin/python tests/verif_vmlocks_inter_processus.py
"""
import fcntl
import os
import subprocess
import sys
import tempfile
import textwrap
import time

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)

ko = 0
DIR = tempfile.mkdtemp(prefix="verif_vmlocks_")


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


os.environ["BOBI_LOCK_DIR"] = DIR
os.environ.pop("BOBI_PROCESS_ROLE", None)
from app import vmlocks as V                                                  # noqa: E402

V._alerter_timeout = lambda *a, **kw: None          # never an alert row in a real database

print("1. single process")
with V.verrou_vmid(41):
    with V.verrou_vmid("41"):
        pass
verifie(os.listdir(DIR) == [], "no lock file without a role", os.listdir(DIR))
verifie(V.est_verrouille(41) is False, "released after use")

print("2. held by another process")
os.environ["BOBI_PROCESS_ROLE"] = "web"
pret = os.path.join(DIR, "pret")
code = textwrap.dedent("""
    import os, sys, time
    from app import vmlocks as V
    V._alerter_timeout = lambda *a, **kw: None
    with V.verrou_vmid(42, op="test"):
        open(sys.argv[1], "w").close()
        time.sleep(1.5)
""")
env = dict(os.environ, BOBI_PROCESS_ROLE="monitor", PYTHONPATH=RACINE)
p = subprocess.Popen([sys.executable, "-c", code, pret], env=env, cwd=RACINE)
t0 = time.monotonic()
while not os.path.exists(pret) and time.monotonic() - t0 < 20:
    time.sleep(0.02)
verifie(os.path.exists(pret), "the other process holds vmid 42")
verifie(V.est_verrouille(42) is True, "★★★ est_verrouille sees a lock held by another process")
t0 = time.monotonic()
with V.verrou_vmid(42, timeout=0.3) as ok:
    pass
dt = time.monotonic() - t0
verifie(ok is False and 0.25 < dt < 1.0, "★★★ not acquired while the other process holds it", (ok, dt))
with V.verrou_vmid(43, timeout=0.3) as ok43:
    pass
verifie(ok43 is True, "another vmid stays free")
p.wait(20)
t0 = time.monotonic()
with V.verrou_vmid(42, timeout=5) as ok:
    dt = time.monotonic() - t0
verifie(ok is True and dt < 0.5, "acquired at once after release", (ok, dt))

print("3. nested in one thread")


def libre_ailleurs(vmid):
    fd = os.open(os.path.join(DIR, "vm-%s.lock" % vmid), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


with V.verrou_vmid(44):
    with V.verrou_vmid(44):
        pass
    verifie(libre_ailleurs(44) is False, "still held after the inner exit")
verifie(libre_ailleurs(44) is True, "released by the outermost exit")

print("4. several vmids")
with V.verrou_vmids(46, 45, 46):
    verifie(not libre_ailleurs(45) and not libre_ailleurs(46), "verrou_vmids holds each one")
verifie(libre_ailleurs(45) and libre_ailleurs(46), "and releases them")
os.environ.pop("BOBI_PROCESS_ROLE")

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)
