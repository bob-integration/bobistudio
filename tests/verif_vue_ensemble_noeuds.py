#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Overview of the nodes (Réglages → Nœuds & Matériel → Vue d'ensemble, 2026-12-06), server side.

What this guard holds, on the real code (fake sysfs, throwaway base, no network):
  1. the agent (0.32.10) lists the SIGNAL cards of the PCI bus — SDI (Blackmagic, AJA), the E810
     of the 2110 engine, ConnectX for RDMA — one entry per physical card (the functions of a
     two-port card are one card, both ports listed), and nothing else (an ordinary NIC is not a
     signal card);
  2. the controller names them: DeckLink models when Desktop Video knows them, « Blackmagic »
     with its driver missing otherwise; an E810 by its device ID; an unknown ID keeps its ID, never
     a guessed model; an agent that does not report cards gives « not known », not « none »;
  3. /api/nodes/overview: the node that carries the controller, containers on air, a declared
     « no BMC », the aptitude verdict — read from the base and the last snapshots only.
"""
import importlib.util
import json
import os
import sys
import tempfile

_R = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _R)
_TMP = tempfile.mkdtemp(prefix="verif_vue_ensemble_")
from app import config, database   # noqa: E402
config.DB_PATH = database.DB_PATH = os.path.join(_TMP, "db.sqlite")   # BEFORE any access (get_db pins)
database.init_db()

ko = []


def ok(cond, title, detail=""):
    print("%s %s" % ("  ok  " if cond else " ÉCHEC", title))
    if not cond:
        print("         %s" % (detail,))
        ko.append(title)


def write(path, txt):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(txt)


spec = importlib.util.spec_from_file_location("bobi_agent_cards", os.path.join(_R, "node_agent", "agent.py"))
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)

print("\n1. L'agent relève les cartes de signal du bus PCI")
root = os.path.join(_TMP, "pci")
drv = os.path.join(_TMP, "drivers")


def dev(slot, vendor, device, driver=None, nets=()):
    base = os.path.join(root, slot)
    write(base + "/vendor", vendor + "\n")
    write(base + "/device", device + "\n")
    write(base + "/subsystem_device", "0x0001\n")
    if driver:
        os.makedirs(os.path.join(drv, driver), exist_ok=True)
        os.symlink(os.path.join(drv, driver), base + "/driver")
    for n in nets:
        os.makedirs(os.path.join(base, "net", n), exist_ok=True)


dev("0000:3b:00.0", "0x8086", "0x159b", "ice", ["ens1f0np0"])
dev("0000:3b:00.1", "0x8086", "0x159b", "ice", ["ens1f1np1"])
dev("0000:5e:00.0", "0xbdbd", "0xa1ff")                       # DeckLink, driver not installed
dev("0000:af:00.0", "0x15b3", "0x1017", "mlx5_core", ["ens4"])
dev("0000:01:00.0", "0x8086", "0x1521", "igb", ["eno1"])      # ordinary NIC: not a signal card
cards = {c["pci"]: c for c in A._signal_cards(root)}
ok(sorted(cards) == ["0000:3b:00", "0000:5e:00", "0000:af:00"], "★ trois cartes de signal, la carte réseau ordinaire écartée", sorted(cards))
e = cards.get("0000:3b:00") or {}
ok(e.get("kind") == "nic2110" and e.get("ports") == ["ens1f0np0", "ens1f1np1"] and e.get("driver") == "ice",
   "★ E810 deux ports = UNE carte, ses deux ports listés", e)
b = cards.get("0000:5e:00") or {}
ok(b.get("kind") == "sdi" and b.get("driver") is None, "DeckLink sans pilote : relevée quand même, pilote absent", b)
ok((cards.get("0000:af:00") or {}).get("kind") == "rdma", "ConnectX : RDMA")
ok(A._signal_cards(os.path.join(_TMP, "absent")) == [], "pas de sysfs PCI : liste vide, pas d'erreur")
ok(A.VERSION == "0.32.10" or A.VERSION > "0.32.9", "version de l'agent montée", A.VERSION)

print("\n2. L'orchestrateur les nomme")
from app import signal_cards as sc   # noqa: E402
machine = {"cards": list(cards.values()), "decklink": None}
d = sc.describe(machine)
labels = [x["label"] for x in d]
ok("Intel E810-XXV SFP" in labels and "ConnectX-5" in labels, "E810 et ConnectX nommés par leur identifiant", labels)
bm = [x for x in d if x["kind"] == "sdi"]
ok(len(bm) == 1 and bm[0]["label"] == "Blackmagic" and bm[0]["driver_missing"] is True,
   "★ DeckLink sans Desktop Video : « Blackmagic », pilote absent — aucun modèle inventé", bm)
machine["decklink"] = [{"model": "DeckLink Duo 2", "id": "A1"}, {"model": "DeckLink 8K Pro", "id": "B2"}]
ok([x["label"] for x in sc.describe(machine) if x["kind"] == "sdi"] == ["DeckLink Duo 2", "DeckLink 8K Pro"],
   "modèles connus : un par carte listée par l'outil")
ok(sc.describe({"cards": [{"kind": "nic2110", "vendor": "0x8086", "device": "0x9999", "driver": "ice"}]})[0]["label"] == "Intel E810 (0x9999)",
   "identifiant inconnu : gardé tel quel, jamais un modèle deviné")
ok(sc.describe({"vendor": "Dell"}) is None and sc.describe(None) is None, "★ agent sans relevé de cartes : « inconnu », pas « aucune »")
# Seen on the cluster the day it shipped: a 2110 engine on a ConnectX, not an E810.
cx = {"cards": [{"pci": "0000:84:00", "kind": "rdma", "vendor": "0x15b3", "device": "0x1021", "driver": "mlx5_core"}]}
r = sc.describe(cx, [{"pci": "0000:84:00.0", "role": "media2110", "model": None}])
ok(r[0]["kind"] == "nic2110" and r[0]["label"] == "ConnectX-7", "★ carte dont un port porte le 2110 : carte 2110, quel que soit son fabricant", r)
r = sc.describe({"cards": [{"pci": "0000:10:00", "kind": "nic2110", "vendor": "0x8086", "device": "0x1592", "driver": "ice"}]},
                [{"pci": "0000:10:00.0", "role": "media2110", "model": "Ethernet Network Adapter E810-C-Q2"}])
ok(r[0]["label"] == "Intel E810-C-Q2", "le modèle relevé par l'inventaire réseau l'emporte sur la table", r)

print("\n3. /api/nodes/overview")
from flask import Flask   # noqa: E402
from app import auth, node_health, node_aptitude   # noqa: E402
from app.routes import node_sheet as ns   # noqa: E402
auth.current_user = lambda: {"id": 1, "username": "admin", "role": "admin"}
auth.has_perm = lambda p: True
app = Flask(__name__)
app.secret_key = "t"
app.add_url_rule("/api/nodes/overview", "ov", ns.api_nodes_overview)
cl = app.test_client()
n1 = database.db_add_node("aio", "127.0.0.1")
n2 = database.db_add_node("r620-2", "192.0.2.13")
database.get_db().execute("INSERT INTO node_interfaces (node_id, ifname, pci, role, model) VALUES (?,?,?,?,?)",
                          (n1, "ens5f0np0", "0000:3b:00.0", "media2110", "Ethernet Network Adapter E810-XXV-2"))
database.get_db().commit()
database.db_update_node(n2, bmc_vendor="none")
import time   # noqa: E402
node_health.latest = lambda: {"nodes": {str(n1): {"ok": True, "ts": time.time(), "machine": machine,
                                                  "ptp": {"locked": True, "offset_ns": -38}},
                                        str(n2): {"ok": True, "ts": time.time(), "machine": {"vendor": "Dell"}}}}
node_aptitude.get = lambda nid: {"verdict": "fit", "ts": 1.0} if nid == n1 else None
ns.air_map = lambda conts: {}
j = cl.get("/api/nodes/overview").get_json()
by = {x["id"]: x for x in j.get("nodes", [])}
ok(j.get("controller", {}).get("node_id") == n1 and by[n1]["all_in_one"] is True and by[n2]["all_in_one"] is False,
   "★ tout-en-un (enrôlé sous 127.0.0.1) : l'orchestrateur est dit SUR ce nœud", j.get("controller"))
ok(by[n2]["bmc"]["absent"] is True and by[n1]["bmc"]["absent"] is False, "« aucun BMC » déclaré : remonté tel quel")
ok(by[n1]["aptitude"] == {"verdict": "fit", "ts": 1.0} and by[n2]["aptitude"] is None, "verdict d'aptitude lu en base, sans mesure")
ok(by[n1]["ptp"] == {"locked": True, "offset_ns": -38}, "PTP du dernier relevé")
ok(by[n2]["cards"] is None and len(by[n1]["cards"]) == 4, "cartes nommées ; agent sans relevé → null", (by[n1]["cards"], by[n2]["cards"]))
ok(any(c["label"] == "Intel E810-XXV-2" and c["kind"] == "nic2110" for c in by[n1]["cards"] or []),
   "la route croise les cartes avec les interfaces du nœud (rôle, modèle)", by[n1]["cards"])
ok(json.dumps(j).count("ilo_password") == 0, "aucun secret dans la réponse")

print("\nÉCHECS : %d" % len(ko) if ko else "\nOK")
sys.exit(1 if ko else 0)
