"""Live state shared between the orchestrator's processes (step A of the process split).

The background monitoring (surveillance loop, metrics, node health, PTP sampler) keeps its live
state in module-level dicts, read by ~20 web routes. To move that work into its own process
without touching every reader, a module declares the dicts it SHARES:

    live_state.share(globals(), "metrics", ("latency_cache", "flux_etat_cache", ...))

and what that does depends on the role of the process (`BOBI_PROCESS_ROLE`):

  * unset / "all" — the historical single process. Nothing changes: the dicts stay plain dicts.
  * "monitor"     — the process that FILLS them. A publisher thread writes a snapshot of every
                    shared module to RUN_DIR, PUBLISH_PERIOD_S apart (atomic rename).
  * "web"         — the process that READS them. Each shared name is replaced by a read-only
                    view over the latest snapshot, with the dict interface (get, in, items, …):
                    readers keep working unmodified, `from .metrics import x` included, since the
                    swap happens while the module is being imported. A write raises: in that role
                    it is a bug (the writer belongs to the monitor process).

The snapshot is a pickle: keys are often tuples, and both ends are the same code base. The
directory is root-only (0700) and the file 0600 — nothing else on the host can plant one.
"""
import logging
import os
import pickle
import socket
import threading
import time
from collections.abc import Mapping

log = logging.getLogger(__name__)

ROLE_ENV = "BOBI_PROCESS_ROLE"
RUN_DIR = os.environ.get("BOBI_LIVE_DIR", "/run/bobistudio/live")
PUBLISH_PERIOD_S = 0.5      # monitor side: snapshot cadence
RELOAD_MIN_S = 0.2          # web side: at most one stat() per module and per period
STALE_S = 15.0              # a snapshot older than this is reported (see `age`)

_shared = {}                # module name → (namespace dict, tuple of names)
_lock = threading.Lock()
_publisher = {"thread": None}
_publish_lock = threading.Lock()


def role():
    r = (os.environ.get(ROLE_ENV) or "all").strip().lower()
    return r if r in ("all", "monitor", "web") else "all"


def _path(module):
    return os.path.join(RUN_DIR, module + ".pkl")


# ─── Web side: read-only views ───────────────────────────────────────────────────────────

class _Snapshot:
    """The latest published snapshot of one module, reloaded when the file changes."""

    def __init__(self, module):
        self.module = module
        self.data = {}
        self.ts = 0.0           # publication time (wall clock, written by the monitor)
        self._sig = None
        self._checked = 0.0
        self._lock = threading.Lock()

    def get(self):
        now = time.monotonic()
        if now - self._checked < RELOAD_MIN_S:
            return self.data
        with self._lock:
            if now - self._checked < RELOAD_MIN_S:
                return self.data
            self._checked = now
            try:
                st = os.stat(_path(self.module))
            except FileNotFoundError:
                return self.data
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            if sig != self._sig:
                try:
                    with open(_path(self.module), "rb") as f:
                        doc = pickle.load(f)
                    self.data, self.ts, self._sig = doc["data"], doc["ts"], sig
                except Exception as e:                                       # noqa: BLE001
                    log.warning("live_state: snapshot %s unreadable (%s)", self.module, e)
        return self.data


class View(Mapping):
    """Read-only dict over one shared name of a snapshot."""

    def __init__(self, snap, name):
        self._snap, self._name = snap, name

    def _d(self):
        return self._snap.get().get(self._name) or {}

    def __getitem__(self, k):
        return self._d()[k]

    def __iter__(self):
        return iter(list(self._d()))

    def __len__(self):
        return len(self._d())

    def __contains__(self, k):
        return k in self._d()

    def get(self, k, default=None):
        return self._d().get(k, default)

    def copy(self):
        return dict(self._d())

    def _refuse(self, *a, **kw):
        raise TypeError("live_state: %s.%s is read-only in the web process (written by the "
                        "monitor process)" % (self._snap.module, self._name))

    __setitem__ = __delitem__ = pop = clear = update = setdefault = popitem = _refuse

    def __repr__(self):
        return "View(%s.%s, %d keys)" % (self._snap.module, self._name, len(self))


_snapshots = {}


