#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Skaarhoj reader thread: ONE log line when a panel is lost, ONE when it comes back.

Measured 2026-11-12: two powered-off panels wrote an INFO "connecting" and a WARNING "retry in
5 s" at every attempt, for ever: 178 000 of the last 200 000 lines of the orchestrator log.

Held here, with a fake socket layer and a fake clock (no network, no DB, no real thread):
1. N failed attempts with the same cause → exactly 1 WARNING, attempts in DEBUG only;
2. the cause is compared NORMALISED (class + errno): another text, same errno → no new line;
3. a different cause → 1 more WARNING;
4. reconnection → 1 INFO carrying how long the panel was unreachable;
5. a live connection closed by the panel → 1 WARNING; silent despite heartbeats → 1 WARNING;
6. the `connected` / `error` fields read by the UI are unchanged, `down_since` is exposed;
7. every socket opened is closed; a thread whose entry was replaced installs nothing.

SKH_MODULE_PATH=<file> runs the same checks against another copy of the service (mutations).
"""
import importlib.util
import logging
import os
import pathlib
import socket as real_socket
import sys
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _composants import exiger  # noqa: E402
exiger("services/panel_skaarhoj")

ROOT = pathlib.Path(__file__).resolve().parent.parent
PATH = os.environ.get("SKH_MODULE_PATH") or str(ROOT / "services/panel_skaarhoj/__init__.py")

# The service imports app.database lazily; give it an in-memory one so nothing opens a real DB.
fake_app = types.ModuleType("app")
fake_db = types.ModuleType("app.database")
fake_db.db_get_setting = lambda k, d=None: d
fake_db.db_set_setting = lambda k, v: None
fake_app.database = fake_db
sys.modules["app"] = fake_app
sys.modules["app.database"] = fake_db

spec = importlib.util.spec_from_file_location("skh_under_test", PATH)
skh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skh)

failures, total = [], [0]


def check(label, ok, detail=""):
    total[0] += 1
    print(("  ok    " if ok else "  FAIL  ") + label + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        failures.append(label)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


class StopEvent:
    """stop_evt double: wait() advances the fake clock; set by the attempt after the last scripted one."""
    def __init__(self, clock, script):
        self.clock, self.script, self.flag, self.waits = clock, script, False, []

    def is_set(self):
        return self.flag

    def set(self):
        self.flag = True

    def wait(self, t):
        self.waits.append(t)
        self.clock.now += t


class Sock:
    """One session: `recv_script` items are bytes, an exception to raise, or a callable."""
    def __init__(self, clock, recv_script):
        self.clock, self.recv_script, self.closed, self.sent = clock, list(recv_script), False, []
        self.seen_connected = None

    def settimeout(self, t):
        pass

    def sendall(self, b):
        self.sent.append(b)

    def recv(self, n):
        if self.seen_connected is None:
            self.seen_connected = skh._connections["p1"]["connected"]
        if not self.recv_script:
            return b""
        item = self.recv_script.pop(0)
        if item is real_socket.timeout:
            self.clock.now += 10
            raise real_socket.timeout()
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True

    def shutdown(self, how):
        pass


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, r):
        self.records.append((r.levelno, r.getMessage()))

    def count(self, level):
        return sum(1 for lv, _ in self.records if lv == level)

    def msgs(self, level):
        return [m for lv, m in self.records if lv == level]


def run(script):
    """Play `script` (one item per connection attempt: an exception or a Sock) → (capture, conn, evt)."""
    clock = Clock()
    cap = Capture()
    skh.log.handlers[:] = [cap]
    skh.log.setLevel(logging.DEBUG)
    skh.log.propagate = False
    skh.time = clock
    script = [s(clock) if callable(s) else s for s in script]
    evt = StopEvent(clock, list(script))
    opened = [s for s in script if isinstance(s, Sock)]

    def create_connection(addr, timeout=None):
        if not evt.script:
            evt.set()                       # end of the scenario: stop silently
            raise OSError("end of script")
        item = evt.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    skh.socket = types.SimpleNamespace(create_connection=create_connection,
                                       timeout=real_socket.timeout,
                                       SHUT_RDWR=real_socket.SHUT_RDWR)
    skh._connections.clear()
    conn = {'stop_evt': evt, 'thread': None, 'sock': None, 'connected': False,
            'ip': '192.0.2.10', 'port': 9923, 'uptime_ts': None, 'error': '',
            'preset_id': None, 'down_since': None}
    skh._connections["p1"] = conn
    skh._reader_thread("p1", "192.0.2.10", 9923)
    return cap, conn, evt, opened, clock


W, I, D = logging.WARNING, logging.INFO, logging.DEBUG
unreach = lambda txt="No route to host": OSError(113, txt)          # noqa: E731
refused = lambda: ConnectionRefusedError(111, "Connection refused")  # noqa: E731

print("1. same cause repeated")
cap, conn, evt, _, clock = run([unreach() for _ in range(20)])
check("1a. 20 failed attempts → exactly 1 WARNING", cap.count(W) == 1, cap.msgs(W))
check("1b. no INFO at all while unreachable", cap.count(I) == 0, cap.msgs(I))
check("1c. every attempt is visible in DEBUG", sum("connecting to" in m for m in cap.msgs(D)) >= 20)
check("1d. the WARNING names the address and the cause",
      cap.msgs(W) and "192.0.2.10:9923" in cap.msgs(W)[0] and "No route to host" in cap.msgs(W)[0])
check("1e. retry period unchanged: 5 s between attempts", set(evt.waits) == {5}, evt.waits)
check("1f. UI fields: connected False, error = cause text",
      conn["connected"] is False and "No route to host" in conn["error"], conn)
check("1g. down_since = time of the FIRST failure", conn["down_since"] == 1_000_000.0, conn["down_since"])

print("2. same errno, different text")
cap, *_ = run([unreach()] * 3 + [unreach("EHOSTUNREACH via eth1")] * 3)
check("2a. cause compared normalised → still 1 WARNING", cap.count(W) == 1, cap.msgs(W))

print("3. cause changes")
cap, conn, *_ = run([unreach()] * 5 + [refused()] * 5 + [unreach()] * 2)
check("3a. unreachable → refused → unreachable = 3 WARNING", cap.count(W) == 3, cap.msgs(W))
check("3b. down_since still the first failure", conn["down_since"] == 1_000_000.0)

print("4. reconnection")
cap, conn, evt, opened, clock = run([unreach()] * 25 + [lambda c: Sock(c, [b"RDY\n", b""])])
check("4a. 25 failures then success → 1 WARNING + 1 INFO… (the drop adds 1 WARNING)",
      cap.count(I) == 1 and cap.count(W) == 2, (cap.msgs(I), cap.msgs(W)))
check("4b. the INFO says how long it was unreachable (25 × 5 s)",
      cap.msgs(I) and "after 2 min 05 s unreachable" in cap.msgs(I)[0], cap.msgs(I))
check("4c. `connected` was True during the session", opened[0].seen_connected is True)
check("4d. socket closed after the drop", opened[0].closed)

print("5. first connection succeeds")
cap, conn, evt, opened, clock = run([lambda c: Sock(c, [b"RDY\n", b""]),
                                     lambda c: Sock(c, [b""])])
check("5a. INFO at connection, without an outage duration",
      cap.msgs(I) and "connected to 192.0.2.10:9923" in cap.msgs(I)[0] and "after" not in cap.msgs(I)[0],
      cap.msgs(I))
check("5b. drop → exactly 1 WARNING per drop (2 sessions, 2 drops)", cap.count(W) == 2, cap.msgs(W))
check("5c. the drop line says who closed", "closed by the panel" in cap.msgs(W)[0], cap.msgs(W))
check("5d. the return after a drop carries the outage duration",
      len(cap.msgs(I)) == 2 and "after 5 s unreachable" in cap.msgs(I)[1], cap.msgs(I))
check("5e. `error` stays empty on a clean close (as before)", conn["error"] == "", conn["error"])
check("5f. both sockets closed", all(s.closed for s in opened))

print("6. silent panel (heartbeat)")
cap, conn, evt, opened, clock = run([lambda c: Sock(c, [real_socket.timeout] * 6)] + [unreach()] * 10)
check("6a. pings were sent", opened[0].sent.count(b"ping\n") >= 3, opened[0].sent)
check("6b. silence past the limit → 1 WARNING for the drop, 1 for the new cause, then nothing",
      cap.count(W) == 2 and "no sign of life" in cap.msgs(W)[0], cap.msgs(W))
check("6c. down_since = time of the drop, not of the last retry",
      conn["down_since"] is not None and clock.now - conn["down_since"] >= 45, conn["down_since"])

print("7. reset while live")
cap, conn, *_ = run([lambda c: Sock(c, [b"RDY\n", ConnectionResetError(104, "reset")])] + [refused()] * 4)
check("7a. exception on a live session → 1 'lost' WARNING, then 1 for the refusals",
      cap.count(W) == 2 and "lost" in cap.msgs(W)[0] and "unreachable" in cap.msgs(W)[1], cap.msgs(W))

print("8. entry replaced while connecting (panel disabled then re-enabled)")
clock = Clock()
cap = Capture()
skh.log.handlers[:] = [cap]
skh.time = clock
late = Sock(clock, [b""])
other = {'connected': 'UNTOUCHED', 'sock': 'UNTOUCHED', 'uptime_ts': 'UNTOUCHED', 'error': 'UNTOUCHED'}


def create_late(addr, timeout=None):
    if skh._connections.get("p1") is other:  # second attempt: the guard did not hold; end here
        evt.set()
        raise OSError("end of script")
    skh._connections["p1"] = other          # what connect_panel() does meanwhile
    return late


skh.socket = types.SimpleNamespace(create_connection=create_late, timeout=real_socket.timeout,
                                   SHUT_RDWR=real_socket.SHUT_RDWR)
skh._connections.clear()
evt = StopEvent(clock, [1])
skh._connections["p1"] = {'stop_evt': evt, 'thread': None, 'sock': None, 'connected': False,
                          'ip': 'x', 'port': 1, 'uptime_ts': None, 'error': '', 'preset_id': None,
                          'down_since': None}
skh._reader_thread("p1", "192.0.2.10", 9923)
check("8a. the late socket is closed, and the thread left without a second attempt",
      late.closed and not evt.flag)
check("8b. the new entry is left untouched", set(other.values()) == {"UNTOUCHED"}, other)
check("8c. nothing announced as connected", cap.count(I) == 0, cap.msgs(I))

print()
if failures:
    print(f"\033[31m{len(failures)} failure(s)\033[0m out of {total[0]} check(s):")
    for f in failures:
        print(f"   · {f}")
    sys.exit(1)
print(f"\033[32m{total[0]} check(s), 0 failure(s)\033[0m")
sys.exit(0)
