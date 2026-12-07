#!/usr/bin/env node
// Overview of the nodes (static/nodes_overview.js), browser side, 2026-12-06.
//
// ★ WHAT THIS GUARD HOLDS:
//  1. « À régler » lists what asks for a gesture, worst first, each with the tab where it is done:
//     a node that does not answer; a BMC not entered — but NOT a declared « no BMC »; missing
//     images; PTP unlocked on a 2110 node only; an outdated agent; servers waiting for enrolment;
//  2. the tiles count what they say (online / enrolled, containers and on air, PTP of 2110 nodes);
//  3. the schema: the controller box says WHICH node carries it on an all-in-one, that node's card
//     says it too; one trunk per RDMA switch; signal cards named, « not known » for an old agent.
//
// The module is loaded as is; its HTML is checked as text. No DOM, no network.
//
//   node tests/verif_vue_ensemble_noeuds_ui.js

const fs = require('fs'), path = require('path');
const code = fs.readFileSync(path.join(__dirname, '..', 'static', 'nodes_overview.js'), 'utf8');
const win = {t: (k) => k + '|{names}|{n}', _escp: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')};
new Function('window', 'document', 'fetch', code)(win, {getElementById: () => null}, () => { throw new Error('no network'); });
const NO = win.NodesOverview;
let ko = 0;
function ok(cond, title, detail) {
    console.log((cond ? '  ok   ' : ' ÉCHEC ') + title);
    if (!cond) { ko++; if (detail !== undefined) console.log('         ' + JSON.stringify(detail).slice(0, 400)); }
}

const nodes = [
    {id: 1, name: 'aio', host: '127.0.0.1', online: true, containers: 9, capabilities: '["compute","decklink"]', docker_network: 'n',
     agent_version: '0.32.10', cores_pool: {physical: 44, physical_dedicated: 13}, cpu_pct: 41, mem_pct: 58, images_missing: []},
    {id: 2, name: 'r620-1', host: '192.0.2.12', online: true, containers: 0, capabilities: '["compute"]', docker_network: 'n',
     agent_version: '0.32.9', cores_pool: {physical: 12, physical_dedicated: 0},
     images: {compute: {expected: true, present: false}, media: {expected: true, present: false}, gpu: {expected: false, present: false}}},
    {id: 3, name: 'dl-360-1', host: '192.0.2.14', online: true, containers: 10, capabilities: '["io2110","compute"]', docker_network: 'n',
     mtl_capable: 1, mtl_iface: 'ens1f0', agent_version: '0.32.9', cores_pool: {physical: 36, physical_dedicated: 6},
     images: {mtl: {expected: true, present: false, unknown: true}}},
    {id: 4, name: 'dl380-1', host: '192.0.2.15', online: false, last_seen_s: 240, containers: 5, capabilities: '["compute"]', docker_network: 'n'},
    {id: 5, name: 'neuf', pending_enroll: true},
];
const ov = {controller: {version: '1.1.0', role: 'active', ha: false, node_id: 1}, nodes: [
    {id: 1, all_in_one: true, onair: 2, aptitude: {verdict: 'fit'}, bmc: {configured: true, vendor: 'dell'},
     cards: [{kind: 'sdi', label: 'DeckLink Duo 2'}, {kind: 'rdma', label: 'ConnectX-5'}]},
    {id: 2, all_in_one: false, onair: 0, aptitude: null, bmc: {configured: false, absent: true}, cards: null},
    {id: 3, all_in_one: false, onair: 0, aptitude: {verdict: 'fit'}, ptp: {locked: false, offset_ns: null}, bmc: {configured: false, absent: false},
     cards: [{kind: 'nic2110', label: 'Intel E810-XXV SFP'}]},
    {id: 4, all_in_one: false, onair: 0, aptitude: {verdict: 'fit'}, ptp: {locked: false}, bmc: {configured: true, vendor: 'hpe'}, cards: []},
]};
const topo = {rdma: {nics: {1: [{link: {type: 'switch', label: 'sw-a'}}], 3: [{link: {type: 'switch', label: 'sw-a'}}, {link: {type: 'direct', label: 'aio'}}]}}};

console.log('\n1. À régler');
const items = NO._todo(nodes, ov, '0.32.10');
const txt = items.map(i => i.sev + ':' + i.text.split(' ')[0] + ':' + i.link);
ok(items[0].sev === 'error', 'le pire d\'abord', txt);
ok(items.some(i => i.link === '#noeuds/4' && i.sev === 'error'), '★ nœud qui ne répond pas → sa page', txt);
ok(items.some(i => i.link === '#noeuds/3/bmc') && !items.some(i => i.link === '#noeuds/2/bmc'),
   '★ BMC non renseigné signalé, « aucun BMC » déclaré NON', txt);
ok(items.some(i => i.link === '#deploiement/build' && i.node === 'r620-1'), 'images absentes → Build', txt);
ok(!items.some(i => i.link === '#deploiement/build' && i.node === 'dl-360-1'), '★ inventaire non lu (agent muet) : pas d\'« image absente » inventée', txt);
ok(items.some(i => i.link === '#reseau/net' && i.node === 'dl-360-1') && !items.some(i => i.link === '#reseau/net' && i.node === 'dl380-1'),
   'PTP non verrouillé : sur un nœud 2110 seulement', txt);
const ag = items.filter(i => i.link === '#deploiement/fleet');
ok(ag.length === 1 && /r620-1, dl-360-1/.test(ag[0].text) && !/aio/.test(ag[0].text),
   'agents plus anciens que celui embarqué : UNE ligne, nœuds nommés → Mise à jour', ag);
ok(items.some(i => i.link === '#noeuds/2/aptitude' && i.sev === 'info'), 'aptitude jamais mesurée : information, pas alarme', txt);
ok(items.some(i => i.link === '#deploiement/enroll'), 'serveur en attente d\'enrôlement → Ajouter un nœud', txt);
ok(NO._cmpVer('0.32.10', '0.32.9') > 0 && NO._cmpVer('0.32.9', '0.32.10') < 0, 'versions comparées en nombres (0.32.10 > 0.32.9)');

console.log('\n2. Chiffres');
const tl = NO._tiles(nodes, ov, items);
ok(tl[0].value === '3 / 4' && tl[0].cls === 'bad' && /dl380-1/.test(tl[0].sub), 'nœuds en ligne : enrôlés seulement, l\'injoignable nommé', tl[0]);
ok(tl[1].value === '24' && /2/.test(tl[1].sub), 'conteneurs et à l\'antenne', tl[1]);
ok(tl[2].value === '0 / 1' && tl[2].cls === 'bad', 'PTP : nœuds 2110 seulement', tl[2]);
ok(tl[3].value === '19 / 92', 'cœurs dédiés / physiques', tl[3]);

console.log('\n3. Schéma');
const box = {innerHTML: ''};
NO._render(box, nodes, ov, topo, '0.32.10', (s) => s + ' s');
const h = box.innerHTML;
ok(/ov-ctrl is-here/.test(h) && /settings\.overview\.ctrl_on/.test(h), '★ tout-en-un : la boîte orchestrateur dit sur quel nœud', h.slice(0, 300));
ok(/ov-card is-ctrl" href="#noeuds\/1"/.test(h) && /controller_here/.test(h), '★ et la carte de ce nœud le dit aussi');
ok((h.match(/class="ov-sw"/g) || []).length === 1 && /grid-template-columns:28px minmax\(280px, 640px\) repeat\(1, 120px\)/.test(h),
   'un tronc par switch RDMA (le lien direct n\'en crée pas)');
const box0 = {innerHTML: ''};
NO._render(box0, nodes, ov, null, '0.32.10', (s) => s + ' s');
ok(!/repeat\(0/.test(box0.innerHTML) && /grid-template-columns:28px minmax\(280px, 640px\)"/.test(box0.innerHTML),
   '★ sans switch RDMA : aucune colonne « repeat(0, …) », qui annulerait toute la grille');
ok((h.match(/ov-stub-l/g) || []).length === 2, 'deux nœuds raccordés au switch');
ok(/DeckLink Duo 2 · settings\.overview\.kind_sdi/.test(h) && /Intel E810-XXV SFP · settings\.overview\.kind_nic2110/.test(h),
   'cartes de signal nommées, avec leur nature');
ok(/settings\.overview\.cards_unknown/.test(h), 'agent sans relevé : « non relevées », pas « aucune E/S »');
ok(!/ConnectX-5 · /.test(h) && /settings\.overview\.rdma_direct/.test(h), 'RDMA : le lien, pas la carte, dans la ligne Signal');
ok(!/href="#noeuds\/5"/.test(h), 'un jeton en attente n\'est pas un nœud du schéma');
ok(/class="ov-todo is-error" href="#noeuds\/4"/.test(h), '« À régler » : chaque point est un lien');

console.log(ko ? '\nÉCHECS : ' + ko : '\nOK');
process.exit(ko ? 1 : 0);
