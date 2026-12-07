#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Multiview consumers: a source format change that keeps the SIZE is still propagated.

`refresh_consumers_of_source` used to rewrite a multiview cell's declared source format only when
in_w/in_h changed. A source going 1080p50 -> 1080i25 kept its size: wall 1406 on dl-360-1
(2026-12-02) kept « p50 » for a 25i source — wrong format label, and a cell signature differing
from a wall deployed later, so the fabric computed the same tile three times.

Checks `_cell_format_update` (the real function, extracted from app/deploy.py, no import of the
app): cadence, scan, colorimetry and size each trigger; the same format written another way
("25.0" vs 25) does not; absent fields in the flow keep the stored value; the input is not mutated;
and the refresh loop uses it.
"""
import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = (ROOT / "app/deploy.py").read_text()
fails = []


def check(ok, msg):
    print((" ok    " if ok else " FAIL  ") + msg)
    if not ok:
        fails.append(msg)


tree = ast.parse(SRC)
fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_same_fps", "_cell_format_update")]
check(len(fns) == 2, "helpers found in app/deploy.py")
ns = {}
exec(compile(ast.Module(body=fns, type_ignores=[]), "deploy", "exec"), ns)
upd = ns["_cell_format_update"]

cell = {"path": "/dev/shm/src_4", "in_w": 1920, "in_h": 1080, "in_fps": "50.0", "in_scan": "p",
        "in_colorimetry": "709", "x": 0, "y": 360}
snap = dict(cell)
fmt_i25 = {"w": 1920, "h": 1080, "fps": "25.0", "scan": "i", "colorimetry": "709"}
r = upd(cell, fmt_i25)
check(r is not None and r["in_fps"] == "25.0" and r["in_scan"] == "i" and r["in_w"] == 1920
      and r["x"] == 0 and r["y"] == 360, "1080p50 -> 1080i25, same size: cadence and scan updated")
check(cell == snap, "the stored cell is not mutated")
check(upd(cell, {"w": 1920, "h": 1080, "fps": "50.0", "scan": "i", "colorimetry": "709"})["in_scan"] == "i",
      "scan alone triggers")
check(upd(cell, {"w": 1920, "h": 1080, "fps": 25, "scan": "p", "colorimetry": "709"})["in_fps"] == 25,
      "cadence alone triggers")
check(upd(cell, {"w": 1920, "h": 1080, "fps": "50.0", "scan": "p", "colorimetry": "2020"})["in_colorimetry"] == "2020",
      "colorimetry alone triggers")
r = upd(cell, {"w": 1280, "h": 720, "fps": "50.0", "scan": "p", "colorimetry": "709"})
check(r is not None and (r["in_w"], r["in_h"]) == (1280, 720), "size alone still triggers")
check(upd(cell, {"w": 1920, "h": 1080, "fps": 50, "scan": "p", "colorimetry": "709"}) is None,
      "same format, cadence written 50 vs \"50.0\": no update")
check(upd(cell, {"w": 1920, "h": 1080, "fps": None, "scan": None, "colorimetry": None}) is None,
      "flow without cadence/scan/colorimetry: stored values kept, no update")
check(upd({"in_w": 1920, "in_h": 1080}, {"w": 1920, "h": 1080, "fps": "25", "scan": "p", "colorimetry": ""})
      == {"in_w": 1920, "in_h": 1080, "in_fps": "25"}, "cell without a stored format: cadence written, defaults kept")
check("ne = _cell_format_update(e, fmt)" in SRC, "refresh_consumers_of_source uses _cell_format_update")

print("\n%d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
