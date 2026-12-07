#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Topology PUSHED to Cables and Monitoring (app/live_topics.py, 2026-12-05).

Held here, offline (throwaway database, no network):
  1. a topic is computed by ONE thread whatever the number of clients; an unchanged document is
     not re-sent; poke() recomputes at once; no client → the thread stops; a stream ends after
     MAX_STREAM_S (the browser reconnects through the rights check);
  2. /api/topology/stream: login required, first event = the same document as /api/topology;
  3. a configuration write (db_update_deploy_config) recomputes the running topology at once;
  4. MXLLive (layout.html), run in node with a fake EventSource: the poll runs only while the
     stream is not open, a refused stream retries later, a hidden tab closes it;
  5. the SharedWorker (static/js/live_hub_worker.js): ONE stream per topic for the whole browser
     (HTTP/1.1 allows 6 connections per server, all tabs together), and MXLLive through it;
     Cables, Monitoring, tally and labels use it.

MUTATIONS, FLUX_MUTATION=partage | doublon | poke | repli | partage_onglets — each must give rc=1.

    ./venv/bin/python tests/verif_flux_topologie.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MUT = os.environ.get("FLUX_MUTATION")

from app import config, database                  # noqa: E402
_DBF = os.path.join(tempfile.mkdtemp(prefix="verif_flux_db_"), "t.db")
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


from app import live_topics                       # noqa: E402
live_topics.IDLE_STOP_S = 0.5
if MUT == "partage":     # one topic per subscriber: N screens, N computations
    _topic = live_topics.topic
    live_topics.topic = lambda key, c, p: live_topics.Topic(key, c, p)
if MUT == "doublon":     # every computation re-sent, changed or not
    _pub = live_topics.Topic._publish
    def _always(self, payload):
        self.digest = None
        return _pub(self, payload)
    live_topics.Topic._publish = _always
if MUT == "poke":        # the config writer no longer wakes the topics
    live_topics.poke = lambda prefix="": None

print("1. one computation for every client")
n = {"c": 0}
value = {"v": b'{"a":1}'}
def compute():
    n["c"] += 1
    return value["v"]
topics = [live_topics.topic("t:shared", compute, 0.2) for _ in range(3)]
gens = [t.generator(*t.first_block()) for t in topics]
firsts = [next(g) for g in gens]
time.sleep(1.0)
verifie(firsts[0] == live_topics.sse_block(b'{"a":1}') and len(set(firsts)) == 1,
        "every client gets the same first event", firsts[0][:40])
verifie(3 <= n["c"] <= 8, "3 clients, ~5 computations in 1 s at 0.2 s (not 3 × 5)", n["c"])
revs = {t.rev for t in topics}
verifie(revs == {1}, "unchanged document: published once (rev stays 1)", revs)
value["v"] = b'{"a":2}'
t0 = time.monotonic()
live_topics.poke("t:")
got = next(gens[0])
dt = time.monotonic() - t0
verifie(got == live_topics.sse_block(b'{"a":2}') and dt < 0.2, "poke: the change is out at once (%.0f ms)" % (dt * 1000), got[:40])
for g in gens:
    g.close()
t = topics[0]
time.sleep(1.2)
verifie(t.thread is None, "no client for IDLE_STOP_S: the computing thread stops")

live_topics.MAX_STREAM_S = 0.3
t2 = live_topics.topic("t:rotate", lambda: b"{}", 0.05)
g = t2.generator(*t2.first_block())
chunks = list(g)
verifie(1 <= len(chunks) <= 30, "a stream ends after MAX_STREAM_S (%d events)" % len(chunks))
live_topics.MAX_STREAM_S = 600.0

print("\n2. /api/topology/stream")
from app.auth import hash_password                # noqa: E402
database.db_create_user("admin_t", hash_password("x"), "admin")
UID = database.db_get_user("admin_t")["id"]
for vmid, hn, t_ in ((102, "ma", "mixer"), (103, "cca", "color_corrector")):
    database.db_upsert_container(vmid, hn)
    database.db_update_deploy_config(vmid, t_, {"hostname": hn})
import main as app_main                           # noqa: E402
app = app_main.app
app.config["TESTING"] = True
anon = app.test_client()
r = anon.get("/api/topology/stream", headers={"Accept": "application/json"})
verifie(r.status_code == 401, "no session: 401, no stream", r.status_code)
cli = app.test_client()
with cli.session_transaction() as s:
    s["user_id"] = UID
    s["username"] = "admin_t"
