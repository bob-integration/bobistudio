/* Fiche d'un nœud + arrêt / redémarrage confirmés (Réglages → Nœuds & Matériel → Nœuds).
 *
 * Demande de Cyril, validée sur maquette le 2026-10-30 : arrêter ou redémarrer un nœud était
 * enfoui dans les pilotes hôte et la préparation MTL — introuvable quand on en a besoin.
 * Depuis le 2026-12-06 la fiche est la PAGE du nœud, dans l'onglet Nœuds : la liste à gauche, la
 * page à droite — un en-tête, puis des ONGLETS (vue d'ensemble, aptitude, configuration, accès
 * distant, pilotes, alertes). Tout sur une page était illisible en vrai : sections de hauteurs très
 * différentes, et la configuration seule fait plusieurs écrans. L'accès distant (BMC) est rendu ici ;
 * la configuration reste le panneau de settings.html (`#nodes-list`). Un clic sur le schéma de
 * Réseau mène ici.
 * Arrêt et redémarrage mènent à UNE boîte de confirmation, qui montre ce qui sera coupé (l'antenne
 * d'abord) et ce que les gardes du serveur diraient maintenant (cf. app/node_power.py).
 *
 * ★ LA BOÎTE INFORME, LE SERVEUR DÉCIDE. Les routes de coupure rejouent les gardes : une
 * vérification vieille de trente secondes n'autorise rien. Si le serveur refuse quand même, son
 * refus est affiché, jamais avalé.
 *
 * Données : GET /api/nodes/<id>/sheet (aucune sonde du nœud), /api/alerts?node_id=, et — à
 * l'ouverture seulement, parce qu'elles exécutent un script sur l'hôte — les pilotes hôte.
 */
