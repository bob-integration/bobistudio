#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""End of the polling survey (2026-12-05): home pushed, Probe, PTP panel, live topics shown.

Held here, offline (throwaway database, no network):
  1. /api/home/summary/stream: login + global access; first event = the summary; ONE topic per
     language (the alerts are rendered in it); a configuration write recomputes it at once; the
     home page uses MXLLive;
  2. Probe: `?only=watched` reads no event table; the page reads the senders every 30 s, not 3;
  3. PTP: `?cached=1` serves the sampler's reading while fresh (with `sample_t`), asks the node
     live when it is stale or missing; `installed` is an ssh once a minute per host; the 2 s loop
     asks cached, and the graph plots one point per reading;
  4. the live topics appear in Monitoring → Connexions, labels in FR and EN.

MUTATIONS, PERF_MUTATION=langue | watched | perime | doublon_ptp — each must give rc=1.

    ./venv/bin/python tests/verif_perfs_suite.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MUT = os.environ.get("PERF_MUTATION")

from app import config, database                  # noqa: E402
_DBF = os.path.join(tempfile.mkdtemp(prefix="verif_perfs_db_"), "t.db")
config.DB_PATH = _DBF
database.DB_PATH = _DBF
database._tls.__dict__.pop("conn", None)
database.init_db()
assert database.DB_PATH == _DBF

ko = 0


def verifie(cond, label, detail=None):
    global ko
    print(("  OK    " if cond else "  ÉCHEC ") + label + ("" if cond or detail is None else "  (%s)" % (detail,)))
    if not cond:
        ko += 1


def read(rel):
    return open(os.path.join(ROOT, rel), encoding="utf-8").read()


from app.auth import hash_password                # noqa: E402
database.db_create_user("admin_t", hash_password("x"), "admin")
UID = database.db_get_user("admin_t")["id"]
for vmid, hn, t_ in ((102, "ma", "mixer"), (103, "cca", "color_corrector")):
    database.db_upsert_container(vmid, hn)
    database.db_update_deploy_config(vmid, t_, {"hostname": hn})
database.db_add_alert("test alert", "error")

import main as app_main                           # noqa: E402
from app import live_topics, i18n                 # noqa: E402
app = app_main.app
app.config["TESTING"] = True


def client():
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = UID
        s["username"] = "admin_t"
    return c


cli = client()

print("1. home summary pushed")
r = cli.get("/api/home/summary/stream", buffered=False)
first = next(iter(r.response))
doc = json.loads(first.split(b"data: ", 1)[1]) if b"data: " in first else {}
ref = cli.get("/api/home/summary").get_json()
verifie(r.status_code == 200 and set(doc) == set(ref) and doc.get("topology") == ref.get("topology"),
        "first event = the summary (same sections, same topology)", sorted(doc)[:6])
r.response.close()
anon = app.test_client()
verifie(anon.get("/api/home/summary/stream", headers={"Accept": "application/json"}).status_code == 401,
        "no session: 401")
import flask                                      # noqa: E402
with app.test_request_context("/"):
    flask.g.lang_forcee = "en"
    lang_en = i18n.current_lang()
_orig_cl = i18n.current_lang
# An English reader. Mutation `langue`: the topic key ignores the language (one topic for all).
i18n.current_lang = lambda: "en"
if MUT == "langue":
    _lt = live_topics.topic
    live_topics.topic = lambda key, c, p: _lt("summary:fr" if key.startswith("summary:") else key, c, p)
try:
    r2 = cli.get("/api/home/summary/stream", buffered=False)
    next(iter(r2.response))
    r2.response.close()
finally:
    i18n.current_lang = _orig_cl
keys = sorted(k for k in live_topics._topics if k.startswith("summary:"))
verifie(lang_en == "en" and len(keys) == 2, "one topic per language (alerts rendered in it)", keys)
tp = live_topics._topics.get(keys[0]) if keys else None
if tp:
    rr = cli.get("/api/home/summary/stream", buffered=False)
    next(iter(rr.response))
    tp.period_s = 30.0
    time.sleep(2.3)
    b0 = tp.computes
    database.db_update_deploy_config(103, "color_corrector", {"hostname": "cca", "y": 2})
    dl = time.monotonic() + 1.0
    while tp.computes == b0 and time.monotonic() < dl:
        time.sleep(0.02)
    verifie(tp.computes > b0, "a configuration write recomputes the summary at once", (b0, tp.computes))
    rr.response.close()
verifie("window.MXLLive('/api/home/summary/stream', _applyHomeDoc, rafraichirHome, 2000);" in read("templates/home.html")
        and "window.MXLPoll(rafraichirHome, 2000)" not in read("templates/home.html"), "home page: live summary")