def share(namespace, module, names, period_s=PUBLISH_PERIOD_S):
    """Declares the shared names of a module. Call it at the END of the module body.

    `module` names the SNAPSHOT, not necessarily the Python module: a module may publish its
    live state and its heavy history as two snapshots with two cadences (ptp: 2 MB of 24 h
    aggregates do not need republishing twice a second)."""
    names = tuple(names)
    missing = [n for n in names if n not in namespace]
    if missing:
        raise KeyError("live_state.share(%s): unknown names %s" % (module, missing))
    r = role()
    with _lock:
        if r != "web":            # a web process READS this snapshot: it never publishes it
            _shared[module] = (namespace, names, float(period_s))
    if r == "web":
        snap = _snapshots.setdefault(module, _Snapshot(module))
        for n in names:
            namespace[n] = View(snap, n)
    elif r == "monitor":
        start_publisher()
        start_request_server()


def age(module):
    """Seconds since the last snapshot of `module` was published (web side), None if never."""
    snap = _snapshots.get(module)
    if snap is None:
        return None
    snap.get()
    return (time.time() - snap.ts) if snap.ts else None


# ─── Monitor side: publication ───────────────────────────────────────────────────────────

def _copy(value):
    """Copy taken under the GIL: dict()/list() of builtins run in C without releasing it, so
    a worker thread cannot change the size mid-copy. Retried if one did between two levels."""
    for _ in range(5):
        try:
            return pickle.loads(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL))
        except RuntimeError:              # "dictionary changed size during iteration"
            time.sleep(0)
    return {}


def publish(module):
    """Writes one snapshot of `module` (atomic). Returns its size in bytes."""
    with _lock:
        entry = _shared.get(module)
    if entry is None:
        return 0
    namespace, names, _ = entry
    # One publication at a time, under a temporary name of its own: two writers sharing one
    # `.tmp` truncate each other and a reader gets half a pickle (seen in the guard).
    with _publish_lock:
        doc = {"ts": time.time(), "data": {n: _copy(namespace[n]) for n in names}}
        blob = pickle.dumps(doc, protocol=pickle.HIGHEST_PROTOCOL)
        os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
        tmp = "%s.%d.%d.tmp" % (_path(module), os.getpid(), threading.get_ident())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        os.replace(tmp, _path(module))
    return len(blob)


_published_at = {}           # snapshot → monotonic time of its last publication


def publish_all(force=False):
    """Publishes every snapshot whose period has elapsed (all of them with `force`)."""
    with _lock:
        due = [(m, e[2]) for m, e in _shared.items()]
    now = time.monotonic()
    for m, period in due:
        if not force and now - _published_at.get(m, 0.0) < period:
            continue
        try:
            publish(m)
            _published_at[m] = now
        except Exception:                                                   # noqa: BLE001
            log.exception("live_state: snapshot %s not published", m)


def start_publisher():
    with _lock:
        th = _publisher["thread"]
        if th is not None and th.is_alive():
            return

        def _loop():
            while True:
                publish_all()
                time.sleep(PUBLISH_PERIOD_S)
        th = threading.Thread(target=_loop, name="live-state-publisher", daemon=True)
        _publisher["thread"] = th
    th.start()


# ─── Web → monitor requests (step C) ─────────────────────────────────────────────────────
# A few web routes ACT on the monitoring state: a manual restart clears the crash-loop
# quarantine, "refresh" forces a health sample, a cable laid despite a predicted format mismatch
# is registered for re-checking… In the split deployment that state lives in the monitor process.
# A function decorated `@runs_in_monitor(name)` keeps its single-process behaviour; in the web
# role the call becomes a request file, executed by the monitor process, which then republishes
# its live snapshots and, when the caller waits, writes the result back.
REQUEST_POLL_S = 0.05
REQUEST_UNHANDLED_S = 60.0  # a request whose handler is not registered yet waits that long
REPLY_ORPHAN_S = 120.0      # a reply nobody took (caller gave up) is removed after that long
_handlers = {}
_requests = {"thread": None}


class MonitorUnavailable(TimeoutError):
    """The monitoring process cannot take this request now: it is silent, or did not answer in
    time. A TimeoutError, so callers written for the timeout keep working; the HTTP error handler
    turns it into a 503 that says so (app/http_errors.py)."""


def monitor_silent():
    """Web side: why the monitoring process cannot be asked anything now, else None. Only a
    process KNOWN to be silent counts (app/liveness.py:monitor_status); one that is starting is
    given its chance."""
    if role() != "web":
        return None
    try:
        from . import liveness
        st = liveness.monitor_status()
    except Exception:                                                        # noqa: BLE001
        return None
    if st and st.get("state") == "stale":
        age = st.get("age_s")
        return "monitoring process silent for %s s" % (int(age) if age is not None else "?")
    return None


def _req_dir():
    return os.path.join(RUN_DIR, "requests")


