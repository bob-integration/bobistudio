#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""A project restarted takes its containers' identity back (2026-12-06).

The instance uuid is an address (NMOS, /api/instances/<uuid>/…, emplacements). Restarting a
project whose containers were destroyed is not a copy: in the default mode it now takes the
snapshot's uuid back — unless a living container still holds it (a real copy next to the original),
which gets a new one. Checked offline (throwaway database; creation and deployment stubbed):
  1. original gone → the new container carries the snapshot's uuid;
  2. original still there → the copy gets a NEW uuid, the original keeps its own;
  3. an emplacement bound to the old uuid is online again, on the new container, with nothing done;
  4. the snapshot cites the uuid the containers really carry.

    ./venv/bin/python tests/verif_projet_identite_reprise.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, database                  # noqa: E402
_DBF = os.path.join(tempfile.mkdtemp(prefix="projet_identite_db_"), "t.db")
config.DB_PATH = _DBF
database.DB_PATH = _DBF
database._tls.__dict__.pop("conn", None)
database.init_db()
assert database.DB_PATH == _DBF

ECHECS = []


def ok(cond, libelle, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond else "  [%s]" % (detail,)))
    if not cond:
        ECHECS.append(libelle)


from app import projects, docker_compute       # noqa: E402

# Snapshot: two correctors. « gone » was destroyed; « alive » still runs (vmid 207, same uuid).
snap = [{"vmid": 205, "hostname": "gone", "instance_uuid": "uuid-gone",
         "deploy_config": {"type": "color_corrector", "params": {}}},
        {"vmid": 207, "hostname": "alive", "instance_uuid": "uuid-alive",
         "deploy_config": {"type": "color_corrector", "params": {}}}]
pid = database.get_db().execute("INSERT INTO projects (name, snapshot) VALUES ('Atelier', '[]')").lastrowid
database.get_db().commit()
database.db_update_project_snapshot(pid, snap)
database.get_db().execute("UPDATE projects SET media_path=? WHERE id=?", (tempfile.mkdtemp(), pid))
database.get_db().commit()
database.db_upsert_container(207, "alive", 1, 512, "running")
database.db_set_instance_uuid(207, "uuid-alive")
ROLE = database.db_role_create("Correcteur régie 1", instance_uuid="uuid-gone")
ok(not database.db_role_container(ROLE["num"]), "0. the emplacement is offline before the restart")

_next = [213]
CREES = {}


def _fake_create(node_id, deploy_type, hostname=None):
    v = _next[0]
    _next[0] += 1
    database.db_upsert_container(v, hostname, 1, 512, "running")
    CREES[hostname.rsplit("-", 1)[-1] if hostname else v] = v
    return v


docker_compute.pick_compute_node = lambda *a, **k: 1
docker_compute.creer_container_compute = _fake_create
projects.deployer_script = lambda *a, **k: True
projects.planifier_restore = lambda snapshot: {"can_restore": True, "remaps": [],
                                               "hostname_conflicts": [], "shm_conflicts": []}

res = projects.restaurer_projet(pid)                      # default mode (not « move »)
ok(res.get("ok") == 2, "restart: both created", res)
v_gone = next((v for h, v in CREES.items() if h.endswith("gone")), None)
v_copy = next((v for h, v in CREES.items() if h.endswith("alive")), None)
u_gone = (database.db_get_container(v_gone) or {}).get("instance_uuid")
u_copy = (database.db_get_container(v_copy) or {}).get("instance_uuid")
ok(u_gone == "uuid-gone", "★★★ 1. original gone → its identity is taken back", (v_gone, u_gone))
ok(u_copy and u_copy != "uuid-alive", "★★★ 2. original still there → the copy gets a new identity",
   (v_copy, u_copy))
ok((database.db_get_container(207) or {}).get("instance_uuid") == "uuid-alive",
   "2b. … and the original keeps its own")
srv = database.db_role_container(ROLE["num"]) or {}
ok(srv.get("vmid") == v_gone, "★★★ 3. the emplacement is online again, on the new container",
   srv.get("vmid"))
p = database.db_get_project(pid)
cited = {sc["vmid"]: sc.get("instance_uuid") for sc in p["snapshot"]}
ok(cited.get(v_gone) == "uuid-gone" and cited.get(v_copy) == u_copy,
   "4. the snapshot cites the uuids the containers carry", cited)

if ECHECS:
    print("\n%d FAILURE(S)" % len(ECHECS))
    sys.exit(1)
print("\nOK")
