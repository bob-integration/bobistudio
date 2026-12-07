#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""The 2110 format watch forgets a drift that is over, on disk too (app/tx_format_watch.py).

A drift is announced once: its signature is kept in RAM and in an episode file that survives a
restart. When the drift ended, only the RAM copy was dropped. After an orchestrator restart the
file brought the signature back, and the SAME drift coming back later was taken as handled: no
alert, no UDC, the output stayed in the wrong format (bench, 2026-12-02). Held here, offline
(throwaway database, engine, flow_def and producer doubled):
  1. a drift raises one alert and one UDC insertion, and is not repeated;
  2. a fixed source clears the episode on disk, an unwired slot too;
  3. after a restart (RAM emptied), a relapse is announced again.

    ./venv/bin/python tests/verif_tx_format_episode.py
"""
import os
import sys
import tempfile
import threading

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)

from app import config, database                                              # noqa: E402
_TMP = tempfile.mkdtemp(prefix="verif_txfmt_ep_")
config.DB_PATH = database.DB_PATH = os.path.join(_TMP, "t.db")
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import episodes                                                      # noqa: E402
episodes.DB_PATH = config.DB_PATH            # episode files next to the THROWAWAY database
from app import settings, tx_format_watch, tx_maintenance                     # noqa: E402
from app.routes import cabling                                                # noqa: E402
if not tx_format_watch._episodes.chemin.startswith(_TMP):
    sys.exit("episode file outside the throwaway directory: " + tx_format_watch._episodes.chemin)

ko = 0


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


# ── doubles: one engine, TX slot 5 fed by a pattern whose real format we choose ──
P1080 = {"width": 1920, "height": 1080, "scan": "p", "fps": 50}
I1080 = {"width": 1920, "height": 1080, "scan": "i", "fps": 25}
STATE = {"shm": "pattern", "real": P1080}
ALERTS, INSERTS = [], []
tx_format_watch._engines = lambda: [({"vmid": 1346, "hostname": "engine"},
                                     {"tx_slots": [{}] * 6, "tx6_shm": STATE["shm"]})]
tx_format_watch._producer_of = lambda shm: 1440
tx_format_watch._container_type = lambda v: "avsync"
tx_format_watch._insert_all = lambda pending: INSERTS.extend(pending)
cabling._flow_def_format = lambda vmid, shm: STATE["real"]
tx_maintenance.slot_format = lambda params, i: dict(P1080, fps=50.0)   # as slot_format gives it: a float
tx_maintenance._slot_label = lambda params, i: "TX #%d" % (i + 1)
database.db_add_alert = lambda *a, **k: ALERTS.append((a, k))
_get = settings.get
settings.get = lambda k, d=None: True if k == "tx_format_autoudc" else _get(k, d)
KEY = (1346, 5)


def scan():
    ALERTS.clear(); INSERTS.clear()
    tx_format_watch.scan_once()
    for t in threading.enumerate():          # the insertion runs in its own thread
        if t.name == "tx-fmt-udc":
            t.join(5)
    return len(ALERTS), len(INSERTS)


def restart():
    tx_format_watch._signaled.clear()
    tx_format_watch._episodes._charger()


def on_disk():
    tx_format_watch._episodes.flush(force=True)
    return tx_format_watch._episodes.get(KEY) is not None


print("\n1. a drift is announced once")
STATE.update(real=I1080)
verifie(scan() == (1, 1), "source turns interlaced: one alert, one UDC insertion")
verifie(scan() == (0, 0), "same drift on the next pass: nothing repeated")
verifie(on_disk(), "the signature is kept on disk")

print("\n2. the end of a drift is forgotten on disk")
STATE.update(real=P1080)
verifie(scan() == (0, 0), "source back to the output format: nothing to do")
verifie(not on_disk(), "★ the episode is removed from disk")
STATE.update(real=I1080); scan()
STATE.update(shm="")
scan()
verifie(not on_disk(), "★ unwiring the slot removes it too")

print("\n3. after a restart, a relapse is announced again")
STATE.update(shm="pattern", real=I1080); scan()
STATE.update(real=P1080); scan()
restart()
STATE.update(real=I1080)
verifie(scan() == (1, 1), "★ fixed, restart, drift again: alerted and converted (was silent)")
STATE.update(shm=""); scan(); restart(); STATE.update(shm="pattern")
verifie(scan() == (1, 1), "★ unwired, restart, rewired in the wrong format: alerted and converted")

print("\n✓ all green" if not ko else "\n✗ %d failure(s)" % ko)
sys.exit(1 if ko else 0)
