#!/usr/bin/env node
// Configuration of a node, in sections (templates/settings.html, maquette validée le 2026-12-06).
//
// ★ WHAT THIS GUARD HOLDS:
//  1. each tile of the state line says what is KNOWN: « reading… » until /readiness or the drivers
//     answered, never a green guessed from nothing; a missing image, an unset container network, an
//     outdated agent are warnings, no Docker / no agent are errors; io2110 is « not concerned » on a
//     node that does not declare it;
//  2. the section shown is the one chosen, else the first that has something to do, else Network;
//  3. the checklist is split by section without changing the full one (still used by the wizard);
//  4. every field `sauverNode` sends is in the page, in whatever section: a field missing from the
//     DOM would be sent EMPTY and wipe the node's value.
//
// The real functions are run, read from the template; only their neighbours are doubled.
//
//   node tests/verif_config_sections.js

const fs = require('fs'), path = require('path');
const tpl = fs.readFileSync(path.join(__dirname, '..', 'templates', 'settings.html'), 'utf8');
let ko = 0;
function ok(cond, title, detail) {
    console.log((cond ? '  ok   ' : ' ÉCHEC ') + title);
    if (!cond) { ko++; if (detail !== undefined) console.log('         ' + JSON.stringify(detail).slice(0, 400)); }
}
function extract(sig) {
    const i = tpl.indexOf(sig);
    if (i < 0) throw new Error('not found: ' + sig);
    let d = 0, j = tpl.indexOf('{', i);
    for (; j < tpl.length; j++) { if (tpl[j] === '{') d++; else if (tpl[j] === '}' && --d === 0) break; }
    return tpl.slice(i, j + 1);
}
const line = (re) => { const m = tpl.match(re); if (!m) throw new Error('not found: ' + re); return m[0]; };
const src = [line(/const CFG_SECS = \[[^\]]*\];/), 'function _cfgT(k) { return "cfg." + k + " {n}{d}{f}"; }',
             ...['function _imgMap(', 'function _io2110Ok(', 'function _reachSummary(', 'function _nodeCaps(',
                 'function _cfgStates(', 'function _cfgPick(', 'function _ckRow(', 'function _secChecklist(', 'function _ptpLine('].map(extract)].join('\n')
    + '\nreturn {states: _cfgStates, pick: _cfgPick, checklist: _secChecklist, SECS: CFG_SECS};';
const esc = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const F = new Function('setT', 'T', 'escapeHtml', src)((k) => k, (k) => k, esc);

const node = (o) => Object.assign({id: 7, name: 'r620-1', capabilities: '["compute","gpu"]', agent_version: '0.32.10',
                                   cores_pool: {physical: 12, physical_dedicated: 0, physical_free: 12}}, o || {});
const ready = (o) => Object.assign({has_agent: true, container_network: {configured: true, name: 'bobimacvlan'},
                                    preflight: {docker_ok: true, shm: 'ok', internet: true}, images: {compute: true, media: true}}, o || {});

console.log('\n1. Les cases d\'état');
let st = F.states(node(), null, null, '0.32.10');
ok(st.pilotes.level === 'unknown' && st.reseau.level === 'unknown' && st.images.level === 'unknown' && st.noeud.level === 'unknown',
   '★ rien de lu : « lecture… », jamais un vert deviné', st);
ok(st.io2110.level === 'na' && st.capacites.level === 'ok' && st.coeurs.level === 'ok', 'sans io2110 : « non concerné » ; capacités et cœurs connus sans /readiness');
st = F.states(node(), ready(), 2, '0.32.10');
ok(st.pilotes.level === 'warn' && /2/.test(st.pilotes.text) && st.reseau.level === 'ok' && st.images.level === 'ok' && st.noeud.level === 'ok',
   'pilotes « 2 à faire » ; le reste en place', st);
