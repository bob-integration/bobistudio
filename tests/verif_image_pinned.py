#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Pinned engine image (2026-12-06), offline, throwaway DB.

An mtl build writes its tag into `nodes.image` of every node it lands on. A node that runs a
bench image was switched back to the fleet tag by the next build, then by its next restart.
A node with `image_pinned=1` keeps its `nodes.image`:
  1. `record_node_only_tag` (node_only build, rollback) skips the pinned node, alerts once;
  2. `_autofill_nodes_image` (shared-image path) skips it too;
  3. an unpinned node is still updated; other fields (compute_gpu_image) ignore the pin;
  4. `db_update_node` stores the flag (outside its whitelist it would be swallowed).

    ./venv/bin/python tests/verif_image_pinned.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="verif_image_pinned_")
from app import config, database                                              # noqa: E402
config.DB_PATH = database.DB_PATH = os.path.join(TMP, "t.db")
database._tls.__dict__.pop("conn", None)
database.init_db()
from app.routes import images as im                                           # noqa: E402

ko = 0


def check(cond, label, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


def pinned_alerts():
    return [a for a in database.db_get_alerts() if a.get("msg_key") == "alert.image.tag_pinned"]


BENCH, OLD, NEW = "bobi-mtl:0.108.9-bench", "bobi-mtl:0.108.10", "bobi-mtl:0.108.11"
a = database.db_add_node("bench", "10.0.0.1", mtl_capable=1, image=BENCH)
b = database.db_add_node("fleet", "10.0.0.2", mtl_capable=1, image=OLD)

print("4. db_update_node stores the flag")
database.db_update_node(a, image_pinned=True)
check(database.db_get_node(a).get("image_pinned") == 1, "image_pinned=1 stored",
      database.db_get_node(a).get("image_pinned"))

print("1. node_only build / rollback")
im.record_node_only_tag("mtl", a, NEW)
im.record_node_only_tag("mtl", b, NEW)
check(database.db_get_node(a)["image"] == BENCH, "pinned node keeps its image", database.db_get_node(a)["image"])
check(database.db_get_node(b)["image"] == NEW, "unpinned node takes the new tag", database.db_get_node(b)["image"])
check(len(pinned_alerts()) == 1, "one alert names the kept tag", len(pinned_alerts()))
im.record_node_only_tag("mtl", a, BENCH)
check(len(pinned_alerts()) == 1, "no alert when the tag is already the pinned one", len(pinned_alerts()))

print("2. shared-image autofill path")
_saved = (im._node_expects_image, im._image_present_node)
im._node_expects_image = lambda which, n: True
im._image_present_node = lambda n, tag, force=False: True
try:
    im._autofill_nodes_image("mtl", "bobi-mtl:0.108.12")
finally:
    im._node_expects_image, im._image_present_node = _saved
check(database.db_get_node(a)["image"] == BENCH, "autofill skips the pinned node", database.db_get_node(a)["image"])
check(database.db_get_node(b)["image"] == "bobi-mtl:0.108.12", "autofill updates the other node")

print("3. the pin covers nodes.image only")
im.record_node_only_tag("compute-gpu", a, "bobi-compute-gpu:0.2")
check(database.db_get_node(a)["compute_gpu_image"] == "bobi-compute-gpu:0.2", "compute_gpu_image still written")

print("   unpinned again")
database.db_update_node(a, image_pinned=0)
im.record_node_only_tag("mtl", a, NEW)
check(database.db_get_node(a)["image"] == NEW, "after unpinning, the build tag is written")

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)
