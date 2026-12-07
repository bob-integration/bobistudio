#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Multi-wiring on the Cables page (2026-12-05).

Held here, offline (throwaway database, no network, nothing wired for real):
  1. /api/home/wire_batch: items applied IN ORDER through the path of /api/home/wire; `confirm`
     and `force` never reach it; a wire that needs a dialog (measured format refusal, TX
     confirmation) is HELD, not applied; one result per item; bounded; rights as /api/home/wire;
  2. the page logic, run in node on a minimal DOM: outputs numbered in click order, kinds not
     mixed, the plan takes the clicked input then the next inputs of the same essence of THAT
     card, skips empty placeholders, says how many do not fit, holds a format mismatch back,
     and sends ONE batch request with the planned items;
  3. one output → several inputs: Ctrl or the banner switch keeps the output in hand, only after
     a wire that went through.

MUTATIONS, MULTI_MUTATION=force | ordre | carte | garde — each must give rc=1.

    ./venv/bin/python tests/verif_cablage_multiple.py
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MUT = os.environ.get("MULTI_MUTATION")

from app import config, database                  # noqa: E402
_DBF = os.path.join(tempfile.mkdtemp(prefix="verif_multi_db_"), "t.db")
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


from app.auth import hash_password                # noqa: E402
database.db_create_user("admin_t", hash_password("x"), "admin")
database.db_create_user("lect", hash_password("x"), "lecteur")
for vmid, hn, t_ in ((101, "cam1", "color_corrector"), (102, "cam2", "color_corrector"),
                     (103, "cam3", "color_corrector"), (200, "mv", "mixer")):
    database.db_upsert_container(vmid, hn)
    database.db_update_deploy_config(vmid, t_, {"hostname": hn})

import main as app_main                           # noqa: E402
from app.routes import cabling                    # noqa: E402
app = app_main.app
app.config["TESTING"] = True
calls = []


def fake_wire_now(from_vmid, to_vmid, shm, kind, to_slot=None, audio_shm=None, force=False):
    calls.append({"shm": shm, "slot": to_slot, "force": force})
    if shm == "cam3_cc":                    # the server measures a format the page did not see
        return False, 409, {"error": "1080p50 ≠ 720p50", "measured": True,
                            "format_conflict": {"why": "x", "shm": shm}}
    return True, 200, {"to_vmid": to_vmid, "hot_wired": True}


cabling._wire_now = fake_wire_now
if MUT == "force":       # a batch item could still force its way through
    _wr = cabling._wire_request
    def _forcing(data):
        return _wr(dict(data, force=True))
    cabling._wire_request = _forcing


def client(user):
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = database.db_get_user(user)["id"]
        s["username"] = user
    return c


adm = client("admin_t")
print("1. /api/home/wire_batch")
items = [{"from_vmid": 101, "to_vmid": 200, "shm": "cam1_cc", "kind": "video", "to_slot": 0, "force": True},
         {"from_vmid": 102, "to_vmid": 200, "shm": "cam2_cc", "kind": "video", "to_slot": 1, "confirm": True},
         {"from_vmid": 103, "to_vmid": 200, "shm": "cam3_cc", "kind": "video", "to_slot": 2}]
r = adm.post("/api/home/wire_batch", json={"items": items})
j = r.get_json() or {}
res = j.get("results") or []
verifie(r.status_code == 200 and [c["shm"] for c in calls] == ["cam1_cc", "cam2_cc", "cam3_cc"]
        and [c["slot"] for c in calls] == [0, 1, 2], "items applied in order, each to its slot", calls)
verifie(all(c["force"] is False for c in calls), "`force` never reaches the wire", [c["force"] for c in calls])
verifie(len(res) == 3 and [x["i"] for x in res] == [0, 1, 2], "one result per item")
verifie(res and res[0]["ok"] and res[1]["ok"] and not res[2]["ok"] and res[2].get("held")
        and res[2].get("format_conflict"), "a measured format refusal is HELD with its answer",
        [(x.get("ok"), x.get("held")) for x in res])