(function () {
    'use strict';
    const P = 'settings.node_sheet.';
    const T = (k) => window.t(P + k);
    const Tf = (k, vars) => {
        let s = T(k);
        Object.keys(vars || {}).forEach(v => { s = s.split('{' + v + '}').join(String(vars[v])); });
        return s;
    };
    const esc = (s) => window._escp(s == null ? '' : s);
    const AGENT_MACHINE = '0.30.2';          // première version d'agent qui remonte `machine`
    const REFRESH_MS = 10000;
    const CUT_SHOWN = 6;                     // lignes de « ce qui sera coupé » avant « + n autres »

    let current = null;                      // id du nœud dont la fiche est ouverte
    let timer = null;
    let lastSheet = null;

    function dur(s) {
        s = Math.max(0, Math.round(s || 0));
        if (s < 60) return s + ' s';
        if (s < 3600) { const m = Math.floor(s / 60), r = s % 60; return m + ' min' + (r ? ' ' + String(r).padStart(2, '0') : ''); }
        if (s < 86400) { const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60); return h + ' h ' + String(m).padStart(2, '0'); }
        return Tf('dur_days', {d: Math.floor(s / 86400), h: Math.floor((s % 86400) / 3600)});
    }
    function lang() { return document.documentElement.lang || undefined; }
    function dateCourte(ts) {
        return new Date(ts * 1000).toLocaleString(lang(), {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
    }
    function heure(ts, sec) {
        return new Date(ts * 1000).toLocaleTimeString(lang(), sec ? {} : {hour: '2-digit', minute: '2-digit'});
    }
    // Le libellé de l'accès distant suit le constructeur — c'est ce que l'exploitant cherche
    // sur la façade de la machine. Inconnu : le terme générique.
    function bmcLabel(vendor) {
        const v = (vendor || '').toLowerCase();
        if (/\bhp\b|hewlett|hpe/.test(v)) return 'iLO';
        if (/dell/.test(v)) return 'iDRAC';
        if (/lenovo/.test(v)) return 'XClarity';
        if (/supermicro/.test(v)) return 'IPMI';
        return 'BMC';
    }
    // Configured BMC: its label comes from the vendor chosen for it (`nodes.bmc_vendor`, the Redfish
    // paths of app/ilo.py), not from the machine's DMI vendor.
    const BMC_VENDORS = [['dell', 'iDRAC'], ['hpe', 'iLO']];
    function bmcName(b) { const v = BMC_VENDORS.find(x => x[0] === (b || {}).vendor); return v ? v[1] : 'BMC'; }

    // ─── Navigation vers les pages qui règlent ce que la fiche montre ─────────────────────────
    function goHash(h) { if (location.hash === h) window.dispatchEvent(new HashChangeEvent('hashchange')); else location.hash = h; }
    function pickHostNode(id) {
        if (!window.HostNode) return;
        HostNode.current = id;
        try { HostNode._render(); } catch (_) {}
    }
    // ─── Onglets de la page ──────────────────────────────────────────────────────────────────
    // Panels of the sheet carry `data-tab`; BMC and configuration live OUTSIDE the sheet (settings.html)
    // and are listed here by element id. A tab whose content is not on the page (no `settings.edit`:
    // no BMC, no configuration) gets no button. `ns-off` hides, never `hidden`: settings.html already
    // uses `hidden` on the removal block for « no node ».
    const TABS = ['overview', 'aptitude', 'config', 'bmc', 'drivers', 'alerts'];
    const OUTSIDE = {config: ['noeud-config'], bmc: ['noeud-bmc']};
    let tab = 'overview';
    let driversTodo = null;                  // drivers measured not in place (null: not read yet)
    let driverStates = {};                   // kind → {txt, col, todo}: shown again by Configuration
    let loaded = {};                         // tabs whose content was read for the open node
    function tabAvailable(t) { return !OUTSIDE[t] || OUTSIDE[t].some(i => !!document.getElementById(i)); }
    // Same drawing as the Settings sub-menu (`.tabs-line`, accent line under the active tab), chosen
    // on mockup 2026-12-06. A tab may carry a COUNTER saying where to look without opening it.
    function tabsHtml() {
        return '<div class="tabs-line ns-tabs" role="tablist" aria-label="' + esc(T('tabs_aria')) + '">'
            + TABS.filter(tabAvailable).map(t => '<button type="button" class="tab" role="tab" data-ns="tab" data-tab="' + t + '" data-label="'
                + esc(T('tab_' + t)) + '"><span>' + esc(T('tab_' + t)) + '</span></button>').join('') + '</div>';
    }
    // n: a number, '!' or null (no counter); level: '' | 'warn'. `data-label` (bold width reserved
    // by base.css) follows the text, counter included, or the neighbours would shift.
    function setTabCount(t, n, level) {
        const b = sheetEl() && sheetEl().querySelector('[data-ns="tab"][data-tab="' + t + '"]');
        if (!b) return;
        const label = T('tab_' + t), show = n != null && n !== 0;
        b.querySelector('span').innerHTML = esc(label) + (show ? ' <em class="ns-tab-n' + (level ? ' ' + level : '') + '">' + esc(n) + '</em>' : '');
        b.setAttribute('data-label', label + (show ? ' ' + n : ''));
    }
    // Shows tab `t` (unknown or unavailable → overview), loads what it needs the first time, and
    // tells settings.html (address, configuration panel) through `window.onNodeTab`.
    function showTab(t, quiet) {
        if (!TABS.includes(t) || !tabAvailable(t)) t = 'overview';
        tab = t;
        const el = sheetEl();
        if (!el || current == null) return;
        el.querySelectorAll('[data-ns="tab"]').forEach(b => {
            const on = b.dataset.tab === t;
            b.classList.toggle('active', on);
            b.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        el.querySelectorAll('.ns-panel').forEach(p => p.classList.toggle('ns-off', p.dataset.tab !== t));
        const body = el.querySelector('.ns-body');            // a tab shown outside the sheet: no empty band
        if (body) body.classList.toggle('ns-off', !!OUTSIDE[t]);
        Object.keys(OUTSIDE).forEach(k => OUTSIDE[k].forEach(i => {
            const x = document.getElementById(i);
            if (x) x.classList.toggle('ns-off', k !== t);
        }));
        const id = current;
        if (t === 'aptitude' && !loaded.aptitude) { loaded.aptitude = true; loadAptitude(id, false); }
        if (t === 'drivers' && !loaded.drivers) { loaded.drivers = true; loadDrivers(id); }   // normally already read at opening (counter)
        if (!quiet && typeof window.onNodeTab === 'function') window.onNodeTab(id, t);
    }
    function goIfaces(id) { pickHostNode(id); goHash('#reseau/interfaces'); if (typeof window.onHostNodeChange === 'function') window.onHostNodeChange(); }
    function goCpu(id) { pickHostNode(id); goHash('#cpu'); if (typeof window.onHostNodeChange === 'function') window.onHostNodeChange(); }
    function goBuild() { goHash('#deploiement/build'); }

    // ─── Schéma : cartes cliquables et sélection ─────────────────────────────────────────────
    function markSelected() {
        document.querySelectorAll('#cluster_topo .ns-node-card').forEach(g => {
            const on = current != null && String(current) === g.dataset.nodeId;
            g.classList.toggle('is-selected', on);
            g.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
    }
    function bindTopology() {
        const host = document.getElementById('cluster_topo');
        if (!host || host.dataset.nsBound) return;
        host.dataset.nsBound = '1';
        const pick = (e) => {
            const g = e.target.closest && e.target.closest('.ns-node-card');
            if (!g) return;
            e.preventDefault();
            goHash('#noeuds/' + parseInt(g.dataset.nodeId, 10));
        };
        host.addEventListener('click', pick);
        host.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') pick(e); });
    }

    // ─── Fiche ─────────────────────────────────────────────────────────────────────────────
    function sheetEl() { return document.getElementById('node_sheet'); }

    function open(id, t) {
        current = id;
        lastSheet = null;
        loaded = {};
        driversTodo = null;
        driverStates = {};
        if (t) tab = t;
        const el = sheetEl();
        if (!el) return;
        el.hidden = false;
        el.innerHTML = '<div class="meta ns-pad">' + esc(T('loading')) + '</div>';
        markSelected();
        clearInterval(timer);
        timer = setInterval(() => { if (!document.hidden && current === id) refresh(false); }, REFRESH_MS);
        refresh(true);
    }
    function close() {
        const was = current;
        current = null;
        clearInterval(timer);
        timer = null;
        const el = sheetEl();
        if (el) { el.hidden = true; el.innerHTML = ''; }
        if (bmcEl()) bmcEl().innerHTML = '';
        Object.keys(OUTSIDE).forEach(k => OUTSIDE[k].forEach(i => { const x = document.getElementById(i); if (x) x.classList.add('ns-off'); }));
        markSelected();
        const g = was != null && document.querySelector('#cluster_topo .ns-node-card[data-node-id="' + was + '"]');
        if (g && g.focus) g.focus();
    }

    async function refresh(first) {
        const id = current;
        let s;
        try {
            const r = await fetch('/api/nodes/' + id + '/sheet');
            s = await r.json();
            if (!r.ok || !s.ok) throw new Error(s.error || ('HTTP ' + r.status));
        } catch (e) {
            if (current === id && first) sheetEl().innerHTML = '<div class="ns-pad" style="color:var(--status-stopped-fg)">' + esc(Tf('load_err', {e: e.message})) + '</div>';
            return;
        }
        if (current !== id) return;
        lastSheet = s;
        render(s, first);
        if (first) {
            renderBmc(s);
            const b = s.bmc || {};
            setTabCount('bmc', !b.configured && !b.absent ? '!' : null, 'warn');
            if (!loaded.drivers) { loaded.drivers = true; loadDrivers(id); }   // its counter is on the tab
            showTab(tab);
        }
        loadAlerts(id);
    }

    function row(label, value) { return '<dt>' + esc(label) + '</dt><dd>' + value + '</dd>'; }
    function section(key, body, link) {
        return '<section class="ns-sec" data-sec="' + key + '"><div class="ns-sec-head"><h3>' + esc(T('sec_' + key)) + '</h3>'
            + (link || '') + '</div>' + body + '</section>';
    }
    function gauge(label, pct) {
        const na = pct == null;
        const cls = na ? ' na' : (pct >= 95 ? ' over' : (pct >= 80 ? ' warn' : ''));
        const v = na ? T('not_measured') : (Math.round(pct) + ' %');
        return '<div class="ns-load"><span class="ns-load-lab">' + esc(label) + '</span>'
            + '<span class="ctl-gauge' + cls + '" tabindex="0" role="meter" aria-label="' + esc(label) + '"'
            + (na ? '' : ' aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + Math.round(pct) + '"') + '>'
            + '<span class="ctl-gauge-fill" style="transform:scaleX(' + (na ? 0 : Math.min(1, pct / 100)) + ')"></span>'
            + '<span class="ctl-gauge-val">' + esc(v) + '</span></span>'
            + '<span class="ns-load-val">' + esc(v) + '</span></div>';
    }

    function machineHtml(s) {
        const m = s.machine || {};
        const unknown = m.reported ? '—' : '<span class="meta">' + esc(Tf('agent_old', {v: AGENT_MACHINE})) + '</span>';
        let model = unknown;
        if (m.product) model = esc(m.vendor && !m.product.toLowerCase().startsWith(m.vendor.toLowerCase().split(' ')[0]) ? m.vendor + ' ' + m.product : m.product);
        let cpu = esc(m.cpu_model || '—');
        if (m.cores && m.threads) cpu += ' · ' + esc(Tf('cores_threads', {cores: m.cores, threads: m.threads}));
        else if (m.threads) cpu += ' · ' + esc(Tf('threads_only', {threads: m.threads}));
        if (m.sockets > 1) cpu += ' · ' + esc(Tf('sockets', {n: m.sockets}));
        const ram = m.ram_mb ? esc(Tf('gib', {n: Math.round(m.ram_mb / 1024)})) : '—';
        let gpu;
        if (m.gpus && m.gpus.length) gpu = esc(m.gpus.join(', '));
        else if (m.gpu_count) gpu = esc('NVIDIA ×' + m.gpu_count);
        else gpu = m.gpus ? esc(T('none')) : unknown;
        const b = s.bmc || {};
        const edit = tabAvailable('bmc');
        const bmc = b.absent ? esc(T('bmc_absent')) + (edit ? ' · <a href="#" data-ns="tab" data-tab="bmc">' + esc(T('bmc_edit')) + '</a>' : '')
            : b.configured ? esc(bmcName(b) + ' · ' + (b.host || T('bmc_configured')))
                + (edit ? ' · <a href="#" data-ns="tab" data-tab="bmc">' + esc(T('bmc_edit')) + '</a>' : '')
            : esc(bmcLabel(m.vendor)) + ' · ' + (edit ? '<a href="#" data-ns="tab" data-tab="bmc">' + esc(T('bmc_missing')) + '</a>'
                                                      : esc(T('bmc_missing')));
        return '<dl class="ns-grid">' + row(T('model'), model) + row(T('cpu'), cpu) + row(T('memory'), ram)
            + row(T('memqos'), memQosHtml(m)) + row(T('gpu'), gpu) + row(T('bmc'), bmc) + '</dl>';
    }

    // What the CPU offers to protect a dedicated core's memory (agent ≥ 0.32.4): reserve L3 cache,
    // cap other cores' memory bandwidth. Absent = older agent; neither = not available on this CPU.
    function memQosHtml(m) {
        const q = m.memory_qos;
        if (!q) return m.reported ? '<span class="meta">' + esc(Tf('agent_old', {v: '0.32.4'})) + '</span>' : '—';
        if (!q.cache_alloc && !q.bw_limit) return esc(T('memqos_none'));
        const parts = [];
        if (q.cache_alloc) parts.push(q.l3_ways && q.l3_kb
            ? Tf('memqos_cat', {ways: q.l3_ways, mb: (q.l3_kb / q.l3_ways / 1024).toFixed(1)}) : T('memqos_cat_short'));
        parts.push(T(q.bw_limit ? 'memqos_mba' : 'memqos_no_mba'));
        return esc(parts.join(' · '));
    }

    function uptimeHtml(s) {
        const b = s.boot || {};
        const up = b.uptime_s != null ? b.uptime_s : (b.last_boot_ts ? Date.now() / 1000 - b.last_boot_ts : null);
        const bootTs = b.uptime_s != null ? Date.now() / 1000 - b.uptime_s : b.last_boot_ts;
        const booted = up != null ? esc(Tf('booted_val', {date: dateCourte(bootTs), dur: dur(up)})) : '—';
        const r = s.recovery;
        let rec;
        if (!r) rec = esc(T('rec_none'));
        else if (r.state === 'done') {
            rec = esc(Tf('rec_done', {up: r.up != null ? r.up : '?', total: r.total != null ? r.total : '?', dur: dur(r.duration_s)}));
            if (r.failed) rec += ' · <span style="color:var(--status-stopped-fg)">' + esc(Tf('rec_failed', {n: r.failed})) + '</span>';
        } else if (r.state === 'disabled') rec = recDisabled(r);
        else if (r.state === 'running') rec = esc(T('rec_running'));
        else rec = '<span style="color:var(--status-stopped-fg)">' + esc(T('rec_error')) + '</span>';
        return '<dl class="ns-grid">' + row(T('booted'), booted) + row(T('recovery'), rec) + '</dl>';
    }

    // Reprise automatique désactivée : la réparation des certificats est alors la seule reprise du
    // démarrage (cf. node_sheet.CERT_KEYS) — on dit ce qu'elle a fait, puis que le reste ne l'est pas.
    function recDisabled(r) {
        const c = r.certs;
        const off = '<span style="color:var(--status-warning-fg)">' + esc(T(c ? 'rec_disabled_short' : 'rec_disabled')) + '</span>';
        if (!c) return off;
        if (c.error) return '<span style="color:var(--status-stopped-fg)">' + esc(T('rec_certs_error')) + '</span> · ' + off;
        let t = esc(Tf('rec_certs', {n: c.repaired, total: c.broken != null ? c.broken : '?', dur: dur(c.duration_s)}));
        if (c.failed) t += ' · <span style="color:var(--status-stopped-fg)">' + esc(Tf('rec_failed', {n: c.failed})) + '</span>';
        return t + ' · ' + off;
    }
    function airText(c) {
        const a = c.air || {};
        return a.kind === 'output' ? T('dlg_air_output') : Tf('dlg_air_feeds', {name: a.output || '?'});
    }

    function loadHtml(s) {
        const l = s.load || {}, p = s.cores_pool;
        const pool = (p && p.total) ? Tf('pool', {used: p.used, total: p.total}) : T('pool_none');
        return gauge(l.cpu_scope === 'schedulable' ? T('load_cpu_shared') : T('load_cpu'), l.cpu_pct)
            + gauge(T('load_mem'), l.mem_pct) + gauge(T('load_disk'), l.disk_pct)
            + '<div class="meta ns-pool">' + esc(pool) + ' · <a href="#cpu" data-ns="cpu">' + esc(T('link_cpu')) + '</a></div>';
    }

    // Un DÉCOMPTE, pas la liste (demande de Cyril, 30/10) : le détail par image est dans
    // Déploiement → Build, à un clic. Seules comptent les images ATTENDUES sur ce nœud.
    function imagesHtml(s) {
        const imgs = Object.values(s.images || {}).filter(i => i.expected);
        if (!imgs.length) return '<span class="meta">' + esc(T('none')) + '</span>';
        if (imgs.some(i => i.unknown)) return '<span style="color:var(--status-warning-fg)">' + esc(T('img_unknown')) + '</span>';
        const n = imgs.filter(i => i.present).length;
        const col = n === imgs.length ? 'var(--status-running-fg)' : 'var(--status-stopped-fg)';
        return '<span style="color:' + col + '">' + esc(Tf('img_count', {n, total: imgs.length})) + '</span>';
    }


    function render(s, first) {
        const el = sheetEl();
        // Un rafraîchissement ne reconstruit pas la fiche : il ne remplace que les sections qui
        // bougent. Sinon le focus clavier (et la lecture d'un lecteur d'écran) sauterait toutes
        // les 10 s, et les pilotes hôte, lus une fois, s'effaceraient.
        if (!first && el.querySelector('.ns-head')) {
            el.querySelector('.ns-sub').innerHTML = subHtml(s);
            el.querySelector('.ns-head .ctl-led').classList.toggle('on', !!s.online);
            [['machine', machineHtml], ['uptime', uptimeHtml], ['load', loadHtml], ['images', imagesHtml]].forEach(([k, f]) => {
                const sec = el.querySelector('.ns-sec[data-sec="' + k + '"]');
                if (sec) sec.querySelector('.ns-sec-head').nextElementSibling.outerHTML = '<div>' + f(s) + '</div>';
            });
            const c = el.querySelector('[data-ns="containers"]');
            if (c) c.textContent = Tf('containers_link', {n: s.containers});
            return;
        }
        el.setAttribute('aria-label', Tf('aria_sheet', {name: s.name}));
        el.innerHTML =
            '<div class="ns-head">'
            + '<div class="ns-title"><span class="ctl-led' + (s.online ? ' on' : '') + '" style="--ctl-led-col:var(--status-running-fg)" aria-hidden="true"></span>'
            + '<h2 id="ns-title">' + esc(s.name) + '</h2>'
            + '<span class="badge">' + esc(s.all_in_one ? T('role_all_in_one') : T('role_node')) + '</span></div>'
            + '<div class="meta ns-sub">' + subHtml(s) + '</div>'
            + '<div class="ns-links">'
            + '<a class="btn" href="/monitoring#nodes/' + s.id + '">' + esc(T('link_monitoring')) + '</a>'
            + '<a class="btn" href="#reseau/interfaces" data-ns="ifaces">' + esc(T('link_ifaces')) + '</a>'
            + '<span class="ns-links-gap"></span>'
            + '<button type="button" class="btn btn-orange" data-ns="reboot">' + esc(T('reboot_btn')) + '</button>'
            + '<button type="button" class="btn btn-red" data-ns="poweroff">' + esc(T('poweroff_btn')) + '</button></div>'
            + '</div>'
            + tabsHtml()
            + '<div class="ns-body">'
            + '<div class="ns-panel ns-panel--cards" data-tab="overview" role="tabpanel">'
            + section('machine', '<div>' + machineHtml(s) + '</div>')
            + section('uptime', '<div>' + uptimeHtml(s) + '</div>')
            + section('load', '<div>' + loadHtml(s) + '</div>')
            + section('containers', '', '<a href="/monitoring#nodes/' + s.id + '" data-ns="containers">' + esc(Tf('containers_link', {n: s.containers})) + '</a>')
            + section('images', '<div>' + imagesHtml(s) + '</div>', '<a href="#deploiement/build" data-ns="build">' + esc(T('link_build')) + '</a>')
            + section('recent', '<div class="ns-recent meta">' + esc(T('reading')) + '</div>',
                      '<a href="#" data-ns="tab" data-tab="alerts">' + esc(T('all_alerts')) + '</a>')
            + '</div>'
            + '<div class="ns-panel ns-panel--narrow" data-tab="aptitude" role="tabpanel">'
            + section('aptitude', '<div class="ns-aptitude meta">' + esc(T('reading')) + '</div>') + '</div>'
            + '<div class="ns-panel ns-panel--narrow" data-tab="drivers" role="tabpanel">'
            + section('drivers', '<div class="ns-drivers meta">' + esc(T('reading')) + '</div>') + '</div>'
            + '<div class="ns-panel ns-panel--narrow" data-tab="alerts" role="tabpanel">'
            + section('alerts', '<div class="ns-alerts meta">' + esc(T('reading')) + '</div>',
                      '<a href="/monitoring#logs">' + esc(T('link_alerts')) + '</a>') + '</div>'
            + '</div>';
    }
    function subHtml(s) {
        const parts = [s.host].concat(s.capabilities || []);
        let seen = s.online ? T('online') : T('offline');
        if (s.last_seen_s != null) seen += ', ' + Tf('seen', {age: dur(s.last_seen_s)});
        if (s.agent_version) parts.push(Tf('agent', {v: s.agent_version}));
        return esc(parts.filter(Boolean).join(' · ')) + ' · ' + esc(seen);
    }

    // The overview shows the RECENT_SHOWN latest (two lines each); the Alertes tab, up to ALERTS_SHOWN.
    const RECENT_SHOWN = 3, ALERTS_SHOWN = 30;
    async function loadAlerts(id) {
        let rows = [];
        try { rows = await (await fetch('/api/alerts?node_id=' + id + '&limit=' + ALERTS_SHOWN)).json(); } catch (_) { return; }
        if (current !== id || !sheetEl()) return;
        const line = (a, long) => {
            const ts = Date.parse(a.timestamp);
            const col = a.niveau === 'error' ? 'var(--status-stopped-fg)' : a.niveau === 'warning' ? 'var(--status-warning-fg)' : 'var(--text-muted)';
            const when = isNaN(ts) ? '' : (long ? dateCourte(ts / 1000) : heure(ts / 1000));
            return '<div><span style="color:' + col + ';font-variant-numeric:tabular-nums">' + esc(when) + '</span> · ' + esc(a.message) + '</div>';
        };
        const day = Date.now() - 86400000;
        setTabCount('alerts', rows.filter(a => (a.niveau === 'warning' || a.niveau === 'error') && Date.parse(a.timestamp) >= day).length,
                    rows.some(a => a.niveau === 'error' && Date.parse(a.timestamp) >= day) ? 'bad' : '');
        [['.ns-recent', rows.slice(0, RECENT_SHOWN), false], ['.ns-alerts', rows, true]].forEach(([sel, list, long]) => {
            const box = sheetEl().querySelector(sel);
            if (!box) return;
            box.classList.toggle('meta', !list.length);
            box.innerHTML = list.length ? list.map(a => line(a, long)).join('') : esc(T('none'));
        });
    }

    // Pilotes hôte : la sonde exécute le script du pilote sur l'hôte (quelques secondes) → lue une
    // fois à l'ouverture. Réservée à `settings.edit` (403 sinon) : la section disparaît alors.
    async function loadDrivers(id) {
        const box = () => current === id && sheetEl().querySelector('.ns-drivers');
        let kinds;
        try {
            const r = await fetch('/api/nodes/' + id + '/host-drivers');
            if (r.status === 403) {   // the tab goes with its content
                const b = box(); if (b) b.closest('.ns-panel').remove();
                const btn = sheetEl() && sheetEl().querySelector('[data-ns="tab"][data-tab="drivers"]'); if (btn) btn.remove();
                showTab('overview');
                return;
            }
            kinds = ((await r.json()).kinds || []);
        } catch (_) { kinds = null; }
        if (!box()) return;
        if (!kinds) { box().textContent = T('drivers_err'); return; }
        // A driver tied to a card is only probed where the card is DECLARED (capability), as in the
        // configuration tab (`_hdVisible`): « Pilote absent » on a node without DeckLink is noise.
        kinds = kinds.filter(k => driverShown(typeof k === 'string' ? k : k.kind, lastSheet));
        if (!kinds.length) { box().textContent = T('none'); return; }
        const H = 'settings.hostdrv.';
        box().innerHTML = '<dl class="ns-grid ns-grid--right">' + kinds.map(k => {
            const kind = typeof k === 'string' ? k : k.kind;
            return '<dt>' + esc(window.t(H + kind + '.title')) + '</dt><dd data-kind="' + esc(kind) + '"><span>' + esc(T('reading')) + '</span></dd>';
        }).join('') + '</dl>';
        box().classList.remove('meta');
        let pending = kinds.length, todo = 0;
        kinds.forEach(async (k) => {
            const kind = typeof k === 'string' ? k : k.kind;
            let txt = T('drivers_err'), col = 'var(--status-stopped-fg)', known = false;
            try {
                const j = await (await fetch('/api/nodes/' + id + '/host-drivers/' + kind + '/state')).json();
                if (j.ok !== false && j.plan) {
                    const v = (j.plan.params || {}).version;
                    txt = (v ? v + ' · ' : '') + window.t(H + kind + '.status.' + j.plan.status);
                    col = j.plan.status === 'ok' ? 'var(--status-running-fg)' : j.plan.status === 'refused' ? 'var(--status-stopped-fg)' : 'var(--status-warning-fg)';
                    known = true;
                }
            } catch (_) { /* reste « illisible » */ }
            // Counted only when MEASURED not in place: a state the node did not answer says nothing.
            const notInPlace = known && col !== 'var(--status-running-fg)';
            if (notInPlace) todo++;
            driverStates[kind] = {txt, col, todo: notInPlace};
            if (--pending === 0 && current === id) {
                setTabCount('drivers', todo, 'warn');
                driversTodo = todo;
                if (typeof window.onNodeDrivers === 'function') window.onNodeDrivers(id, todo);   // Configuration's state line
            }
            const b = box();
            const dd = b && b.querySelector('dd[data-kind="' + kind + '"]');
            if (!dd) return;
            dd.firstChild.textContent = txt;
            dd.firstChild.style.color = col;
            // Not in place: say WHERE it is done, one click away (its box in the Configuration tab).
            if (notInPlace) {
                dd.insertAdjacentHTML('beforeend', ' <a href="#" class="ns-drv-fix" data-ns="drvfix" data-kind="' + esc(kind) + '">' + esc(T('drv_fix')) + '</a>');
            }
        });
    }

    const DRIVER_CAP = {blackmagic: 'decklink', nvidia: 'gpu'};
    function driverShown(kind, s) {
        const cap = DRIVER_CAP[kind];
        if (!cap) return true;                               // kernel, interrupts: every node
        const caps = (s && s.capabilities) || [];
        return caps.includes(cap) || (kind === 'nvidia' && !!((s && s.machine) || {}).gpu_count);
    }
    // « Régler » : the Configuration tab, then the driver's box, opened (never toggled shut). The
    // card is rendered asynchronously by settings.html: wait for the box, bounded.
    function goDriver(id, kind) {
        showTab('config');
        if (typeof window.cfgSection === 'function') window.cfgSection(id, 'pilotes');
        let n = 0;
        const t = setInterval(() => {
            const box = document.getElementById('hostdrv_' + kind + '_' + id);
            if (box || ++n > 40) {
                clearInterval(t);
                if (!box) return;
                if (box.style.display !== 'block' && typeof window.hostDrvToggle === 'function') window.hostDrvToggle(id, kind);
                box.scrollIntoView({block: 'center', behavior: 'smooth'});
            }
        }, 100);
    }

    // Real-time aptitude (app/node_aptitude.py): read from the base; « Mesurer » probes the node
    // (a few seconds, one second of work on ONE shared core — never a dedicated one).
    const APT_COL = { ok: 'var(--status-running-fg)', warn: 'var(--status-warning-fg)',
                      bad: 'var(--status-stopped-fg)', unknown: 'var(--text-muted)' };
    function aptValue(l) {
        if (l.level === 'unknown') return T('apt_unknown');
        switch (l.key) {
        case 'kernel': return Tf(l.rt ? 'apt_kernel_rt' : (l.reason === 'decklink' ? 'apt_kernel_decklink' : 'apt_kernel_normal'), {v: l.value});
        case 'freq': return Tf(l.burst ? 'apt_freq_v2' : 'apt_freq_v', {v: l.value, full: l.full, burst: l.burst, nominal: l.nominal, pct: l.pct});
        case 'governor': return l.total ? Tf('apt_governor_v', {n: l.value, total: l.total}) : T('apt_governor_none');
        case 'ht': return l.value ? Tf('apt_ht_v', {n: l.value}) : T('apt_ht_ok');
        case 'rt': return l.value === -1 ? T('apt_rt_none') : Tf('apt_rt_v', {pct: Math.round(l.value / 10000)});
        case 'irq': return l.value ? Tf('apt_irq_v', {n: l.value, names: (l.names || []).join(', ')})
            + ((l.managed || []).length ? ' — ' + Tf('apt_irq_managed', {names: l.managed.join(', ')}) : '') : T('apt_irq_ok');
        case 'membw': return Tf('apt_membw_v', {v: l.value, ratio: l.ratio == null ? '—' : l.ratio});
        default: return String(l.value == null ? '' : l.value);
        }
    }
    function aptitudeHtml(sh, id) {
        const btn = '<button type="button" class="ctl-push" data-ns="apt-measure">' + esc(T('apt_measure')) + '</button>';
        if (!sh) return '<p class="meta">' + esc(T('apt_never')) + '</p>' + btn;
        const v = '<p><b style="color:' + (sh.verdict === 'unfit' ? APT_COL.bad : sh.verdict === 'fit' ? APT_COL.ok : APT_COL.warn) + '">'
            + esc(T('apt_verdict_' + sh.verdict)) + '</b> <span class="meta">' + esc(Tf('apt_measured', {t: dateCourte(sh.ts)})) + '</span></p>';
        return v + '<dl class="ns-grid ns-grid--right">' + (sh.lines || []).map(l =>
            '<dt>' + esc(T('apt_' + l.key)) + '</dt><dd style="color:' + (APT_COL[l.level] || '') + '">' + esc(aptValue(l))
            + (l.action ? '<div class="meta">' + esc(Tf('apt_action_' + l.action, {cmdline: (l.cmdline || []).join(' ') || '—'})) + aptFixLink(l.action) + '</div>' : '')
            + (l.action === 'irq_managed' && l.fixable
                ? '<div><button type="button" class="ctl-push" data-ns="apt-irq-fix">' + esc(T('apt_irq_fix')) + '</button> <span class="meta" data-ns="apt-irq-msg" role="status"></span></div>' : '')
            + '</dd>').join('')
            + '</dl>' + btn;
    }
    // Where each aptitude problem is fixed (requested 2026-12-06: « plein d'infos, mais il manque des
    // liens »). Only where a screen really does it: the RT kernel and managed IRQs have their host
    // driver, HT siblings the Cores section, the frequency set in the BIOS the BMC console, governor
    // and stray IRQs the host preparation — which exists on 2110 nodes only —, memory bandwidth the
    // node's Monitoring. `rt_runtime` has no screen: no link rather than one that leads nowhere.
    const APT_FIX = {
        rt_kernel: {driver: 'rt_kernel'}, irq_managed: {driver: 'irq_managed'},
        ht: {config: 'ndcores_'}, governor: {config: 'io_', io2110: true}, irq: {config: 'io_', io2110: true},
        bios: {bmc: true}, membw: {monitoring: true},
    };
    function aptFixLink(action) {
        const f = APT_FIX[action];
        if (!f) return '';
        const s = lastSheet || {};
        if (f.io2110 && !(s.capabilities || []).includes('io2110')) return '';
        // BIOS without a BMC entered: the way there is to enter it first; a declared « no BMC » means
        // going to the machine, and no screen helps with that.
        if (f.bmc && (s.bmc || {}).absent) return '';
        if ((f.driver || f.config || f.bmc) && !tabAvailable(f.bmc ? 'bmc' : 'config')) return '';
        const label = f.bmc ? T((s.bmc || {}).configured ? 'apt_fix_bios' : 'apt_fix_bios_nobmc') : f.monitoring ? T('apt_fix_membw') : T('drv_fix');
        if (f.monitoring) return ' <a href="/monitoring#nodes/' + esc(s.id) + '">' + esc(label) + '</a>';
        return ' <a href="#" data-ns="aptfix" data-action="' + esc(action) + '">' + esc(label) + '</a>';
    }
    // Opens the Configuration tab and brings the element whose id starts with `prefix` + node id
    // into view (rendered asynchronously by settings.html: wait for it, bounded).
    function goConfigTarget(id, elId) {
        showTab('config');
        if (typeof window.cfgSection === 'function') window.cfgSection(id, /^ndcores_/.test(elId) ? 'coeurs' : /^io_/.test(elId) ? 'io2110' : 'reseau');
        let n = 0;
        const t = setInterval(() => {
            const el = document.getElementById(elId);
            if (el || ++n > 60) { clearInterval(t); if (el) el.scrollIntoView({block: 'center', behavior: 'smooth'}); }
        }, 100);
    }
    function goAptFix(id, action) {
        const f = APT_FIX[action] || {};
        if (f.driver) goDriver(id, f.driver);
        else if (f.bmc) showTab('bmc');
        else if (f.config === 'ndcores_') goConfigTarget(id, 'ndcores_' + id);
        else if (f.config === 'io_') goConfigTarget(id, 'io_' + id + '_huge');
    }

    // Kernel-managed IRQs: the host driver `irq_managed` (NODE_AGENT.md §4.6) puts the boot parameter
    // on the node's boot line. It never reboots: the outcome says a reboot is still REQUIRED, and the
    // drivers section of the sheet (and the node card) shows it pending. Pure, tested on its own
    // (tests/verif_irq_managed_ui.js): finished job → label key.
    function irqFixOutcome(job) {
        if (!job || job.status === 'running' || job.status === 'none') return 'apt_irq_fix_running';
        if (job.pending === 'reboot' || job.rc === 10) return 'apt_irq_fix_done';
        if (job.status === 'done' && job.rc === 0) return 'apt_irq_fix_nothing';
        return 'apt_irq_fix_failed';
    }
    async function fixManagedIrq(id, line, btn, msg) {
        const say = (txt, col) => { msg.textContent = txt; msg.style.color = col || ''; };
        const cmdline = (line.cmdline || []).join(' ') || '—';
        const go = window.mxlConfirm
            ? await window.mxlConfirm({title: T('apt_irq_fix_title'), message: Tf('apt_irq_fix_confirm', {cmdline}),
                                       confirmLabel: T('apt_irq_fix_go'), cancelLabel: T('cancel')})
            : window.confirm(Tf('apt_irq_fix_confirm', {cmdline}));
        if (!go) return;
        btn.disabled = true;
        say(T('apt_irq_fix_running'));
        const base = '/api/nodes/' + id + '/host-drivers/irq_managed/';
        try {
            const r = await fetch(base + 'run', {method: 'POST'});
            if (r.status === 403) { say(T('apt_irq_fix_denied'), APT_COL.bad); btn.disabled = false; return; }
            const j = await r.json();
            if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
            let job = j.job || {status: 'running'};
            for (let i = 0; i < 90 && (!job.status || job.status === 'running'); i++) {
                await new Promise(res => setTimeout(res, 2000));
                const jj = await (await fetch(base + 'job?offset=0')).json();
                job = jj.job || job;
            }
            const k = irqFixOutcome(job);
            say(k === 'apt_irq_fix_failed' ? Tf(k, {rc: job.rc == null ? '?' : job.rc}) : T(k),
                k === 'apt_irq_fix_failed' ? APT_COL.bad : k === 'apt_irq_fix_done' ? APT_COL.warn : '');
            if (k === 'apt_irq_fix_failed') btn.disabled = false;
        } catch (e) { say(Tf('load_err', {e: e.message}), APT_COL.bad); btn.disabled = false; }
        loadDrivers(id);
    }
    async function loadAptitude(id, measure) {
        const box = () => current === id && sheetEl().querySelector('.ns-aptitude');
        if (measure && box()) { const b = box().querySelector('[data-ns="apt-measure"]'); if (b) { b.disabled = true; b.textContent = T('apt_measuring'); } }
        let j = null;
        try {
            const r = await fetch('/api/nodes/' + id + '/aptitude' + (measure ? '/measure' : ''), measure ? {method: 'POST'} : {});
            j = await r.json();
            if (!r.ok || !j.ok) throw new Error(j.error || ('HTTP ' + r.status));
        } catch (e) { if (box()) box().innerHTML = '<span style="color:var(--status-stopped-fg)">' + esc(Tf('load_err', {e: e.message})) + '</span>'; return; }
        const b = box();
        if (!b) return;
        b.classList.remove('meta');
        b.innerHTML = aptitudeHtml(j.sheet, id);
        const m = b.querySelector('[data-ns="apt-measure"]');
        if (m) m.onclick = () => loadAptitude(id, true);
        const fx = b.querySelector('[data-ns="apt-irq-fix"]');
        const irqLine = ((j.sheet || {}).lines || []).find(l => l.key === 'irq');
        if (fx && irqLine) fx.onclick = () => fixManagedIrq(id, irqLine, fx, fx.parentNode.querySelector('[data-ns="apt-irq-msg"]'));
    }

    // ─── Accès distant (BMC) ───────────────────────────────────────────────────────────────
    // Before 2026-12-06 the BMC could only be entered while ENROLLING a node: once enrolled, no
    // screen showed it, and the vendor (iDRAC or iLO) could not be chosen anywhere. The form writes
    // through POST /api/nodes/<id>/ilo; the password never comes back to the browser, an empty
    // field keeps the stored one. Rendered once per opening: the 10 s refresh would wipe a typing.
    function bmcEl() { return document.getElementById('noeud-bmc'); }
    // Third choice « none »: the operator DECLARES the machine has no BMC — the « BMC non renseigné »
    // warning goes away (decided 2026-12-06: warn by default, but let it be dismissed for good).
    const BMC_CHOICES = BMC_VENDORS.map(v => v[0]).concat(['none']);
    function bmcFormHtml(b) {
        b = b || {};
        const vendor = b.absent ? 'none' : (BMC_VENDORS.some(v => v[0] === b.vendor) ? b.vendor : 'hpe');
        const i = BMC_CHOICES.indexOf(vendor), none = vendor === 'none';
        const state = b.absent ? esc(T('bmc_absent_state')) : b.configured ? esc(bmcName(b) + ' · ' + b.host) : esc(T('bmc_none_hint'));
        const off = none ? ' ns-off' : '';
        return '<div class="ns-sec-head"><h3>' + esc(T('sec_bmc')) + '</h3></div>'
            + '<p class="meta" data-bmc="state">' + state + '</p>'
            + '<div class="ctl-segtabs ns-bmc-vendor" role="radiogroup" aria-label="' + esc(T('bmc_vendor')) + '" style="--n:' + BMC_CHOICES.length + ';--i:' + i + '">'
            + '<span class="ctl-segtabs-ind" aria-hidden="true"></span>'
            + BMC_CHOICES.map(v => '<button type="button" class="ctl-segtab' + (v === vendor ? ' on' : '') + '" role="radio" aria-checked="'
                + (v === vendor) + '" data-bmc="vendor" data-v="' + v + '">' + esc(T('bmc_vendor_' + v)) + '</button>').join('')
            + '</div>'
            + '<div class="ns-bmc-grid' + off + '" data-bmc-creds>'
            + '<label>' + esc(T('bmc_host')) + '<input class="ctl-input" data-bmc="host" autocomplete="off" spellcheck="false" value="' + esc(b.host || '') + '" placeholder="192.0.2.50"></label>'
            + '<label>' + esc(T('bmc_user')) + '<input class="ctl-input" data-bmc="user" autocomplete="off" spellcheck="false" value="' + esc(b.user || '') + '" placeholder="' + (vendor === 'dell' ? 'root' : 'Administrator') + '"></label>'
            + '<label class="ns-bmc-wide">' + esc(T('bmc_password')) + '<input class="ctl-input" data-bmc="password" type="password" autocomplete="new-password"'
            + (b.has_password ? ' placeholder="' + esc(T('bmc_password_kept')) + '"' : '') + '></label></div>'
            + '<div class="ns-bmc-btns">'
            + '<button type="button" class="btn btn-blue" data-bmc="save">' + esc(T('bmc_save')) + '</button>'
            + '<button type="button" class="btn' + off + '" data-bmc="test" data-bmc-creds>' + esc(T('bmc_test')) + '</button>'
            + '<button type="button" class="btn' + off + '" data-bmc="console" data-bmc-creds>' + esc(T('bmc_console')) + '</button>'
            + ((b.configured || b.absent) ? '<button type="button" class="btn btn-red ns-bmc-clear" data-bmc="clear">' + esc(T('bmc_clear')) + '</button>' : '')
            + '</div><p class="ns-bmc-result" role="status" aria-live="polite"></p>';
    }
    function renderBmc(s) {
        const el = bmcEl();
        if (el) el.innerHTML = bmcFormHtml(s.bmc);
    }
    function bmcForm() {
        const el = bmcEl(), q = (k) => el.querySelector('[data-bmc="' + k + '"]');
        const on = el.querySelector('[data-bmc="vendor"].on');
        return {ilo_host: q('host').value.trim(), ilo_user: q('user').value.trim(),
                ilo_password: q('password').value, bmc_vendor: on ? on.dataset.v : 'hpe'};
    }
    function bmcSay(txt, col) {
        const out = bmcEl() && bmcEl().querySelector('.ns-bmc-result');
        if (out) { out.textContent = txt; out.style.color = col || ''; }
    }
    async function bmcPost(id, body) {
        const r = await fetch('/api/nodes/' + id + '/ilo', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
    }
    // After a write: the sheet is read again so its machine line and the form say what is STORED.
    async function bmcReload(id, txt, col) {
        try {
            const s = await (await fetch('/api/nodes/' + id + '/sheet')).json();
            if (current !== id || !s.ok) return;
            lastSheet = s;
            render(s, false);
            renderBmc(s);
        } catch (_) { /* the message below still says what happened */ }
        bmcSay(txt, col);
    }
    async function bmcAction(id, what, btn) {
        if (what === 'vendor') {
            const box = btn.parentNode;
            box.querySelectorAll('[data-bmc="vendor"]').forEach((b, i) => {
                const on = b === btn;
                b.classList.toggle('on', on);
                b.setAttribute('aria-checked', on ? 'true' : 'false');
                if (on) box.style.setProperty('--i', i);
            });
            const none = btn.dataset.v === 'none';
            bmcEl().querySelectorAll('[data-bmc-creds]').forEach(x => x.classList.toggle('ns-off', none));
            return;
        }
        if (what === 'console') {
            const host = bmcForm().ilo_host.replace(/^https?:\/\//, '').replace(/\/.*$/, '');
            if (!host) { bmcSay(T('bmc_need_host'), APT_COL.bad); return; }
            // iLO: its HTML5 console page; iDRAC: its home page (the console opens from there).
            const path = bmcForm().bmc_vendor === 'hpe' ? '/irc.html' : '/';
            const w = window.open('https://' + host + path, 'bobi_bmc_console_' + host, 'width=1100,height=760,resizable=yes,scrollbars=yes');
            if (!w) bmcSay(T('bmc_popup_blocked'), APT_COL.warn);
            return;
        }
        const f = bmcForm();
        if (what === 'save' && f.bmc_vendor === 'none') {
            btn.disabled = true;
            try { await bmcPost(id, {bmc_vendor: 'none'}); await bmcReload(id, T('bmc_saved'), APT_COL.ok); }
            catch (e) { bmcSay('✕ ' + Tf('load_err', {e: e.message}), APT_COL.bad); }
            finally { if (document.body.contains(btn)) btn.disabled = false; }
            return;
        }
        if ((what === 'save' || what === 'test') && !(f.ilo_host && f.ilo_user)) { bmcSay(T('bmc_need_host'), APT_COL.bad); return; }
        btn.disabled = true;
        try {
            if (what === 'clear') {
                const go = window.mxlConfirm
                    ? await window.mxlConfirm({title: T('bmc_clear_title'), message: T('bmc_clear_confirm'),
                                               confirmLabel: T('bmc_clear'), cancelLabel: T('cancel')})
                    : window.confirm(T('bmc_clear_confirm'));
                if (!go) return;
                await bmcPost(id, {clear: true});
                await bmcReload(id, T('bmc_cleared'), APT_COL.ok);
                return;
            }
            // « Tester » tests what is on screen: it saves first, like the enrolment panel.
            bmcSay(T(what === 'test' ? 'bmc_testing' : 'bmc_saving'));
            await bmcPost(id, f);
            if (what === 'save') { await bmcReload(id, T('bmc_saved'), APT_COL.ok); return; }
            const r = await fetch('/api/nodes/' + id + '/ilo/test', {method: 'POST'});
            const j = await r.json().catch(() => ({}));
            await bmcReload(id, (j.ok ? '✓ ' : '✕ ') + (j.msg || j.error || ('HTTP ' + r.status)), j.ok ? APT_COL.ok : APT_COL.bad);
        } catch (e) {
            bmcSay('✕ ' + Tf('load_err', {e: e.message}), APT_COL.bad);
        } finally {
            if (document.body.contains(btn)) btn.disabled = false;
        }
    }

    // ─── Boîte de confirmation ─────────────────────────────────────────────────────────────
    // Construite ici plutôt qu'avec `mxlConfirm` : celle-ci ne sait pas débloquer son bouton sur
    // une SAISIE (exigée pour l'arrêt), et son piège de focus ne connaît que ses deux boutons.
    // Mêmes classes (`modal-overlay` / `modal-card`) : même apparence que toutes les boîtes.
    function busyText(b) {
        return (b || []).map(x => {
            if (x.kind === 'host_driver') return Tf('busy_host_driver', {d: window.t('settings.hostdrv.' + x.detail + '.title')});
            return Tf('busy_' + x.kind, {d: x.detail || ''});
        }).join(', ');
    }
    // La DÉCISION de la boîte, sans DOM (testée seule : tests/verif_fiche_noeud_ui.js).
    //   · sonde muette → rien n'est permis (on ne coupe pas à l'aveugle) ;
    //   · installation en cours → rien n'est permis, `force` n'y change rien (le serveur non plus) ;
    //   · processus en D → redémarrage FORCÉ seulement ; arrêt impossible ;
    //   · l'arrêt exige en plus la saisie du nom.
    function verdict(c, action) {
        if (!c || !c.probe_ok) return {allowed: false, force: false, needName: false};
        const blocked = (c.blocked || []).length > 0, busy = (c.busy || []).length > 0;
        const allowed = !busy && !(blocked && action === 'poweroff');
        return {allowed, force: allowed && action === 'reboot' && blocked, needName: allowed && action === 'poweroff'};
    }
    function nameMatches(typed, name) { return String(typed || '').trim() === String(name == null ? '' : name); }
    function blockedList(b) { return (b || []).slice(0, 4).map(p => p.comm + (p.wchan ? '/' + p.wchan : '')).join(', '); }

    function confirmPower(id, action) {
        const prevFocus = document.activeElement;
        const ov = document.createElement('div');
        ov.className = 'modal-overlay';
        ov.style.display = 'flex';
        ov.innerHTML = '<div class="modal-card ns-dlg" role="dialog" aria-modal="true" aria-labelledby="ns-dlg-t" aria-describedby="ns-dlg-b">'
            + '<h3 id="ns-dlg-t"></h3><div id="ns-dlg-b" class="ns-dlg-body"><p class="meta">' + esc(T('dlg_checking')) + '</p></div>'
            + '<p class="ns-dlg-result" role="status" aria-live="polite"></p>'
            + '<div class="flex-row ns-dlg-btns"><button type="button" class="btn" data-act="cancel">' + esc(T('cancel')) + '</button>'
            + '<button type="button" class="btn ' + (action === 'poweroff' ? 'btn-red' : 'btn-orange') + '" data-act="ok" disabled>'
            + esc(T(action === 'poweroff' ? 'do_poweroff' : 'do_reboot')) + '</button></div></div>';
        document.body.appendChild(ov);
        const card = ov.querySelector('.modal-card');
        const okBtn = ov.querySelector('[data-act=ok]'), cancelBtn = ov.querySelector('[data-act=cancel]');
        let check = null, sent = false, v = verdict(null, action), nameOk = false;
        const setOk = () => { okBtn.disabled = sent || !v.allowed || (v.needName && !nameOk); };
        const shut = () => { document.removeEventListener('keydown', onKey, true); ov.remove(); if (prevFocus && prevFocus.focus) prevFocus.focus(); };
        function onKey(e) {
            if (e.key === 'Escape') { e.preventDefault(); shut(); return; }
            if (e.key !== 'Tab') return;
            const f = Array.from(card.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href]'));
            if (!f.length) return;
            const i = f.indexOf(document.activeElement);
            e.preventDefault();
            f[e.shiftKey ? (i <= 0 ? f.length - 1 : i - 1) : (i === f.length - 1 ? 0 : i + 1)].focus();
        }
        document.addEventListener('keydown', onKey, true);
        ov.addEventListener('mousedown', e => { if (e.target === ov) shut(); });
        cancelBtn.addEventListener('click', shut);
        cancelBtn.focus();

        okBtn.addEventListener('click', async () => {
            if (okBtn.disabled) return;
            sent = true; setOk();
            const out = ov.querySelector('.ns-dlg-result');
            const force = v.force;
            let j;
            try {
                const r = action === 'poweroff'
                    ? await fetch('/api/nodes/' + id + '/host-poweroff', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({confirm: true})})
                    : await fetch('/api/mtl/reboot?node_id=' + id, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({confirm: true, force})});
                j = await r.json();
            } catch (e) {
                // Le nœud porteur de l'orchestrateur peut couper la réponse elle-même : ce n'est
                // pas un échec, c'est le geste qui aboutit.
                j = check && check.all_in_one ? {ok: true} : {ok: false, error: String(e)};
            }
            if (j.ok) {
                out.style.color = 'var(--status-running-fg)';
                out.textContent = '✓ ' + T(action === 'poweroff' ? 'sent_poweroff' : (force || j.mode === 'sysrq' ? 'sent_reboot_force' : 'sent_reboot'))
                    + (check.all_in_one ? ' ' + T('sent_ctrl') : '');
            } else {
                out.style.color = 'var(--status-stopped-fg)';
                const e = j.error === 'probe_failed' ? T('chk_probe_failed')
                    : j.error === 'node_busy' ? Tf('chk_busy', {list: busyText(j.busy)})
                    : j.error === 'blocked_processes' ? Tf(action === 'poweroff' ? 'chk_d_poweroff' : 'chk_d_reboot', {n: (j.blocked || []).length, list: blockedList(j.blocked)})
                    : (j.msg || j.detail || j.error || '?');
                out.textContent = '✕ ' + Tf('refused', {e});
            }
            cancelBtn.textContent = T('done_close');
            okBtn.hidden = true;
            cancelBtn.focus();
        });

        (async () => {
            try {
                const r = await fetch('/api/nodes/' + id + '/power-check');
                check = await r.json();
                if (!r.ok || !check.ok) throw new Error(check.error || ('HTTP ' + r.status));
            } catch (e) {
                ov.querySelector('#ns-dlg-b').innerHTML = '<p style="color:var(--status-stopped-fg)">✕ ' + esc(Tf('load_err', {e: e.message})) + '</p>';
                return;
            }
            if (!document.body.contains(ov)) return;
            ov.querySelector('#ns-dlg-t').textContent = Tf(action === 'poweroff' ? 'dlg_poweroff_title' : 'dlg_reboot_title', {name: check.name});
            let html = '';
            if (check.all_in_one || (action === 'poweroff' && !check.bmc_configured)) {
                html += '<div class="ns-danger">';
                if (check.all_in_one) html += '<strong>' + esc(T('dlg_ctrl_head')) + '</strong> ' + esc(T(action === 'poweroff' ? 'dlg_ctrl_poweroff' : 'dlg_ctrl_reboot'));
                if (action === 'poweroff' && !check.bmc_configured) html += (check.all_in_one ? ' ' : '') + esc(T('dlg_no_bmc'));
                html += '</div>';
            }
            const cs = check.containers || [];
            html += '<div class="ns-cut"><div class="ns-cut-head">' + esc(cs.length ? Tf('dlg_cut', {n: cs.length}) : T('dlg_cut_none')) + '</div>'
                + cs.slice(0, CUT_SHOWN).map(c => '<div class="ns-cut-row"><span>' + esc(c.hostname || ('#' + c.vmid)) + '</span>'
                    + (c.onair ? '<span class="ns-onair">' + esc(airText(c)) + '</span>'
                       : '<span class="meta">' + esc(c.status === 'running' ? (c.type || '') : T('dlg_stopped')) + '</span>') + '</div>').join('')
                + (cs.length > CUT_SHOWN ? '<div class="meta">' + esc(Tf('dlg_more', {n: cs.length - CUT_SHOWN})) + '</div>' : '') + '</div>';
            // Les gardes : chacune dit son verdict, en clair — vert, ou la raison exacte.
            const ok = (txt) => '<li><span class="ns-ok" aria-hidden="true">✓</span> ' + esc(txt) + '</li>';
            const ko = (txt) => '<li class="ns-ko"><span aria-hidden="true">✕</span> ' + esc(txt) + '</li>';
            const warn = (txt) => '<li class="ns-warn-li"><span aria-hidden="true">⚠</span> ' + esc(txt) + '</li>';
            v = verdict(check, action);
            let checks = '';
            if (!check.probe_ok) checks += ko(T('chk_probe_failed'));
            else {
                const b = check.blocked || [];
                if (!b.length) checks += ok(Tf('chk_d_ok', {time: heure(check.checked_at, true)}));
                else if (action === 'reboot') checks += warn(Tf('chk_d_reboot', {n: b.length, list: blockedList(b)}));
                else checks += ko(Tf('chk_d_poweroff', {n: b.length, list: blockedList(b)}));
                if ((check.busy || []).length) checks += ko(Tf('chk_busy', {list: busyText(check.busy)}));
                else checks += ok(T('chk_busy_ok'));
            }
            if (v.force) okBtn.textContent = T('do_reboot_force');
            html += '<ul class="ns-checks">' + checks + '</ul>';
            if (v.needName) {
                html += '<label class="ns-type" for="ns-type-in">' + esc(Tf('type_name', {name: check.name})) + '</label>'
                    + '<input id="ns-type-in" type="text" autocomplete="off" spellcheck="false" placeholder="' + esc(check.name) + '">';
            }
            ov.querySelector('#ns-dlg-b').innerHTML = html;
            const inp = ov.querySelector('#ns-type-in');
            if (inp) {
                inp.addEventListener('input', () => { nameOk = nameMatches(inp.value, check.name); setOk(); });
                inp.addEventListener('keydown', e => { if (e.key === 'Enter' && !okBtn.disabled) okBtn.click(); });
                inp.focus();
            }
            setOk();
        })();
    }

    // ─── Clics délégués dans la fiche ──────────────────────────────────────────────────────
    document.addEventListener('click', (e) => {
        const a = e.target.closest && e.target.closest('#node_sheet [data-ns]');
        if (!a || current == null) return;
        const what = a.dataset.ns, id = current;
        if (what === 'tab') { e.preventDefault(); showTab(a.dataset.tab); }
        else if (what === 'drvfix') { e.preventDefault(); goDriver(id, a.dataset.kind); }
        else if (what === 'aptfix') { e.preventDefault(); goAptFix(id, a.dataset.action); }
        else if (what === 'ifaces') { e.preventDefault(); goIfaces(id); }
        else if (what === 'cpu') { e.preventDefault(); goCpu(id); }
        else if (what === 'build') { e.preventDefault(); goBuild(); }
        else if (what === 'reboot' || what === 'poweroff') { e.preventDefault(); confirmPower(id, what); }
    });
    document.addEventListener('click', (e) => {
        const b = e.target.closest && e.target.closest('#noeud-bmc [data-bmc]');
        if (!b || current == null || b.tagName !== 'BUTTON') return;
        e.preventDefault();
        bmcAction(current, b.dataset.bmc, b);
    });

    window.NodeSheet = {
        open, close, confirmPower, showTab,
        get tab() { return tab; },
        get driversTodo() { return driversTodo; },
        get driverStates() { return driverStates; },
        // Appelé par dessinerTopologieCluster après chaque rendu du schéma.
        afterTopology() { bindTopology(); markSelected(); },
        _dur: dur, _recDisabled: recDisabled, _airText: airText, _verdict: verdict, _nameMatches: nameMatches, _imagesHtml: imagesHtml,
        _aptitudeHtml: aptitudeHtml, _irqFixOutcome: irqFixOutcome, _bmcFormHtml: bmcFormHtml, _bmcName: bmcName, _driverShown: driverShown, _aptFixLink: aptFixLink, _setLastSheet(s) { lastSheet = s; },
    };
})();
