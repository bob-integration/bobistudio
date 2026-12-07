#!/usr/bin/env node
// Nodes tab, browser side (maquette validée le 2026-12-06): the BMC form of the node's page
// (static/node_sheet.js) and the list + page opening of templates/settings.html.
//
// ★ WHAT THIS GUARD HOLDS:
//  1. the BMC form shows the STORED vendor, never a password value, says when one is kept, escapes
//     what it shows, and offers « Effacer » only when a BMC is stored;
//  2. the list picks the first node when the chosen one is gone, marks the current one, and says
//     what is missing (offline, no BMC, to finish);
//  3. the page opens only when the Nœuds tab is shown — rafraichirNodes also serves « Ajouter un
//     nœud », where neither the sheet nor the address may move; it opens once per node, on the
//     current page tab, reads the configuration (on the node) only in its tab, keeps the tab in
//     the address, and closes when no node is left.
//
// The real functions are run, read from the files; only the DOM and the neighbours are doubled.
//
//   node tests/verif_noeuds_onglet_ui.js

const fs = require('fs'), path = require('path');
const ROOT = path.join(__dirname, '..');
let ko = 0;
function ok(cond, title, detail) {
    console.log((cond ? '  ok   ' : ' ÉCHEC ') + title);
    if (!cond) { ko++; if (detail !== undefined) console.log('         ' + JSON.stringify(detail)); }
}

// ── 1. The BMC form ─────────────────────────────────────────────────────────────────────────
const code = fs.readFileSync(path.join(ROOT, 'static', 'node_sheet.js'), 'utf8');
const escp = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const win = { t: (k) => k, _escp: escp };
const doc = { addEventListener() {}, getElementById: () => null, querySelector: () => null, querySelectorAll: () => [] };
new Function('window', 'document', 'fetch', code)(win, doc, () => { throw new Error('no network'); });
const NS = win.NodeSheet;

console.log('\n1. Formulaire du BMC');
let h = NS._bmcFormHtml({configured: true, vendor: 'dell', host: '192.0.2.52', user: 'root', has_password: true});
ok(/data-v="dell"[^>]*>/.test(h) && /class="ctl-segtab on" role="radio" aria-checked="true" data-bmc="vendor" data-v="dell"/.test(h),
   '★ iDRAC enregistré : iDRAC est le choix allumé', h);
ok(/--i:0/.test(h) && /class="ctl-segtab" role="radio" aria-checked="false" data-bmc="vendor" data-v="hpe"/.test(h),
   'la pastille est sur iDRAC, iLO éteint');
const pw = (h.match(/<input class="ctl-input" data-bmc="password"[^>]*>/) || [''])[0];
ok(pw && !/\bvalue=/.test(pw) && /type="password"/.test(pw) && /placeholder="settings\.node_sheet\.bmc_password_kept"/.test(pw),
   '★ aucun mot de passe dans la page ; « vide = garder l\'enregistré » est dit', pw);
ok(/data-bmc="clear"/.test(h), 'BMC enregistré : « Effacer » proposé');
h = NS._bmcFormHtml({configured: false, vendor: 'hpe', host: '', user: '', has_password: false});
ok(!/data-bmc="clear"/.test(h) && !/bmc_password_kept/.test(h), 'aucun BMC : ni « Effacer », ni « mot de passe gardé »');
ok(/aria-checked="true" data-bmc="vendor" data-v="hpe"/.test(NS._bmcFormHtml({vendor: 'supermicro'})),
   'constructeur inconnu : iLO, le défaut du serveur (app/ilo.py)');
h = NS._bmcFormHtml({configured: true, vendor: 'hpe', host: '"><img src=x onerror=1>', user: 'a"b'});
ok(!/<img/.test(h) && /&quot;&gt;&lt;img/.test(h), 'adresse et utilisateur échappés', h.slice(0, 300));
h = NS._bmcFormHtml({configured: false, absent: true, vendor: 'none', host: '', user: ''});
ok(/aria-checked="true" data-bmc="vendor" data-v="none"/.test(h) && /--n:3;--i:2/.test(h),
   '★ « aucun BMC » déclaré : le troisième choix est allumé', h.slice(0, 600));
