#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""/api/nodes calls the agent WITH its credentials, and answers WITHOUT them.

The route strips `agent_token` and `node_cert` from each node before answering (a `lecteur`
account can read it). That stripping was moved ahead of the agent calls on 2026-12-05: the image
inventory and verify_image then reached the agent unauthenticated, were refused, and the error
was cached 20 s — every node read « unreachable » in the create palette while all were up
(2026-12-06). `?refresh=1` on /api/nodes/images-status kept working, which hid the cause.

Offline: throwaway database, agent calls replaced by recorders.

Checked against the code before the fix (HEAD of 2026-12-06, run from an exported copy): rc=1.

    ./venv/bin/python tests/verif_api_nodes_jeton_agent.py
"""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import config, database                  # noqa: E402
_DBF = os.path.join(tempfile.mkdtemp(prefix="verif_nodes_jeton_"), "t.db")
config.DB_PATH = _DBF
database.DB_PATH = _DBF
database._tls.__dict__.pop("conn", None)
database.init_db()
assert database.DB_PATH == _DBF

ko = 0


def verifie(cond, label, detail=None):
    global ko
    print(("  OK    " if cond else "  ÉCHEC ") + label + ("" if cond or detail is None else "  (%s)" % (detail,)))
    if not cond:
        ko += 1


from app.auth import hash_password                # noqa: E402
database.db_create_user("admin_t", hash_password("x"), "admin")
UID = database.db_get_user("admin_t")["id"]
NID = database.db_add_node("n1", "192.0.2.10")
database.db_update_node(NID, agent_url="http://192.0.2.10:9100", agent_token="secret-token",
                        node_cert="CERT", capabilities='["compute"]')

import main as app_main                           # noqa: E402
from app import core_pool, docker_driver, gpu_pool, node_driver, node_health  # noqa: E402
from app.routes import nodes as nodes_routes      # noqa: E402

seen = {}


def _images(n):
    seen["images"] = (n.get("agent_token"), n.get("node_cert"))
    return {"compute": {"expected": True, "present": True, "tag": "bobi-compute:1"}}


def _verify(n):
    seen["verify"] = (n.get("agent_token"), n.get("node_cert"))
    return True, ""


node_driver.ensure_registered = lambda n: False
nodes_routes.node_images_state = _images
docker_driver.verify_image = _verify
core_pool.cores_status = lambda nid: {}
gpu_pool.gpu_status = lambda nid: {}
node_health.latest = lambda: {"nodes": {str(NID): {"ok": True, "ts": time.time() - 3}}}

app = app_main.app
app.config["TESTING"] = True
cli = app.test_client()
with cli.session_transaction() as s:
    s["user_id"] = UID

print("1. /api/nodes : appels à l'agent AUTHENTIFIÉS")
r = cli.get("/api/nodes")
verifie(r.status_code == 200, "la route répond", r.status_code)
verifie(seen.get("images") == ("secret-token", "CERT"),
        "★★ l'inventaire d'images reçoit le jeton et le certificat du nœud", seen.get("images"))
# verify_image only runs for a node that expects bobi-mtl; give it one and read again.
nodes_routes.node_images_state = lambda n: (_images(n), {"mtl": {"expected": True}})[1]
cli.get("/api/nodes")
verifie(seen.get("verify") == ("secret-token", "CERT"),
        "★★ verify_image reçoit le jeton et le certificat du nœud", seen.get("verify"))

print("2. … et la réponse n'en contient aucun")
body = r.get_data(as_text=True)
verifie("secret-token" not in body and "CERT" not in body,
        "★★ ni le jeton ni le certificat ne sortent vers le navigateur")
n = r.get_json()["nodes"][0]
verifie(n.get("agent_auth") == "stored", "l'interface sait qu'un jeton est posé", n.get("agent_auth"))

print()
if ko:
    print("%d échec(s)" % ko)
    sys.exit(1)
print("Tout passe")
sys.exit(0)
