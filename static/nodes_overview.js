/* Vue d'ensemble des nœuds (Réglages → Nœuds & Matériel → Vue d'ensemble), maquette validée le
 * 2026-12-06.
 *
 * Avant d'entrer dans Nœuds, Réseau, CPU… : une ligne de chiffres, le schéma du cluster
 * (orchestrateur, bus de contrôle, nœuds, switchs RDMA) avec, par nœud, ce qui le résume — charge,
 * conteneurs, aptitude, PTP, BMC et cartes de SIGNAL présentes (modèle) —, puis « À régler » : ce
 * qui demande un geste, chacun menant à l'onglet où il se fait. Le détail réseau (interfaces,
 * adresses, réseaux 2110) reste dans Réseau → Vue d'ensemble.
 *
 * Données : /api/nodes (déjà payé par l'onglet Nœuds), /api/nodes/overview (base + derniers relevés,
 * aucune sonde), /api/cluster/topology (liens RDMA ; facultatif). Rien n'est écrit d'ici.
 */
(function () {
    'use strict';
    const P = 'settings.overview.';
    const T = (k) => window.t(P + k);
    const Tf = (k, vars) => {
        let s = T(k);
        Object.keys(vars || {}).forEach(v => { s = s.split('{' + v + '}').join(String(vars[v])); });
        return s;
    };
    const esc = (s) => window._escp(s == null ? '' : s);
    const REFRESH_MS = 30000;
    const SEV = {error: 0, warn: 1, info: 2};
    let timer = null;

    function caps(n) {
        if (Array.isArray(n.capabilities)) return n.capabilities;
        try { return JSON.parse(n.capabilities || '[]') || []; } catch (_) { return []; }
    }
    function cmpVer(a, b) {
        const pa = String(a || '').split('.').map(x => parseInt(x, 10) || 0), pb = String(b || '').split('.').map(x => parseInt(x, 10) || 0);
        for (let i = 0; i < Math.max(pa.length, pb.length); i++) { const d = (pa[i] || 0) - (pb[i] || 0); if (d) return d; }
        return 0;
    }
    function needsCfg(n) { return (!n.docker_network) || (n.mtl_capable && !n.mtl_iface); }   // même règle que la liste des nœuds

    // RDMA, from the topology: node id → [{type: 'switch'|'direct', label}] (one per distinct link).
    function rdmaLinks(topo) {
        const out = {};
        const nics = ((topo || {}).rdma || {}).nics || {};
        Object.keys(nics).forEach(nid => (nics[nid] || []).forEach(e => {
            const l = e.link || {};
            if ((l.type !== 'switch' && l.type !== 'direct') || !l.label) return;
            const list = out[nid] = out[nid] || [];
            if (!list.some(x => x.type === l.type && x.label === l.label)) list.push({type: l.type, label: l.label});
        }));
        return out;
    }

    // ─── « À régler » : what asks for a gesture, worst first, each with where it is done ───────
    // Pure (tests/verif_vue_ensemble_noeuds.js): nodes of /api/nodes, `ov` of /api/nodes/overview.
    function todo(nodes, ov, bundled) {
        const byId = {};
        ((ov || {}).nodes || []).forEach(o => { byId[o.id] = o; });
        const items = [];
        const add = (sev, n, key, link, vars) => items.push({sev, node: n ? n.name : null, text: Tf(key, Object.assign({name: n ? n.name : ''}, vars || {})), link});
        let pending = 0;
        const oldAgents = [];
        (nodes || []).forEach(n => {
            if (n.pending_enroll) { pending++; return; }
            const o = byId[n.id] || {};
            if (!n.online) add('error', n, 'todo_offline', '#noeuds/' + n.id, {});
            if (o.bmc && !o.bmc.configured && !o.bmc.absent) add('warn', n, 'todo_no_bmc', '#noeuds/' + n.id + '/bmc');
            // Only an image MEASURED absent: an inventory the agent did not answer (`unknown`) says nothing.
            const missing = Object.values(n.images || {}).filter(st => st && st.expected && !st.present && !st.unknown).length;
            if (missing) add('warn', n, 'todo_images', '#deploiement/build', {n: missing});
            if (needsCfg(n)) add('warn', n, 'todo_config', '#noeuds/' + n.id + '/config');
            if (o.ptp && o.ptp.locked === false && caps(n).includes('io2110')) add('error', n, 'todo_ptp', '#reseau/net');
            // Same rule as the drivers tab: the DeckLink driver only matters where the card is declared.
            ((o.cards || []).filter(c => c.driver_missing && c.kind === 'sdi' && caps(n).includes('decklink'))).slice(0, 1)
                .forEach(() => add('warn', n, 'todo_sdi_driver', '#noeuds/' + n.id + '/config'));
            if (o.aptitude && o.aptitude.verdict === 'unfit') add('warn', n, 'todo_unfit', '#noeuds/' + n.id + '/aptitude');
            else if (n.online && !o.aptitude) add('info', n, 'todo_aptitude', '#noeuds/' + n.id + '/aptitude');
            if (bundled && n.agent_version && cmpVer(n.agent_version, bundled) < 0) oldAgents.push(n.name);
        });
        // One gesture for the whole fleet (Mise à jour updates every agent): one line, nodes named.
        if (oldAgents.length) items.push({sev: 'info', node: null, text: Tf('todo_agent', {names: oldAgents.join(', '), v: bundled}), link: '#deploiement/fleet'});
        if (pending) items.push({sev: 'info', node: null, text: Tf('todo_pending', {n: pending}), link: '#deploiement/enroll'});
        return items.sort((a, b) => SEV[a.sev] - SEV[b.sev]);
    }

    function tiles(nodes, ov, items) {
        const enrolled = (nodes || []).filter(n => !n.pending_enroll);
        const byId = {};
        ((ov || {}).nodes || []).forEach(o => { byId[o.id] = o; });
        const online = enrolled.filter(n => n.online);
        const off = enrolled.filter(n => !n.online).map(n => n.name);
        const cont = enrolled.reduce((s, n) => s + (n.containers || 0), 0);
        const air = enrolled.reduce((s, n) => s + ((byId[n.id] || {}).onair || 0), 0);
        const ptpNodes = enrolled.filter(n => caps(n).includes('io2110') && (byId[n.id] || {}).ptp);
        const locked = ptpNodes.filter(n => byId[n.id].ptp.locked);
        let ded = 0, phys = 0;
        enrolled.forEach(n => { const p = n.cores_pool || {}; ded += p.physical_dedicated || 0; phys += p.physical || 0; });
        const tile = (label, value, sub, cls) => ({label: T(label), value, sub, cls: cls || ''});
        return [
            tile('tile_online', online.length + ' / ' + enrolled.length, off.length ? Tf('tile_offline', {names: off.join(', ')}) : T('tile_all_online'), off.length ? 'bad' : ''),
            tile('tile_containers', String(cont), Tf('tile_onair', {n: air})),
            ptpNodes.length ? tile('tile_ptp', locked.length + ' / ' + ptpNodes.length, T(locked.length === ptpNodes.length ? 'tile_ptp_locked' : 'tile_ptp_unlocked'), locked.length === ptpNodes.length ? 'ok' : 'bad')
                            : tile('tile_ptp', '—', T('tile_ptp_none')),
            tile('tile_cores', phys ? ded + ' / ' + phys : '—', T('tile_cores_sub')),
            tile('tile_todo', String(items.filter(i => i.sev !== 'info').length), items.length ? T('tile_todo_sub') : T('tile_todo_none'), items.some(i => i.sev !== 'info') ? 'warn' : 'ok'),
        ];
    }

    function gauge(label, pct) {
        const na = pct == null;
        const cls = na ? ' na' : (pct >= 95 ? ' over' : (pct >= 80 ? ' warn' : ''));
        return '<span class="ov-g"><span class="meta">' + esc(label) + '</span><span class="ctl-gauge' + cls + '" role="meter" aria-label="' + esc(label) + '"'
            + (na ? '' : ' aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + Math.round(pct) + '"') + '>'
            + '<span class="ctl-gauge-fill" style="transform:scaleX(' + (na ? 0 : Math.min(1, pct / 100)) + ')"></span>'
            + '<span class="ctl-gauge-val">' + esc(na ? '—' : Math.round(pct) + ' %') + '</span></span></span>';
    }
    function bmcText(o) {
        const b = (o || {}).bmc || {};
        if (b.absent) return '<span class="meta">' + esc(T('bmc_none')) + '</span>';
        if (b.configured) return '<span class="meta">' + esc(b.vendor === 'dell' ? 'iDRAC' : 'iLO') + '</span>';
        return '<span class="ov-warn">' + esc(T('bmc_missing')) + '</span>';
    }
    function signalHtml(o, links) {
        const chips = [];
        if (o.cards == null) chips.push('<span class="meta">' + esc(T('cards_unknown')) + '</span>');
        else {
            o.cards.filter(c => c.kind !== 'rdma').forEach(c => chips.push('<span class="ov-chip ov-chip--' + esc(c.kind) + '">'
                + esc(c.label) + ' · ' + esc(T('kind_' + c.kind)) + (c.driver_missing ? ' · ' + esc(T('driver_missing')) : '') + '</span>'));
            if (!chips.length) chips.push('<span class="meta">' + esc(T('no_io')) + '</span>');
        }
        (links || []).forEach(l => chips.push('<span class="ov-chip ov-chip--rdma">' + esc(Tf(l.type === 'switch' ? 'rdma_switch' : 'rdma_direct', {to: l.label})) + '</span>'));
        return '<span class="ov-sig"><span class="meta">' + esc(T('signal')) + '</span>' + chips.join('') + '</span>';
    }
    function cardHtml(n, o, links, seen) {
        o = o || {};
        const badges = caps(n).map(c => '<span class="ov-badge' + (c === 'io2110' ? ' ov-badge--2110' : '') + '">' + esc(c === 'io2110' ? '2110' : c) + '</span>').join('');
        let line2;
        if (!n.online) {
            line2 = '<span class="ov-bad">' + esc(n.last_seen_s != null ? Tf('offline_since', {age: seen(n.last_seen_s)}) : T('offline')) + '</span>'
                + (n.containers ? '<span class="meta">' + esc(Tf('containers_absent', {n: n.containers})) + '</span>' : '');
        } else {
            const apt = o.aptitude ? '<span class="' + (o.aptitude.verdict === 'unfit' ? 'ov-bad' : o.aptitude.verdict === 'fit' ? 'ov-ok' : 'ov-warn') + '">' + esc(T('apt_' + o.aptitude.verdict)) + '</span>'
                                   : '<span class="meta">' + esc(T('apt_never')) + '</span>';
            const ptp = (o.ptp && caps(n).includes('io2110'))
                ? '<span class="' + (o.ptp.locked ? 'ov-ok' : 'ov-bad') + '">' + esc(o.ptp.locked ? Tf('ptp_locked', {ns: o.ptp.offset_ns == null ? '?' : Math.abs(Math.round(o.ptp.offset_ns))}) : T('ptp_unlocked')) + '</span>' : '';
            line2 = gauge(T('cpu'), n.cpu_pct) + gauge(T('ram'), n.mem_pct)
                + '<span>' + esc(Tf('containers', {n: n.containers || 0})) + (o.onair ? ' · <span class="ov-air">' + esc(Tf('onair', {n: o.onair})) + '</span>' : '') + '</span>'
                + apt + ptp;
        }
        return '<a class="ov-card' + (n.online ? '' : ' is-off') + (o.all_in_one ? ' is-ctrl' : '') + '" href="#noeuds/' + n.id + '">'
            + '<span class="ov-l1"><span class="nd-dot' + (n.online ? ' on' : '') + '" aria-hidden="true"></span><strong>' + esc(n.name) + '</strong>'
            + '<span class="meta">' + esc(n.host || '') + '</span>'
            + (o.all_in_one ? '<span class="ov-badge ov-badge--ctrl">' + esc(T('controller_here')) + '</span>' : '')
            + '<span class="ov-badges">' + badges + '</span></span>'
            + '<span class="ov-l2">' + line2 + '<span class="ov-bmc">' + bmcText(o) + '</span></span>'
            + signalHtml(o, links) + '</a>';
    }

    // The schema as a grid: [control bus] [card] [one trunk per RDMA switch]. Row 0 = the controller
    // and the switches; one row per node. Lines are CSS on the grid cells, so the page stays fluid.
    function schemaHtml(enrolled, byId, links, ctrl, seen) {
        const switches = [];
        enrolled.forEach(n => (links[n.id] || []).forEach(l => { if (l.type === 'switch' && !switches.includes(l.label)) switches.push(l.label); }));
        const last = {};
        switches.forEach(sw => { enrolled.forEach((n, i) => { if ((links[n.id] || []).some(l => l.type === 'switch' && l.label === sw)) last[sw] = i; }); });
        const ctrlNode = ctrl && ctrl.node_id != null ? enrolled.find(n => n.id === ctrl.node_id) : null;
        const ctrlSub = [ctrl && ctrl.version ? ctrl.version : null,
                         ctrl && ctrl.ha ? T(ctrl.role === 'standby' ? 'ctrl_standby' : 'ctrl_active') : null,
                         ctrlNode ? Tf('ctrl_on', {name: ctrlNode.name}) : null].filter(Boolean).join(' · ');
        // Column list built here: `repeat(0, …)` is invalid CSS and would void the whole template.
        const cols = '28px minmax(280px, 640px)' + (switches.length ? ' repeat(' + switches.length + ', 120px)' : '');
        let html = '<div class="ov-grid" style="grid-template-columns:' + cols + '">';
        html += '<div class="ov-bus ov-v-bottom ov-stub"></div>'
            + '<div class="ov-ctrl' + (ctrlNode ? ' is-here' : '') + '"><strong>' + esc(T('controller')) + '</strong><span class="meta">' + esc(ctrlSub) + '</span></div>'
            + switches.map(sw => '<div class="ov-sw"><strong>' + esc(T('switch_rdma')) + '</strong><span class="meta">' + esc(sw) + '</span></div>').join('');
        enrolled.forEach((n, i) => {
            html += '<div class="ov-bus ' + (i === enrolled.length - 1 ? 'ov-v-top' : 'ov-v-full') + ' ov-stub"></div>'
                + cardHtml(n, byId[n.id], links[n.id], seen)
                + switches.map(sw => {
                    if (last[sw] == null || i > last[sw]) return '<div class="ov-trunk"></div>';
                    const on = (links[n.id] || []).some(l => l.type === 'switch' && l.label === sw);
                    return '<div class="ov-trunk ' + (i === last[sw] ? 'ov-v-top' : 'ov-v-full') + (on ? ' ov-stub-l' : '') + '"></div>';
                }).join('');
        });
        return html + '</div>';
    }

    function render(box, nodes, ov, topo, bundled, seen) {
        const enrolled = (nodes || []).filter(n => !n.pending_enroll);
        const byId = {};
        ((ov || {}).nodes || []).forEach(o => { byId[o.id] = o; });
        const items = todo(nodes, ov, bundled);
        const links = rdmaLinks(topo);
        box.innerHTML =
            '<div class="ov-tiles">' + tiles(nodes, ov, items).map(t => '<div class="ov-tile' + (t.cls ? ' is-' + t.cls : '') + '"><span class="meta">' + esc(t.label)
                + '</span><span class="ov-val">' + esc(t.value) + '</span><span class="meta">' + esc(t.sub) + '</span></div>').join('') + '</div>'
            + '<div class="ov-main"><section class="ov-schema" aria-label="' + esc(T('schema_aria')) + '">'
            + (enrolled.length ? schemaHtml(enrolled, byId, links, (ov || {}).controller, seen) : '<p class="meta">' + esc(T('no_node')) + '</p>')
            + '<p class="meta ov-legend">' + esc(T('legend')) + ' <a href="#reseau/vue">' + esc(T('network_link')) + '</a></p></section>'
            + '<aside class="ov-side"><h3>' + esc(T('todo_title')) + '</h3>'
            + (items.length ? items.map(i => '<a class="ov-todo is-' + i.sev + '" href="' + esc(i.link) + '"><span>' + esc(i.text) + '</span></a>').join('')
                            : '<p class="meta">' + esc(T('todo_none')) + '</p>')
            + '</aside></div>';
    }

    function seenText(s) {
        s = Math.max(0, Math.round(s || 0));
        if (s < 60) return s + ' s';
        if (s < 3600) return Math.floor(s / 60) + ' min';
        if (s < 86400) return Math.floor(s / 3600) + ' h';
        return Math.floor(s / 86400) + ' j';
    }

    async function load() {
        const box = document.getElementById('nodes_overview');
        if (!box) return;
        try {
            const [nr, or, tr] = await Promise.all([fetch('/api/nodes'), fetch('/api/nodes/overview'), fetch('/api/cluster/topology').catch(() => null)]);
            const nj = await nr.json(), oj = await or.json();
            if (!nr.ok || !or.ok) throw new Error((oj && oj.error) || ('HTTP ' + (nr.ok ? or.status : nr.status)));
            let topo = null;
            try { topo = tr && tr.ok ? await tr.json() : null; } catch (_) { topo = null; }
            render(box, nj.nodes || [], oj, topo, nj.agent_bundled || '', seenText);
        } catch (e) {
            box.innerHTML = '<p style="color:var(--status-stopped-fg)">' + esc(Tf('load_err', {e: e.message})) + '</p>';
        }
    }
    function open() {
        clearInterval(timer);
        load();
        timer = setInterval(() => {
            const box = document.getElementById('nodes_overview');
            if (!document.hidden && box && box.offsetParent !== null) load();
        }, REFRESH_MS);
    }
    function close() { clearInterval(timer); timer = null; }

    window.NodesOverview = {open, close, _todo: todo, _tiles: tiles, _render: render, _rdmaLinks: rdmaLinks, _cmpVer: cmpVer};
})();
