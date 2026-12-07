// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
//
// ONE stream per live topic for the whole browser, shared by every tab (window.MXLLive, layout.html).
//
// The orchestrator speaks HTTP/1.1 (Waitress, cheroot): a browser opens at most 6 connections to
// it, ALL TABS TOGETHER, and each EventSource holds one for good. One stream per topic and per tab
// would block the 6th request of the browser with three Cables tabs open. Here a topic is opened
// once, whatever the number of tabs reading it, and closed when the last one leaves.
//
// Messages from a tab: {op:'sub'|'unsub', url} · {op:'ping'} · {op:'bye'}.
// Messages to a tab:   {url, type:'open'|'doc'|'error'|'noes', data?, closed?}.
'use strict';

const RETRY_MS = 30000;        // a refused stream (401, 403, 503…) is retried after that
const PORT_SILENT_MS = 30000;  // a tab that stopped pinging (crashed, frozen) is dropped

const topics = new Map();      // url → {es, ports:Set, last, open, retry}
const seen = new Map();        // port → last message time

function send(port, msg) {
    try { port.postMessage(msg); } catch (e) { dropPort(port); }
}
function broadcast(t, msg) { for (const p of Array.from(t.ports)) send(p, msg); }

function openStream(url, t) {
    if (typeof EventSource === 'undefined') {
        broadcast(t, {url, type: 'noes'});
        return;
    }
    const es = t.es = new EventSource(url);
    es.onopen = () => { t.open = true; broadcast(t, {url, type: 'open'}); };
    es.onmessage = ev => { t.last = ev.data; broadcast(t, {url, type: 'doc', data: ev.data}); };
    es.onerror = () => {
        t.open = false;
        const closed = es.readyState === EventSource.CLOSED;
        broadcast(t, {url, type: 'error', closed});
        if (closed) {                       // EventSource will not retry by itself
            es.close();
            t.es = null;
            clearTimeout(t.retry);
            t.retry = setTimeout(() => { if (t.ports.size && !t.es) openStream(url, t); }, RETRY_MS);
        }
    };
}

function sub(port, url) {
    let t = topics.get(url);
    if (!t) { t = {es: null, ports: new Set(), last: null, open: false, retry: null}; topics.set(url, t); }
    t.ports.add(port);
    if (!t.es && !t.retry) openStream(url, t);
    else {
        if (t.open) send(port, {url, type: 'open'});
        else send(port, {url, type: 'error', closed: !t.es});
        if (t.last !== null) send(port, {url, type: 'doc', data: t.last});
    }
}

function unsub(port, url) {
    const t = topics.get(url);
    if (!t) return;
    t.ports.delete(port);
    if (!t.ports.size) {
        if (t.es) t.es.close();
        clearTimeout(t.retry);
        topics.delete(url);
    }
}

function dropPort(port) {
    seen.delete(port);
    for (const url of Array.from(topics.keys())) unsub(port, url);
}

self.onconnect = e => {
    const port = e.ports[0];
    seen.set(port, Date.now());
    port.onmessage = m => {
        const d = m.data || {};
        seen.set(port, Date.now());
        if (d.op === 'sub') sub(port, d.url);
        else if (d.op === 'unsub') unsub(port, d.url);
        else if (d.op === 'bye') dropPort(port);
    };
    port.start();
};

setInterval(() => {
    const now = Date.now();
    for (const [port, ts] of Array.from(seen)) if (now - ts > PORT_SILENT_MS) dropPort(port);
}, PORT_SILENT_MS / 3);
