#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Split orchestrator: what the web process sees of the monitor process (2026-12-06).

Two gaps of the web + monitor split, checked offline (temporary run directory, no database):
  1. POKES. A live-topic poke raised in the monitor process (configuration write, tally signal)
     reaches the topics, which run in the web process: relayed on a datagram socket, coalesced,
     the light snapshots published BEFORE the datagram, the web snapshot cache invalidated before
     the topic is woken; never blocking and counted as lost when no web process listens.
  2. LIVENESS. The web watchdog reports ONCE a monitor process that stopped publishing (and ONCE
     its return), and /api/liveness shows the monitor's loops instead of idle placeholders.
  3. HA. /api/ha/peer answers from the web process: it now carries the monitoring state, and the
     standby's probe says when the active's monitoring is silent.
  4. Defects of the VM trial: a request queued while the monitor restarts waits for its handler;
     a silent monitor is refused at once with a 503 that says so; a timed-out request is
     withdrawn and orphan replies purged; the resume alert gives the whole silence; an
     unreachable peer's monitoring state is unknown.

    ./venv/bin/python tests/verif_monitor_process_vu_du_web.py
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_RUN = tempfile.mkdtemp(prefix="split_vu_web_")
os.environ["BOBI_LIVE_DIR"] = _RUN
os.environ.pop("BOBI_PROCESS_ROLE", None)
from app import config, database                         # noqa: E402
config.DB_PATH = database.DB_PATH = os.path.join(_RUN, "t.db")   # BEFORE any access
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import live_state, liveness, live_topics        # noqa: E402

ECHECS = []


def ok(cond, libelle, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond else "  [%s]" % (detail,)))
    if not cond:
        ECHECS.append(libelle)


def wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def as_role(r):
    os.environ["BOBI_PROCESS_ROLE"] = r


# ─── 1. Pokes ────────────────────────────────────────────────────────────────────────────────
print("1. pokes relayed from the monitor to the web")
events = []
live_state._publish_light = lambda: events.append(("publish",))
snap = live_state._snapshots.setdefault("metrics", live_state._Snapshot("metrics"))


def on_poke(prefix):
    events.append(("poke", prefix, snap._checked))


as_role("monitor")
live_state.relay_poke("topology:")                       # nobody listens yet
ok(wait_for(lambda: live_state.poke_stats()["dropped"] >= 1), "1a. no web process: poke lost, counted",
   live_state.poke_stats())
ok(not any(e[0] == "poke" for e in events), "1a. … and nothing delivered")

as_role("web")
th = live_state.start_poke_listener(on_poke)
ok(th is not None and os.path.exists(os.path.join(_RUN, live_state.POKE_SOCKET)), "1b. web binds the socket")
ok(oct(os.stat(os.path.join(_RUN, live_state.POKE_SOCKET)).st_mode & 0o777) == "0o600",
   "1b. socket is root-only (0600)")

as_role("monitor")
events.clear()
snap._checked = 123.0
for _ in range(10):
    live_state.relay_poke("topology:")
live_state.relay_poke("summary:")
ok(wait_for(lambda: len([e for e in events if e[0] == "poke"]) >= 2), "★★★ 1c. pokes reach the web", events)
time.sleep(0.2)
pokes = [e for e in events if e[0] == "poke"]
ok(sorted(e[1] for e in pokes) == ["summary:", "topology:"], "1c. coalesced: 11 pokes → 2 deliveries",
   [e[1] for e in pokes])
first_poke = next(i for i, e in enumerate(events) if e[0] == "poke")
ok(any(e[0] == "publish" for e in events[:first_poke]),
   "★★ 1d. light snapshots published BEFORE the poke is sent", events)
ok(all(e[2] == 0.0 for e in pokes), "★★ 1e. web snapshot cache invalidated before waking the topic",
   [e[2] for e in pokes])

events.clear()
live_state.relay_poke("tally")
live_state.relay_poke("")
ok(wait_for(lambda: any(e[0] == "poke" for e in events)), "1f. a poke of every topic is delivered")
time.sleep(0.2)
ok([e[1] for e in events if e[0] == "poke"] == [""], "1f. … and absorbs the narrower ones",
   [e[1] for e in events if e[0] == "poke"])

