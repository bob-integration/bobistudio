#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.
"""Lifecycle operations are journaled, WITH their actor (`ops_journal`, category `lifecycle`).

★ WHY THIS GUARD. On 2026-11-26, 15 containers were destroyed between 11:14:51 and 11:15:19 and
  no actor could be found: the ops journal recorded plugin commands, structure applies, macros and
  settings — not a single lifecycle operation. Nobody could say who destroyed, deployed or
  restarted what.

★ THE THREE TRAPS IT MEASURES, because re-introducing any of them is silent:
  1. THE ACTOR IS RESOLVED IN THE REQUEST THREAD. Every lifecycle route returns at once and
     dispatches into a `threading.Thread`; `current_actor()` falls back to `auto` outside a
     request context. So each operation here is run FROM A BACKGROUND THREAD with the actor the
     view resolved — and the line must say `user`. Resolve the actor in the worker instead and
     every human destroy is filed as "automatic": these checks go red.
  2. A DESTROY LINE SURVIVES THE ROW. After `detruire_container`, nothing in the database names
     what was destroyed: the line must carry the hostname, instance_uuid and plugin type captured
     BEFORE the deletion.
  3. THE MACHINE IS NOT A HUMAN. An automatic call (watch loop, cascade) is filed as `auto` with a
     named `detail`, never attributed to the last human who passed by.

Offline: disposable database, no network, no real container. The node drivers' shell/SSH calls and
the deploy body are stubbed; what is measured is the journaling, not the drivers.

    $ ./venv/bin/python tests/verif_journal_cycle_de_vie.py
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# ── Database isolation: a test NEVER opens production, not even read-only ─────────────
# Disposable database, set BEFORE the first access: the connection is memoized per thread, so
# overriding DB_PATH afterwards isolates nothing (documented trap).
import tempfile as _tempfile_iso                                            # noqa: E402
from app import config as _cfg_iso, database as _dbm_iso                    # noqa: E402
_cfg_iso.DB_PATH = _dbm_iso.DB_PATH = os.path.join(
    _tempfile_iso.mkdtemp(prefix="verif-opsj-cycle-"), "principale.db")
# ⚠ `PRODUCTION_DB_PATH` is left alone: it must keep naming the REAL production.
_dbm_iso._tls.__dict__.pop("conn", None)
_dbm_iso.init_db()

from app import containers, deploy, docker_compute, docker_driver     # noqa: E402
from app import host_driver_gate, ops_journal                         # noqa: E402
from app.database import (db_api_token_creer, db_create_user, db_get_container,       # noqa: E402
                          db_update_deploy_config, db_upsert_container_docker)

FAILS = 0


def check(cond, msg):
    global FAILS
    print(("ok   " if cond else "FAIL ") + msg)
    FAILS += 0 if cond else 1


# ─── Helpers ──────────────────────────────────────────────────────────────────────────

def lines(vmid=None, op=None):
    """Journal lines of category `lifecycle`, newest first."""
    out = []
    for r in ops_journal.query({"category": "lifecycle"}, limit=200):
        if vmid is not None and r.get("vmid") != vmid:
            continue
        lc = (r.get("details") or {}).get("lifecycle") or {}
        if op is not None and lc.get("op") != op:
            continue
        r["lc"] = lc
        out.append(r)
    return out


def one(vmid, op):
    rows = lines(vmid, op)
    return rows[0] if len(rows) == 1 else None


def make_container(vmid, hostname, type_="hello_world", node_id=None):
    db_upsert_container_docker(vmid, hostname, node_id, "bobi-cmp-%s" % vmid, status="running")
    db_update_deploy_config(vmid, type_, {})
    return (db_get_container(vmid) or {}).get("instance_uuid")


def in_thread(fn, *a, expect_exc=False, **kw):
    """Run `fn` the way a lifecycle route does: in a background thread, with NO request context.
    Any actor that reaches the journal must therefore have been passed down by the caller."""
    box = {}

    def _w():
        try:
            box["r"] = fn(*a, **kw)
        except BaseException as e:            # noqa: BLE001 — reported, never swallowed
            box["exc"] = e
    t = threading.Thread(target=_w)
    t.start()
    t.join(60)
    check(not t.is_alive(), "%s returned within 60 s" % getattr(fn, "__name__", fn))
    if expect_exc:
        check("exc" in box, "%s propagated its exception (the journal never swallows one)"
                            % getattr(fn, "__name__", fn))
    elif "exc" in box:
        check(False, "%s raised %r" % (getattr(fn, "__name__", fn), box["exc"]))
    return box.get("r")


OPERATOR = ops_journal.user_actor("operator-1")


# ─── 1. Destroy ───────────────────────────────────────────────────────────────────────

def t_destroy():
    vmid = 90001
    uuid = make_container(vmid, "t-destroy", "hello_world")
    in_thread(containers.detruire_container, vmid, actor=OPERATOR)
    check(db_get_container(vmid) is None, "destroy: the container row is gone")
    r = one(vmid, "destroy")
    check(r is not None, "destroy: exactly one lifecycle line")
    if not r:
        return
    # Trap 1 — the actor came from the view, not from the worker thread.
    check(r["actor_kind"] == "user" and r["actor_name"] == "operator-1",
          "destroy: actor = user operator-1 (not « automatique »), although journaled from a thread")
    # Trap 2 — the line survives the deletion of the row it describes.
    check(r["instance_label"] == "t-destroy", "destroy: hostname kept after the row is gone")
    check(r["instance_uuid"] == uuid, "destroy: instance_uuid kept after the row is gone")
    check(r["plugin_type"] == "hello_world", "destroy: plugin type kept after the row is gone")
    check("t-destroy" in (r.get("summary_text") or ""), "destroy: readable summary names the host")


def t_destroy_auto():
    """An internal call with no actor is `auto` — and that is an information, not a default."""
    vmid = 90002
    make_container(vmid, "t-destroy-auto")
    in_thread(containers.detruire_container, vmid)
    r = one(vmid, "destroy")
    check(r is not None and r["actor_kind"] == "auto",
          "destroy without actor: filed as automatic, never attributed to a human")


# ─── 2. Restart ───────────────────────────────────────────────────────────────────────

def t_restart():
    vmid = 90010
    make_container(vmid, "t-restart")
    _real = docker_compute.start_compute
    docker_compute.start_compute = lambda v, actor=None: True
    try:
        in_thread(containers.redemarrer_container, vmid, actor=OPERATOR)
        r = one(vmid, "restart")
        check(r is not None, "restart: exactly one lifecycle line")
        if r:
            check(r["actor_kind"] == "user" and r["actor_name"] == "operator-1",
                  "restart: actor = user operator-1, although journaled from a thread")
            check(r["lc"].get("ok") is True, "restart: success recorded")
    finally:
        docker_compute.start_compute = _real


def t_restart_watch_loop():
    """Trap 3 — an automatic restart names its source, so it cannot pass for a human gesture."""
    vmid = 90011
    make_container(vmid, "t-restart-auto")
    _real = docker_compute.start_compute
    docker_compute.start_compute = lambda v, actor=None: True
    try:
        in_thread(containers.redemarrer_container, vmid,
                  actor=ops_journal.auto_actor("surveillance"))
        r = one(vmid, "restart")
        check(r is not None and r["actor_kind"] == "auto" and r["actor_detail"] == "surveillance",
              "restart from the watch loop: auto, with « surveillance » as its source")
        check(r is not None and "surveillance" in (r.get("actor_text") or ""),
              "restart from the watch loop: the named source is readable")
    finally:
        docker_compute.start_compute = _real


# ─── 3. Deploy ────────────────────────────────────────────────────────────────────────

def _stub_deploy(result):
    """Replace the deploy BODY: what is measured is the journaling done by `deployer_script`."""
    def _f(*a, **kw):
        if isinstance(result, BaseException):
            raise result
        return result
    return _f


def t_deploy():
    vmid = 90020
    make_container(vmid, "t-deploy")
    _locked, _hold = deploy._deployer_script_locked, host_driver_gate.hold_if_missing
    host_driver_gate.hold_if_missing = lambda *a, **kw: False
    try:
        deploy._deployer_script_locked = _stub_deploy(True)
        in_thread(deploy.deployer_script, vmid, "hello_world", {}, actor=OPERATOR)
        r = one(vmid, "deploy")
        check(r is not None, "deploy: exactly one lifecycle line")
        if r:
            check(r["actor_kind"] == "user" and r["actor_name"] == "operator-1",
                  "deploy: actor = user operator-1, although journaled from a thread")
            check(r["lc"].get("ok") is True and r["lc"].get("type") == "hello_world",
                  "deploy: success and plugin type recorded")

        # A FAILED deploy is a fact too (the gesture happened).
        deploy._deployer_script_locked = _stub_deploy(False)
        in_thread(deploy.deployer_script, vmid, "hello_world", {}, actor=OPERATOR)
        ko = [x for x in lines(vmid, "deploy") if x["lc"].get("ok") is False]
        check(len(ko) == 1, "deploy: a refused deployment is journaled as a failure")

        # … and so is one that blew up: the line is written in a `finally`.
        deploy._deployer_script_locked = _stub_deploy(RuntimeError("boom"))
        in_thread(deploy.deployer_script, vmid, "hello_world", {}, actor=OPERATOR, expect_exc=True)
        ko = [x for x in lines(vmid, "deploy") if x["lc"].get("ok") is False]
        check(len(ko) == 2, "deploy: a deployment that raises is journaled too")
    finally:
        deploy._deployer_script_locked, host_driver_gate.hold_if_missing = _locked, _hold


# ─── 4. Create / recreate ─────────────────────────────────────────────────────────────

def _node(name="n-test", compute=True):
    from app.database import db_add_node, db_update_node
    nid = db_add_node(name, "127.0.0.1")
    db_update_node(nid, compute_image="bobi-compute:test", docker_network="br-test")
    return nid


def t_create_compute():
    nid = _node("n-compute")
    vmid = in_thread(docker_compute.creer_container_compute, nid, "hello_world",
                     hostname="t-create", actor=OPERATOR)
    check(isinstance(vmid, int), "create (compute): a vmid was allocated")
    if not isinstance(vmid, int):
        return
    r = one(vmid, "create")
    check(r is not None, "create (compute): exactly one lifecycle line")
    if r:
        check(r["actor_kind"] == "user" and r["actor_name"] == "operator-1",
              "create (compute): actor = user operator-1, although journaled from a thread")
        check(r["plugin_type"] == "hello_world" and r["lc"].get("node_id") == nid,
              "create (compute): plugin type and node recorded")
        check(r["instance_label"] == "t-create", "create (compute): hostname recorded")


def t_create_mtl():
    nid = _node("n-mtl")
    _verify = docker_driver.verify_image
    docker_driver.verify_image = lambda node: (True, "")
    try:
        vmid = in_thread(docker_driver.creer_container_docker, nid,
                         hostname="t-engine", deploy_type="2110_io", actor=OPERATOR)
        check(isinstance(vmid, int), "create (MTL): a vmid was allocated")
        if not isinstance(vmid, int):
            return
        r = one(vmid, "create")
        check(r is not None and r["actor_kind"] == "user" and r["actor_name"] == "operator-1",
              "create (MTL): actor = user operator-1, although journaled from a thread")
        check(r is not None and r["plugin_type"] == "2110_io",
              "create (MTL): engine type recorded")
    finally:
        docker_driver.verify_image = _verify


def t_recreate():
    nid = _node("n-recreate")
    vmid = 90030
    make_container(vmid, "t-recreate", node_id=nid)
    _saved = (docker_compute.ssh_run, docker_compute.status_compute,
              docker_compute.start_compute, docker_compute.image_courante_compute)
    docker_compute.ssh_run = lambda *a, **kw: (0, "", "")
    docker_compute.status_compute = lambda v: "absent"
    docker_compute.start_compute = lambda v, actor=None: True
    docker_compute.image_courante_compute = lambda v: "bobi-compute:test"
    try:
        in_thread(docker_compute.recreer_compute, vmid, actor=OPERATOR)
        r = one(vmid, "recreate")
        check(r is not None, "recreate: exactly one lifecycle line")
        if r:
            check(r["actor_kind"] == "user" and r["actor_name"] == "operator-1",
                  "recreate: actor = user operator-1, although journaled from a thread")
            check(r["lc"].get("ok") is True, "recreate: success recorded")
    finally:
        (docker_compute.ssh_run, docker_compute.status_compute,
         docker_compute.start_compute, docker_compute.image_courante_compute) = _saved


# ─── 5. The category is declared, and renders ─────────────────────────────────────────

def t_category():
    from app import ops_journal_rules as rules
    check("lifecycle" in rules.CATEGORIES,
          "the `lifecycle` category is in the closed vocabulary (filter + query accept it)")
    import json as _json
    for lang in ("fr", "en"):
        for op in ops_journal.LIFECYCLE_OPS:
            txt = ops_journal.render_details(
                "lifecycle", {"lifecycle": {"op": op, "host": "h1", "type": "t1"}}, lang=lang)
            check(bool(txt) and "{" not in txt and "opsj." not in txt,
                  "%s: %s renders without a missing key (%r)" % (lang, op, txt))
    cat = _json.load(open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "i18n", "fr.json"), encoding="utf-8"))
    check("opsj.cat.lifecycle" in cat, "the category label exists in the i18n catalogue")


# ─── 6. An API-token request resolves to its user, not to « automatique » ─────────────

def t_api_token():
    from app.auth import hash_password
    uid = db_create_user("jeton-user", hash_password("x" * 12), "admin")
    _tid, clair = db_api_token_creer(uid, label="test")
    import flask
    app = flask.Flask(__name__)
    app.secret_key = "t"
    with app.test_request_context("/api/containers/1", method="DELETE",
                                  headers={"Authorization": "Bearer " + clair}):
        a = ops_journal.current_actor()
    check(a.get("kind") == "user" and a.get("name") == "jeton-user",
          "API token: current_actor() resolves to its account, not « automatique » (%r)" % (a,))


def main():
    for fn in (t_destroy, t_destroy_auto, t_restart, t_restart_watch_loop, t_deploy,
               t_create_compute, t_create_mtl, t_recreate, t_category, t_api_token):
        fn()
    print("\n%s — %d failure(s)" % ("FAIL" if FAILS else "OK", FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
