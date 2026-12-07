#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""L'alarme de QUALITÉ du servo PTP. On vérifie surtout les cas où elle doit se TAIRE :
une alarme qui sonne au démarrage ou en doublon est pire que pas d'alarme.

⚠ Le critère a changé le 2026-11-09 : la QUALITÉ se juge sur l'écart MESURÉ (`offset_ns`), plus sur
le drapeau `locked` de libmtl — c'est un cliquet qui ne retombe jamais. Le cas 7 est celui que
l'ancienne garde ne pouvait pas exprimer, et c'est précisément le défaut constaté en production :
`locked: true` pendant 12,3 h de dégradation sur 25 h. Écarts du scénario = valeurs mesurées sur le
nœud 34 (25 ns hors épisode, 2,5 ms pendant)."""
import sys, time; sys.path.insert(0,'/opt/bobistudio')
# ── Isolation de la base : un test n'OUVRE JAMAIS la production, même en lecture ──────
# `connect_guarded` ne donne la base de prod à un test qu'en lecture seule et l'avertit sur
# stderr. Lire la prod reste une dépendance cachée : le verdict dépendrait des réglages du site,
# et sur un exécuteur neuf (CI) la base est VIDE — le test passe alors en mesurant du vide.
# Base jetable, posée AVANT le premier accès : la connexion est mémorisée par thread, donc
# surcharger DB_PATH après coup n'isole plus rien.
import os as _os_iso                                                        # noqa: E402
import tempfile as _tempfile_iso                                            # noqa: E402
from app import config as _cfg_iso, database as _dbm_iso                    # noqa: E402
_cfg_iso.DB_PATH = _dbm_iso.DB_PATH = _os_iso.path.join(
    _tempfile_iso.mkdtemp(prefix="verif-iso-"), "principale.db")
# ⚠ On NE touche PAS `PRODUCTION_DB_PATH` : il doit continuer de désigner la VRAIE base de
# production. Le poser sur la base jetable la ferait prendre POUR la production par la
# garde, qui — le fichier n'existant pas encore — la remplacerait par une autre base
# jetable à elle : le test écrirait alors ailleurs que là où il croit. Mesuré le 25/10.
_dbm_iso._tls.__dict__.pop("conn", None)
_dbm_iso.init_db()
from app import ptp
from app import database as db

events, alertes = [], []
db.db_add_ptp_event = lambda *a, **k: events.append(a)
db.db_add_alert     = lambda cle, niv="info", **k: alertes.append((cle, niv))
db.db_get_setting   = lambda k, d=None: 2.0 if k == "ptp_servo_warn_s" else d
ptp._ptp_alertes_actives = lambda: True

NODE = {"id": 34, "name": "dl360-1"}
OFF_SAIN, OFF_DEGRADE = 25, 2_546_000      # ns, mesurés sur le nœud 34 (2026-11-09)

def dom(locked, synced=True, engine=True, offset_ns=None):
    """Un domaine PTP. `offset_ns` par défaut suit `locked`, pour que les cas historiques gardent
    leur sens ; le cas 7 les dissocie, puisque c'est tout l'objet du correctif."""
    if offset_ns is None:
        offset_ns = OFF_SAIN if locked else OFF_DEGRADE
    return {"network_id": 1, "name": "STC Bondy", "locked": locked, "synced": synced,
            "engine_ptp": engine, "ifaces_state": {}, "grandmaster_id": "GM1",
            "ptp4l_running": False, "offset_ns": offset_ns}
def passe(d):
    n0 = len(alertes)
    ptp._detect_ptp_events(NODE, {"domains": [d]})
    return [a for a in alertes[n0:]]

def raz():
    # ⚠ `_episode_ouvert` MANQUAIT ici (ajouté le 2026-11-09). Un épisode de perte d'horloge ouvert
    # par un cas précédent ne se refermait jamais, et le branchement de `_detect_ptp_events` se fait
    # sur LUI, pas sur `clock_ok` : tous les cas suivant le cas 5 partaient donc dans la branche
    # d'escalade, qui remet le chronomètre de qualité à zéro. Le cas 6 passait au vert sans jamais
    # atteindre le code qu'il prétend vérifier — un état résiduel non nettoyé entre deux cas rend
    # les suivants muets, pas faux.
    ptp._ptp_event_state.clear(); ptp._servo_loose_since.clear(); ptp._servo_alerted.clear()
    ptp._unlocked_since.clear(); ptp._unlock_alerted.clear(); ptp._alerte_diffusee.clear()
    ptp._episode_ouvert.clear()
    alertes.clear()

def cas(nom, attendu, fait):
    ok = (attendu == fait)
    print('%s %-44s attendu=%-8s obtenu=%s' % ('OK  ' if ok else '✕ KO', nom, attendu, fait))
    return ok

tout = True
# 1) Démarrage : servo non convergé mais SOUS le seuil → silence
raz(); passe(dom(False))                       # seed muet
a = passe(dom(False))
tout &= cas("servo non convergé, sous le seuil", [], [x[0] for x in a])

# 2) Au-delà du seuil → une alarme, UNE seule
time.sleep(2.2)
a = passe(dom(False))
tout &= cas("au-delà du seuil", ['alert.ptp.servo_degrade'], [x[0] for x in a])
a = passe(dom(False))
tout &= cas("passe suivante : pas de répétition", [], [x[0] for x in a])

# 3) Reconvergence → retour à la normale
a = passe(dom(True))
tout &= cas("servo reconvergé", ['alert.ptp.servo_rentre'], [x[0] for x in a])

# 4) Nœud ptp4l (pas de PTP moteur) : jamais cette alarme
raz(); passe(dom(False, engine=False)); time.sleep(2.2)
a = passe(dom(False, engine=False))
tout &= cas("nœud ptp4l : hors sujet", [], [x[0] for x in a if 'servo' in x[0]])

# 5) Horloge ABSENTE : la disponibilité prime, pas d'alarme de qualité
raz(); passe(dom(False, synced=False)); time.sleep(2.2)
a = passe(dom(False, synced=False))
tout &= cas("horloge absente : la qualité se tait", [], [x[0] for x in a if 'servo' in x[0]])

# 6) Servo convergé en permanence : silence total
raz(); passe(dom(True)); time.sleep(2.2)
a = passe(dom(True))
tout &= cas("servo convergé : silence", [], [x[0] for x in a])

# 7) LE CAS DU CLIQUET : `locked` reste à true (il ne retombe jamais) alors que l'écart mesuré est
#    dégradé. C'est l'état observé en production 12,3 h sur 25 h, et l'ancienne garde — qui lisait
#    `locked` — le déclarait sain. Si ce cas repasse au silence, le correctif a été défait.
raz()
passe(dom(True, offset_ns=OFF_DEGRADE))            # amorce muette
passe(dom(True, offset_ns=OFF_DEGRADE))            # démarre le chronomètre de dégradation
time.sleep(2.2)
a = passe(dom(True, offset_ns=OFF_DEGRADE))
tout &= cas("cliquet : locked menteur, écart dégradé", ['alert.ptp.servo_degrade'],
            [x[0] for x in a])

# 8) Télémétrie ABSENTE (offset null) : on ne juge pas. Une mesure manquante n'est pas une
#    dégradation, et alarmer dessus rapporterait l'état de la sonde, pas celui de l'horloge.
MUET = {**dom(True), "offset_ns": None}       # `dom(offset_ns=None)` résout vers l'écart SAIN
raz(); passe(MUET); passe(MUET); time.sleep(2.2)
a = passe(MUET)
tout &= cas("télémétrie absente : pas de verdict", [], [x[0] for x in a if 'servo' in x[0]])

print('\n' + ('✓ les huit cas se comportent comme voulu' if tout else '✕ RÉGRESSION'))
sys.exit(0 if tout else 1)
