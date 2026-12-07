#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Skaarhoj: a panel can be DISABLED without being deleted (PUT /api/skaarhoj/panels/<id>).

The Settings switch relies on this route. Held here, against the real route code, real threads
and real sockets on 127.0.0.1 (a local listener plays the panel) — no orchestrator DB: the two
settings helpers are an in-memory dict.

1. PUT {enabled: false} → reader thread stopped, the panel sees the socket CLOSE promptly, and
   the stored configuration is kept (label, ip, port, mapping) with enabled = false;
2. PUT {enabled: true} → a new thread connects again;
3. `enabled` must be a real boolean: the string "false" used to ENABLE the panel;
4. disabling a panel whose thread is stuck inside connect() answers at once, and when that
   connect finally returns, its socket is closed and the re-enabled panel's state is untouched;
5. GET lists `unreachable_since` next to connected / error.

SKH_MODULE_PATH=<file> runs the same checks against another copy of the service (mutations).
"""
import importlib.util
import logging
import os
import pathlib
import socket
import sys
import threading
import time
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _composants import exiger  # noqa: E402
exiger("services/panel_skaarhoj")

ROOT = pathlib.Path(__file__).resolve().parent.parent
PATH = os.environ.get("SKH_MODULE_PATH") or str(ROOT / "services/panel_skaarhoj/__init__.py")

from flask import Blueprint, Flask  # noqa: E402

SETTINGS = {}
fake_app = types.ModuleType("app")
fake_db = types.ModuleType("app.database")
fake_db.db_get_setting = lambda k, d=None: SETTINGS.get(k, d)
fake_db.db_set_setting = lambda k, v: SETTINGS.__setitem__(k, v)
fake_auth = types.ModuleType("app.auth")
fake_auth.require_login = lambda view: view
fake_auth.require_perm = lambda perm: (lambda view: view)
fake_app.database, fake_app.auth = fake_db, fake_auth
sys.modules.update({"app": fake_app, "app.database": fake_db, "app.auth": fake_auth})

spec = importlib.util.spec_from_file_location("skh_under_test", PATH)
skh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skh)



class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.msgs = []

    def emit(self, r):
        self.msgs.append(r.getMessage())


cap = Capture()
skh.log.addHandler(cap)
skh.log.setLevel(logging.DEBUG)
skh.log.propagate = False

bp = Blueprint("routes", __name__)
skh.register_routes(bp)
flask_app = Flask(__name__)
flask_app.register_blueprint(bp)
client = flask_app.test_client()

failures, total = [], [0]


def check(label, ok, detail=""):
    total[0] += 1
    print(("  ok    " if ok else "  FAIL  ") + label + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        failures.append(label)


def until(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


# ── the "panel": a loopback listener that records each session and when it sees EOF ──
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(8)
PORT = srv.getsockname()[1]
sessions = []          # [{'eof': Event}]


def serve():
    while True:
        try:
            c, _ = srv.accept()
        except OSError:
            return
        s = {'eof': threading.Event()}
        sessions.append(s)

        def pump(c=c, s=s):
            try:
                while c.recv(256):
                    pass
            except OSError:
                pass
            s['eof'].set()
            c.close()
        threading.Thread(target=pump, daemon=True).start()


threading.Thread(target=serve, daemon=True).start()

PID = "panel-1"
STORED = {"id": PID, "label": "Quick Bar <régie>", "ip": "127.0.0.1", "port": PORT,
          "enabled": True, "preset_id": "preset-9"}
SETTINGS["skaarhoj_panels"] = [dict(STORED)]


def stored():
    return SETTINGS["skaarhoj_panels"][0]


def put(body):
    t0 = time.time()
    r = client.put(f"/api/skaarhoj/panels/{PID}", json=body)
    return r, time.time() - t0


try:
    skh.start()
    check("0. enabled panel connects at start", until(lambda: skh.is_connected(PID)))
    thread1 = skh._connections[PID]['thread']

    print("1. disable")
    r, dt = put({"enabled": False})
    check("1a. PUT {enabled:false} → 200", r.status_code == 200, r.status_code)
    check("1b. answers quickly", dt < 1.5, f"{dt:.2f} s")
    check("1c. reader thread stopped", until(lambda: not thread1.is_alive(), 2.0))
    check("1d. the panel sees the socket close (no socket left)", sessions[0]['eof'].wait(2.0))
    check("1e. no live entry any more", PID not in skh._connections and not skh.is_connected(PID))
    check("1f. configuration KEPT, enabled stored as False",
          stored() == dict(STORED, enabled=False), stored())
    time.sleep(0.3)
    check("1g. no reconnection while disabled", len(sessions) == 1, len(sessions))
    rows = client.get("/api/skaarhoj/panels").get_json()
    check("1h. GET: enabled False, connected False, no error, unreachable_since None",
          rows[0]["enabled"] is False and rows[0]["connected"] is False
          and rows[0]["error"] == "" and rows[0].get("unreachable_since", "absent") is None, rows[0])

    print("2. enable again")
    r, _ = put({"enabled": True})
    check("2a. PUT {enabled:true} → 200", r.status_code == 200)
    check("2b. connected again, on a new session",
          until(lambda: skh.is_connected(PID)) and len(sessions) == 2, len(sessions))
    check("2c. configuration intact", stored() == STORED, stored())

    print("3. `enabled` must be a boolean")
    for bad in ("false", "0", 0, None, "off"):
        r, _ = put({"enabled": bad})
        check(f"3. enabled={bad!r} refused (400), stored value unchanged",
              r.status_code == 400 and stored()["enabled"] is True, (r.status_code, stored()["enabled"]))
    r, _ = put({"port": "abc"})
    check("3b. unparsable port refused, stored port unchanged",
          r.status_code == 400 and stored()["port"] == PORT, (r.status_code, stored()["port"]))
    check("3c. the refusals did not disturb the live session",
          skh.is_connected(PID) and len(sessions) == 2, len(sessions))

    print("4. disable while the thread is stuck in connect()")
    put({"enabled": False})
    until(lambda: PID not in skh._connections)
    real_cc = socket.create_connection
    gate, entered, late = threading.Event(), threading.Event(), []

    def slow_cc(addr, timeout=None):
        entered.set()
        gate.wait(10)
        s = real_cc(addr, timeout=timeout)
        late.append(s)
        return s

    skh.socket.create_connection = slow_cc
    n0 = len(sessions)
    del cap.msgs[:]
    put({"enabled": True})
    check("4a. thread is inside connect()", entered.wait(2.0))
    stuck = skh._connections[PID]['thread']
    r, dt = put({"enabled": False})
    check("4b. disabling answers at once although the thread cannot be interrupted",
          r.status_code == 200 and dt < 1.5, f"{dt:.2f} s")
    skh.socket.create_connection = real_cc
    put({"enabled": True})                                  # re-enabled: NEW entry, same id
    check("4c. the re-enabled panel connects", until(lambda: skh.is_connected(PID)))
    fresh = skh._connections[PID]
    gate.set()                                              # the old connect() returns now
    check("4d. the old thread ends", until(lambda: not stuck.is_alive(), 3.0))
    check("4e. its late socket is closed (panel sees EOF)",
          until(lambda: len(sessions) == n0 + 2, 2.0) and until(
              lambda: sum(s['eof'].is_set() for s in sessions[n0:]) == 1, 2.0),
          [s['eof'].is_set() for s in sessions[n0:]])
    check("4f. the re-enabled panel's state is untouched (still connected, its own socket)",
          skh._connections.get(PID) is fresh and fresh['connected'] is True
          and fresh['sock'] is not None and (not late or fresh['sock'] is not late[0]))

    check("4g. only the re-enabled session is announced as connected (the late one says nothing)",
          sum("connected to" in m for m in cap.msgs) == 1, [m for m in cap.msgs if "connected to" in m])

    print("5. unreachable panel")
    put({"enabled": False})
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()                                            # nothing listens there → refused
    put({"port": dead_port, "enabled": True})
    until(lambda: (client.get("/api/skaarhoj/panels").get_json()[0].get("unreachable_since")) is not None)
    row = client.get("/api/skaarhoj/panels").get_json()[0]
    check("5a. GET: connected False, error text, unreachable_since = a recent epoch",
          row["connected"] is False and row["error"]
          and isinstance(row.get("unreachable_since"), float)
          and abs(time.time() - row["unreachable_since"]) < 10, row)
finally:
    skh.stop()
    srv.close()

print()
if failures:
    print(f"\033[31m{len(failures)} failure(s)\033[0m out of {total[0]} check(s):")
    for f in failures:
        print(f"   · {f}")
    sys.exit(1)
print(f"\033[32m{total[0]} check(s), 0 failure(s)\033[0m")
sys.exit(0)