relayed = []
real_relay = live_state.relay_poke
live_state.relay_poke = lambda p: relayed.append(p)
live_topics.poke("labels")
live_state.relay_poke = real_relay
ok(relayed == ["labels"], "★★★ 1g. live_topics.poke() relays (the producers call only this)", relayed)

as_role("all")
n = live_state.poke_stats()["sent"]
live_state.relay_poke("x")
time.sleep(0.15)
ok(live_state.poke_stats()["sent"] == n, "1h. single process: no relay")
ok(live_state.start_poke_listener(on_poke) is None, "1h. … and no listener outside the web role")


# ─── 2. Liveness of the monitor process ──────────────────────────────────────────────────────
print("2. the monitor process judged by the web")
alerts = []


def alert(key, level, params, **kw):
    alerts.append((key, level, params, kw))
    return True


clock = [1000.0]
liveness._clock = lambda: clock[0]
liveness._imported_at = 1000.0
age = [None]
live_state.age = lambda module: age[0] if module == "liveness" else None
as_role("web")

ok(liveness.monitor_status()["state"] == "starting", "2a. never published, just started: expected")
liveness.check(alert)
ok(not alerts, "2a. … no alert while starting", alerts)

clock[0] += liveness.MONITOR_SILENT_S + 1
ok(liveness.monitor_status()["state"] == "stale", "2b. never published past the delay: silent")
liveness.check(alert)
ok([a[0] for a in alerts] == ["alert.liveness.processus_surveillance_muet"] and alerts[0][1] == "error",
   "★★★ 2b. ONE error alert", alerts)
liveness.check(alert)
ok(len(alerts) == 1, "2c. not repeated at the next pass", alerts)

age[0] = 1.0
liveness.monitor_view = {"at": time.time() - 4, "pid": 4242, "pokes": {"sent": 7, "dropped": 1},
                         "loops": [{"name": "surveillance", "state": "ok", "age_s": 2.0},
                                   {"name": "ptp-sampler", "state": "stale", "age_s": 300.0}]}
liveness.check(alert)
ok([a[0] for a in alerts][1:] == ["alert.liveness.processus_surveillance_repris"] and alerts[1][1] == "info"
   and alerts[1][2]["pid"] == 4242, "★★ 2d. ONE info alert when it publishes again", alerts)

snap_l = liveness.snapshot()
rows = {r["name"]: r for r in snap_l["loops"]}
ok(rows.get("surveillance", {}).get("process") == "monitor", "★★ 2e. /api/liveness shows the monitor's loops",
   rows.get("surveillance"))
ok(5.5 <= (rows.get("surveillance") or {}).get("age_s", 0) <= 7.0,
   "2e. … aged by the time since its publication", rows.get("surveillance"))
ok(sum(1 for r in snap_l["loops"] if r["name"] == "surveillance") == 1,
   "2e. … in place of the web's idle placeholder")
ok("ptp-sampler" in snap_l["stale"] and liveness.MONITOR_PROCESS not in snap_l["stale"],
   "2f. a stalled monitor loop is listed stale", snap_l["stale"])
mon = snap_l["monitor"]
ok(mon["pid"] == 4242 and mon["stale_loops"] == ["ptp-sampler"] and mon["pokes"]["sent"] == 7
   and "received" in mon["pokes"], "2g. status: pid, stalled loops, poke counters of both sides", mon)

age[0] = liveness.MONITOR_SILENT_S + 5
snap_l = liveness.snapshot()
rows = {r["name"]: r for r in snap_l["loops"]}
ok(liveness.MONITOR_PROCESS in snap_l["stale"], "2h. silent process listed stale", snap_l["stale"])
ok(rows["surveillance"]["state"] == "unknown", "★★ 2h. … and none of its loops still claims ok",
   rows["surveillance"]["state"])

