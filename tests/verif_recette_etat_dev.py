#!/usr/bin/env python3
"""Guard: development state of an item on the Recette page (/tests).

Added 2026-11-29: the status is the tester's verdict, so a defect fixed weeks ago stayed
"defect"/"untested" and the page could not say what was left to do. `state[id].dev` is a second
axis owned by the developer. Checked here: closed vocabulary, set / clear, the tester's verdict
does NOT erase it (and it does not move the verdict), counters in the summary, permission
required on the route, the CLI helper, the campaign export carries it, and the page knows how
to show and filter it.

Store in a throwaway directory; no database, no network."""
import os, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask
from app import auth, testplan as tp

TMP = tempfile.mkdtemp(prefix="recette_dev_")
tp.STORE_PATH = os.path.join(TMP, "db_testplan.json")
tp.LOCK_PATH = tp.STORE_PATH + ".lock"
tp.IMAGES_DIR = os.path.join(TMP, "testplan_images")
tp.SEED_ITEMS = [("pt-1", "Zone", "Point 1", "", ""), ("pt-2", "Zone", "Point 2", "", "")]
PERMS = {"settings.edit"}
auth.current_user = lambda: {"id": 1, "username": "t"}
auth.has_perm = lambda p: p in PERMS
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


def api():
    return c.get("/api/tests").get_json()


def etat(iid):
    return (api().get("state") or {}).get(iid) or {}


r = c.post("/api/tests/dev", json={"id": "pt-1", "dev_state": "fixed", "note": "commit abc1234"})
d = etat("pt-1").get("dev") or {}
controle("★★★ l'état de développement se pose, avec sa note et sa date",
         r.status_code == 200 and d.get("state") == "fixed" and d.get("note") == "commit abc1234"
         and d.get("updated", 0) > 0, d)
controle("★★ poser l'état ne touche PAS au verdict du testeur",
         etat("pt-1").get("status") == "untested", etat("pt-1"))

r = c.post("/api/tests/state", json={"id": "pt-1", "status": "defect", "severite": "majeur",
                                     "remark": "toujours là", "tester": "le testeur"})
e = etat("pt-1")
controle("★★★ le verdict du testeur N'EFFACE PAS l'état de développement",
         r.status_code == 200 and e.get("status") == "defect" and (e.get("dev") or {}).get("state") == "fixed", e)

r = c.post("/api/tests/dev", json={"id": "pt-1", "dev_state": "inventé"})
controle("★★ vocabulaire fermé : un état inconnu est refusé, l'ancien reste",
         r.status_code == 400 and (etat("pt-1").get("dev") or {}).get("state") == "fixed")
r = c.post("/api/tests/dev", json={"id": "absent", "dev_state": "fixed"})
controle("un élément inconnu répond 404", r.status_code == 404)

c.post("/api/tests/dev", json={"id": "pt-2", "dev_state": "declined", "note": "décision"})
s = api().get("summary") or {}
controle("★★ le résumé compte chaque état de développement",
         (s.get("dev") or {}) == {"triage": 0, "fixed": 1, "declined": 1, "deferred": 0}, s.get("dev"))

r = c.post("/api/tests/dev", json={"id": "pt-2", "dev_state": ""})
controle("★★ un état vide EFFACE (retour à « sans état »)",
         r.status_code == 200 and "dev" not in etat("pt-2") and api()["summary"]["dev"]["declined"] == 0)

PERMS.clear()
r = c.post("/api/tests/dev", json={"id": "pt-2", "dev_state": "fixed"},
           headers={"Accept": "application/json"})
controle("★★★ sans la permission d'administration : refusé, rien n'est écrit",
         r.status_code in (401, 403) and "dev" not in etat("pt-2"), r.status_code)
controle("la page apprend qu'elle ne peut pas poser l'état (can_dev faux)", api().get("can_dev") is False)
r = c.post("/api/tests/state", json={"id": "pt-2", "status": "ok"})
controle("non-régression : le testeur pose toujours son verdict sans cette permission",
         r.status_code == 200 and etat("pt-2").get("status") == "ok")
PERMS.add("settings.edit")
controle("la page apprend qu'elle peut poser l'état (can_dev vrai)", api().get("can_dev") is True)

res = tp.set_dev_state("pt-2", "deferred", note="après la 1.2", author="cli")
controle("★★ l'assistant du CLI pose l'état sans passer par HTTP (set_dev_state)",
         (res or {}).get("state") == "deferred" and etat("pt-2").get("status") == "ok"
         and tp.set_dev_state("absent", "fixed") is None and tp.set_dev_state("pt-2", "n'importe") == {})

exp = tp._recette_export(True)
controle("★★ l'export de CAMPAGNE emporte l'état de développement",
         ((exp.get("state") or {}).get("pt-1") or {}).get("dev", {}).get("state") == "fixed")
controle("l'export du MODÈLE ne l'emporte pas (aucun état)", "state" not in tp._recette_export(False))

html = open(os.path.join(ROOT, "templates", "tests.html"), encoding="utf-8").read()
controle("★★ la page affiche l'état, le filtre et l'envoie à /api/tests/dev",
         all(k in html for k in ('id="tp-filter-dev"', "function renderDev(", '"/api/tests/dev"',
                                 "DATA.can_dev", 'devEl.value === "none"')))
controle("la page nomme les quatre états du serveur",
         all(('%s:"' % k) in html for k in tp.DEV_STATES), tp.DEV_STATES)

print()
if echecs:
    print("ÉCHEC — %d contrôle(s) :" % len(echecs))
    for e in echecs:
        print("  ·", e)
    sys.exit(1)
print("OK — état de développement de la page Recette")
