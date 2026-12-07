#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Multiview: several /window hot-applies at once are ALL persisted, not only the last one.

A multi-window gesture in the composer (window panel applied to a selection, asked by the tester
on 2026-12-04; « paste settings ») posts one /plugin/window per tile at the same time. The relay
read `deploy_config` at the start of each request and `_persist_multiview_hot` edited its own
tile in that snapshot: the last write won, the wall showed every tile changed, the base kept one
— lost at the next full deploy, with nothing said.

Checks, on the real `plugin_registry._persist_multiview_hot` with a throw-away base:
  1. 4 threads, 4 tiles, all holding the SAME stale snapshot, writes slowed so they overlap:
     every tile is persisted, and the tiles left alone keep their values;
  2. a no-op post (same values) still reports « unchanged » (the fabric relies on it);
  3. a style post and window posts at once: both persisted.
No network; the base is a temp file.
"""
import copy
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, database                                   # noqa: E402

fails = []


def check(ok, msg):
    print((" ok    " if ok else " FAIL  ") + msg)
    if not ok:
        fails.append(msg)


path = os.path.join(tempfile.mkdtemp(), "t.db")
config.DB_PATH = path
database.DB_PATH = path
database._tls.__dict__.pop("conn", None)
database.init_db()

from app.routes import plugin_registry as pr                       # noqa: E402

VMID = 4242
STORE = {}
store_lock = threading.Lock()


def tile(i):
    return {"path": "/dev/shm/src_%d" % i, "x": 100 * i, "y": 0, "w": 320, "h": 180,
            "tally_red": False, "tally_green": False, "tally_level": [], "meter_channels": 0}


def reset(n=6):
    STORE[VMID] = {"type": "multiview", "params": {"flux_config": [tile(i) for i in range(n)],
                                                   "show_no_signal": True}}


def fake_get(vmid):
    with store_lock:
        if vmid not in STORE:
            return None
        return {"vmid": vmid, "deploy_config": json.dumps(STORE[vmid])}


def fake_update(vmid, type_, params):
    snap = copy.deepcopy(params)
    time.sleep(0.05)                 # widen the read-modify-write window: threads overlap
    with store_lock:
        STORE[vmid] = {"type": type_, "params": snap}


pr.db_get_container = fake_get
database.db_update_deploy_config = fake_update


def stale():
    return pr._load_dc(fake_get(VMID))


def run_parallel(calls):
    res = [None] * len(calls)
    bar = threading.Barrier(len(calls))

    def go(k, fn):
        bar.wait()
        res[k] = fn()

    th = [threading.Thread(target=go, args=(k, fn)) for k, fn in enumerate(calls)]
    for t in th:
        t.start()
    for t in th:
        t.join(10)
    return res


# 1. Four tiles at once, same stale snapshot.
reset()
snap = stale()
SEL = [0, 2, 3, 5]
res = run_parallel([lambda i=i: pr._persist_multiview_hot(
    VMID, snap, "window", {"idx": i, "tally_red": True, "tally_level": ["PGM"]}) for i in SEL])
fc = STORE[VMID]["params"]["flux_config"]
check(all(res), "each post reports a change: %r" % res)
got = [i for i, f in enumerate(fc) if f["tally_red"] and f["tally_level"] == ["PGM"]]
check(got == SEL, "every selected tile persisted: %r (want %r)" % (got, SEL))
check(fc[1] == tile(1) and fc[4] == tile(4), "unselected tiles untouched")

# 2. Same values again: unchanged.
check(pr._persist_multiview_hot(VMID, stale(), "window", {"idx": 2, "tally_red": True}) is False,
      "a no-op post reports unchanged")

# 3. Style and windows at once.
reset()
snap = stale()
calls = [lambda: pr._persist_multiview_hot(VMID, snap, "style", {"show_no_signal": False})]
calls += [lambda i=i: pr._persist_multiview_hot(VMID, snap, "window", {"idx": i, "meter_channels": 8})
          for i in (1, 4)]
run_parallel(calls)
p = STORE[VMID]["params"]
check(p["show_no_signal"] is False, "style persisted alongside window posts")
check([f["meter_channels"] for f in p["flux_config"]] == [0, 8, 0, 0, 8, 0],
      "both window posts persisted alongside the style post")

print("\n%d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