as_role("monitor")
liveness.monitor_view = {}
liveness._publish_monitor_view()
names = [r["name"] for r in liveness.monitor_view.get("loops", [])]
ok(liveness.monitor_view.get("pid") == os.getpid() and "surveillance" in names
   and liveness.WATCHDOG not in names and "pokes" in liveness.monitor_view,
   "2i. monitor side publishes its own loops", names)
ok(liveness.monitor_status() is None, "2j. no judgement outside the web role")
as_role("all")


# ─── 3. HA: the other controller learns about it ─────────────────────────────────────────────
print("3. the standby sees the active's monitoring process")
import json                                                  # noqa: E402
from app import ha, ha_tls                                   # noqa: E402
from app import settings as _settings                        # noqa: E402
_settings.get = (lambda real: lambda k, *a, **kw: "https://peer" if k == "ha_standby_url"
                 else real(k, *a, **kw))(_settings.get)
peer_doc = {}
ha_tls.requete = lambda method, path, timeout=5: (200, json.dumps(peer_doc).encode())
peer_doc.update({"ok": True, "role": "active", "monitor": {"state": "stale", "age_s": 95.0}})
alive, why = ha.probe_peer()
ok(alive is True and "muet" in why and "95" in why, "★★ 3a. silent monitoring of the active: said, not hidden",
   (alive, why))
ok(ha._peer.get("monitor") == "stale", "3a. … and kept in the peer state", ha._peer.get("monitor"))
peer_doc.update({"monitor": {"state": "ok", "age_s": 0.5}})
alive, why = ha.probe_peer()
ok(alive is True and "muet" not in why, "3b. healthy monitoring: the usual answer", why)
peer_doc.pop("monitor")
alive, why = ha.probe_peer()
ok(alive is True and ha._peer.get("monitor") is None, "3c. single-process peer: nothing claimed", why)

from flask import Flask                                      # noqa: E402
from app.routes import ha as ha_routes                       # noqa: E402
appli = Flask("verif_split_ha")
ha_routes._pair_mtls = lambda: "peer"
ha.role = lambda: "active"
as_role("web")
with appli.test_request_context("/api/ha/peer"):
    d = ha_routes.ha_peer().get_json()
ok(d.get("monitor", {}).get("state") == "stale" and "age_s" in d["monitor"],
   "★★ 3d. /api/ha/peer carries the monitoring state (web role)", d)
as_role("all")
with appli.test_request_context("/api/ha/peer"):
    d = ha_routes.ha_peer().get_json()
ok("monitor" not in d and d.get("ok") is True, "3e. single process: the route is unchanged", d)

# ─── 4. Defects found on the VM trial (2026-12-06) ───────────────────────────────────────────
print("4. requests to the monitor: restart, silence, timeout; resume length; unreachable peer")
import pickle                                                # noqa: E402
reqdir = live_state._req_dir()
os.makedirs(reqdir, exist_ok=True)
for n in os.listdir(reqdir):
    os.unlink(os.path.join(reqdir, n))

as_role("web")
age[0] = 1.0                                                 # monitor publishing
live_state._remote("late.handler", (7,), {}, 0)
as_role("monitor")
ok(live_state.serve_requests_once() == 0 and len(os.listdir(reqdir)) == 1,
   "★★★ 4a. handler not registered yet (monitor restarting): request KEPT in the queue")
got = []
live_state._handlers["late.handler"] = lambda x: got.append(x)
ok(live_state.serve_requests_once() == 1 and got == [7] and not os.listdir(reqdir),
   "4a. … and run once its module is imported", got)
as_role("web")
live_state._remote("never.handler", (), {}, 0)
f = os.path.join(reqdir, os.listdir(reqdir)[0])
doc = pickle.load(open(f, "rb"))
doc["id"] = "%.6f-1-1" % (time.time() - live_state.REQUEST_UNHANDLED_S - 1)
pickle.dump(doc, open(f, "wb"))
as_role("monitor")
live_state.serve_requests_once()
ok(not os.listdir(reqdir), "4b. a request whose handler never comes is dropped after the delay")