r = cli.get("/api/topology/stream?attention=1", buffered=False)
it = iter(r.response)
first = next(it)
verifie(r.status_code == 200 and r.headers.get("Content-Type", "").startswith("text/event-stream"),
        "200 text/event-stream", (r.status_code, r.headers.get("Content-Type")))
doc = json.loads(first.split(b"data: ", 1)[1].strip()) if b"data: " in first else None
ref = cli.get("/api/topology?attention=1").get_json()
verifie(doc is not None and doc["topology"] == ref["topology"] and doc["cable_filters"] == ref["cable_filters"]
        and "attention" in doc, "first event = /api/topology?attention=1",
        doc and sorted(doc))

print("\n3. a configuration write pushes at once")
tp = live_topics._topics.get("topology:flat:attention")
before = tp.computes if tp else None
time.sleep(0.1)
tp.period_s = 30.0          # only a poke can recompute within the next second
time.sleep(2.2)             # let the current wait (2 s period) run out
base = tp.computes
database.db_update_deploy_config(103, "color_corrector", {"hostname": "cca", "x": 1})
deadline = time.monotonic() + 1.0
while tp.computes == base and time.monotonic() < deadline:
    time.sleep(0.02)
verifie(tp.computes > base, "db_update_deploy_config → recomputed within 1 s", (before, base, tp.computes))
r.response.close()

def _pushed_at_once(url, key, trigger):
    rr = cli.get(url, buffered=False)
    next(iter(rr.response))
    tk = live_topics._topics[key]
    tk.period_s = 30.0
    time.sleep(2.2 if key == "tally" else 5.2)
    b0 = tk.computes
    trigger()
    dl = time.monotonic() + 1.0
    while tk.computes == b0 and time.monotonic() < dl:
        time.sleep(0.02)
    rr.response.close()
    return tk.computes > b0, (b0, tk.computes)
from app import tally                             # noqa: E402
ok_, det = _pushed_at_once("/api/tally/stream", "tally", tally.signaler_changement)
verifie(ok_, "tally signal → the tally topic recomputes at once", det)
ok_, det = _pushed_at_once("/api/labels/stream", "labels", tally.invalider_libelles)
verifie(ok_, "label write (invalider_libelles) → the labels topic recomputes at once", det)

print("\n4. MXLLive in the browser")
lay = open(os.path.join(ROOT, "templates", "layout.html"), encoding="utf-8").read()
a = lay.index("        window.MXLLive = function(url, onDoc, fallback, ms) {")
b = lay.index("\n        };\n", a) + len("\n        };\n")
fn = lay[a:b]
if MUT == "repli":
    fn = fn.replace("es.onerror = () => {\n                    startPoll();", "es.onerror = () => {\n                    ;")
harness = r"""
const log = [];
let polls = 0, timers = [];
const listeners = {};
global.document = {hidden: false, addEventListener: (k, f) => listeners[k] = f, removeEventListener: () => {}};
global.window = {MXLPoll: (f, ms) => { polls++; log.push('poll+'); return {stop() { polls--; log.push('poll-'); }}; },
                 addEventListener: () => {}, removeEventListener: () => {}};
global.setTimeout = (f, ms) => { timers.push([f, ms]); return timers.length; };
global.clearTimeout = () => {};
const made = [];
class ES { constructor(u) { this.url = u; this.readyState = 0; made.push(this); }
           close() { this.readyState = 2; this.closed = true; } }
ES.CLOSED = 2;
window.EventSource = ES; global.EventSource = ES;
""" + fn + r"""
const docs = [];
const live = window.MXLLive('/s', d => docs.push(d), () => {}, 2000);
const out = {};
let es = made[0];
out.opened = made.length === 1 && es.url === '/s' && polls === 0;
es.onerror();                       // connecting: poll until open
out.pollWhileConnecting = polls === 1;
es.onopen();
out.pollStopsOnOpen = polls === 0;
es.onmessage({data: '{"x":1}'});
out.doc = docs.length === 1 && docs[0].x === 1;
es.readyState = 2; es.onerror();    // refused: poll + retry later
out.refusedPolls = polls === 1 && timers.some(t => t[1] === 30000) && es.closed === true;
document.hidden = true; listeners.visibilitychange();
out.hiddenStops = polls === 0;
document.hidden = false; listeners.visibilitychange();
out.shownReopens = made.length === 2 && !made[1].closed;
live.setUrl('/s2');
out.setUrl = made.length === 3 && made[2].url === '/s2' && made[1].closed === true;
live.stop();
out.stop = made[2].closed === true && polls === 0;
process.stdout.write(JSON.stringify(out));
"""
res = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=30)
out = json.loads(res.stdout) if res.returncode == 0 and res.stdout else {"error": res.stderr[-400:]}
for k, label in (("opened", "opens the stream, no poll"),
                 ("pollWhileConnecting", "stream not open: the poll takes over"),
                 ("pollStopsOnOpen", "stream open: the poll stops"),
                 ("doc", "each event → onDoc(JSON)"),
                 ("refusedPolls", "stream refused (CLOSED): poll, and retry in 30 s"),
                 ("hiddenStops", "hidden tab: stream closed, no poll"),
                 ("shownReopens", "shown again: stream reopened"),
                 ("setUrl", "setUrl: the stream moves (projects view)"),
                 ("stop", "stop: nothing left")):
    verifie(out.get(k) is True, "MXLLive: " + label, out.get("error") or out.get(k))

