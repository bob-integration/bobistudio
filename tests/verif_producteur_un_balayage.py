#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""metrics._producteur_de: ONE fleet pass per minute, whatever the number of inputs (2026-12-05).

Each fleet pass re-derives every manifest with the GIL held. The cache used to be cleared every
minute and refilled one shm at a time, one full pass per watched input: the bursts held up every
HTTP request of the orchestrator (a proxied mixer command went from 9 to 100-190 ms). Checked here
offline, the fleet pass replaced by a counting stub:
  1. many shms looked up → one pass;
  2. inside the minute → no new pass; after it → exactly one;
  3. the answer: lowest producer vmid, None for an unknown shm;
  4. a failing pass → None, no exception, retried after the minute, not on every call;
  5. shm_producer_vmids and shm_producer_map agree.

    ./venv/bin/python tests/verif_producteur_un_balayage.py
"""
import os
import sys
import tempfile

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)

from app import config, database                                              # noqa: E402

_TMP = os.path.join(tempfile.mkdtemp(prefix="verif_prod_"), "t.db")
config.DB_PATH = _TMP
database.DB_PATH = _TMP
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import auth, metrics as M                                            # noqa: E402

ko = 0


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


FLOTTE = {"a/v": {12, 7}, "b/v": {3}, "c/a": {9}}
passes = []
panne = [False]


def faux_balayage(want):
    passes.append(want)
    if panne[0]:
        raise RuntimeError("boom")
    return {s: set(v) for s, v in FLOTTE.items() if want is None or s in want}


auth._fleet_producers = faux_balayage
horloge = [1000.0]
M.time.monotonic = lambda: horloge[0]          # _producteur_de imports `time` locally: same module


def reinit():
    M._fige_prod.update(t=0.0, map=None)
    passes.clear()


print("1. many shms, one pass")
reinit()
res = [M._producteur_de(s) for s in ["a/v", "b/v", "c/a", "x/v"] * 25]
verifie(len(passes) == 1, "100 lookups → 1 fleet pass", len(passes))

print("2. minute boundary")
horloge[0] += 59
M._producteur_de("a/v")
verifie(len(passes) == 1, "inside the minute → no new pass", len(passes))
horloge[0] += 2
for s in ("a/v", "b/v", "x/v"):
    M._producteur_de(s)
verifie(len(passes) == 2, "after the minute → exactly one more pass", len(passes))

print("3. answers")
verifie(res[:4] == [7, 3, 9, None], "lowest producer vmid, None when unknown", res[:4])

print("4. failing pass")
reinit()
panne[0] = True
try:
    r = [M._producteur_de(s) for s in ("a/v", "b/v", "c/a")]
    verifie(r == [None, None, None], "failure → None", r)
except Exception as e:                                                      # noqa: BLE001
    verifie(False, "failure → None, no exception", e)
verifie(len(passes) == 1, "failure not retried on every call", len(passes))
panne[0] = False
horloge[0] += 61
verifie(M._producteur_de("a/v") == 7, "retried after the minute")

print("5. both entry points agree")
verifie(auth.shm_producer_vmids(["a/v", "x/v", ""]) == {"a/v": {12, 7}}, "shm_producer_vmids filters")
verifie(auth.shm_producer_map() == FLOTTE, "shm_producer_map returns the whole fleet")
verifie(auth.shm_producer_vmids([]) == {} and passes[-1] is None, "empty request → no pass")

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)