verifie(j.get("applied") == 2 and j.get("held") == 1 and j.get("failed") == 0 and j.get("ok") is False,
        "summary: 2 applied, 1 held, 0 failed", {k: j.get(k) for k in ("applied", "held", "failed", "ok")})
calls.clear()
for body, lab in (({}, "no items"), ({"items": []}, "empty list"), ({"items": "x"}, "not a list"),
                  ({"items": [items[0]] * 65}, "65 items")):
    rr = adm.post("/api/home/wire_batch", json=body)
    verifie(rr.status_code == 400 and calls == [], "refused, nothing wired: " + lab, rr.status_code)
rr = adm.post("/api/home/wire_batch", json={"items": ["x", items[0]]})
verifie(rr.status_code == 200 and (rr.get_json()["results"][0]["status"] == 400) and len(calls) == 1,
        "a malformed item fails alone, the next one goes")
calls.clear()
rr = client("lect").post("/api/home/wire_batch", json={"items": [items[0]]}, headers={"Accept": "application/json"})
verifie(rr.status_code == 403 and calls == [], "no containers.deploy right: 403, nothing wired", rr.status_code)
calls.clear()
rr = adm.post("/api/home/wire", json=items[0])
verifie(rr.status_code == 200 and calls and calls[0]["force"] is True, "/api/home/wire unchanged (force honoured)")

print("\n2. the page logic")
page = open(os.path.join(ROOT, "templates", "cables.html"), encoding="utf-8").read()
a = page.index("// ─── One output → several inputs: the output stays in hand")
b = page.index("\n/* ─── Gestes de la vue globale")
block = page[a:b]
if MUT == "ordre":
    block = block.replace("const src = _multiSel[i], slot = slotKey(el.dataset.slot);",
                          "const src = _multiSel[_multiSel.length - 1 - i], slot = slotKey(el.dataset.slot);")
if MUT == "carte":
    block = block.replace("Array.from(targetNode.querySelectorAll(", "Array.from(document.querySelectorAll(")
if MUT == "keep":
    block = block.replace("if (_multiKeep) { _multiPlan = null; _multiRender(); }", "if (false) {}")
if MUT == "garde":
    block = block.replace("if (await _postWire(payload, src, target, targetVmid, autoA, autoAnc) && keep) _retakeOutput(src);\n}",
                          "await _postWire(payload, src, target, targetVmid, autoA, autoAnc); if (keep) _retakeOutput(src);\n}")
