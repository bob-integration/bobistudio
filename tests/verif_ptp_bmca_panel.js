#!/usr/bin/env node
// The BMCA panel of the PTP tab (templates/settings.html, _ptpRenderBmca), rendered offline from
// status dicts shaped like app/ptp.py:_bmca_view. What it holds:
//  1. the "why" sentence names the criterion the ENGINE reported (decided_by) and reads the two
//     values from the elected and runner-up candidates — it never re-runs the election;
//  2. legs are named (red/blue + interface), not port indexes;
//  3. off the nominal port in active mode: a warning; no master in active mode: a red banner and
//     no "why"; libmtl disagreeing in shadow mode: a warning;
//  4. a single qualified master says there was no election;
//  5. an image without the BMCA block shows nothing.
//
//   node tests/verif_ptp_bmca_panel.js
const fs = require('fs'), path = require('path');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates', 'settings.html'), 'utf8');
const a = html.indexOf('// ─── BMCA panel'), z = html.indexOf('async function rafraichirPtp()');
if (a < 0 || z < a) { console.log('✕ KO  BMCA panel block not found'); process.exit(1); }
const esc = html.match(/function escapeHtml\(s\) \{[\s\S]*?\n\}/);
const fr = JSON.parse(fs.readFileSync(path.join(root, 'i18n', 'fr.json'), 'utf8'));
const el = {style: {}, innerHTML: '', querySelector: () => null};
global.window = {t: k => fr[k] || k};
global.document = {getElementById: id => id === 'ptp_bmca_panel' ? el : null};
const T = k => window.t(k);
eval(esc[0] + '\n' + html.slice(a, z) + '\nglobal._r = _ptpRenderBmca;');

let ok = true;
function check(name, cond) { ok = ok && !!cond; console.log((cond ? 'OK    ' : '✕ KO  ') + name); }
const text = () => el.innerHTML.replace(/<[^>]+>/g, ' ').replace(/&#39;/g, "'").replace(/\s+/g, ' ');

const BC = '4C-77-6D-FF-FE-FB-C6-03', GM = '00:09:0D:FF:FE:01:14:D9';
const ports = [{port: 0, iface: 'ens1f0np0', leg: 'red'}, {port: 1, iface: 'ens1f1np1', leg: 'blue'}];
const cand = (port, sp, o) => Object.assign({port, src: `${BC}:${sp}`, gm_identity: GM, priority1: 128,
    clock_class: 6, clock_accuracy: 33, variance: 20061, priority2: 128, steps_removed: 1,
    log_interval: -3, age_s: 0.1, qualified: true, elected: false, runner_up: false}, o || {});
const bm = o => Object.assign({mode: 'active', slave_port: 0, parent: `${BC}:53`, clock_class: 6,
    steps_removed: 1, agrees: true, qualified: [[1, 1], [1, 1]], changes: 1, writer_changes: 0,
    since_change_s: 120, decided_by: 'sender', truncated: false, ports,
    candidates: [cand(0, 53, {elected: true}), cand(1, 54, {runner_up: true})]}, o || {});

_r({bmca: bm()});
check('nominal: shown, leg named red with its interface', el.style.display === '' && text().includes('rouge (ens1f0np0)'));
check('nominal: decided by the sender port, 53 before 54', text().includes('Le port émetteur décide') && text().includes('53 passe avant 54'));
check('nominal: same grandmaster said, GM criteria not listed', text().includes('même grandmaster') && !text().includes('La classe ·'));
check('nominal: no warning banner', !el.innerHTML.includes('status-warning-bg') && !el.innerHTML.includes('status-stopped-bg)'));
check('nominal: elected and 2nd ranked', text().includes('élu') && text().includes('2e'));
check('nominal: announce rate 8/s', text().includes('qualifié · 8/s'));

_r({bmca: bm({slave_port: 1, parent: `${BC}:54`, qualified: [[0, 0], [1, 1]], decided_by: null,
              candidates: [cand(1, 54, {elected: true})]})});
check('red down: warning naming the blue leg', el.innerHTML.includes('status-warning-bg') && text().includes('par bleu (ens1f1np1), plus par le port nominal'));
check('red down: single master, no election', text().includes("il n'y a pas eu d'élection"));

_r({bmca: bm({slave_port: null, decided_by: null, candidates: [], qualified: [[0, 0], [0, 0]]})});
check('no master (active): red banner, no why', el.innerHTML.includes('status-stopped-bg') && !text().includes('Élection BMCA'));

_r({bmca: bm({mode: 'shadow', agrees: false})});
check('shadow, libmtl disagrees: warning', text().includes('libmtl suit un autre maître'));

const other = '00:09:0D:FF:FE:01:14:DA';
_r({bmca: bm({slave_port: 1, decided_by: 'clock_class', candidates: [
    cand(1, 1, {gm_identity: other, steps_removed: 0, elected: true}),
    cand(0, 53, {clock_class: 7, runner_up: true}), cand(0, 9, {qualified: false})]})});
check('better GM on blue: the class decides, 6 before 7', text().includes('La classe décide') && text().includes('6 passe avant 7'));
check('better GM on blue: priority 1 equal, later criteria not reached', text().includes('La priorité 1 · égalité') && text().includes('La précision · non atteint'));
check('an unqualified master is listed as such', text().includes('pas encore qualifié'));

_r({bmca: null});
check('no BMCA block: panel hidden', el.style.display === 'none' && el.innerHTML === '');

console.log(ok ? 'ALL OK' : 'FAILED');
process.exit(ok ? 0 : 1);
