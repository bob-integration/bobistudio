#!/usr/bin/env python3
"""Guard: reading the Recette page (GET /api/tests) does not rewrite its store (2026-12-05).

The page polls every 12 s per open tab. Each GET used to persist the builtin merge — read,
rewrite and re-read the whole store (1.8 MB on the work instance), ~100 ms of GIL during which
every other request of the orchestrator waited (a proxied mixer command: 9 → 100-190 ms).
Checked here: the first GET persists the merge (a new builtin item reaches the file), the next
ones do not write, and a GET still returns the builtin items.

Store in a throwaway directory; no database, no network."""
import json, os, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask
from app import auth, testplan as tp

TMP = tempfile.mkdtemp(prefix="recette_get_")
tp.STORE_PATH = os.path.join(TMP, "db_testplan.json")
tp.LOCK_PATH = tp.STORE_PATH + ".lock"
tp.IMAGES_DIR = os.path.join(TMP, "testplan_images")
tp.SEED_ITEMS = [("pt-1", "Zone", "Point 1", "", "")]
tp._seed_persisted = False
auth.current_user = lambda: {"id": 1, "username": "t"}
auth.has_perm = lambda p: True
tp._actif = lambda: True

app = Flask(__name__)
app.register_blueprint(tp.testplan_bp)
c = app.test_client()
echecs = []


def controle(intitule, cond, expl=""):
    print("  %-5s %s" % ("OK" if cond else "ÉCHEC", intitule))
    if not cond:
        echecs.append(intitule)
        if expl:
            print("        → %s" % expl)


ecritures = []
_save = tp._save
tp._save = lambda store: (ecritures.append(1), _save(store))[1]

r = c.get("/api/tests")
controle("first GET persists the builtin merge", len(ecritures) == 1 and os.path.exists(tp.STORE_PATH),
         ecritures)
with open(tp.STORE_PATH, encoding="utf-8") as f:
    controle("the builtin item is in the file", any(it["id"] == "pt-1" for it in json.load(f)["items"]))

for _ in range(5):
    r = c.get("/api/tests")
controle("★★★ next GETs do not write the store", len(ecritures) == 1, "%d writes" % len(ecritures))
controle("a GET still returns the builtin items",
         r.status_code == 200 and [it["id"] for it in r.get_json()["items"]] == ["pt-1"], r.get_json())

print("\n%s" % ("OK" if not echecs else "%d ÉCHEC(S)" % len(echecs)))
sys.exit(1 if echecs else 0)