harness = r"""
// ── minimal DOM: elements with classes, data-*, children; selectors `.a`, `.a.b`, `.a[data-x="v"]`, lists.
class El {
  constructor(cls, data, parent) { this.cls = new Set(cls.split(' ').filter(Boolean)); this.dataset = data || {};
    this.children = []; this.parent = parent || null; if (parent) parent.children.push(this); this.textContent = ''; }
  get classList() { const s = this.cls; return {add: (...c) => c.forEach(x => s.add(x)), remove: (...c) => c.forEach(x => s.delete(x)),
                                              contains: c => s.has(c), toggle: (c, on) => on ? s.add(c) : s.delete(c)}; }
  set className(v) { this.cls = new Set(v.split(' ')); }
  all() { return this.children.flatMap(c => [c, ...c.all()]); }
  querySelectorAll(sel) { return this.all().filter(e => matches(e, sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) { let e = this; while (e) { if (e.cls && matches(e, sel)) return e; e = e.parent; } return null; }
  prepend(c) { c.parent = this; this.children.unshift(c); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(x => x !== this); }
}
function matches(e, sel) {
  return sel.split(',').some(one => {
    one = one.trim();
    const attrs = [...one.matchAll(/\[data-([a-z-]+)="([^"]*)"\]/g)].map(m => [m[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase()), m[2]]);
    const classes = one.replace(/\[[^\]]*\]/g, '').split('.').filter(Boolean);
    return classes.every(c => e.cls.has(c)) && attrs.every(([k, v]) => e.dataset[k] === v);
  });
}
const root = new El('root');
const body = new El('body', {}, root);
global.CSS = {escape: s => s};
global.document = {body, addEventListener: () => {}, querySelectorAll: s => root.querySelectorAll(s), querySelector: s => root.querySelector(s),
  getElementById: id => id === 'wire-banner' ? banner : (id === 'auto-anc' || id === 'auto-audio' ? {checked: false} : null),
  createElement: () => { const e = new El(''); return e; }};
let banner = null;
body.appendChild = e => { banner = e; };
global.wireBanner = () => banner;
const toasts = [];
global.showToast = (m, k) => toasts.push([k, m]);
global.T = k => ({'cables.multi.banner_plan': '{n} → {host}: {first} … {last}', 'cables.multi.short': '{k} short',
                  'cables.multi.held_client': '{k} held', 'cables.multi.apply': 'Wire {n}', 'cables.multi.result': '{ok} ok',
                  'cables.multi.result_held': '{n} held: {list}', 'cables.multi.result_failed': '{n} failed: {list}'})[k] || k;
global.escapeHtml = s => String(s);
global.stopPolling = () => {}; global.startPolling = () => {};
global.slotKey = s => s == null ? null : (/^\d+$/.test(s) ? parseInt(s) : s);
global.setTimeout = () => 0; global.rafraichirCables = () => {};
const fmt = {cam1_cc: {width: 1920, height: 1080}, cam2_cc: {width: 1920, height: 1080}, cam4_cc: {width: 1280, height: 720}};
global.producesFmt = (v, shm) => fmt[shm];
global.consumesFmt = () => ({width: 1920, height: 1080});
global.formatsDiffer = (a, b) => !!(a && b && (a.width !== b.width || a.height !== b.height));
global.associatedAncShm = () => null; global.associatedAudioShm = () => null;
let wireSrc = null; let _wireCancelAt = 0;
global.nodesByVmid = {};
// cards: 4 sources (one output each), a 4-input mixer (slot 1 empty placeholder), a second mixer
function card(vmid, host) { nodesByVmid[vmid] = {vmid, hostname: host}; return new El('topo-node', {vmid: String(vmid)}, body); }
const outs = {};
for (const [v, shm] of [[101, 'cam1_cc'], [102, 'cam2_cc'], [103, 'cam3_cc'], [104, 'cam4_cc']]) {
  const c = card(v, 'c' + v); outs[shm] = new El('topo-port topo-port-out', {shm, kind: 'video'}, c); }
const aud = new El('topo-port topo-port-out', {shm: 'cam1_a', kind: 'audio'}, document.querySelector('.topo-node[data-vmid="101"]'));
const mx = card(200, 'mixer');
const mins = [0, 1, 2, 3, 4].map(i => new El('topo-port topo-port-in' + (i === 1 ? ' topo-port-placeholder' : ''), {kind: 'video', slot: String(i)}, mx));
new El('topo-port topo-port-in', {kind: 'audio', slot: '0'}, mx);
const mx2 = card(300, 'other');
const oins = [0, 1].map(i => new El('topo-port topo-port-in', {kind: 'video', slot: String(i)}, mx2));
let posted = null;
global.fetch = async (u, o) => { posted = {u, body: JSON.parse(o.body)};
  return {ok: true, json: async () => ({results: posted.body.items.map((it, i) => ({i, ok: true}))})}; };
""" + block + r"""
const out = {};
(async () => {
  toggleMultiOutput(document.querySelector('.topo-node[data-vmid="102"]'), outs.cam2_cc);
  toggleMultiOutput(document.querySelector('.topo-node[data-vmid="101"]'), outs.cam1_cc);
  toggleMultiOutput(document.querySelector('.topo-node[data-vmid="104"]'), outs.cam4_cc);
  out.numbered = [outs.cam2_cc, outs.cam1_cc, outs.cam4_cc].map(e => e.querySelector('.topo-multi-n')?.textContent).join(',');
  toggleMultiOutput(document.querySelector('.topo-node[data-vmid="101"]'), aud);
  out.kindMix = _multiSel.length === 3 && toasts.some(t => t[1] === 'cables.multi.kind_mix');
  out.targetsMarked = mx.cls.has('topo-node-target') && mx2.cls.has('topo-node-target');
  planMultiFrom(mx, mins[0]);
  out.plan = _multiPlan.rows.map(r => [r.src.shm, r.slot, r.held]);
  out.badges = mins.map(e => e.querySelector('.topo-multi-n')?.textContent || '-').join(',');
  planMultiFrom(mx, mins[3]);
  out.short = _multiPlan.rows.length === 2 && /1 short/.test(banner.innerHTML);
  planMultiFrom(mx, mins[0]);
  await applyMultiPlan();
  out.posted = posted && posted.u === '/api/home/wire_batch' ? posted.body.items.map(i => [i.shm, i.to_slot, i.to_vmid]) : null;
  out.cleared = _multiSel.length === 0 && !document.querySelector('.topo-multi-n');
  out.toast = toasts[toasts.length - 1];
  // « Keep the selection »: after Wire N the same outputs stay picked, numbered, with no plan left.
  toggleMultiOutput(document.querySelector('.topo-node[data-vmid="102"]'), outs.cam2_cc);
  toggleMultiOutput(document.querySelector('.topo-node[data-vmid="101"]'), outs.cam1_cc);
  toggleMultiKeep(null);
  planMultiFrom(mx2, oins[0]);
  await applyMultiPlan();
  out.keptDbg = [_multiSel.map(s => s.shm).join(), _multiPlan, outs.cam2_cc.querySelector(".topo-multi-n")?.textContent];
  out.kept = _multiSel.map(s => s.shm).join() === 'cam2_cc,cam1_cc' && _multiPlan === null
             && String(outs.cam2_cc.querySelector('.topo-multi-n')?.textContent) === '1';
  planMultiFrom(mx, mins[0]);
  out.keptSecond = _multiPlan && _multiPlan.rows.length === 2;
  clearMultiSel();
  out.keepReset = _multiKeep === false;
  process.stdout.write(JSON.stringify(out));
})();
"""
res = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=30)
out = json.loads(res.stdout) if res.returncode == 0 and res.stdout else {"error": res.stderr[-600:]}
verifie(out.get("numbered") == "1,2,3", "outputs numbered in click order", out.get("numbered") or out.get("error"))
verifie(out.get("kindMix") is True, "an audio output is refused in a video selection")
verifie(out.get("targetsMarked") is True, "cards with a video input are marked as targets")
verifie(out.get("plan") == [["cam2_cc", 0, False], ["cam1_cc", 2, False], ["cam4_cc", 3, True]],
        "plan: clicked input, then the next ones of the card, placeholder skipped, mismatch held", out.get("plan"))
