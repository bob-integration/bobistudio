// SPDX-License-Identifier: GPL-3.0-or-later
// Murs (fabric rework step 4, 2026-11-25; everything said made readable 2026-12-06): every wall,
// what computes it, the cores it holds, the delay each stage adds, and the fabric's proposals.
// Data: GET /api/fabric/walls (read only). Actions: apply a proposal, the two per-wall settings
// « cut when it saturates » and « pooling ».
(function () {
  'use strict';
  const T = (k, p) => window.tp ? window.tp(k, p) : k;
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const $ = id => document.getElementById(id);
  // One colour per CONTAINER over the whole page (2026-12-06): the same colour on two walls means
  // ONE zone computed once and read by both. Colours were picked wall by wall until then, so every
  // wall's first shard was blue — two unrelated shards looked shared. Neighbours differ in lightness.
  const PALETTE = ['#2F6FD6', '#C7772B', '#1F9C8A', '#8E5BD0', '#B84A3A', '#5AA02C', '#D4A72C', '#3B8FC4'];
  const WALL_GREY = '#8A8A84';
  const S = { data: null, filter: 'all', timer: null, open: new Set(), colours: {} };
  const canDeploy = () => typeof PS_CAN_DEPLOY !== 'undefined' && !!PS_CAN_DEPLOY;
  const later = () => { try { return JSON.parse(localStorage.getItem('walls.later') || '{}'); } catch (e) { return {}; } };
  const setLater = v => { try { localStorage.setItem('walls.later', JSON.stringify(v)); } catch (e) { /* per viewer only */ } };
  const num = (v, d) => (typeof v === 'number' ? (Math.round(v * Math.pow(10, d || 0)) / Math.pow(10, d || 0)).toLocaleString(document.documentElement.lang || 'fr') : '—');

  function wallName(w) { return w.label || w.hostname || ('#' + w.vmid); }

  function byVmid() { const m = {}; for (const w of (S.data && S.data.walls) || []) m[w.vmid] = w; return m; }

  function proposedWalls() {
    const s = new Set();
    for (const p of Object.values((S.data && S.data.proposals) || {})) for (const v of (p.changed || [])) s.add(v);
    return s;
  }

  // Colours: page-wide, in the order containers first appear (walls sorted by vmid server side).
  function assignColours() {
    const c = {};
    let i = 0;
    for (const w of (S.data && S.data.walls) || []) {
      for (const cell of w.cells || []) {
        if (cell.by == null || cell.by === w.vmid || cell.by in c) continue;
        c[cell.by] = PALETTE[i++ % PALETTE.length];
      }
    }
    S.colours = c;
  }
  const colourOf = (w, by) => (by === w.vmid || by == null ? WALL_GREY : (S.colours[by] || WALL_GREY));

  function map(w) {
    const owners = [...new Set(w.cells.map(c => c.by))];
    const W = 128, H = w.out_w ? Math.round(W * w.out_h / w.out_w) : 72;
    const k = w.out_w ? W / w.out_w : 0;
    const cells = w.cells.map(c => `<span style="left:${c.x * k}px;top:${c.y * k}px;width:${c.w * k}px;height:${c.h * k}px;background:${colourOf(w, c.by)}" title="${esc(c.by === w.vmid ? T('section.walls.by_wall') : '#' + c.by)}"></span>`).join('');
    return `<div class="wl-map" style="height:${H}px" role="img" aria-label="${esc(T('section.walls.map_aria', { n: owners.length }))}">${cells}</div>`;
  }

  function compoText(w) {
    if (!w.shards.length) return T('section.walls.one_container');
    const shared = w.shards.filter(s => s.kind === 'shared').length;
    return T('section.walls.n_shards', { n: w.shards.length }) + (shared ? ' · ' + T('section.walls.n_shared', { n: shared }) : '');
  }

  function level(l) { return l ? T('settings.cores.weight.' + l) : '—'; }

  const unreachable = m => (m || {}).status === 'unreachable';
  const members = w => [w.assembler || { vmid: w.vmid }].concat(w.shards || []);

  function node(w) {
    if (!unreachable(w)) return esc(w.node || '—');
    return esc(w.node || '—') + `<div class="wl-sub wl-bad">${esc(T('section.walls.node_unreachable'))}</div>`;
  }

  // Cores the wall takes from the node: its own reservation plus every shard's (a shared node is
  // counted for each wall reading it — what the wall would give back if it went).
  function cores(w) {
    const own = (w.assembler || {}).cores || 0;
    const sh = (w.shards || []).reduce((a, s) => a + (s.cores || 0), 0);
    let out = `<span class="wl-badge">${esc(level(w.level))}</span>`;
    if (own + sh) out += `<div class="wl-sub"><strong>${esc(T('section.walls.cores_total', { n: own + sh }))}</strong>${w.shards.length ? esc(' · ' + T('section.walls.cores_split', { a: own, s: sh })) : ''}</div>`;
    else out += `<div class="wl-sub">${esc(T('section.walls.cores_shared_pool'))}</div>`;
    if (w.shards.length) out += `<div class="wl-sub">${esc(T('section.walls.shards_level', { l: [...new Set(w.shards.map(s => level(s.level)))].join(', ') }))}</div>`;
    const iso = members(w).filter(m => m.isolation_refused).length;
    if (iso) out += `<div class="wl-sub wl-warn">${esc(T('section.walls.isolation_refused', { n: iso }))}</div>`;
    return out;
  }

  function rate(w) {
    const f = w.fps != null ? (Math.round(w.fps * 10) / 10) + ' i/s' : '—';
    return esc(f) + `<div class="wl-sub">${esc(T('section.walls.containers', { n: 1 + w.shards.length }))}</div>`;
  }

  // Delay each stage adds (index written − index read). In slice mode a shard should add 0 and
  // the assembler 1 (measured dl380-1 2026-12-06); more is a stage that waits.
  function delay(w) {
    if (unreachable(w)) return '—';
    const a = (w.assembler || {}).delay;
    if (!w.shards.length) return a == null ? '—' : esc(T('section.walls.delay_frames', { n: num(a, 1) }));
    const ds = w.shards.map(s => s.delay).filter(v => typeof v === 'number');
    const missing = w.shards.length - ds.length;
    let out = esc(T('section.walls.delay_split', { s: ds.length ? num(Math.max(...ds), 1) : '—', a: num(a, 1) }));
    if (missing) out += `<div class="wl-sub wl-warn">${esc(T('section.walls.delay_unpublished', { n: missing }))}</div>`;
    return out;
  }

  function deadlines(w) {
    const d = w.deadline;
    if (unreachable(w)) return '—';
    let out = d == null ? `<span class="wl-warn">${esc(T('section.walls.no_witness'))}</span>`
      : `<span class="${d.missed ? 'wl-bad' : 'wl-ok'}">${esc(T('section.walls.missed', { n: d.missed, s: d.window_s }))}</span>`;
    const blk = (w.assembler || {}).deadline;
    if (blk && typeof blk.late_p999_ms === 'number') out += `<div class="wl-sub">${esc(T('section.walls.margin', { ms: num(-blk.late_p999_ms, 1) }))}</div>`;
    for (const s of w.shards) if (s.deadline && s.deadline.missed) out += `<div class="wl-sub wl-warn">${esc(T('section.walls.shard_missed', { v: s.vmid, n: s.deadline.missed, s: s.deadline.window_s }))}</div>`;
    const blind = w.shards.filter(s => s.deadline == null).length;
    if (blind) out += `<div class="wl-sub wl-warn">${esc(T('section.walls.shards_no_witness', { n: blind }))}</div>`;
    return out;
  }

  function watch(w) {
    // What « À surveiller » shows: unreachable, missed deadlines, no witness, isolation refused.
    if (members(w).some(unreachable)) return true;
    if ((w.deadline && w.deadline.missed) || w.shards.some(s => s.deadline && s.deadline.missed)) return true;
    if (w.deadline == null || w.shards.some(s => s.deadline == null)) return true;
    return members(w).some(m => m.isolation_refused);
  }

  function select(kind, w, value, modes) {
    const label = T('section.walls.col_' + kind);
    if (!canDeploy()) return esc(T('section.walls.' + kind + '_' + value));
    return `<label><span class="sr-only" style="position:absolute;left:-9999px">${esc(label + ' — ' + wallName(w))}</span>
      <select data-${kind}="${w.vmid}">${modes.map(m => `<option value="${m}"${value === m ? ' selected' : ''}>${esc(T('section.walls.' + kind + '_' + m))}</option>`).join('')}</select></label>`;
  }

  function stage(m, title, colour) {
    const facts = [];
    if (m.tile) facts.push(T('section.walls.zone', { w: m.tile.w, h: m.tile.h }));
    facts.push(level(m.level) + (m.cores ? ' · ' + T('section.walls.cores_list', { c: m.assigned || m.cores }) : ''));
    const lines = [`<strong>${esc(title)}</strong>`, `<span class="wl-sub">${esc(facts.join(' · '))}</span>`];
    if (unreachable(m)) lines.push(`<span class="wl-sub wl-bad">${esc(T('section.walls.node_unreachable'))}</span>`);
    else {
      const d = m.deadline;
      lines.push(`<span class="wl-sub${m.delay == null ? ' wl-warn' : ''}">${esc(m.delay == null ? T('section.walls.delay_none') : T('section.walls.delay_frames', { n: num(m.delay, 1) }))}</span>`);
      lines.push(d ? `<span class="wl-sub${d.missed ? ' wl-warn' : ''}">${esc(T('section.walls.missed', { n: d.missed, s: d.window_s }) + (typeof d.late_p999_ms === 'number' ? ' · ' + T('section.walls.margin', { ms: num(-d.late_p999_ms, 1) }) : ''))}</span>`
        : `<span class="wl-sub wl-warn">${esc(T('section.walls.no_witness'))}</span>`);
    }
    if (m.isolation_refused) lines.push(`<span class="wl-sub wl-warn">${esc(T('section.walls.isolation_refused_one'))}</span>`);
    return `<div class="wl-stage"${colour ? ` style="border-left:4px solid ${colour}"` : ''}>${lines.join('')}</div>`;
  }

  function detail(w) {
    const shards = w.shards.map(s => stage(s, T('section.walls.shard_title', { v: s.vmid }) + (s.kind === 'shared' ? ' · ' + T('section.walls.shared_one') : ''), S.colours[s.vmid])).join('');
    return `<tr class="wl-detail"><td colspan="9"><div class="wl-chain">
      <div class="wl-col">${shards}</div><span class="wl-arrow" aria-hidden="true">→</span>
      ${stage(w.assembler || { vmid: w.vmid }, T('section.walls.assembler_title', { v: w.vmid }))}</div></td></tr>`;
  }

  function banner() {
    const ws = (S.data && S.data.walls) || [];
    const byNode = {};
    for (const w of ws) if (members(w).some(unreachable)) (byNode[w.node || '?'] = byNode[w.node || '?'] || []).push(wallName(w) + ' #' + w.vmid);
    $('wl-alert').innerHTML = Object.entries(byNode).map(([n, list]) =>
      `<div class="wl-alert" role="alert"><strong>${esc(T('section.walls.banner_node', { node: n }))}</strong> ${esc(T('section.walls.banner_walls', { n: list.length, w: list.join(', ') }))}</div>`).join('');
  }

  function rows() {
    const ws = (S.data && S.data.walls) || [];
    const prop = proposedWalls();
    const test = { all: () => true, sharded: w => w.shards.length, proposed: w => prop.has(w.vmid), watch };
    const shown = ws.filter(test[S.filter] || test.all);
    document.querySelectorAll('#wl-embed .wl-chip').forEach(b => {
      const f = b.dataset.f;
      b.textContent = T('section.walls.f_' + f, { n: ws.filter(test[f]).length });
      b.classList.toggle('active', f === S.filter);
    });
    if (!shown.length) { $('wl-rows').innerHTML = `<tr><td colspan="9" class="wl-empty">${esc(T('section.walls.none'))}</td></tr>`; return; }
    $('wl-rows').innerHTML = shown.map(w => `<tr class="${prop.has(w.vmid) ? 'wl-proposed' : ''}">
      <td><strong>${esc(wallName(w))}</strong><div class="wl-sub">#${w.vmid}${w.project ? ' · ' + esc(w.project) : ''}</div>${w.on_air ? `<div class="wl-air">${esc(T('section.walls.on_air'))}</div>` : `<div class="wl-sub">${esc(T('section.walls.starting'))}</div>`}
        ${w.shards.length ? `<button type="button" class="wl-chip wl-more" data-detail="${w.vmid}" aria-expanded="${S.open.has(w.vmid)}">${esc(T('section.walls.detail'))}</button>` : ''}</td>
      <td>${map(w)}<div class="wl-sub">${esc(compoText(w))}</div></td>
      <td>${node(w)}</td>
      <td>${cores(w)}</td>
      <td>${rate(w)}</td>
      <td>${delay(w)}</td>
      <td>${deadlines(w)}</td>
      <td>${select('saturation', w, w.saturation, ['auto', 'manual'])}</td>
      <td>${select('pooling', w, w.pooling || 'own', ['own', 'proposed', 'auto'])}</td></tr>${S.open.has(w.vmid) && w.shards.length ? detail(w) : ''}`).join('');
  }

  function names(vmids) { const m = byVmid(); return vmids.map(v => wallName(m[v] || { vmid: v })).join(', '); }

  function propCard(nid, p) {
    const c = p.cutover || {};
    const head = p.saturated && p.saturated.length
      ? T('section.walls.prop_saturated', { w: names(p.saturated), node: p.node || nid })
      : T('section.walls.prop_regroup', { node: p.node || nid });
    const gain = T('section.walls.prop_gain', { c0: p.containers[0], c1: p.containers[1], a0: p.area_mpx[0], a1: p.area_mpx[1] });
    const air = (p.recut || []).filter(v => (byVmid()[v] || {}).on_air);
    let how;
    if (c.mode === 'restart_in_place') how = `<p class="wl-hole">${esc(T('section.walls.mode_in_place', { w: names(p.changed || []) }))}</p><p>${esc(T('section.walls.mode_in_place_why', { cn: c.cores[0], cf: c.cores[1], mem: (c.memory_mb || [])[1] }))}</p>`;
    else if (c.mode === 'prepare') how = `<p>${esc(T('section.walls.mode_prepare'))}</p>`;
    else how = `<p>${esc(T('section.walls.mode_unknown'))}</p>`;
    const acts = canDeploy() ? `<div class="wl-acts"><button type="button" class="btn btn-blue" data-apply="${nid}">${esc(T('section.walls.validate'))}</button>
      <button type="button" class="btn" data-later="${nid}">${esc(T('section.walls.later'))}</button></div>` : '';
    return `<section class="wl-prop" aria-label="${esc(head)}"><h3>${esc(head)}</h3><p>${esc(gain)}</p>
      ${air.length ? `<p>${esc(T('section.walls.prop_on_air', { w: names(air) }))}</p>` : ''}${how}${acts}</section>`;
  }

  function props() {
    const ps = (S.data && S.data.proposals) || {}, l = later();
    $('wl-props').innerHTML = Object.entries(ps).filter(([nid, p]) => l[nid] !== p.since).map(([nid, p]) => propCard(nid, p)).join('');
  }

  async function apply(nid) {
    const p = ((S.data && S.data.proposals) || {})[nid];
    if (!p) return;
    const c = p.cutover || {}, air = (p.recut || []).filter(v => (byVmid()[v] || {}).on_air);
    const msg = (c.mode === 'restart_in_place' ? T('section.walls.confirm_in_place', { w: names(p.changed || []) }) : T('section.walls.confirm_prepare'))
      + (air.length ? ' ' + T('section.walls.confirm_on_air', { w: names(air) }) : '');
    const ok = await mxlConfirm({ title: T('section.walls.validate'), message: msg, confirmLabel: T('section.walls.validate'), danger: c.mode === 'restart_in_place' });
    if (!ok) return;
    const r = await fetch('/api/fabric/proposals/' + encodeURIComponent(nid) + '/apply', { method: 'POST' });
    if (!r.ok) await mxlConfirm({ alert: true, title: T('section.walls.validate'), message: T('section.walls.apply_failed') });
    load();
  }

  async function setMode(kind, vmid, mode) {
    const r = await fetch('/api/fabric/walls/' + vmid + '/' + kind, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode }) });
    if (!r.ok) await mxlConfirm({ alert: true, title: T('section.walls.col_' + kind), message: T('section.walls.apply_failed') });
    load();
  }

  async function load() {
    try {
      const r = await fetch('/api/fabric/walls');
      if (!r.ok) throw new Error('HTTP ' + r.status);
      S.data = await r.json();
    } catch (e) {
      $('wl-rows').innerHTML = `<tr><td colspan="9" class="wl-empty">${esc(T('section.walls.load_failed'))}</td></tr>`;
      return;
    }
    assignColours();
    banner();
    props();
    // A select being used is not redrawn under the finger; the next refresh does it.
    if (!(document.activeElement && document.activeElement.closest && document.activeElement.closest('#wl-rows select'))) rows();
  }

  document.addEventListener('click', e => {
    const b = e.target.closest('#wl-embed [data-f], #wl-embed [data-apply], #wl-embed [data-later], #wl-embed [data-detail]');
    if (!b) return;
    if (b.dataset.f) { S.filter = b.dataset.f; rows(); }
    else if (b.dataset.detail) { const v = +b.dataset.detail; if (S.open.has(v)) S.open.delete(v); else S.open.add(v); rows(); }
    else if (b.dataset.apply) apply(b.dataset.apply);
    else if (b.dataset.later) { const l = later(); l[b.dataset.later] = ((S.data.proposals || {})[b.dataset.later] || {}).since; setLater(l); props(); }
  });
  document.addEventListener('change', e => {
    const s = e.target.closest('#wl-embed select[data-saturation], #wl-embed select[data-pooling]');
    if (!s) return;
    if (s.dataset.saturation) setMode('saturation', s.dataset.saturation, s.value);
    else setMode('pooling', s.dataset.pooling, s.value);
  });

  window.wallsLoad = function () { load(); if (!S.timer) S.timer = setInterval(load, 5000); };
  window.wallsStop = function () { if (S.timer) { clearInterval(S.timer); S.timer = null; } };
})();
