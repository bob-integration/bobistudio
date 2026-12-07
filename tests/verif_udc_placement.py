#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Node of an automatically created UDC (app/routes/cabling.py: _udc_home_node, _insert_udc).

An MXL flow is local to its node. The format watch inserted the UDC of a dl-360-1 engine on
dell-1 (2026-12-02), chosen by free capacity alone: two inter-node cables, no RDMA interface on
dl-360-1, black output. The UDC now goes to the consumer's node, else the producer's, else the
capacity pick; an explicit node is still honoured.

The function is taken from the source and run against doubles: no database, no node.

    ./venv/bin/python tests/verif_udc_placement.py
"""
import ast
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "app", "routes", "cabling.py")

ko = 0


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{str(detail)[:300]}]"))
    if not cond:
        ko += 1


source = open(SRC, encoding="utf-8").read()
tree = ast.parse(source)
fonctions = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}

# Fake package so that the function's relative imports resolve to doubles.
NODE_OF = {}          # vmid -> node_id
ELIGIBLE = set()      # nodes able to host a compute container
CAPACITY_PICK = [None]
pkg, routes = types.ModuleType("fk"), types.ModuleType("fk.routes")
pkg.__path__, routes.__path__ = [], []
database, compute = types.ModuleType("fk.database"), types.ModuleType("fk.docker_compute")
database.db_get_container = lambda v: {"vmid": v, "node_id": NODE_OF.get(v)} if v in NODE_OF else None


def pick(prefer_id=None, deploy_type=None):
    if prefer_id and prefer_id in ELIGIBLE:
        return prefer_id
    return CAPACITY_PICK[0]


compute.pick_compute_node = pick
pkg.database, pkg.docker_compute = database, compute
sys.modules.update({"fk": pkg, "fk.routes": routes, "fk.database": database, "fk.docker_compute": compute})
env = {"__name__": "fk.routes.cabling", "__package__": "fk.routes"}
verifie("_udc_home_node" in fonctions, "_udc_home_node is defined")
exec(compile(ast.Module(body=[fonctions["_udc_home_node"]], type_ignores=[]), SRC, "exec"), env)
home = env["_udc_home_node"]


def cas(node_of, eligible, capacity, want, libelle):
    NODE_OF.clear(); NODE_OF.update(node_of)
    ELIGIBLE.clear(); ELIGIBLE.update(eligible)
    CAPACITY_PICK[0] = capacity
    got = home(1346, 1440)
    verifie(got == want, libelle, got)


print("1. where the UDC goes")
cas({1346: 55, 1440: 55}, {55, 35}, 35, 55, "★ producer and consumer on dl-360-1: UDC on dl-360-1, not the roomier dell-1")
cas({1346: 55, 1440: 35}, {55, 35}, 43, 55, "different nodes: the consumer's node wins")
cas({1346: 55, 1440: 35}, {35}, 43, 35, "consumer's node cannot host compute: the producer's")
cas({1346: 55, 1440: 42}, set(), 43, 43, "neither can: the capacity pick, as before")
cas({}, {55}, 43, 43, "containers unknown: the capacity pick")
cas({1346: 55, 1440: 55}, set(), None, None, "no eligible node at all: None (the caller raises its alert)")

print("2. _insert_udc uses it only when no node was asked for")
ins = ast.get_source_segment(source, fonctions["_insert_udc"])
verifie("pick_compute_node(node_id) if node_id" in ins and "else _udc_home_node(to_vmid, from_vmid)" in ins,
        "explicit node_id still honoured, otherwise _udc_home_node(consumer, producer)", ins[:0])
verifie(ins.count("pick_compute_node(") == 1, "no other placement path left in _insert_udc")

print()
print("OK" if not ko else f"{ko} FAILED")
sys.exit(1 if ko else 0)