verifie(out.get("badges") == "1,-,2,3,-", "the planned inputs carry their number", out.get("badges"))
verifie(out.get("short") is True, "too few inputs: the banner says how many do not fit")
verifie(out.get("posted") == [["cam2_cc", 0, 200], ["cam1_cc", 2, 200]],
        "ONE batch request, the held wire not sent", out.get("posted"))
verifie(out.get("cleared") is True, "selection cleared after sending")
verifie(out.get("kept") is True, "« keep the selection »: outputs still picked and numbered after sending", out.get("keptDbg"))
verifie(out.get("keptSecond") is True, "the kept selection plans on another card")
verifie(out.get("keepReset") is True, "cancelling resets « keep the selection »")
verifie(out.get("toast") and out["toast"][0] == "warn" and "cam4_cc" in out["toast"][1],
        "result toast names the wire held back", out.get("toast"))

print("\n3. one output → several inputs")
h2 = r"""
global.showToast = () => {}; global.T = k => k; global.escapeHtml = s => s;
global.window = {t: k => k};
let wireSrc = null; const started = [];
global.startWire = (v, shm) => { started.push(shm); };
global.nodesByVmid = {200: {vmid: 200, hostname: 'mx'}};
global.document = {addEventListener: () => {}, getElementById: () => ({checked: false}), querySelectorAll: () => [], querySelector: () => null};
global.consumesPort = () => null; global.producesFmt = () => null; global.consumesFmt = () => null; global.formatsDiffer = () => false;
global.cancelWire = () => { wireSrc = null; };
let okNext = true; global._postWire = async () => okNext;
let _wireCancelAt = 0;
""" + block[block.index("let _wireKeep = false"):block.index("function stopWiring()")] + \
    page[page.index("async function commitWire(targetVmid, portEl, toSlot) {"):page.index("/* ─── Gestes de la vue globale")].replace(
        "if (await _postWire(payload, src, target, targetVmid, autoA, autoAnc) && keep) _retakeOutput(src);\n}",
        ("await _postWire(payload, src, target, targetVmid, autoA, autoAnc); if (keep) _retakeOutput(src);\n}"
         if MUT == "garde" else "if (await _postWire(payload, src, target, targetVmid, autoA, autoAnc) && keep) _retakeOutput(src);\n}")) + r"""
(async () => {
  const out = {};
  wireSrc = {vmid: 101, shm: 'cam1_cc', kind: 'video'};
  await commitWire(200, null, 0); out.plain = started.length === 0;
  wireSrc = {vmid: 101, shm: 'cam1_cc', kind: 'video'}; _wireKeepOnce = true;
  await commitWire(200, null, 1); out.ctrl = started.join() === 'cam1_cc';
  started.length = 0; _wireKeep = true; okNext = false;
  wireSrc = {vmid: 101, shm: 'cam1_cc', kind: 'video'};
  await commitWire(200, null, 2); out.notAfterFail = started.length === 0;
  okNext = true; wireSrc = {vmid: 101, shm: 'cam1_cc', kind: 'video'};
  await commitWire(200, null, 3); out.sticky = started.join() === 'cam1_cc';
  process.stdout.write(JSON.stringify(out));
})();
"""
res = subprocess.run(["node", "-e", h2], capture_output=True, text=True, timeout=30)
out = json.loads(res.stdout) if res.returncode == 0 and res.stdout else {"error": res.stderr[-600:]}
verifie(out.get("plain") is True, "plain click: the output is put down", out.get("error"))
verifie(out.get("ctrl") is True, "Ctrl held: the output is taken again")
verifie(out.get("notAfterFail") is True, "not after a wire that failed or opened a dialog")
verifie(out.get("sticky") is True, "banner switch: kept until cancelled")
verifie('onclick="toggleMultiMode(this)"' in page and 'id="cables-multi-btn"' in page
        and 'onclick="toggleWireKeep(this)"' in page, "touch: the two switches exist (no Ctrl on an iPad)")
for lang in ("fr", "en"):
    cat = json.load(open(os.path.join(ROOT, "i18n", lang + ".json"), encoding="utf-8"))
    used = set(__import__("re").findall(r"T\('(cables\.(?:multi|wire)\.[a-z_]+)'\)", page)) | {"cables.multi.toggle", "cables.multi.toggle_tip"}
    miss = [k for k in used if not cat.get(k)]
    verifie(not miss, lang + ": every label present", miss)
    if lang == "fr":
        bad = [k for k in used if any(" " + c in cat.get(k, "") for c in ":;!?%")]
        verifie(not bad, "fr: no-break spaces", bad)

print()
if ko:
    print("✗ %d failure(s)" % ko)
    sys.stdout.flush()
    os._exit(1)
print("✓ all green")
sys.stdout.flush()
os._exit(0)
