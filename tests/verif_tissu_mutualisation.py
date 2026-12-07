#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Fabric pooling: a wall shares a zone with other walls only if its setting says so (2026-12-06).

Decided with Cyril on 2026-12-04, confirmed 2026-12-06 (« gardons les 2 réglages »): pooling is a
setting PER WALL, independent of the level and of « cut when it saturates »:
  own (Calcul propre, default) · proposed (Mutualiser si proposé) · auto (Mutualiser d'office).
Until then every cut wall shared a common cell silently.

Offline (throwaway database, the REAL compositor_fabric.reconcile_fabric with stub callbacks):
  1. plan_fabric: pool=None shares (unchanged), a wall outside `pool` keeps the common cell in
     its own shards, both inside share it;
  2. reconcile, both « own » (and an unknown mode): no shared node, no proposal;
  3. both « auto »: one shared node read by both walls;
  4. both « proposed »: no shared node live, a proposal naming both walls (recut), applied with
     regroup → shared;
  5. one « auto », one « own »: nothing shared (sharing takes two);
  6. deploy wiring: pooling_modes reads `fabric_pooling` (proposed/auto only), the reconcile call
     passes `pooling=`; the API stores a mode per instance and refuses an unknown one.

MUTATIONS, MUT_POOL=<name> — each must give rc=1:
    pool_ignore    plan_fabric ignores `pool`
    default_auto   a wall without a mode shares (old behaviour)
    no_asked       « proposed » walls are never proposed
    regroup_off    applying a proposal does not pool « proposed » walls

    ./venv/bin/python tests/verif_tissu_mutualisation.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import config, database                                              # noqa: E402

_TMP = os.path.join(tempfile.mkdtemp(prefix="verif_pool_"), "t.db")
config.DB_PATH = database.DB_PATH = _TMP
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import compositor_fabric as cf, deploy, settings                     # noqa: E402

MUT = os.environ.get("MUT_POOL") or ""
MUTATIONS = {
    "pool_ignore": ('    _pooled = {k: d for k, d in decomps.items() if pool is None or k in pool}',
                    '    _pooled = dict(decomps)'),
    "default_auto": ('DEFAULT_POOLING = "own"', 'DEFAULT_POOLING = "auto"'),
    "no_asked": ('    _asked = {v for v in mvs if _mode(v) == "proposed"}', '    _asked = set()'),
    "regroup_off": ('or (regroup and _mode(v) == "proposed")}', 'or (False and _mode(v) == "proposed")}'),
}
if MUT:
    if MUT not in MUTATIONS:
        print("unknown mutation:", MUT)
        sys.exit(2)
    _old, _new = MUTATIONS[MUT]
    _src = open(cf.__file__, encoding="utf-8").read()
    if _src.count(_old) != 1:
        print("mutation %s: pattern found %d times — the guard is stale" % (MUT, _src.count(_old)))
        sys.exit(1)
    exec(compile(_src.replace(_old, _new), cf.__file__, "exec"), cf.__dict__)
    print("MUTATION active:", MUT)

ko = 0


def check(cond, label, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


def wall(vmid, common="/dev/shm/common"):
    """4 cells in a 2×2 grid; the first one is the same source in every wall."""
    cells = []
    for i in range(4):
        src = common if i == 0 else "/dev/shm/w%d_%d" % (vmid, i)
        cells.append({"path": src, "name": "S", "x": (i % 2) * 960, "y": (i // 2) * 540,
                      "w": 960, "h": 540, "in_w": 1920, "in_h": 1080})
    return {"out_width": 1920, "out_height": 1080, "shm_out": "wall%d" % vmid, "flux_config": cells,
            "overlays": [], "fps": 50}


A, B = 100, 101
WALLS = {str(A): wall(A), str(B): wall(B)}


def kinds(plan):
    return sorted(n["kind"] for n in plan["nodes"].values())


# 1. plan_fabric
print("1. plan_fabric and its pool")
check("shared" in kinds(cf.plan_fabric(WALLS, 2)), "1a. pool=None: the common cell is shared (unchanged)")
p = cf.plan_fabric(WALLS, 2, pool={str(A)})
check("shared" not in kinds(p), "1b. only one wall in the pool: nothing shared", kinds(p))
p = cf.plan_fabric(WALLS, 2, pool={str(A), str(B)})
check(kinds(p).count("shared") == 1, "1c. both in the pool: one shared node", kinds(p))

# 2-5. reconcile_fabric
_ref = [2000]


def run(pooling, regroup=False, node=None, base=None):
    """Two walls with a common cell on a fresh node. The fabric registry is keyed by signature
    across nodes (known defect, 2026-11-25): each run gets its own sources (`base`)."""
    a, b = (base or _ref[0]), (base or _ref[0]) + 1
    common = "/dev/shm/common%d" % a
    pooling = {(a if k == A else b): m for k, m in pooling.items()}
    created = []

    def deploy_fn(name, params, hostname):
        _ref[0] += 1
        created.append(name)
        return _ref[0]
    nid = node if node is not None else database.db_add_node("fab-%d" % _ref[0], "127.0.0.1")
    res = cf.reconcile_fabric(nid, {a: wall(a, common), b: wall(b, common)}, {a: 40.0, b: 40.0}, deploy_fn,
                              lambda n: None, lambda v, p: None, lambda v, p: None,
                              max_cells_per_shard=2, pooling=pooling, regroup=regroup)
    rows = database.db_fabric_all(nid)
    res["walls"] = (a, b)
    return nid, res, [r for r in rows if r.get("kind") == "shared"]


print("2. both « own » (the default)")
_n, res, sh = run({A: "own", B: "garbage"})
check(not sh, "2a. no shared node", sh)
check(not res.get("proposal"), "2b. nothing proposed", res.get("proposal"))
_n, res, sh = run({})
check(not sh, "2c. no mode at all = own: no shared node", sh)

print("3. both « auto »")
_n, res, sh = run({A: "auto", B: "auto"})
import json as _json                                                            # noqa: E402
check(len(sh) == 1 and sorted(_json.loads(sh[0]["parents"])) == sorted(str(v) for v in res["walls"]),
      "3. one shared node read by both walls", sh)

print("4. both « proposed »")
nid, res, sh = run({A: "proposed", B: "proposed"})
prop = res.get("proposal") or {}
check(not sh, "4a. nothing shared live", sh)
check(sorted(prop.get("recut") or []) == list(res["walls"]), "4b. ★ a proposal naming both walls", prop)
_n, res, sh = run({A: "proposed", B: "proposed"}, regroup=True, node=nid, base=res["walls"][0])
check(len(sh) == 1, "4c. ★ applied (regroup): the common cell is shared", sh)

print("5. one « auto », one « own »")
_n, res, sh = run({A: "auto", B: "own"})
check(not sh, "5. sharing takes two: nothing shared", sh)

print("6. wiring")
check(deploy.pooling_modes() == {}, "6a. nothing set: no wall pools")
settings.set("fabric_pooling", {"u-a": "auto", "u-b": "proposed", "u-c": "own", "u-d": "x"})
check(deploy.pooling_modes() == {"u-a": "auto", "u-b": "proposed"}, "6b. only proposed/auto kept",
      deploy.pooling_modes())
src = open(deploy.__file__, encoding="utf-8").read()
check("pooling=pooling," in src and 'pooling[vmid] = _pooling.get(' in src,
      "6c. the deploy reconcile passes each wall's mode")
api = open(os.path.join(ROOT, "app", "routes", "fabric_api.py"), encoding="utf-8").read()
check('/api/fabric/walls/<int:vmid>/pooling' in api and '"fabric_pooling"' in api,
      "6d. the Murs API stores the mode")

print("\n✗ %d failure(s)" % ko if ko else "\nOK — pooling per wall")
sys.exit(1 if ko else 0)
