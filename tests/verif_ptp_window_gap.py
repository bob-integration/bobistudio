#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""False PTP unlocks on engine nodes (node 34, 2026-11-11): 24 "clock unlocked" + "holdover" errors
in one evening while the clock never left ±170 ns. And a real stop must be reported FAST.

Checked here in app/ptp.py, on replayed sequences:
  1. ONE engine sample without raw delta nor path delay (libmtl's stats window just cleared) was
     read as a frozen reference. The frozen reference is now read from `exchange_age_s`, the age
     of the last accepted exchange: declared on the first sample older than
     ENGINE_EXCHANGE_TIMEOUT_S, with no confirmation delay. Images without the field keep the
     old inference (null stats), also without delay.
  2. The escalation fired while the clock was back and only waiting for `ptp_relock_stable_s`:
     "holdover (for 30 s)" for a 5 s episode. Now it fires only on a bad sample.
  3. BMCA shadow: no qualified master on any port (Announces lost) is a warning of its own.
Time is simulated: no sleep, no network, throwaway database."""
import sys; sys.path.insert(0, '/opt/bobistudio')
import os as _os_iso                                                        # noqa: E402
import tempfile as _tempfile_iso                                            # noqa: E402
from app import config as _cfg_iso, database as _dbm_iso                    # noqa: E402
_cfg_iso.DB_PATH = _dbm_iso.DB_PATH = _os_iso.path.join(
    _tempfile_iso.mkdtemp(prefix="verif-iso-"), "principale.db")
_dbm_iso._tls.__dict__.pop("conn", None)
_dbm_iso.init_db()
import types                                                                 # noqa: E402
import requests                                                              # noqa: E402
from app import ptp, addressing                                              # noqa: E402
from app import database as db                                               # noqa: E402

CLOCK = {"t": 1_000_000.0}
ptp.time = types.SimpleNamespace(time=lambda: CLOCK["t"], sleep=lambda s: None)

AGE = object()                                    # sentinel: the image does not publish the age

def engine(raw, pd, age=0.1, slave=None):
    p = {"engine": True, "locked": True, "synced": True, "domain": 127, "utc_offset": 37,
         "offset_ns": 57, "raw_delta_ns": raw, "path_delay_ns": pd,
         "gm_identity": "4C-77-6D-FF-FE-FB-C6-03"}
    if age is not AGE:
        p["exchange_age_s"] = age
    if slave is not None:
        p["bmca_shadow"] = {"mode": "shadow", "slave_port": slave if slave >= 0 else None,
                            "parent": "4C-77-6D-FF-FE-FB-C6-03:53", "agrees": slave >= 0 or None}
    return {"ptp": p, "rl": {"rx_sessions": 3, "tx_sessions": 3}}
CUR = {"p": engine(40, 154)}
class _R:
    status_code = 200
    def json(self): return CUR["p"]
requests.get = lambda *a, **k: _R()
ptp._find_node_engine = lambda nid: {"vmid": 900}
addressing.get_container_ip = lambda vmid: "192.0.2.10"
db.db_get_node_interfaces = lambda nid: [{"role": "media2110", "pmd": "dpdk", "media_network_id": 1}]
db.db_get_media_networks = lambda: [{"id": 1, "name": "Net", "domain": 127}]
alerts = []
db.db_add_ptp_event = lambda *a, **k: None
db.db_add_alert = lambda key, lvl="info", **k: alerts.append((key, lvl))
db.db_get_setting = lambda k, d=None: d          # defaults: 30 s escalation, 30 s relock
ptp._ptp_alertes_actives = lambda: True
NODE = {"id": 34, "name": "dl360-1"}

def sample(raw, pd, age=0.1, dt=5.0, slave=None):
    """One sampler tick (5 s) with the engine publishing raw/pd and the exchange age."""
    CLOCK["t"] += dt
    CUR["p"] = engine(raw, pd, age, slave)
    ptp._engine_status_cache.clear()
    s = ptp.status_from_engine(34)
    n0 = len(alerts)
    ptp._detect_ptp_events(NODE, s)
    return s, alerts[n0:]

ok_all = True
def check(name, cond, got=""):
    global ok_all
    ok_all &= bool(cond)
    print("%s %-72s %s" % ("OK  " if cond else "✕ KO", name, got))

# 1. the replayed 23:36 sequence: good, ONE gap, good for 60 s
sample(40, 154)                                   # muted seed
sample(40, 154)
s, a = sample(None, None)
check("one sample without raw delta nor path delay: still synced", s["synced"] and s["error"] is None, s["error"])
got = list(a)
for _ in range(12):
    got += sample(40, 154)[1]
check("the 23:36 sequence raises no alert at all", got == [], got)

def reset():
    for st in (ptp._ptp_event_state, ptp._unlocked_since, ptp._relock_depuis):
        st.clear()
    for st in (ptp._unlock_alerted, ptp._alerte_diffusee, ptp._episode_ouvert):
        st.clear()
    alerts.clear()
    for _ in range(2):
        sample(40, 154)

# 2. a real freeze: declared on the FIRST sample older than the timeout, then escalated
for _ in range(10):
    sample(40, 154)
s, a = sample(40, 154, age=ptp.ENGINE_EXCHANGE_TIMEOUT_S - 0.5)
check("exchange age just under the timeout: still synced", s["synced"] and s["error"] is None, s["error"])
s, a = sample(None, None, age=ptp.ENGINE_EXCHANGE_TIMEOUT_S + 0.5)
check("first sample past the timeout: frozen reference declared at once",
      not s["synced"] and "FIGÉE" in (s["error"] or ""), s["error"])
got = list(a)
check("... and alerted on that same sample", "alert.ptp.horloge_deverrouillee" in [k for k, _ in got], got)
for n in range(8):                                # past the 30 s escalation
    s, a = sample(None, None, age=8.5 + 5 * n); got += a
check("a real freeze escalates", ("alert.ptp.holdover", "error") in got, got)
for _ in range(10):
    sample(40, 154)

# 2b. no exchange yet (age null): "not locked yet", never a frozen reference
reset()
s, _ = sample(None, None, age=None)
check("no exchange yet: no frozen reference", "FIGÉE" not in (s["error"] or ""), s["error"])

# 2c. an image without the age: the null stats are read at once, as before
reset()
s, a = sample(None, None, age=AGE)
check("image without exchange_age_s: one null sample is a frozen reference",
      not s["synced"] and "FIGÉE" in (s["error"] or ""), s["error"])

# 3. escalation while relocking: a 10 s real episode must not be announced as a 30 s holdover
reset()
got = []
for n in range(2):                                # 10 s without exchange
    got += sample(None, None, age=5.0 + 5 * n)[1]
for _ in range(12):                               # back: 60 s of good samples
    got += sample(40, 154)[1]
check("short real episode: unlocked then relocked, never a holdover error",
      ("alert.ptp.horloge_deverrouillee", "warning") in got
      and not any(lvl == "error" for _, lvl in got), got)

# 4. BMCA shadow: Announces lost on every port, then back
reset()
sample(40, 154, slave=0); sample(40, 154, slave=0)
_, a = sample(40, 154, slave=-1)
check("shadow, no qualified master: warning", ("alert.ptp.announce_perdus", "warning") in a, a)
_, a = sample(40, 154, slave=0)
check("shadow, master back: closed by the nominal-master info", ("alert.ptp.maitre_nominal", "info") in a, a)

print("ALL OK" if ok_all else "FAILED")
sys.exit(0 if ok_all else 1)