print("\n2. Probe")
from app import probe_monitor                     # noqa: E402
calls = []
_ge = probe_monitor.db_get_probe_events
probe_monitor.db_get_probe_events = lambda *a, **k: calls.append(1) or []
probe_url = "/api/probe/monitor?only=" + ("ignored" if MUT == "watched" else "watched")
j = cli.get(probe_url).get_json()
verifie(calls == [] and set(j) == {"watched"}, "?only=watched: no event table read", (len(calls), sorted(j)))
calls.clear()
j = cli.get("/api/probe/monitor").get_json()
verifie(len(calls) == 2 and {"active", "recent", "watched"} <= set(j), "without it: unchanged")
probe_monitor.db_get_probe_events = _ge
pj = read("static/probe.js")
verifie('api("/api/probe/monitor?only=watched", {})' in pj, "the page asks only the watched signals")
fn = pj[pj.index("  var SENDERS_EVERY_MS"):pj.index("  // ── Phase B")]
h = r"""
let now = 0; global.Date = {now: () => now};
const urls = []; function api(u) { urls.push(u); return Promise.resolve({j: {}}); }
let senders = [], nodes = []; function fillNodeSelect() {} function renderCards() {}
""" + fn + r"""
(async () => { const seen = [];
  for (const t of [0, 3000, 6000, 30500, 33000]) { now = t; urls.length = 0; refresh(); await new Promise(r => setImmediate(r));
    seen.push(urls.includes('/api/probe/senders')); }
  process.stdout.write(JSON.stringify(seen)); })();
"""
res = subprocess.run(["node", "-e", h], capture_output=True, text=True, timeout=30)
seen = json.loads(res.stdout) if res.returncode == 0 and res.stdout else res.stderr[-300:]
verifie(seen == [True, False, False, True, False], "senders read at 0 s and 30.5 s only, engines every pass", seen)

print("\n3. PTP panel")
from app import ptp                               # noqa: E402
from app.routes import ptp_routes                 # noqa: E402
live_calls, ssh_inst = [], []
ptp.status_for_node = lambda nid, host, dom=None: live_calls.append(nid) or {"offset_ns": 99, "ptp4l_running": True}
ptp.is_installed = lambda host: ssh_inst.append(host) or True
ptp.get_stats_24h = lambda nid, *a: {}
ptp.groups_from_node_interfaces = lambda nid: []
ptp_routes._node_host = lambda nid: "192.0.2.7"
NID = database.db_add_node("n1", "192.0.2.7")
fresh_t = time.time() - 3
ptp._last_status[NID] = {"offset_ns": 5, "ptp4l_running": True, "t": fresh_t}
if MUT == "perime":    # the age check is lost: any reading is served, however old
    ptp_routes._CACHED_STATUS_MAX_AGE_S = 1e9
s1 = cli.get("/api/ptp/status?node_id=%d&cached=1" % NID).get_json()
verifie(s1.get("offset_ns") == 5 and live_calls == [] and abs((s1.get("sample_t") or 0) - fresh_t) < 1e-3,
        "fresh sampler reading served, with sample_t, no live query", (s1.get("offset_ns"), live_calls))
ptp._last_status[NID]["t"] = time.time() - 30
s2 = cli.get("/api/ptp/status?node_id=%d&cached=1" % NID).get_json()
verifie(s2.get("offset_ns") == 99 and live_calls == [NID] and "sample_t" not in s2, "stale reading: asked live")
s3 = cli.get("/api/ptp/status?node_id=%d" % NID).get_json()
verifie(s3.get("offset_ns") == 99 and len(live_calls) == 2, "without ?cached: always live (tab opening, apply)")
verifie(len(ssh_inst) == 1, "installed: one ssh for three calls", len(ssh_inst))
st = read("templates/settings.html")
verifie("rafraichirNet2110Ptp(sig); rafraichirPtp(sig, true);" in st
        and "const cached = arguments[1] === true;" in st
        and "+ (cached ? '&cached=1' : '')" in st, "the 2 s loop asks cached")
body = st[st.index("async function rafraichirPtp() {"):]
body = body[:body.index("\n}\n")]
if MUT == "doublon_ptp":
    body = body.replace("if (s.sample_t == null || s.sample_t !== _ptpLastSampleT) {", "if (true) {")
verifie("if (s.sample_t == null || s.sample_t !== _ptpLastSampleT) {" in body,
        "the graph plots one point per reading")

print("\n4. Monitoring → Connexions")
from app import http_connections                  # noqa: E402
snap = http_connections.snapshot()
keys_ = {t["key"] for t in snap.get("live_topics") or []}
verifie(any(k.startswith("summary:") for k in keys_), "live topics listed in the connections snapshot", sorted(keys_))
mon = read("templates/monitoring.html")
verifie("const topics = j.live_topics || [];" in mon, "the panel renders them")
for lang in ("fr", "en"):
    cat = json.loads(read("i18n/%s.json" % lang))
    miss = [k for k in ("monitoring.conn_live", "monitoring.conn_live_line", "monitoring.conn_live_idle") if not cat.get(k)]
    verifie(not miss, lang + ": labels present", miss)

print()
if ko:
    print("✗ %d failure(s)" % ko)
    sys.stdout.flush()
    os._exit(1)
print("✓ all green")
sys.stdout.flush()
os._exit(0)