def _reply_path(rid):
    return os.path.join(RUN_DIR, "replies", rid + ".pkl")


def _write_atomic(path, obj):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        pickle.dump(obj, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, path)


def runs_in_monitor(name, wait_s=0.0):
    """Decorator: the function runs where the monitoring state lives.

    `wait_s` > 0: the web caller waits for the result (TimeoutError past it); 0: fire and forget
    (returns None at once in the web role)."""
    def deco(fn):
        _handlers[name] = fn

        def wrapper(*args, **kwargs):
            if role() != "web":
                return fn(*args, **kwargs)
            return _remote(name, args, kwargs, wait_s)
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        wrapper.__wrapped__ = fn
        return wrapper
    return deco


def _remote(name, args, kwargs, wait_s):
    if wait_s > 0:
        why = monitor_silent()
        if why:                       # do not make the caller wait for nobody
            raise MonitorUnavailable("%s: %s" % (name, why))
    rid = "%.6f-%d-%d" % (time.time(), os.getpid(), threading.get_ident())
    req_path = os.path.join(_req_dir(), rid + ".pkl")
    _write_atomic(req_path,
                  {"id": rid, "name": name, "args": args, "kwargs": kwargs, "reply": wait_s > 0})
    if wait_s <= 0:
        return None                   # queued: run when the monitor takes it, even after a restart
    path = _reply_path(rid)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            with open(path, "rb") as f:
                doc = pickle.load(f)
        except FileNotFoundError:
            time.sleep(REQUEST_POLL_S)
            continue
        try:
            os.unlink(path)
        except OSError:
            pass
        for snap in _snapshots.values():          # the monitor republished: read it now
            snap._checked = 0.0
        if doc.get("error"):
            raise RuntimeError("monitor: %s failed: %s" % (name, doc["error"]))
        return doc.get("result")
    try:
        os.unlink(req_path)           # not taken yet: withdrawn, nobody waits for it any more
    except OSError:
        pass
    raise MonitorUnavailable("monitor did not answer %s within %.1f s" % (name, wait_s))


def serve_requests_once():
    """Monitor side: executes the pending requests, oldest first. Returns how many."""
    try:
        names = sorted(n for n in os.listdir(_req_dir()) if n.endswith(".pkl"))
    except FileNotFoundError:
        return 0
    done = 0
    for n in names:
        path = os.path.join(_req_dir(), n)
        try:
            with open(path, "rb") as f:
                req = pickle.load(f)
        except Exception as e:                                               # noqa: BLE001
            log.warning("live_state: request %s unreadable (%s)", n, e)
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        fn = _handlers.get(req.get("name"))
        if fn is None and _request_age(req) < REQUEST_UNHANDLED_S:
            # Its module is not imported yet (requests queued while the monitor restarted): left
            # in the queue for a later pass, not failed.
            continue
        try:
            os.unlink(path)
        except FileNotFoundError:     # withdrawn by its caller (gave up) in the meantime
            continue
        reply = {"result": None, "error": None}
        if fn is None:
            reply["error"] = "no handler for %s" % req.get("name")
            log.error("live_state: %s", reply["error"])
        else:
            try:
                reply["result"] = fn(*req.get("args", ()), **req.get("kwargs", {}))
            except Exception as e:                                           # noqa: BLE001
                log.exception("live_state: request %s failed", req.get("name"))
                reply["error"] = "%s: %s" % (type(e).__name__, e)
        done += 1
        _publish_light()      # the caller reads them right after the reply
        if req.get("reply"):
            try:
                _write_atomic(_reply_path(req["id"]), reply)
            except Exception:                                                # noqa: BLE001
                log.exception("live_state: reply to %s not written", req.get("name"))
    return done


def _request_age(req):
    try:
        return time.time() - float(str(req.get("id") or "").split("-", 1)[0])
    except ValueError:
        return REQUEST_UNHANDLED_S


def purge_orphan_replies(now=None):
    """Monitor side: removes the replies nobody took (the caller gave up). Returns how many."""
    now = time.time() if now is None else now
    d = os.path.dirname(_reply_path("x"))
    n = 0
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return 0
    for name in names:
        p = os.path.join(d, name)
        try:
            if now - os.stat(p).st_mtime > REPLY_ORPHAN_S:
                os.unlink(p)
                n += 1
        except OSError:
            pass
    return n