print("\n5. one stream per topic for the whole browser (SharedWorker)")
worker = open(os.path.join(ROOT, "static", "js", "live_hub_worker.js"), encoding="utf-8").read()
if MUT == "partage_onglets":
    worker = worker.replace("if (!t.es && !t.retry) openStream(url, t);", "if (true) openStream(url, t);")
wh = r"""
let now = 0; const timers = [];
global.Date = {now: () => now};
global.setTimeout = (f, ms) => { timers.push({f, at: now + ms}); return timers.length; };
global.clearTimeout = () => {};
global.setInterval = (f, ms) => { global._tick = f; };
const made = [];
class ES { constructor(u) { this.url = u; this.readyState = 0; made.push(this); }
           close() { this.readyState = 2; this.closed = true; } }
ES.CLOSED = 2;
global.EventSource = ES;
global.self = {};
""" + worker + r"""
function port() { const p = {got: [], postMessage(m) { this.got.push(m); }, start() {}}; self.onconnect({ports: [p]}); return p; }
const A = port(), B = port();
const out = {};
A.onmessage({data: {op: 'sub', url: '/t'}});
B.onmessage({data: {op: 'sub', url: '/t'}});
out.oneStream = made.length === 1;
made[0].onopen(); made[0].onmessage({data: '{"v":1}'});
out.bothGetDoc = A.got.some(m => m.type === 'doc') && B.got.some(m => m.type === 'doc');
const C = port(); C.onmessage({data: {op: 'sub', url: '/t'}});
out.lateGetsLast = C.got.some(m => m.type === 'open') && C.got.some(m => m.type === 'doc' && m.data === '{"v":1}');
A.onmessage({data: {op: 'unsub', url: '/t'}}); C.onmessage({data: {op: 'bye'}});
out.keptForB = !made[0].closed;
B.onmessage({data: {op: 'unsub', url: '/t'}});
out.closedAtLast = made[0].closed === true;
A.onmessage({data: {op: 'sub', url: '/r'}});
const r = made[made.length - 1]; r.readyState = 2; r.onerror();
out.refusedRetries = A.got.some(m => m.type === 'error' && m.closed) && timers.some(t => t.at === 30000);
const D = port(); D.onmessage({data: {op: 'sub', url: '/d'}});
const d = made[made.length - 1];
now = 31000; A.onmessage({data: {op: 'ping'}}); global._tick();
out.silentDropped = d.closed === true;
process.stdout.write(JSON.stringify(out));
"""
res = subprocess.run(["node", "-e", wh], capture_output=True, text=True, timeout=30)
out = json.loads(res.stdout) if res.returncode == 0 and res.stdout else {"error": res.stderr[-400:]}
for k, label in (("oneStream", "two tabs, one topic: ONE EventSource"),
                 ("bothGetDoc", "every tab gets each document"),
                 ("lateGetsLast", "a tab that joins gets the state and the last document at once"),
                 ("keptForB", "a tab leaving keeps the stream for the others"),
                 ("closedAtLast", "the last tab leaving closes it"),
                 ("refusedRetries", "refused stream: tabs told, retried in 30 s"),
                 ("silentDropped", "a tab silent for 30 s (crashed) is dropped")):
    verifie(out.get(k) is True, "worker: " + label, out.get("error") or out.get(k))

