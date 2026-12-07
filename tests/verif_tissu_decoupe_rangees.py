#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Fabric: a wall is cut into ROWS first, so a shard's tiles sit side by side, not stacked.

In slice mode a shard composes and publishes top-down, band by band: two tiles stacked in one
shard serialize (the bottom tile's work waits for the top source to finish arriving). Measured on
dl380-1 on 2026-12-04: a 2x2 wall cut into two COLUMNS gave shard 1523 (two 2110 sources stacked)
~7 ms of work after the slot and ~0.3 slot lost per second.

Checks on the real app.compositor_fabric (pure, no base, no network):
  1. 2x2, 2x3, 3x2, 3x3, 4x4 grids: no shard holds stacked tiles (several distinct y);
  2. the 2x3 case: the vertical cut is perfectly balanced, the row cut is not — rows still win
     (ROW_CUT_SLACK covers a third of imbalance, the minimum for an odd number of rows);
  3. a very lopsided row cut still loses to a balanced column cut (the slack is bounded);
  4. a single column has no row alternative: it is still cut (stacking is then unavoidable);
  5. the guillotine invariant holds: the shards' bboxes never overlap;
  6. plan_fabric on the dl380-1 bench wall (2x2, 1080p) gives two 1920x540 row shards.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import compositor_fabric as cf  # noqa: E402

fails = []


def check(ok, msg):
    print((" ok    " if ok else " FAIL  ") + msg)
    if not ok:
        fails.append(msg)


def grid(cols, rows, W=1920, H=1080):
    w, h = W // cols, H // rows
    return [dict(x=c * w, y=r * h, w=w, h=h, id="%d%d" % (r, c)) for r in range(rows) for c in range(cols)]


def stacked(parts):
    return sum(1 for p in parts if len({e["y"] for e in p}) > 1)


def overlap(parts):
    boxes = [cf._bbox(p) for p in parts]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            if a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]:
                return True
    return False


BUDGET = 1920 * 1080 // 2
# 1 + 5
for cols, rows, mx in ((2, 2, 2), (2, 3, 2), (3, 2, 3), (3, 3, 3), (4, 4, 4), (4, 4, 2)):
    parts = cf._guillotine_partition(grid(cols, rows), mx, BUDGET, force=True)
    check(stacked(parts) == 0 and len(parts) > 1, "%dx%d (max %d per shard): no stacked shard, %d shards"
          % (cols, rows, mx, len(parts)))
    check(not overlap(parts), "%dx%d: shard bboxes do not overlap" % (cols, rows))
# 2
check(abs(cf.ROW_CUT_SLACK - 0.34) < 1e-9, "ROW_CUT_SLACK = 0.34 (a third of imbalance, just above)")
cut = cf._best_cut(grid(2, 3))
check(cut is not None and cut[0] == "y", "2x3: the row cut wins over the perfectly balanced column cut")
# 3
lop = [dict(x=0, y=0, w=960, h=100, id="a"), dict(x=960, y=0, w=960, h=100, id="b"),
       dict(x=0, y=100, w=960, h=980, id="c"), dict(x=960, y=100, w=960, h=980, id="d")]
cut = cf._best_cut(lop)
check(cut is not None and cut[0] == "x", "a strip of 100 px against 980 px: the balanced column cut wins")
# 4
parts = cf._guillotine_partition(grid(1, 4), 2, BUDGET, force=True)
check(len(parts) == 2 and stacked(parts) == 2, "single column: still cut in two (stacking unavoidable)")
# 6
cells = [dict(path="/dev/shm/mire-dl380-1", x=0, y=0, w=960, h=540, in_w=1920, in_h=1080),
         dict(path="/dev/shm/2110-io-dl380-1_1", x=960, y=0, w=960, h=540, in_w=1920, in_h=1080),
         dict(path="/dev/shm/2110-io-dl380-1_2", x=0, y=540, w=960, h=540, in_w=1920, in_h=1080),
         dict(path="/dev/shm/2110-io-dl380-1_3", x=960, y=540, w=960, h=540, in_w=1920, in_h=1080)]
params = {"out_width": 1920, "out_height": 1080, "flux_config": cells, "chroma": "422", "bit_depth": 8}
plan = cf.plan_fabric({1521: params})
shards = [n for n in plan["nodes"].values() if n.get("kind") == "shard"]
rows = sorted(tuple(sorted(w["path"].rsplit("/", 1)[-1] for w in n["windows"])) for n in shards)
check([tuple(n["out_wh"]) for n in shards] == [(1920, 540), (1920, 540)],
      "bench wall: two 1920x540 shards: %r" % [n["out_wh"] for n in shards])
check(rows == [("2110-io-dl380-1_1", "mire-dl380-1"), ("2110-io-dl380-1_2", "2110-io-dl380-1_3")],
      "bench wall: top row (mire, 2110 #1), bottom row (2110 #2, #3): %r" % rows)

print("\n%d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
