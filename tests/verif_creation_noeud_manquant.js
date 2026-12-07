#!/usr/bin/env node
// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Container creation: when NO node can take the chosen type, the page must say what is missing.
//
// WHY. Reported by the tester on 2026-12-06, right after an install: « Add to list » did nothing
// useful. Every node was refused (no node enrolled, image not built, capability missing), the node
// <select> stayed empty, and the only message was « a Docker node is required » — read as a bug.
//
// Checked, each by its own case:
//   1. no node enrolled → the notice says so and points to « New server »;
//   2. a node without the required capability → named, with that capability;
//   3. a node whose image is missing → named, with the image tag and the Build tab;
//   4. an unreachable node (images unknown) → said, not passed off as « image missing »;
//   5. one node that fits → no notice, « Add to list » goes through;
//   6. « Add to list » while blocked → the warning names the type, nothing added;
//   7. an unknown capability is named, not shown as « (image missing) ».
// The functions are taken from static/scripts.js itself; the DOM is a minimal stand-in.
'use strict';
const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '..', 'static', 'scripts.js'), 'utf8');

let fails = 0;
const ok = (c, label, d) => { console.log((c ? '  ✓ ' : '  ✗ ') + label + (c ? '' : '  [' + JSON.stringify(d) + ']')); if (!c) fails++; };

// Source of a top-level declaration, braces matched (strings in these functions hold no stray brace
// that would unbalance the count: checked by the run itself, a bad cut fails to compile).
function grab(head) {
    const i = src.indexOf(head);
    if (i < 0) throw new Error('not found in scripts.js: ' + head);
    let depth = 0, j = src.indexOf('{', i);
    for (; j < src.length; j++) {
        if (src[j] === '{') depth++;
        else if (src[j] === '}' && --depth === 0) break;
    }
    let end = j + 1;
    if (src[end] === ';') end++;
    return src.slice(i, end);
}
const parts = [
    'function _ccCapMissing(', 'const _CC_NO_CAP_SUFFIX', 'function _ccNodeBlock(',
    'function _ccNodeOptionsHtml(', 'function _ccBlockedHtml(', 'async function _addToCart(',
].map(grab).join('\n');

function load({ nodes, type }) {
    const warns = [];
    const cart = [];
    const doc = { querySelectorAll: () => [], querySelector: () => null, getElementById: () => null };
    const ctx = new Function('window', 'document', 'escapeHtml', '_createSetWarn', 'state', `
        let _ccNodes = state.nodes, _curType = state.type, _createCart = state.cart;
        ${parts}
        return { _ccNodeOptionsHtml, _ccBlockedHtml, _addToCart };
    `)({ t: k => k }, doc, s => String(s).replace(/</g, '&lt;'), m => warns.push(m),
       { nodes, type, cart });
    return Object.assign(ctx, { warns, cart });
}

const T_DECK = { type: 'decklink_io', label: 'Decklink IO', imageKind: 'compute', requiredCap: 'decklink' };
const T_MIX  = { type: 'mixer', label: 'Mixer', imageKind: 'compute', requiredCap: '' };
const imgs = (present, extra) => ({ compute: Object.assign({ tag: 'bobi-compute:1.0', present, expected: true }, extra || {}) });

(async () => {
    {   // 1
        const c = load({ nodes: [], type: T_MIX });
        const h = c._ccBlockedHtml();
        ok(h.includes('containers.create.blocked.no_node') && h.includes('#deploiement/enroll'),
           'no node enrolled → said, with the way to enrol one', h);
    }
    {   // 2
        const c = load({ nodes: [{ id: 1, name: 'z8', host: 'h', capabilities: ['media'], images: imgs(true) }], type: T_DECK });
        const h = c._ccBlockedHtml();
        ok(h.includes('<b>z8</b>') && h.includes('containers.create.blocked.node_cap') && h.includes('#noeuds/1'),
           'missing capability → node named, capability tab linked', h);
    }
    {   // 3
        const c = load({ nodes: [{ id: 1, name: 'z8', host: 'h', capabilities: [], images: imgs(false) }], type: T_MIX });
        const h = c._ccBlockedHtml();
        ok(h.includes('containers.create.blocked.node_image') && h.includes('#deploiement/build'),
           'image not built → said, Build tab linked', h);
    }
    {   // 4
        const c = load({ nodes: [{ id: 1, name: 'z8', host: 'h', capabilities: [], images: imgs(false, { unknown: true }) }], type: T_MIX });
        const h = c._ccBlockedHtml();
        ok(h.includes('containers.create.blocked.node_unreachable') && !h.includes('node_image'),
           'unreachable node → said as such, not as a missing image', h);
        ok(c._ccNodeOptionsHtml().includes('js.node_unreachable'), 'its <option> says unreachable', c._ccNodeOptionsHtml());
    }
    {   // 5
        const c = load({ nodes: [{ id: 1, name: 'a', host: 'h', capabilities: [], images: imgs(false) },
                                 { id: 2, name: 'b', host: 'h', capabilities: [], images: imgs(true) }], type: T_MIX });
        ok(c._ccBlockedHtml() === '', 'one node fits → no notice', c._ccBlockedHtml());
        await c._addToCart();
        ok(!c.warns.some(w => String(w).includes('blocked')), 'one node fits → « Add to list » is not stopped by the notice', c.warns);
    }
    {   // 6
        const c = load({ nodes: [], type: T_MIX });
        await c._addToCart();
        ok(c.warns.length === 1 && c.warns[0] === 'containers.create.blocked.warn' && c.cart.length === 0,
           'blocked → « Add to list » says why, adds nothing', { w: c.warns, cart: c.cart });
    }
    {   // 7
        const c = load({ nodes: [{ id: 1, name: 'z8', host: 'h', capabilities: [], images: imgs(true) }],
                         type: Object.assign({}, T_MIX, { requiredCap: 'rdma' }) });
        const o = c._ccNodeOptionsHtml();
        ok(o.includes('js.node_no_cap') && !o.includes('js.node_image_missing') && o.includes('disabled'),
           'unknown capability → named, not « image missing »', o);
    }
    console.log(fails ? `\n${fails} failure(s)` : '\nOK');
    process.exit(fails ? 1 : 0);
})();
