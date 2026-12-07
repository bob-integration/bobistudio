// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
//
// « What is left to do » after the first-run wizard — ONE renderer for its two readers:
// the wizard's last step (templates/setup_wizard.html) and the Commissioning dialog that
// layout.html keeps within reach until an administrator closes it.
//
// ★ WHY THE DIALOG EXISTS (tester, 2026-12-06). Every gesture on the last screen is a link to
//   another page, and the wizard marks itself complete as soon as that screen shows: the first
//   link followed lost the list for good. The list is MEASURED (app/install_gestures.py), so it
//   shrinks by itself as gestures get done — reopening it is how the operator sees progress.
(function () {
    const T = k => (window.t ? window.t(k) : k);
    const esc = s => (s === null || s === undefined ? '' : String(s))
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    const fmt = (s, p) => String(s).replace(/\{(\w+)\}/g, (m, k) => esc((p || {})[k] ?? m));

    // Settings with no site value, read AT DEPLOY TIME. Named and linked, never copied: the list
    // that is authoritative is INSTALL.md, rendered in the help page.
    const BEFORE_DEPLOY = [
        ['mcast', '/settings#mcast'],
        ['clocks', '/settings#reseau/horloge'],
        // ⚠ NOT `#nmos`: a service whose `*_enabled` key is false has its tab REMOVED
        //   (routes/pages.py), and `nmos_enabled` is false on a fresh install. Services lists it.
        ['nmos', '/settings?focus=svc-row-nmos#services'],
    ];
    const REGRETTED = [
        ['backup', '/settings#database'],
        ['alerts', '/settings#alarmes'],
    ];

    window.SetupGuide = {
        // A failed call never becomes « nothing to do »: it is published as unmeasured.
        async load() {
            try {
                const r = await fetch('/api/setup/gestures', { cache: 'no-store' });
                if (r.ok) return await r.json();
            } catch (e) { /* falls through */ }
            return { gestures: [], unmeasured: [{ code: 'all' }] };
        },

        gesturesHtml(mes) {
            mes = mes || {};
            const bloquants = (mes.gestures || []).filter(g => g.blocking);
            const utiles    = (mes.gestures || []).filter(g => !g.blocking);
            const flous     = mes.unmeasured || [];
            const item = g => `<li>${fmt(T('wiz.done.geste_' + g.code), g.params)}
                <a href="${esc(g.link)}">${esc(T('wiz.done.geste_' + g.code + '_link'))}</a></li>`;
            return (bloquants.length
                    ? `<ol class="wiz-next">${bloquants.map(item).join('')}</ol>`
                    : `<p style="margin:8px 0 0">${esc(T('wiz.done.next_none'))}</p>`)
                + (utiles.length
                    ? `<ul class="wiz-next" style="margin-top:10px">${utiles.map(item).join('')}</ul>`
                    : '')
                + (flous.length
                    ? `<p style="margin:8px 0 0">${fmt(T('wiz.done.next_unmeasured'),
                         { codes: [...new Set(flous.map(f => f.code))].join(', ') })}</p>`
                    : '');
        },

        settingsHtml() {
            const li = ([k, href]) => `<li>${esc(T('wiz.done.set_' + k))}
                <a href="${href}">${esc(T('wiz.done.set_' + k + '_link'))}</a></li>`;
            return `<p style="margin:8px 0 0">${esc(T('wiz.done.settings_lead'))}</p>
                <ul class="wiz-next">${BEFORE_DEPLOY.map(li).join('')}</ul>
                <p style="margin:10px 0 0">${esc(T('wiz.done.settings_later'))}</p>
                <ul class="wiz-next">${REGRETTED.map(li).join('')}</ul>`;
        },
    };
})();