hub_h = r"""
let polls = 0; const timers = [];
const listeners = {};
global.document = {hidden: false, addEventListener: (k, f) => listeners[k] = f, removeEventListener: () => {}};
const sent = [];
let H = null;
global.window = {MXLPoll: () => { polls++; return {stop() { polls--; }}; },
                 addEventListener: () => {}, removeEventListener: () => {},
                 MXLLiveHub: {sub(u, h) { sent.push(['sub', u]); H = h; }, unsub(u, h) { sent.push(['unsub', u]); }}};
global.setTimeout = (f, ms) => { timers.push([f, ms]); return timers.length; };
global.clearTimeout = () => {};
global.EventSource = function () { throw new Error('direct EventSource in hub mode'); };
""" + fn + r"""
const docs = [];
const live = window.MXLLive('/s', d => docs.push(d), () => {}, 2000);
const out = {};
out.subscribed = sent.length === 1 && sent[0][1] === '/s' && polls === 0;
timers.find(t => t[1] === 4000)[0]();
out.watchPolls = polls === 1;
H({url: '/s', type: 'doc', data: '{"y":2}'});
out.docStopsPoll = docs.length === 1 && docs[0].y === 2 && polls === 0;
H({url: '/other', type: 'doc', data: '{"z":3}'});
out.filtersUrl = docs.length === 1;
H({url: '/s', type: 'error', closed: true});
out.errorPolls = polls === 1;
live.setUrl('/s2');
out.moves = sent.some(x => x[0] === 'unsub' && x[1] === '/s') && sent[sent.length - 1][1] === '/s2';
live.stop();
out.stops = sent[sent.length - 1][0] === 'unsub' && polls === 0;
process.stdout.write(JSON.stringify(out));
"""
res = subprocess.run(["node", "-e", hub_h], capture_output=True, text=True, timeout=30)
out = json.loads(res.stdout) if res.returncode == 0 and res.stdout else {"error": res.stderr[-400:]}
for k, label in (("subscribed", "through the worker: subscribed, no own EventSource, no poll"),
                 ("watchPolls", "nothing within 4 s: the poll takes over"),
                 ("docStopsPoll", "a document → onDoc, the poll stops"),
                 ("filtersUrl", "documents of other topics are ignored"),
                 ("errorPolls", "stream error: the poll takes over"),
                 ("moves", "setUrl: unsubscribes the old topic, subscribes the new"),
                 ("stops", "stop: unsubscribed, no poll")):
    verifie(out.get(k) is True, "MXLLive (shared): " + label, out.get("error") or out.get(k))
verifie("new SharedWorker('/static/js/live_hub_worker.js?v={{ asset_v('js/live_hub_worker.js') }}'" in lay,
        "layout loads the shared worker")

cab = open(os.path.join(ROOT, "templates", "cables.html"), encoding="utf-8").read()
mon = open(os.path.join(ROOT, "templates", "monitoring.html"), encoding="utf-8").read()
verifie("window.MXLLive('/api/topology/stream' + _liveQuery," in cab
        and "pollInterval.setUrl('/api/topology/stream' + _liveQuery)" in cab,
        "Cables: live stream, moved with the projects view")
verifie("window.MXLLive('/api/labels/stream'," in cab and "setInterval(reload, 30000);" in cab
        and "}, 3000);\n}" not in cab.split("async function _loadCablesTslData()")[1].split("\nfunction ")[0],
        "Cables: labels reloaded on a pushed change (30 s safety net), not every 3 s")
verifie("window.MXLLive('/api/topology/stream?attention=1', _applyTopoDoc, rafraichir, 5000)" in mon,
        "Monitoring: live stream with the attention points")
slj = open(os.path.join(ROOT, "static", "source_labels.js"), encoding="utf-8").read()
lab = open(os.path.join(ROOT, "templates", "labels.html"), encoding="utf-8").read()
verifie("_timer = window.MXLLive('/api/tally/stream', _onState, refresh, _periode());" in slj,
        "SourceTally (Cables, monitor popup): live tally")
verifie("window.MXLLive('/api/tally/stream', _onTallyDoc, _tallyPoll, 400);" in lab
        and "window.MXLLive('/api/labels/stream', _onLabelsDoc, _labelsPoll, 2000);" in lab
        and "window.MXLPoll(_labelsLivePoll, 400)" not in lab, "Labels page: live tally and labels, no 400 ms poll")

print()
if ko:
    print("✗ %d failure(s)" % ko)
    sys.stdout.flush()
    os._exit(1)
print("✓ all green")
sys.stdout.flush()
os._exit(0)
