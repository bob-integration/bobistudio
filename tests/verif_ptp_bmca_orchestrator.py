#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""BMCA step 5, orchestrator side (docs/chantiers/BMCA_LIBMTL.md): what app/ptp.py makes of the
engine's `ptp.bmca_shadow` block.

  · status_from_engine: the real grandmaster (Announce body) only while libmtl follows the BMCA's
    choice; no master anywhere in active mode = no clock, whatever values the engine still holds.
  · alarms: following the master through another port than 0 warns in active mode only, and is
    closed by the return to port 0; no master anywhere escalates as `no_master`; a change of the
    grandmaster's SOURCE (image upgrade) is not a change of grandmaster.
  · SDP: a=ts-refclk carries the Announce-body grandmaster, and nothing when libmtl disagrees or
    the image has no BMCA block (the boundary clock must never be announced)."""
import sys, time; sys.path.insert(0, '/opt/bobistudio')
# Throwaway database, set BEFORE the first access (one connection per thread, cf. CLAUDE.md).
import os as _os_iso                                                        # noqa: E402
import tempfile as _tempfile_iso                                            # noqa: E402
from app import config as _cfg_iso, database as _dbm_iso                    # noqa: E402
_cfg_iso.DB_PATH = _dbm_iso.DB_PATH = _os_iso.path.join(
    _tempfile_iso.mkdtemp(prefix="verif-iso-"), "principale.db")
_dbm_iso._tls.__dict__.pop("conn", None)
_dbm_iso.init_db()
import requests                                                              # noqa: E402
from app import ptp, addressing                                              # noqa: E402
from app import database as db                                               # noqa: E402

BC  = "4C-77-6D-FF-FE-FB-C6-03"         # the switch, boundary clock: libmtl's immediate master
GM  = "00-09-0D-FF-FE-01-14-D9"         # the real grandmaster it relays
GM2 = "00-09-0D-FF-FE-01-14-DA"

def bmca(mode="active", slave=0, agrees=True, gm=GM, with_mode=True):
    b = {"writer_port": slave, "writer_changes": 0, "qualified": [[1, 1], [1, 1]], "changes": 0,
         "since_change_s": 10.0, "slave_port": slave}
    if with_mode:
        b["mode"] = mode
    if slave is not None:
        b.update({"parent": BC + ":%d" % (53 + slave), "gm_identity": gm, "priority1": 128,
                  "clock_class": 6, "clock_accuracy": 33, "variance": 20061, "priority2": 128,
                  "steps_removed": 1, "agrees": agrees, "decided_by": "sender",
                  "candidates": [{"port": 0, "src": BC + ":53", "gm_identity": gm, "qualified": True,
                                  "elected": slave == 0},
                                 {"port": 1, "src": BC + ":54", "gm_identity": gm, "qualified": True,
                                  "elected": slave == 1}],
                  "truncated": False})
    return b

def payload(b=None, raw=12, pd=154):
    p = {"engine": True, "locked": True, "synced": True, "domain": 127, "utc_offset": 37,
         "offset_ns": 25, "raw_delta_ns": raw, "path_delay_ns": pd, "gm_identity": BC,
         "port_ifaces": ["ens1f0np0", "ens1f1np1"]}
    if b is not None:
        p["bmca_shadow"] = b
    return {"ptp": p, "rl": {"rx_sessions": 1, "tx_sessions": 1}}

CUR = {"p": payload()}
class _R:
    status_code = 200
    def json(self): return CUR["p"]
requests.get = lambda *a, **k: _R()
ptp._find_node_engine = lambda nid: {"vmid": 900}
addressing.get_container_ip = lambda vmid: "192.0.2.10"
db.db_get_node_interfaces = lambda nid: [
    {"role": "media2110", "pmd": "dpdk", "media_network_id": 1, "ifname": "ens1f0np0", "pair_role": "red"},
    {"role": "media2110", "pmd": "dpdk", "media_network_id": 1, "ifname": "ens1f1np1", "pair_role": "blue"}]
db.db_get_media_networks = lambda: [{"id": 1, "name": "Net", "domain": 127}]

def status(p):
    CUR["p"] = p
    ptp._engine_status_cache.clear()
    return ptp.status_from_engine(34)

def refclk(p):
    CUR["p"] = p
    ptp._refclk_cache.clear()
    return ptp.refclk_from_engine("192.0.2.10")

ok_all = True
def check(name, cond, got=""):
    global ok_all
    ok_all &= bool(cond)
    print("%s %-70s %s" % ("OK  " if cond else "✕ KO", name, got))

# ── status_from_engine ───────────────────────────────────────────────────────────────────────
s = status(payload(None))
check("no BMCA block: grandmaster stays libmtl's immediate master",
      s["grandmaster_id"] == BC.replace("-", ":") and s["bmca"] is None, s["grandmaster_id"])
s = status(payload(bmca()))
check("BMCA agrees: grandmaster = Announce body, parent kept",
      s["grandmaster_id"] == GM.replace("-", ":") and s["parent_id"] == BC.replace("-", ":")
      and s["grandmaster_source"] == "bmca_announce", s["grandmaster_id"])
check("domain entry carries the same", s["domains"][0]["grandmaster_id"] == GM.replace("-", ":")
      and s["domains"][0]["bmca"]["slave_port"] == 0)
b = s["bmca"]
check("why: decided_by and candidates relayed, GM ids normalised",
      b["decided_by"] == "sender" and len(b["candidates"]) == 2
      and b["candidates"][1]["gm_identity"] == GM.replace("-", ":") and b["truncated"] is False)
check("ports named by their leg", b["ports"] == [
      {"port": 0, "iface": "ens1f0np0", "leg": "red"}, {"port": 1, "iface": "ens1f1np1", "leg": "blue"}],
      b["ports"])
s = status(payload(bmca(mode="shadow", agrees=False)))
check("shadow, libmtl disagrees: back to the immediate master",
      s["grandmaster_id"] == BC.replace("-", ":") and s["grandmaster_source"] == "engine_parent")
s = status(payload(bmca(with_mode=False)))
check("image before the active patch (no `mode`): read as shadow", s["bmca"]["mode"] == "shadow")
s = status(payload(bmca(slave=None)))
check("active, no master anywhere: not synced, explicit error",
      not s["synced"] and not s["locked"] and "aucun maître" in (s["error"] or "")
      and not ptp.clock_ok(s["domains"][0]), s["error"])
s = status(payload(bmca(mode="shadow", slave=None)))
check("shadow, no master seen by the BMCA: libmtl's verdict stands", s["synced"] and s["error"] is None)

# ── SDP a=ts-refclk ─────────────────────────────────────────────────────────────────────────
check("SDP: Announce-body grandmaster", refclk(payload(bmca())) ==
      "a=ts-refclk:ptp=IEEE1588-2008:%s:127\r\na=mediaclk:direct=0\r\n" % GM)
check("SDP: never the boundary clock (image without BMCA block)", refclk(payload(None)) == "")
check("SDP: nothing while libmtl disagrees", refclk(payload(bmca(mode="shadow", agrees=False))) == "")
check("SDP: nothing without a master", refclk(payload(bmca(slave=None))) == "")

# ── alarms ──────────────────────────────────────────────────────────────────────────────────
alerts = []
db.db_add_ptp_event = lambda *a, **k: None
last_params = {}
def _add_alert(key, lvl="info", **k):
    alerts.append((key, lvl)); last_params[key] = k.get("params") or {}
db.db_add_alert = _add_alert
db.db_get_setting = lambda k, d=None: {"ptp_unlock_err_s": 0.001, "ptp_relock_stable_s": 0.001}.get(k, d)
ptp._ptp_alertes_actives = lambda: True
NODE = {"id": 34, "name": "dl360-1"}

def reset():
    for st in (ptp._ptp_event_state, ptp._servo_loose_since, ptp._unlocked_since,
               ptp._relock_depuis):
        st.clear()
    for st in (ptp._servo_alerted, ptp._unlock_alerted, ptp._alerte_diffusee, ptp._episode_ouvert):
        st.clear()
    alerts.clear()

def step(p):
    n0 = len(alerts)
    ptp._detect_ptp_events(NODE, status(p))
    return alerts[n0:]

reset(); step(payload(bmca()))                                   # muted seed
check("nominal, port 0: silence", step(payload(bmca())) == [])
a = step(payload(bmca(slave=1)))
check("active, master through port 1: one warning", a == [("alert.ptp.maitre_change", "warning")], a)
check("the alarm names the interface and its leg",
      last_params["alert.ptp.maitre_change"].get("port") == "ens1f1np1 (blue)",
      last_params["alert.ptp.maitre_change"].get("port"))
a = step(payload(bmca(slave=0)))
check("back to port 0: the warning is closed", a == [("alert.ptp.maitre_nominal", "info")], a)

reset(); step(payload(bmca(mode="shadow")))
a = step(payload(bmca(mode="shadow", slave=1)))
check("shadow, BMCA would pick port 1: journal only", a == [], a)

reset(); step(payload(bmca()))
a = step(payload(bmca(slave=None)))
time.sleep(0.01)
a += step(payload(bmca(slave=None)))
keys = [k for k, _ in a]
check("active, no master: unlock episode then `sans_maitre` escalation",
      "alert.ptp.horloge_deverrouillee" in keys
      and ("alert.ptp.sans_maitre", "error") in a
      and "alert.ptp.maitre_change" not in keys, a)
a = step(payload(bmca(slave=0)))
time.sleep(0.01)
a += step(payload(bmca(slave=0)))
check("master back on port 0: clock restored, no master-change warning",
      ("alert.ptp.horloge_retablie", "info") in a
      and not any(k == "alert.ptp.maitre_change" for k, _ in a), a)

reset(); step(payload(None))
a = step(payload(bmca()))
check("image upgrade (BC id -> Announce-body GM): no grandmaster alarm",
      not any(k == "alert.ptp.grandmaster_change" for k, _ in a), a)
a = step(payload(bmca(gm=GM2)))
check("a real grandmaster change still warns",
      ("alert.ptp.grandmaster_change", "warning") in a, a)

print("ALL OK" if ok_all else "FAILED")
sys.exit(0 if ok_all else 1)
