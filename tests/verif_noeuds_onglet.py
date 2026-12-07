#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Nodes tab and BMC (maquette validée le 2026-12-06).

Before: enrolled nodes were managed from Déploiement → Nœuds, mixed with enrolment, and the BMC
(iLO / iDRAC) could only be entered while enrolling a node; the vendor could not be chosen at all,
so a Dell iDRAC was driven with HPe paths. What this guard holds, on the real code:
  1. POST /api/nodes/<id>/ilo stores the vendor, refuses an unknown one, keeps it when absent,
     keeps the password when left empty, and `clear` forgets everything;
  2. the sheet says which BMC is stored — never the password itself;
  3. the page: a Nœuds tab first in its group, holding the sheet, the BMC section and the
     configuration; Déploiement keeps only what adds or updates; the old address still leads to
     the nodes; no core link points to the old address any more.
"""
import json
import os
import re
import sys
import tempfile

_R = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _R)
_TMP = tempfile.mkdtemp(prefix="verif_noeuds_onglet_")
from app import config, database   # noqa: E402
config.DB_PATH = database.DB_PATH = os.path.join(_TMP, "db.sqlite")   # BEFORE any access (get_db pins)
database.init_db()

ko = []


def ok(cond, title, detail=""):
    print("%s %s" % ("  ok  " if cond else " ÉCHEC", title))
    if not cond:
        print("         %s" % (detail,))
        ko.append(title)


from flask import Flask   # noqa: E402
from app import auth   # noqa: E402
from app.routes import node_sheet as ns, enrollment as en   # noqa: E402

auth.current_user = lambda: {"id": 1, "username": "admin", "role": "admin"}
auth.has_perm = lambda p: True
app = Flask(__name__)
app.secret_key = "t"
app.testing = True
app.add_url_rule("/api/nodes/<int:node_id>/sheet", "sheet", ns.api_node_sheet)
app.add_url_rule("/api/nodes/<int:node_id>/ilo", "ilo", en.api_node_ilo_creds, methods=["POST"])
cl = app.test_client()

nid = database.db_add_node("r620-2", "192.0.2.12")
SECRET = "pw-never-shown"

print("\n1. Enregistrer, choisir le constructeur, effacer")
r = cl.post("/api/nodes/%d/ilo" % nid, json={"ilo_host": "192.0.2.52", "ilo_user": "root",
                                            "ilo_password": SECRET, "bmc_vendor": "dell"})
n = database.db_get_node(nid)
ok(r.status_code == 200 and n["bmc_vendor"] == "dell" and n["ilo_host"] == "192.0.2.52" and n["ilo_password"] == SECRET,
   "★ iDRAC enregistré : constructeur, adresse, mot de passe", (r.status_code, r.get_json(), n.get("bmc_vendor")))
r = cl.post("/api/nodes/%d/ilo" % nid, json={"ilo_host": "192.0.2.52", "ilo_user": "root", "bmc_vendor": "supermicro"})
ok(r.status_code == 400 and database.db_get_node(nid)["bmc_vendor"] == "dell",
   "constructeur inconnu : refusé, rien d'écrit", (r.status_code, r.get_json()))
r = cl.post("/api/nodes/%d/ilo" % nid, json={"ilo_host": "192.0.2.53", "ilo_user": "root", "ilo_password": ""})
n = database.db_get_node(nid)
ok(r.status_code == 200 and n["bmc_vendor"] == "dell" and n["ilo_password"] == SECRET and n["ilo_host"] == "192.0.2.53",
   "★ sans constructeur ni mot de passe (formulaire d'enrôlement d'avant) : les deux sont gardés", n)
r = cl.post("/api/nodes/%d/ilo" % nid, json={"ilo_host": "192.0.2.53", "ilo_user": "root", "bmc_vendor": "HPE "})
ok(database.db_get_node(nid)["bmc_vendor"] == "hpe", "constructeur normalisé (casse, espaces)")
cl.post("/api/nodes/%d/ilo" % nid, json={"bmc_vendor": "dell", "ilo_host": "192.0.2.53", "ilo_user": "root"})

print("\n2. La fiche dit quel BMC est enregistré, jamais son mot de passe")
j = cl.get("/api/nodes/%d/sheet" % nid).get_json()
b = j.get("bmc") or {}
ok(b == {"configured": True, "vendor": "dell", "host": "192.0.2.53", "user": "root", "has_password": True, "absent": False},
   "configuré, iDRAC, adresse, utilisateur, « un mot de passe est enregistré »", b)
ok(SECRET not in json.dumps(j), "★ le mot de passe n'apparaît nulle part dans la réponse")
r = cl.post("/api/nodes/%d/ilo" % nid, json={"clear": True})
n = database.db_get_node(nid)
ok(r.status_code == 200 and not n["ilo_host"] and not n["ilo_user"] and not n["ilo_password"],
   "★ Effacer : adresse, utilisateur ET mot de passe oubliés", n)
b = cl.get("/api/nodes/%d/sheet" % nid).get_json().get("bmc") or {}
ok(b.get("configured") is False and b.get("has_password") is False, "la fiche le dit aussitôt", b)
print("\n2b. « Aucun BMC » : déclaré, l'avertissement s'en va ; Effacer le fait revenir")
cl.post("/api/nodes/%d/ilo" % nid, json={"ilo_host": "192.0.2.53", "ilo_user": "root", "ilo_password": SECRET, "bmc_vendor": "dell"})
r = cl.post("/api/nodes/%d/ilo" % nid, json={"bmc_vendor": "none", "ilo_host": "192.0.2.99", "ilo_user": "x"})
n = database.db_get_node(nid)
b = cl.get("/api/nodes/%d/sheet" % nid).get_json().get("bmc") or {}
ok(r.status_code == 200 and n["bmc_vendor"] == "none" and not n["ilo_host"] and not n["ilo_user"] and not n["ilo_password"],
   "★ « aucun BMC » : enregistré, et les identifiants d'avant sont oubliés (rien n'est gardé « au cas où »)", n)
ok(b.get("absent") is True and b.get("configured") is False, "la fiche dit « absent », pas « non configuré »", b)
cl.post("/api/nodes/%d/ilo" % nid, json={"clear": True})
b = cl.get("/api/nodes/%d/sheet" % nid).get_json().get("bmc") or {}
ok(b.get("absent") is False and database.db_get_node(nid)["bmc_vendor"] == "hpe",
   "Effacer : retour à « non renseigné » (l'avertissement revient)", b)
cl.post("/api/nodes/%d/ilo" % nid, json={"bmc_vendor": "dell", "ilo_host": "192.0.2.53", "ilo_user": "root"})
r = cl.post("/api/nodes/%d/ilo" % nid, json={"clear": "yes"})
ok(r.status_code == 200 and database.db_get_node(nid)["bmc_vendor"] == "dell",
   "`clear` n'efface que sur true exact (une chaîne est un enregistrement ordinaire)")

print("\n3. La page")
tpl = open(os.path.join(_R, "templates", "settings.html"), encoding="utf-8").read()
grp = re.search(r"\{id: 'nodes',\s*tabs: \[([^\]]*)\]", tpl)
ok(grp and grp.group(1).replace(" ", "").startswith("'noeuds_vue','noeuds','reseau'"),
   "« Nœuds & Matériel » : la vue d'ensemble d'abord, puis Nœuds, puis Réseau",
   grp and grp.group(1))
m = re.search(r'<div id="set-tab-noeuds".*?\n</div>\n', tpl, re.S)
panel = m.group(0) if m else ""
ok(all(x in panel for x in ('id="node_sheet"', 'id="noeud-bmc"', 'id="noeud-config"', 'id="nodes-list"')),
   "★ l'onglet porte la fiche, l'accès distant et la configuration")
cfgpage = tpl.split("function _cfgPage(")[1].split("\nfunction ")[0] if "function _cfgPage(" in tpl else ""
ok("sec('noeud'" in cfgpage and 'id="noeud-retirer"' in cfgpage.split("sec('noeud'")[1],
   "le retrait du nœud est dans la section « Agent & retrait » de la configuration")
ok(tpl.count('id="node_sheet"') == 1 and tpl.count('id="nodes-list"') == 1,
   "une seule fiche et une seule configuration sur la page (plus de tiroir dans Réseau)")
ok("asset_v('node_sheet.js')" in panel, "le script de la fiche est chargé avec l'onglet")
deploy = tpl.split('<div id="set-tab-deploiement"')[1].split("<!-- ═══")[0]
ok("switchDeployTab('nodes')" not in deploy and "switchDeployTab('enroll')" in deploy
   and "const DEPLOY_TABS = ['enroll', 'build', 'newserver', 'fleet'];" in tpl,
   "Déploiement : Ajouter un nœud, Build, Nouveau serveur, Mise à jour")
ok("s_auto_recovery_enabled" in panel and "s_auto_recovery_enabled" not in deploy,
   "la reprise au redémarrage d'un nœud suit les nœuds")
ok(re.search(r"if \(onglet === 'deploiement' && sous === 'nodes'\) \{ onglet = 'noeuds'; sous = null; \}", tpl),
   "★ l'ancienne adresse #deploiement/nodes (plugins, favoris) mène à l'onglet Nœuds")
ok("if (h.sous) _setSousOnglet[h.onglet] = h.sous;" in tpl,
   "changer d'adresse ne repose pas l'ancien nœud (sous-onglet mémorisé avant la bascule)")

print("\n4. Plus aucun lien du cœur vers l'ancienne adresse")
stale = []
for base in ("app", "templates", "static"):
    for root, _dirs, files in os.walk(os.path.join(_R, base)):
        for f in files:
            if f.endswith((".py", ".html", ".js")):
                p = os.path.join(root, f)
                txt = open(p, encoding="utf-8", errors="replace").read()
                for mm in re.finditer(r"#deploiement/nodes", txt):
                    line = txt[:mm.start()].count("\n") + 1
                    src = txt.splitlines()[line - 1]
                    if "sous === 'nodes'" not in src and "//" not in src.split("#deploiement")[0]:
                        stale.append("%s:%d" % (os.path.relpath(p, _R), line))
ok(not stale, "aucun lien vers #deploiement/nodes", stale)
fr = json.load(open(os.path.join(_R, "i18n", "fr.json"), encoding="utf-8"))
en_ = json.load(open(os.path.join(_R, "i18n", "en.json"), encoding="utf-8"))
old = sorted(k for k, v in fr.items() if "Déploiement → Nœuds" in v) + sorted(k for k, v in en_.items() if "Deployment → Nodes" in v)
ok(not old, "aucun texte d'interface ne renvoie à « Déploiement → Nœuds »", old)
keys = set(re.findall(r"settings\.nodes_page\.\w+|settings\.subtab\.add_node|settings\.tab\.nodes", tpl))
miss = sorted(k for k in keys for cat in (fr, en_) if k not in cat)
ok(keys and not miss, "toutes les clés de l'onglet existent en FR et en EN (%d)" % len(keys), miss)

print("\nÉCHECS : %d" % len(ko) if ko else "\nOK")
sys.exit(1 if ko else 0)