def _publish_light():
    """Publishes the light snapshots now; the 30 s ones wait for their period."""
    with _lock:
        light = [m for m, e in _shared.items() if e[2] <= PUBLISH_PERIOD_S]
    for m in light:
        try:
            publish(m)
        except Exception:                                                    # noqa: BLE001
            log.exception("live_state: snapshot %s not published", m)


def start_request_server():
    with _lock:
        th = _requests["thread"]
        if th is not None and th.is_alive():
            return

        def _loop():
            last_purge = 0.0
            while True:
                try:
                    if time.monotonic() - last_purge > REPLY_ORPHAN_S / 2:
                        last_purge = time.monotonic()
                        purge_orphan_replies()
                    if not serve_requests_once():
                        time.sleep(REQUEST_POLL_S)
                except Exception:                                            # noqa: BLE001
                    log.exception("live_state: request loop")
                    time.sleep(1.0)
        th = threading.Thread(target=_loop, name="live-state-requests", daemon=True)
        _requests["thread"] = th
    th.start()


# ─── Monitor → web pokes (live topics, 2026-12-06) ───────────────────────────────────────
# A live topic (app/live_topics.py) is recomputed at once after a poke: a configuration write, a
# tally signal, a label. The topics run in the WEB process; a poke raised in the monitor process
# (the surveillance tick writes configurations and raises tally signals) used to wake nothing,
# and the open screens saw the change only at the next period of the topic.
# The monitor relays them on a Unix datagram socket the web process binds: coalesced for
# POKE_COALESCE_S, the light snapshots published FIRST (the recomputation must read the new state,
# not the snapshot of up to PUBLISH_PERIOD_S ago), never blocking — no web process, a full
# buffer: the poke is dropped and counted, and the topic still recomputes at its period.
POKE_SOCKET = "poke.sock"
POKE_COALESCE_S = 0.05
POKE_MAX_BYTES = 256
_poke = {"pending": set(), "thread": None, "sent": 0, "dropped": 0, "received": 0}
_poke_event = threading.Event()
_poke_lock = threading.Lock()


def _poke_path():
    return os.path.join(RUN_DIR, POKE_SOCKET)


def relay_poke(prefix):
    """Monitor side: forwards a live-topic poke to the web process. Never blocks, never raises."""
    if role() != "monitor":
        return
    with _poke_lock:
        _poke["pending"].add(str(prefix or ""))
        th = _poke["thread"]
        if th is None or not th.is_alive():
            th = threading.Thread(target=_poke_relay_loop, name="live-state-pokes", daemon=True)
            _poke["thread"] = th
            th.start()
    _poke_event.set()


def _poke_relay_loop():
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    while True:
        _poke_event.wait()
        time.sleep(POKE_COALESCE_S)
        _poke_event.clear()
        with _poke_lock:
            prefixes, _poke["pending"] = _poke["pending"], set()
        if not prefixes:
            continue
        _publish_light()
        if "" in prefixes:
            prefixes = {""}              # "" pokes every topic
        for p in prefixes:
            try:
                sock.sendto(("p:" + p).encode("utf-8")[:POKE_MAX_BYTES], _poke_path())
                _poke["sent"] += 1
            except OSError:              # no web process listening, or its buffer is full
                _poke["dropped"] += 1


def start_poke_listener(on_poke):
    """Web side: binds the poke socket and calls `on_poke(prefix)` for each relayed poke, after
    invalidating the snapshot cache (the monitor published just before). Returns the thread, or
    None outside the web role or when the socket cannot be bound (topics keep their period)."""
    if role() != "web":
        return None
    path = _poke_path()
    try:
        os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
        try:
            os.unlink(path)              # left by a previous web process
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(path)
        os.chmod(path, 0o600)
    except OSError as e:
        log.error("live_state: poke socket %s not bound (%s): live topics will only follow "
                  "their period for changes made by the monitor process", path, e)
        return None

    def _loop():
        while True:
            try:
                data = sock.recv(POKE_MAX_BYTES)
            except OSError as e:
                log.error("live_state: poke socket closed (%s)", e)
                return
            if not data.startswith(b"p:"):
                continue
            _poke["received"] += 1
            for snap in list(_snapshots.values()):
                snap._checked = 0.0
            try:
                on_poke(data[2:].decode("utf-8", "replace"))
            except Exception:                                                # noqa: BLE001
                log.exception("live_state: poke handler")
    th = threading.Thread(target=_loop, name="live-state-poke-listener", daemon=True)
    th.start()
    return th


def poke_stats():
    return {"sent": _poke["sent"], "dropped": _poke["dropped"], "received": _poke["received"]}