ok(/ns-bmc-grid ns-off/.test(h) && /class="btn ns-off" data-bmc="test"/.test(h) && /data-bmc="clear"/.test(h)
   && /settings\.node_sheet\.bmc_absent_state/.test(h),
   'champs, Tester et Console masqués ; « Effacer » proposé ; l\'état le dit');
ok(!/ns-off/.test(NS._bmcFormHtml({configured: true, vendor: 'dell', host: 'h', user: 'u'}).split('data-bmc="save"')[0].replace('ns-bmc-vendor', '')),
   'BMC enregistré : rien de masqué');
const SRC = require('fs').readFileSync(require('path').join(__dirname, '..', 'static', 'node_sheet.js'), 'utf8');
ok(/class="tabs-line ns-tabs"/.test(SRC) && /class="tab" role="tab" data-ns="tab"/.test(SRC),
   '★ onglets de la page : le dessin du sous-menu des Réglages (.tabs-line), maquette A du 2026-12-06');
const stc = SRC.split('function setTabCount')[1] || '';
ok(/setAttribute\('data-label', label \+ \(show \? ' ' \+ n : ''\)\)/.test(stc),
   'compteur : la largeur réservée au gras suit le texte (sinon les voisins se décalent)');
ok(/setTabCount\('drivers', todo, 'warn'\)/.test(SRC) && /setTabCount\('alerts'/.test(SRC) && /setTabCount\('bmc', !b\.configured && !b\.absent \? '!'/.test(SRC),
   'compteurs : pilotes pas en place, alertes du jour, BMC non renseigné (pas « aucun BMC »)');
ok(/const notInPlace = known && /.test(SRC), '★ compteur des pilotes : un état illisible ne compte pas comme « à faire »');
// Aptitude: a link under each problem that has a screen (2026-12-06), none where nothing fixes it.
const w2 = {t: (k) => k, _escp: escp};
new Function('window', 'document', 'fetch', code)(w2, {addEventListener() {}, documentElement: {lang: 'fr'}, getElementById: () => ({}), querySelector: () => null, querySelectorAll: () => []},
                                                  () => { throw new Error('no network'); });
const NS2 = w2.NodeSheet;
NS2._setLastSheet({id: 42, capabilities: ['compute'], bmc: {configured: true}});
const L = (a) => NS2._aptFixLink(a);
ok(/data-action="rt_kernel"/.test(L('rt_kernel')) && /data-action="irq_managed"/.test(L('irq_managed')) && /data-action="ht"/.test(L('ht')),
   '★ noyau, interruptions gérées, frères HT : un lien « Régler »');
ok(/apt_fix_bios/.test(L('bios')) && /href="\/monitoring#nodes\/42"/.test(L('membw')), 'fréquence (BIOS) : console du BMC ; bande mémoire : Monitoring du nœud');
ok(L('governor') === '' && L('irq') === '', 'gouverneur, IRQ : préparation de l\'hôte, qui n\'existe que sur un nœud 2110 — pas de lien ailleurs');
ok(L('rt_runtime') === '', 'seuil RT : aucun écran ne le règle, donc aucun lien vers nulle part');
NS2._setLastSheet({id: 42, capabilities: ['io2110'], bmc: {configured: false}});
ok(/data-action="governor"/.test(L('governor')) && /apt_fix_bios_nobmc/.test(L('bios')), 'nœud 2110 : gouverneur réglable ; BMC pas renseigné → « Renseigner le BMC »');
NS2._setLastSheet({id: 42, capabilities: [], bmc: {configured: false, absent: true}});
ok(L('bios') === '', '« aucun BMC » déclaré : pas de lien (il faut aller à la machine)');
ok(/data-action="rt_kernel"/.test(NS2._aptitudeHtml({verdict: 'unfit', ts: 1, lines: [{key: 'kernel', level: 'bad', value: '6.12', action: 'rt_kernel'}]})),
   'le lien est bien rendu sous la consigne de la fiche d\'aptitude');
const DS = NS._driverShown;
ok(!DS('blackmagic', {capabilities: ['compute']}) && DS('blackmagic', {capabilities: ['decklink']}),
   '★ pilote DeckLink : seulement sur un nœud qui déclare la capacité decklink');
ok(!DS('nvidia', {capabilities: ['compute'], machine: {}}) && DS('nvidia', {capabilities: ['gpu']}) && DS('nvidia', {capabilities: [], machine: {gpu_count: 1}}),
   '★ pilote NVIDIA : capacité gpu, ou GPU déjà détecté (même règle que la configuration)');
ok(DS('rt_kernel', {capabilities: []}) && DS('irq_managed', {capabilities: []}), 'noyau temps réel et interruptions : sur tout nœud');
ok(/data-ns="drvfix"/.test(require('fs').readFileSync(require('path').join(__dirname, '..', 'static', 'node_sheet.js'), 'utf8').split('function loadDrivers')[1].split('function driverShown')[0]),
   'pilote pas en place : un lien « Régler » vers sa boîte de configuration');
ok(NS._bmcName({vendor: 'dell'}) === 'iDRAC' && NS._bmcName({vendor: 'hpe'}) === 'iLO' && NS._bmcName({}) === 'BMC',
   'libellé selon le constructeur enregistré');

// ── 2-3. List and page (functions read from the template) ───────────────────────────────────
const tpl = fs.readFileSync(path.join(ROOT, 'templates', 'settings.html'), 'utf8');
function extract(sig) {
    const i = tpl.indexOf(sig);
    if (i < 0) throw new Error('not found: ' + sig);
    let d = 0, j = tpl.indexOf('{', i);
    for (; j < tpl.length; j++) { if (tpl[j] === '{') d++; else if (tpl[j] === '}' && --d === 0) break; }
    return tpl.slice(i, j + 1);
}
const state = tpl.match(/let _noeudCourant = null, _noeudOuvert = null, _noeudOnglet = 'overview';/);
ok(!!state, 'état de la page déclaré dans le gabarit');
const src = state[0] + '\nconst _cfgSec = {};\n' + ['function _noeudsAdresse(', 'function _noeudsItem(', 'function _noeudsIndex(', 'function _noeudsPage(', 'window.onNodeTab = function', 'function _noeudsLire('].map(extract).join('\n')
    + '\nreturn {idx: _noeudsIndex, page: _noeudsPage, lire: _noeudsLire, setTab(t) { _noeudOnglet = t; }, get cur() { return _noeudCourant; }, get open() { return _noeudOuvert; }};';
function env(panelShown) {
    const calls = [];
    const els = {
        'set-tab-noeuds': {style: {display: panelShown ? 'block' : 'none'}},
        'noeuds-index': {innerHTML: ''},
        'set-tab-deploiement': {},
        'ndcfg_7': {style: {display: 'none'}}, 'ndcfg_9': {style: {display: 'none'}},
    };
    const d = {getElementById: (id) => els[id] || null};
    const sheet = {open: (id, t) => calls.push('open:' + id + ':' + t), close: () => calls.push('close')};
    const w = {NodeSheet: sheet};
    const api = new Function('document', 'window', 'NodeSheet', 'T', 'setT', 'escapeHtml', '_setMajHash', 'basculerConfigNode', src)(
        d, w, sheet, (k) => k, (k) => k, escp,
        (o, s) => calls.push('hash:' + o + '/' + s),
        (id) => { calls.push('cfg:' + id); els['ndcfg_' + id].style.display = ''; });
    return {api, calls, els, w};
}
const N7 = {id: 7, name: 'dell-1', host: '192.0.2.11', online: true, containers: 12, docker_network: 'net', ilo_host: '192.0.2.50'};
const N9 = {id: 9, name: 'r620-2', host: '192.0.2.12', online: false, containers: 0, docker_network: '', ilo_host: ''};

console.log('\n2. La liste');
let e = env(true);
ok(e.api.idx([N7, N9]) === 7, 'aucun nœud choisi : le premier');
const html = e.els['noeuds-index'].innerHTML;
ok(/href="#noeuds\/7" class="nd-item" aria-current="page"/.test(html) && /href="#noeuds\/9" class="nd-item">/.test(html),
   'un lien par nœud (#noeuds/<id>), le courant marqué', html.slice(0, 200));
const item9 = html.split('#noeuds/9')[1] || '';
ok(/settings\.node_sheet\.offline/.test(item9) && /settings\.st\.to_finalise/.test(item9) && /settings\.nodes_page\.no_bmc/.test(item9),
   '★ ce qui manque se lit dans la liste : hors ligne, à finaliser, sans BMC');
ok(!/no_bmc/.test(html.split('#noeuds/9')[0]), 'un nœud avec BMC n\'est pas signalé');
e.api.idx([N7, Object.assign({}, N9, {bmc_vendor: 'none'})]);
ok(!/no_bmc/.test(e.els['noeuds-index'].innerHTML), '★ « aucun BMC » déclaré : plus signalé dans la liste');
ok(/#deploiement\/enroll/.test(html), '« Ajouter un nœud » mène à Déploiement');

console.log('\n3. La page');
e = env(false);
e.api.idx([N7, N9]);
e.api.page(7, false);
ok(e.calls.length === 0, '★ onglet Nœuds caché (Ajouter un nœud) : ni fiche ouverte, ni adresse changée', e.calls);
e = env(true);
e.api.idx([N7, N9]);
e.api.page(7, false);
ok(e.calls.join(' ') === 'hash:noeuds/7 open:7:overview', '★ arrivée sur un nœud : adresse, fiche sur la vue d\'ensemble, configuration PAS lue', e.calls);
e.calls.length = 0;
e.api.page(7, false);
ok(e.calls.length === 0, 'même nœud rafraîchi : rien n\'est rouvert', e.calls);
e.w.onNodeTab(7, 'config');
ok(e.calls.join(' ') === 'hash:noeuds/7/config cfg:7', '★ onglet Configuration : l\'adresse le dit, la configuration est lue', e.calls);
e.calls.length = 0;
e.els.ndcfg_7.style.display = 'none';            // the card was re-rendered by rafraichirNodes
e.api.page(7, true);
ok(e.calls.join(' ') === 'cfg:7', 'configuration ouverte avant le rafraîchissement : redépliée', e.calls);
e.calls.length = 0;
e.els.ndcfg_7.style.display = 'none';
e.api.page(7, false);
ok(e.calls.length === 0, 'configuration repliée par l\'exploitant : elle le reste', e.calls);
e.api.page(9, false);
ok(e.calls.join(' ') === 'hash:noeuds/9/config open:9:config cfg:9' && e.api.open === 9,
   'autre nœud : sa page, sur le MÊME onglet (comparer deux configurations)', e.calls);
e.calls.length = 0;
e.w.onNodeTab(9, 'aptitude');
ok(e.calls.join(' ') === 'hash:noeuds/9/aptitude', 'onglet sans lecture sur le nœud : l\'adresse seule', e.calls);
e.w.onNodeTab(9, 'overview');
ok(e.calls[e.calls.length - 1] === 'hash:noeuds/9', 'vue d\'ensemble : adresse sans suffixe', e.calls);
ok(JSON.stringify(e.api.lire('35/config/coeurs')) === '{"id":35,"onglet":"config","section":"coeurs"}'
   && JSON.stringify(e.api.lire('35/config')) === '{"id":35,"onglet":"config","section":null}'
   && JSON.stringify(e.api.lire('35')) === '{"id":35,"onglet":null,"section":null}' && e.api.lire('').id === null,
   'adresse lue : « 35/config/coeurs », « 35/config », « 35 », vide');
e.calls.length = 0;
e.api.page(null);
ok(e.calls.join(' ') === 'close' && e.api.open === null, 'plus aucun nœud : la fiche se ferme', e.calls);
e.api.idx([N9]);
ok(e.api.cur === 9, 'le nœud choisi a disparu (retiré) : le premier restant');

console.log(ko ? '\nÉCHECS : ' + ko : '\nOK');
process.exit(ko ? 1 : 0);
