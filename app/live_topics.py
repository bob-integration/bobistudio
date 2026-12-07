# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""LIVE TOPICS: one computation pushed to every open screen, instead of one request per screen.

WHY (measured 2026-12-04). Cables polled its topology every 2 s and Monitoring every 5 s, each tab
on its own: N open screens = N computations of the same, user-independent document (~90 ms of
Python each, under the GIL), and a wire showed up only at the next tick.

HOW. A topic is a named, user-independent document with a `compute()` function. While at least one
client is subscribed, ONE thread recomputes it every `period_s`, or at once after `poke()` (a
configuration write). A result different from the last one gets a new revision and is published:
- to the stream hub (app/stream_hub.py) for detached clients: no web server thread is held;
- to the generator of the clients that could not be detached (HA mTLS listener, test client).
No client for IDLE_STOP_S → the thread stops; the next subscriber starts it again.

Rights are checked by the Flask view BEFORE a client is handed over, as for the state relay. To
keep a revoked session from watching for ever, every stream ends after MAX_STREAM_S: EventSource
reconnects by itself (`retry:`), and the reconnection goes through the view again.
"""
import hashlib
import logging
import threading
import time

log = logging.getLogger(__name__)

IDLE_STOP_S = 30.0          # no client for that long → the computing thread stops
MAX_STREAM_S = 600.0        # a stream ends after that long; the browser reconnects (rights re-checked)
KEEPALIVE_S = 15.0
FIRST_WAIT_S = 5.0          # a new subscriber waits that long for the first document
RETRY_MS = 1000


def sse_block(payload):
    """One SSE event carrying `payload` (bytes, a JSON document on ONE line)."""
    return b"retry: %d\ndata: " % RETRY_MS + payload + b"\n\n"


class Topic:
    def __init__(self, key, compute, period_s):
        self.key, self.compute, self.period_s = key, compute, period_s
        self.cv = threading.Condition()
        self.raw = None             # last SSE block
        self.digest = None
        self.rev = 0
        self.clients = 0            # hub clients + generator clients
        self.last_client = time.monotonic()
        self.thread = None
        self.feed = None
        self.feed_start = 0.0
        self.poked = threading.Event()
        self.computes = 0
        self.compute_ms = None
        self.last_error = None

    # -- producer --------------------------------------------------------------------------------
    def _ensure_thread(self):
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, name="live-topic %s" % self.key, daemon=True)
            self.thread.start()

    def _run(self):
        log.info("live topic %s: started", self.key)
        while True:
            t0 = time.monotonic()
            try:
                payload = self.compute()
                self.last_error = None
            except Exception as e:                                        # noqa: BLE001
                payload = None
                self.last_error = str(e)
                log.warning("live topic %s: compute failed: %s", self.key, e)
            self.computes += 1
            self.compute_ms = round((time.monotonic() - t0) * 1000, 1)
            if payload is not None:
                self._publish(payload)
            with self.cv:
                self._rotate_feed()
                if self.clients <= 0 and time.monotonic() - self.last_client > IDLE_STOP_S:
                    self.thread = None
                    if self.feed is not None:
                        self.feed.end()
                        self.feed = None
                    log.info("live topic %s: stopped (no client)", self.key)
                    return
            self.poked.wait(max(0.05, self.period_s - (time.monotonic() - t0)))
            self.poked.clear()

    def _publish(self, payload):
        digest = hashlib.blake2b(payload, digest_size=16).digest()
        with self.cv:
            if digest == self.digest:
                return
            self.digest = digest
            self.rev += 1
            self.raw = sse_block(payload)
            if self.feed is not None:
                self.feed.publish(self.raw, self.rev)
            self.cv.notify_all()

    def _rotate_feed(self):
        """Called with `cv` held. Ends the hub feed (all its clients reconnect) once it is older
        than MAX_STREAM_S; the next hand-off creates a new one."""
        if self.feed is not None and time.monotonic() - self.feed_start > MAX_STREAM_S:
            self.feed.end()
            self.feed = None

    def poke(self):
        if self.thread is not None:
            self.poked.set()

    # -- clients ---------------------------------------------------------------------------------
    def _leave(self, _client=None):
        with self.cv:
            self.clients -= 1
            self.last_client = time.monotonic()

    def first_block(self):
        """Start the topic if needed and wait for its first document. None if none came in time."""
        with self.cv:
            self.last_client = time.monotonic()
            self._ensure_thread()
            deadline = time.monotonic() + FIRST_WAIT_S
            while self.raw is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None, 0
                self.cv.wait(left)
            return self.raw, self.rev

    def hand_off(self, sock, tls, head, chunked, meta):
        """Give a detached browser socket to the hub: head, the LATEST block (taken now), then
        every later one. Posted while holding `cv`, as every publish: nothing lost or doubled."""
        from . import stream_hub
        hub = stream_hub.hub()
        with self.cv:
            if self.raw is not None:
                if self.feed is None:
                    self.feed = hub.feed(label="live %s" % self.key, keepalive_s=KEEPALIVE_S,
                                         on_leave=self._leave)
                    self.feed_start = time.monotonic()
                self.clients += 1
                self.last_client = time.monotonic()
                self._ensure_thread()
                hub.attach(sock, tls, head, self.raw, self.rev, self.feed, chunked,
                           dict(meta or {}, topic=self.key))
                return
        hub.attach(sock, tls, head, None, 0, None, chunked, meta)

    def generator(self, first, rev):
        """Fallback for a client that cannot be detached: holds a server thread, as before the hub."""
        end_at = time.monotonic() + MAX_STREAM_S
        with self.cv:
            self.clients += 1
            self._ensure_thread()
        try:
            yield first
            while time.monotonic() < end_at:
                with self.cv:
                    if self.rev == rev:
                        self.cv.wait(KEEPALIVE_S)
                    if self.rev != rev:
                        rev, out = self.rev, self.raw
                    else:
                        out = b": ka\n\n"
                    self.last_client = time.monotonic()
                yield out
        finally:
            self._leave()

    def snapshot(self):
        with self.cv:
            return {"key": self.key, "clients": self.clients, "rev": self.rev,
                    "running": self.thread is not None, "computes": self.computes,
                    "compute_ms": self.compute_ms, "period_s": self.period_s,
                    "bytes": len(self.raw or b""), "error": self.last_error}


_topics = {}
_lock = threading.Lock()


def topic(key, compute, period_s):
    """The topic `key`, created on first use with `compute` (a callable returning bytes)."""
    with _lock:
        t = _topics.get(key)
        if t is None:
            t = _topics[key] = Topic(key, compute, period_s)
        return t


def poke(prefix=""):
    """Recompute now every running topic whose key starts with `prefix` (after a config write).
    Cheap and never blocking: it only sets an event."""
    with _lock:
        ts = [t for k, t in _topics.items() if k.startswith(prefix)]
    for t in ts:
        t.poke()
    # Split orchestrator: the topics run in the web process; a poke raised here, in the monitor
    # process, is relayed to it (app/live_state.py). In the other roles this does nothing.
    from . import live_state
    live_state.relay_poke(prefix)


def serve(t):
    """Flask response streaming topic `t`. Call it from a view, AFTER the rights check."""
    from flask import Response, jsonify, request
    from . import stream_hub
    first, rev = t.first_block()
    if first is None:
        return jsonify({"error": "live topic unavailable", "detail": t.last_error}), 503
    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    if stream_hub.detachable(request.environ):
        # The hub takes the socket once Flask has built this response. If the detach fails, the
        # middleware serves this response as is: the generator below, never an empty stream. A
        # generator closed before its first step runs nothing, so the client is not counted twice.
        request.environ[stream_hub.ENV_PENDING] = t.hand_off
    return Response(t.generator(first, rev), status=200, content_type="text/event-stream",
                    headers=headers, direct_passthrough=True)


def stats():
    with _lock:
        ts = list(_topics.values())
    return [t.snapshot() for t in ts]
