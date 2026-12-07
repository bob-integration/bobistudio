#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Three periodic requests that computed what their page never read (survey of 2026-12-04).

Held here, offline (throwaway database, no network):
  1. /api/nodes?light=1, the 5 s status-dot poll of Réglages → Nœuds: no re-registration, no
     image inventory, no verify_image, no core or GPU pool; still online, last_seen_s,
     containers and the agent fields, and still no secret. The page merges it into the full list.
  2. Réglages, 2 s loop: the CPU map refreshes on the CPU tab (it targeted the Cluster tab), and
     host_cpu_count runs its ssh once per host, never keeping a failure.
  3. scripts.js on the Projects page: no /api/alerts without an alert list, no /api/containers
     right after the project sheet fetched it; the Containers page still gets both.

MUTATIONS, POLL_MUTATION=lourd | cpu | alertes — each must give rc=1.

    ./venv/bin/python tests/verif_polls_sans_gaspillage.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MUT = os.environ.get("POLL_MUTATION")

from app import config, database                  # noqa: E402
_DBF = os.path.join(tempfile.mkdtemp(prefix="verif_polls_db_"), "t.db")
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


def read(rel):
    return open(os.path.join(ROOT, rel), encoding="utf-8").read()


print("1. /api/nodes?light=1")
from app.auth import hash_password                # noqa: E402
database.db_create_user("admin_t", hash_password("x"), "admin")
UID = database.db_get_user("admin_t")["id"]
NID = database.db_add_node("n1", "192.0.2.10")
database.db_update_node(NID, agent_token="secret-token", agent_version="1.2.3")
database.db_upsert_container(301, "c1")
with database.get_db() as db:
    db.execute("UPDATE containers SET node_id=? WHERE vmid=301", (NID,))

import main as app_main                           # noqa: E402
from app import core_pool, docker_driver, gpu_pool, node_driver, node_health  # noqa: E402
from app.routes import nodes as nodes_routes      # noqa: E402
calls = []
node_driver.ensure_registered = lambda n: calls.append("register") or False
nodes_routes.node_images_state = lambda n: calls.append("images") or {"mtl": {"expected": True}}
docker_driver.verify_image = lambda n: calls.append("verify") or (True, "")
core_pool.cores_status = lambda nid: calls.append("cores") or {}
gpu_pool.gpu_status = lambda nid: calls.append("gpu") or {}
node_health.latest = lambda: {"nodes": {str(NID): {"ok": True, "ts": time.time() - 3}}}
if MUT == "lourd":
    nodes_routes.request = type("R", (), {"args": {}})()   # the light flag never reaches the route

app = app_main.app
app.config["TESTING"] = True
cli = app.test_client()
with cli.session_transaction() as s:
    s["user_id"] = UID
    s["username"] = "admin_t"

r = cli.get("/api/nodes?light=1")
light = r.get_json()
n = (light.get("nodes") or [{}])[0]
verifie(r.status_code == 200 and calls == [], "light: no register, images, verify_image, pools", calls)
verifie(n.get("online") is True and n.get("last_seen_s") == 3 and n.get("containers") == 1
        and n.get("agent_version") == "1.2.3" and "agent_bundled" in light,
        "light: online, last_seen_s, containers, agent fields", {k: n.get(k) for k in ("online", "last_seen_s", "containers", "agent_version")})
verifie(n.get("agent_auth") == "stored" and not {"agent_token", "ilo_password", "node_cert"} & set(n),
        "light: no secret leaves", sorted(n))
calls.clear()
full = cli.get("/api/nodes").get_json()
verifie({"register", "images", "verify", "cores", "gpu"} <= set(calls),
        "full: everything still computed (the spies bite)", sorted(set(calls)))
nf = full["nodes"][0]
verifie("agent_token" not in nf and nf.get("agent_auth") == "stored", "full: no secret either")
page = read("templates/settings.html")
body = page.split("async function majVoyantsNodes()")[1].split("\n}\n")[0]
verifie("fetch('/api/nodes?light=1')" in body, "the status dots use ?light=1")
verifie("Object.assign(byId.get(n.id) || {}, n)" in body and "window._nodesCache = d.nodes" not in body,
        "the light answer is MERGED into the full list (the enrolment list reads images)")

print("\n2. CPU map")
loop = page.split("let _liveAC = null;")[1].split("}, 2000);")[0]
if MUT == "cpu":
    loop = loop.replace("getElementById('set-tab-cpu')", "getElementById('set-tab-proxmox')")
m = re.search(r"getElementById\('(set-tab-[a-z]+)'\);\s*if \(_ct && _ct\.style\.display !== 'none'\) \{\s*rafraichirCpu\(sig\);", loop)
verifie(m and m.group(1) == "set-tab-cpu", "the 2 s loop refreshes the map on the CPU tab", m and m.group(1))
verifie('id="set-tab-cpu"' in page and 'id="cpu_map"' in page.split('id="set-tab-cpu"')[1].split('<div id="set-tab-')[0],
        "cpu_map is inside set-tab-cpu")
from app import host_ops                          # noqa: E402
ssh = []
answers = iter([(255, "", "unreachable"), (0, "48\n", ""), (0, "99\n", "")])
host_ops.ssh_run = lambda h, cmd, **k: ssh.append(h) or next(answers)
host_ops._cpu_count_memo.clear()
a = host_ops.host_cpu_count("h1")
b = host_ops.host_cpu_count("h1")
c = host_ops.host_cpu_count("h1")
verifie(a[0] is False and b == (True, 48, "ok") and c == (True, 48, "ok") and len(ssh) == 2,
        "nproc: failure retried, success kept (2 ssh for 3 calls)", (a, b, c, len(ssh)))

print("\n3. scripts.js poller")
js = read("static/scripts.js")
fn = "async function rafraichirDonnees()" + js.split("async function rafraichirDonnees()")[1].split("\n}\n")[0] + "\n}\n"
if MUT == "alertes":
    fn = fn.replace("!!document.getElementById('alerts-list')", "true")
harness = fn + r"""
const out = [];
async function run(hasAlerts, freshMs) {
    const urls = [];
    global.document = {getElementById: id => (id === 'alerts-list' && hasAlerts) ? {} : null};
    global.window = {_containersAt: freshMs == null ? undefined : Date.now() - freshMs};
    global.fetch = async u => { urls.push(u); return {json: async () => []}; };
    global.alertsQueryString = () => '';
    global.updateContainers = () => {};
    global.updateAlerts = () => {};
    global.console = {error: () => {}};
    await rafraichirDonnees();
    out.push(urls);
}
(async () => { await run(true, null); await run(false, 1000); await run(false, 6000);
               process.stdout.write(JSON.stringify(out)); })();
"""
res = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=30)
got = json.loads(res.stdout or "null") if res.returncode == 0 else res.stderr[-300:]
verifie(isinstance(got, list) and got[0] == ["/api/containers", "/api/alerts"],
        "Containers page: containers and alerts", got)
verifie(isinstance(got, list) and got[1] == [], "Projects page, sheet fetched 1 s ago: nothing", got)
verifie(isinstance(got, list) and got[2] == ["/api/containers"], "Projects page, stale: containers only", got)
proj = read("templates/projects.html")
verifie("updateContainers(list); window._containersAt = Date.now();" in proj,
        "the project sheet shares its /api/containers with scripts.js")

print()
if ko:
    print("✗ %d failure(s)" % ko)
    sys.stdout.flush()
    os._exit(1)
print("✓ all green")
sys.stdout.flush()
os._exit(0)