as_role("web")
age[0] = liveness.MONITOR_SILENT_S + 5                       # monitor known silent
t0 = time.monotonic()
try:
    live_state._remote("gpu.sample_all", (), {}, 15)
    raised = None
except live_state.MonitorUnavailable as e:
    raised = e
ok(raised is not None and time.monotonic() - t0 < 1.0 and not os.listdir(reqdir),
   "★★★ 4c. monitor silent: refused AT ONCE, nothing queued", (raised, time.monotonic() - t0))
ok(isinstance(raised, TimeoutError), "4c. … still a TimeoutError for older callers")

age[0] = 1.0
live_state.REQUEST_POLL_S = 0.01
try:
    live_state._remote("gpu.sample_all", (), {}, 0.2)
    raised = None
except live_state.MonitorUnavailable as e:
    raised = e
ok(raised is not None and not os.listdir(reqdir), "★★ 4d. no answer in time: refused, request withdrawn",
   os.listdir(reqdir))

rdir = os.path.dirname(live_state._reply_path("x"))
os.makedirs(rdir, exist_ok=True)
old_r, new_r = os.path.join(rdir, "old.pkl"), os.path.join(rdir, "new.pkl")
for q in (old_r, new_r):
    open(q, "wb").write(b"x")
os.utime(old_r, (time.time() - live_state.REPLY_ORPHAN_S - 5,) * 2)
ok(live_state.purge_orphan_replies() == 1 and not os.path.exists(old_r) and os.path.exists(new_r),
   "4e. replies nobody took are purged, fresh ones kept")

from app import http_errors                                  # noqa: E402
app_e = Flask("verif_split_errors")
http_errors.register(app_e)


@app_e.route("/api/x", methods=["POST"])
def _x():
    raise live_state.MonitorUnavailable("gpu.sample_all: monitoring process silent for 40 s")


r = app_e.test_client().post("/api/x")
ok(r.status_code == 503 and (r.get_json() or {}).get("code") == "monitor_unavailable",
   "★★ 4f. HTTP: 503 « monitoring process does not answer », not 500 unexpected",
   (r.status_code, r.get_json()))

from app.routes import monitoring_api                        # noqa: E402
app_m = Flask("verif_split_membw")
http_errors.register(app_m)
age[0] = liveness.MONITOR_SILENT_S + 5
with app_m.test_request_context("/api/membw/reset", method="POST", json={}):
    try:
        monitoring_api.api_membw_reset.__wrapped__()
        said = "ok"
    except live_state.MonitorUnavailable:
        said = "refused"
ok(said == "refused" and not os.listdir(reqdir), "★★ 4g. membw reset: no « ok » for nothing when silent", said)
age[0] = 1.0

alerts.clear()
liveness._mp.update(stale=False, since=None)
clock[0] = 5000.0
age[0] = 50.0                                                # silent for 50 s when judged
liveness.check(alert)
clock[0] += 10
age[0] = 1.0
liveness.check(alert)
dur = [a[2]["dur"] for a in alerts if a[0] == "alert.liveness.processus_surveillance_repris"]
ok(dur and 58 <= dur[0] <= 62, "★★ 4h. resume says the whole silence (~60 s), not since the alert", dur)
mp_alerts = [a for a in alerts if "processus_surveillance" in a[0]]
ok(len(mp_alerts) == 2 and all(a[3].get("antirebond") is False for a in mp_alerts),
   "★★ 4j. silence and resume bypass the anti-bounce (a 2nd silence within 15 min is reported)",
   [(a[0], a[3]) for a in mp_alerts])

peer_doc.update({"monitor": {"state": "ok", "age_s": 0.5}})
ha.probe_peer()


def _down(*a, **kw):
    raise OSError("unreachable")


ha_tls.requete = _down
alive, why = ha.probe_peer()
ok(alive is False and ha._peer.get("monitor") is None,
   "4i. peer unreachable: its monitoring state is unknown, not the last one seen", ha._peer.get("monitor"))
as_role("all")

if ECHECS:
    print("\n%d FAILURE(S)" % len(ECHECS))
    sys.exit(1)
print("\nOK — monitor process seen from the web: pokes and liveness")
