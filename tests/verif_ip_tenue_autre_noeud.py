#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""An IP an orphan still holds on ANOTHER node must not be given out (2026-12-06).

A destroy that could not be verified (node frozen) deleted the row; the container survived the
node's reboot with its IP. A container then created on another node got the same address: a
conflict on the LAN, and an agent nobody could reach. The allocation only skipped the IPs held on
the TARGET node. Held here, offline (throwaway database, nodes doubled):
  1. site range: an IP held on node A is skipped when allocating on node B, and its unknown
     occupant is named in an alert;
  2. private subnet: the other nodes' IPs do not count (each node has its own subnet);
  3. ips_held_on_other_nodes reads every other node, never the target, and names the node;
  4. the deploy passes that view to the allocator.

    ./venv/bin/python tests/verif_ip_tenue_autre_noeud.py
"""
import os
import sys
import tempfile

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)

from app import config, database                                              # noqa: E402
_TMP = os.path.join(tempfile.mkdtemp(prefix="verif_ip_autre_noeud_"), "t.db")
config.DB_PATH = _TMP
database.DB_PATH = _TMP
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import allocations, container_net, docker_compute, settings          # noqa: E402

ko = 0


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


def alertes(vmid, cle):
    return [a for a in database.db_get_alerts(vmid=vmid) if cle in (a.get("msg_key") or "")]


settings.set("net_mode", "static")
settings.set("ip_start", "192.0.2.100")
settings.set("ip_end", "192.0.2.120")
a = database.db_add_node("node-a", "192.0.2.9", kind="docker")
b = database.db_add_node("node-b", "192.0.2.10", kind="docker")
database.db_update_node(a, docker_network="bobi-net")
database.db_update_node(b, docker_network="bobi-net")

print("\n1. site range: an IP held on node A is skipped on node B")
verifie(allocations.node_ip_bounds(b)[2] != "interne", "node B allocates from the site range",
        allocations.node_ip_bounds(b))
database.db_upsert_container_docker(1533, "console", b, "bobi-cmp-1533")
first = allocations._ip_range(b)[0]
ip = allocations.allocate_container_ip(1533, node_id=b, held_on_node={},
                                       held_elsewhere={first: "bobi-cmp-1518 (node-a)"})
verifie(ip is not None and ip != first, "the IP held on node A is not given out", (ip, first))
al = alertes(1533, "ip_tenue_hors_base")
verifie(bool(al) and "bobi-cmp-1518 (node-a)" in (al[0].get("msg_params") or ""),
        "the orphan and its node are named", al[:1])

print("\n2. private subnet: the other nodes do not count")
database.db_update_node(b, container_net_mode="interne")
database.db_upsert_container_docker(1534, "c1534", b, "bobi-cmp-1534")
lo = allocations._ip_range(b)[0]
ip2 = allocations.allocate_container_ip(1534, node_id=b, held_on_node={},
                                        held_elsewhere={lo: "bobi-cmp-9 (node-a)"})
verifie(ip2 == lo, "an IP held on another node stays free on a private subnet", (ip2, lo))
verifie(not alertes(1534, "ip_tenue_hors_base"), "… and raises no alert")

print("\n3. ips_held_on_other_nodes")
seen = []


def faux_inspect(node, name):
    seen.append(node["name"])
    return {"Containers": {"x": {"Name": "bobi-cmp-1518", "IPv4Address": "192.0.2.110/24"}}}


container_net.inspect_reseau = faux_inspect
held = docker_compute.ips_held_on_other_nodes(database.db_get_node(b))
verifie(seen == ["node-a"], "reads every other node, never the target", seen)
verifie(held == {"192.0.2.110": "bobi-cmp-1518 (node-a)"}, "names the container and its node", held)

print("\n4. the deploy passes it")
src = open(os.path.join(RACINE, "app", "docker_compute.py"), encoding="utf-8").read()
verifie("else ips_held_on_other_nodes(node)))" in src,
        "creer_container_compute feeds held_elsewhere to allocate_container_ip")

print()
if ko:
    print("✗ %d failure(s)" % ko)
    sys.exit(1)
print("✓ all green")
