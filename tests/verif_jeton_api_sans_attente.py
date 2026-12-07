#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""API token: resolving it never waits for the database write lock (2026-12-05).

The token marks its last use at most once a minute. That write used to run inside the request:
once a minute it waited for the write lock (up to 79 ms measured on a busy WAL) and a proxied
mixer command took 137 ms instead of 13. Checked here, another connection holding the write lock:
  1. a stale token resolves at once, without waiting for the lock;
  2. once the lock is released, last_used_at is written;
  3. a second resolution while a write is pending does not start another one.

Offline, throwaway database, no network.
"""
import os
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ECHECS = []


def verifier(cond, libelle, detail=None):
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ECHECS.append(libelle)


def main():
    rep = tempfile.mkdtemp()
    chemin = os.path.join(rep, "t.db")
    from app import config, database
    config.DB_PATH = chemin
    database.DB_PATH = chemin
    database._tls.__dict__.pop("conn", None)     # thread-local connection: isolate from prod
    database.init_db()
    from app.auth import hash_password
    database.db_create_user("admine", hash_password("Banc-Jeton-2026!"), "admin")
    uid = database.db_get_user("admine")["id"]
    tid, jeton = database.db_api_token_creer(uid, label="banc")

    def last_used():
        return sqlite3.connect(chemin).execute(
            "SELECT last_used_at FROM api_tokens WHERE id=?", (tid,)).fetchone()[0]

    verrou = sqlite3.connect(chemin, isolation_level=None)
    verrou.execute("BEGIN IMMEDIATE")                # another writer holds the lock
    t0 = time.perf_counter()
    u = database.db_api_token_resoudre(jeton, "10.0.0.1")
    dt = (time.perf_counter() - t0) * 1000
    verifier(u is not None and u["id"] == uid, "the token resolves to its user")
    verifier(dt < 200, "★★★ resolution does not wait for the write lock", "%.0f ms" % dt)
    database.db_api_token_resoudre(jeton, "10.0.0.1")
    verifier(len([t for t in database._token_touch_pending.values() if t.is_alive()]) <= 1,
             "a second resolution does not start another write")
    verifier(last_used() is None, "nothing written while the lock is held")
    verrou.execute("ROLLBACK")
    database.api_token_touch_wait()
    verifier(bool(last_used()), "last_used_at written once the lock is released", last_used())

    print("\n%s" % ("OK" if not ECHECS else "%d ÉCHEC(S)" % len(ECHECS)))
    return 1 if ECHECS else 0


if __name__ == "__main__":
    sys.exit(main())