ok(F.states(node(), ready(), 0, '0.32.10').pilotes.level === 'ok', 'aucun pilote à faire : en place');
st = F.states(node({agent_version: '0.32.9'}), ready({images: {compute: true, media: false}, container_network: {configured: false}}), 0, '0.32.10');
ok(st.images.level === 'warn' && st.reseau.level === 'warn' && st.noeud.level === 'warn', 'image absente, réseau non réglé, agent ancien : à régler', st);
st = F.states(node(), ready({has_agent: false, preflight: {docker_ok: false}}), 0, '0.32.10');
ok(st.noeud.level === 'bad' && st.images.level === 'bad', 'pas d\'agent, pas de Docker : en rouge', st);
st = F.states(node({capabilities: '["io2110"]'}), ready({io2110: {iface_set: false, mtl_prep: {}}}), 0, '');
ok(st.io2110.level === 'warn', 'nœud 2110 dont la carte n\'est pas choisie : à régler', st.io2110);
ok(F.states(node({capabilities: '[]'}), null, null, '').capacites.level === 'warn', 'aucune capacité déclarée : à régler');
const ioOk = {iface_set: true, mtl_iface: 'ens1f0', media_ip_ok: true, ptp: {running: true, locked: true}, hugepages: {total: 16},
              mtl_prep: {hugepages_size_ok: true, iommu_active: true, vfio_present: true, ice_present: true}};
const io = (o) => F.states(node({capabilities: '["io2110"]'}), ready({io2110: Object.assign({}, ioOk, o)}), 0, '').io2110.level;
ok(io({}) === 'ok' && io({media_ip_ok: false}) === 'warn' && io({ptp: {running: false}}) === 'warn',
   '★ carte 2110 : la case suit les points de sa section (IP média, PTP), jamais verte avec un ✗ dessous', [io({}), io({media_ip_ok: false}), io({ptp: {running: false}})]);

console.log('\n2. La section affichée');
const s2 = F.states(node(), ready({images: {compute: false}}), 0, '');
ok(F.pick(s2, null) === 'images', '★ la première qui a quelque chose à faire (ordre des sections)', s2);
ok(F.pick(s2, 'coeurs') === 'coeurs', 'celle choisie par l\'exploitant l\'emporte');
ok(F.pick(F.states(node(), ready(), 0, ''), null) === 'reseau', 'rien à faire : Réseau');
ok(F.pick(s2, 'nimporte') === 'images', 'section inconnue (adresse tapée) : ignorée');

console.log('\n3. Les points de contrôle par section');
const j = ready();
const full = F.checklist(7, j), net = F.checklist(7, j, 'reseau'), dock = F.checklist(7, j, 'docker');
ok(/Configuration requise/.test(full) && /Docker/.test(full) && /container_network_macvlan/.test(full), 'liste complète inchangée (assistant)');
ok(/container_network_macvlan/.test(net) && !/Docker/.test(net), 'section Réseau : le réseau, pas Docker');
ok(/Docker/.test(dock) && !/container_network_macvlan/.test(dock) && !/Configuration requise/.test(dock), 'section Images & Docker : Docker et images, pas le réseau');
ok(F.checklist(7, j, 'io2110') === '', 'nœud sans 2110 : section 2110 sans points de contrôle');

console.log('\n4. Les champs enregistrés');
const save = extract('async function sauverNode(');
const sent = [...save.matchAll(/g\('(\w+)'\)/g)].map(m => m[1]).concat(/_image_pinned/.test(save) ? ['image_pinned'] : []);
const page = extract('function _cfgPage(');
const missing = sent.filter(k => !page.includes('id="nde_${id}_' + k + '"'));
ok(sent.length >= 9 && !missing.length, '★ chaque champ envoyé par « Enregistrer » est dans la page (sinon il partirait VIDE)', {sent, missing});
ok(/msgId \|\| \('nde_'\+id\+'_msg'\)/.test(save), 'chaque section a son message d\'enregistrement');
ok(/page\.classList\.toggle\('cfg-wiz', _cfgMode\[id\] === 'wizard'\)/.test(extract('async function chargerReadiness(')),
   'nœud à finaliser : l\'assistant prend toute la place');

ok(/_cfgMode\[id\] = \(_nodeNeedsCfg\(j\) && !_cfgSec\[id\]\) \? 'wizard' : 'full'/.test(extract('async function chargerReadiness(')),
   'une section demandée (adresse, lien « Régler ») : les sections, pas l\'assistant');
const lines = ['function _hdLigneRt(', 'function _hdLigneIrq(', 'function _hdLigneGpu(', 'function _hdLigneDecklink('].map(extract).join('\n');
ok(['rt_kernel', 'irq_managed', 'nvidia', 'blackmagic'].every(k => lines.includes('id="drvst_${n.id}_' + k + '"')),
   'section Pilotes : l\'état mesuré de chaque pilote en face de sa ligne');
console.log(ko ? '\nÉCHECS : ' + ko : '\nOK');
process.exit(ko ? 1 : 0);
