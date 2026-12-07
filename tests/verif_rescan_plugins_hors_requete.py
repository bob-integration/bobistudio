#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Plugin registry check off the request path (2026-12-05).

The plugin proxy checked the manifests inline: one stat() per plugin (~70) once a second, each
one releasing and re-taking the GIL. On a busy orchestrator a mixer command sent after a pause
took 100-340 ms instead of 12. Checked here, the fingerprint replaced by a slow stub:
  1. rescan_in_background returns at once, the check runs in another thread;
  2. throttled: inside the second, no new check; one check in flight at a time;
  3. a changed manifest is picked up by the background check;
  4. rescan_if_changed(force=True) ignores the throttle (the proxy's refusal path).

    ./venv/bin/python tests/verif_rescan_plugins_hors_requete.py
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import plugins as P                                                  # noqa: E402

ko = 0


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


appels = []
empreinte = [{"a/plugin.json": 1.0}]
fils = []


def lente():
    appels.append(threading.current_thread().name)
    fils.append(threading.current_thread())
    time.sleep(0.3)
    return dict(empreinte[0])


rechargements = []
P._manifests_fingerprint = lente
P.reload = lambda: (rechargements.append(1), P._FINGERPRINT.clear(), P._FINGERPRINT.update(empreinte[0]))
P._FINGERPRINT.clear()
P._FINGERPRINT.update(empreinte[0])

print("1. the caller does not wait")
P._FP_LAST_CHECK[0] = 0.0
t0 = time.perf_counter()
P.rescan_in_background()
dt = (time.perf_counter() - t0) * 1000
verifie(dt < 50, "★★★ returns without waiting for the check", "%.0f ms" % dt)
time.sleep(0.05)
verifie(appels and appels[0] == "plugins-rescan", "the check runs in its own thread", appels)

print("2. throttle and single flight")
P.rescan_in_background()
verifie(len(appels) == 1, "inside the second → no new check", len(appels))
for t in fils:
    t.join(2)

print("3. a changed manifest is picked up")
empreinte[0] = {"a/plugin.json": 2.0}
P._FP_LAST_CHECK[0] = 0.0
P.rescan_in_background()
P._rescan_bg["thread"].join(2)
verifie(rechargements == [1], "registry reloaded once", rechargements)

print("4. force ignores the throttle")
empreinte[0] = {"a/plugin.json": 3.0}
P._FP_LAST_CHECK[0] = time.time()
verifie(P.rescan_if_changed() is False, "throttled call does nothing")
verifie(P.rescan_if_changed(force=True) is True and len(rechargements) == 2,
        "force=True checks and reloads", rechargements)

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)
