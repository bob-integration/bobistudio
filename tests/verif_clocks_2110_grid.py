#!/usr/bin/env python3
"""Guard: a node with a 2110 engine off the controller's time by more than 1 ms raises an alert.

dl-360-1, 2026-12-04: CLOCK_REALTIME 76.6 ms off TAI for hours, outputs 76.4 ms late, engine
reporting "locked, -6 ns", and no alert anywhere: the inter-node check only fires past one grain
and `problemes` never reached the alert table. Alerts are stubbed; no database, no node.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import clocks, database  # noqa: E402

FAILS = []
SENT = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


database.db_add_alert = lambda key, niveau="info", **kw: SENT.append((key, niveau, kw))
clocks._a_un_moteur_2110 = lambda node: node.get("engine", False)
NODES = {55: {"id": 55, "name": "n2110", "engine": True}, 7: {"id": 7, "name": "compute"}}


def tick(off_2110, unc=0.2, off_compute=None, mesure="agent_natif"):
    rows = [{"id": 55, "name": "n2110", "joignable": True, "mesure": mesure,
             "ecart_ms": off_2110, "incertitude_ms": unc}]
    if off_compute is not None:
        rows.append({"id": 7, "name": "compute", "joignable": True, "mesure": "agent_natif",
                     "ecart_ms": off_compute, "incertitude_ms": 0.2})
    clocks._alert_2110_grid(rows, NODES)


tick(0.02, off_compute=0.5)
tick(0.03, off_compute=0.5)
check(SENT == [], "a node on time raises nothing")

tick(76.6)
check(SENT == [], "one sample off the grid is not enough")
tick(76.6)
check(len(SENT) == 1 and SENT[0][0] == "alert.ptp.tai_off_grid" and SENT[0][1] == "error",
      "two samples at +76.6 ms raise the alert")
check(SENT and SENT[0][2].get("node_id") == 55 and SENT[0][2].get("kind") == "ptp"
      and SENT[0][2]["params"]["ms"] == "+76.6", "alert carries node, kind and offset")
tick(76.6); tick(76.6)
check(len(SENT) == 1, "no repeat while the fault lasts")

tick(0.0, unc=0.8); tick(0.0, unc=0.8)
check(len(SENT) == 1, "exchanges too uncertain to decide are skipped")
tick(0.0, mesure="sonde_shell"); tick(0.0, mesure="sonde_shell")
check(len(SENT) == 1, "the shell probe (tens of ms) never decides")

tick(0.01); tick(0.01)
check(len(SENT) == 2 and SENT[1][0] == "alert.ptp.tai_back_on_grid" and SENT[1][1] == "info",
      "two samples back on time clear it")

SENT.clear()
for _ in range(3):
    tick(0.0, off_compute=15.0)
check(SENT == [], "a compute node 15 ms off is not judged by the 2110 threshold")

SENT.clear()
for _ in range(3):
    tick(-1.5)
check(len(SENT) == 1 and SENT[0][2]["params"]["ms"] == "-1.5", "a negative offset past 1 ms counts too")

if FAILS:
    print("\n✗ %d failure(s)" % len(FAILS))
    sys.exit(1)
print("\n✓ all green")
