#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Serveur MCP Bobi.Studio — surface de LECTURE de l'orchestrateur pour un agent.

POURQUOI : un agent qui diagnostique le cluster le fait aujourd'hui par `ssh root@` et `curl`
sur les nœuds. C'est un canal LATÉRAL : il ignore les habilitations du produit, n'apparaît dans
aucun journal applicatif, et son autorisation se règle par motifs sur des lignes de commande.
Passer par MCP déplace les trois : l'autorisation devient par OPÉRATION NOMMÉE (règles
`mcp__bobi__*`), l'accès emprunte un COMPTE Bobi.Studio avec ses habilitations, et les actions
retombent dans la piste d'audit du produit.

PÉRIMÈTRE — LECTURE SEULE, par CONSTRUCTION et pas par convention : `_get()` est le seul
transport, il n'émet que des GET, et seuls les chemins de `OUTILS` sont atteignables. Le seul
POST n'existe plus depuis le passage aux jetons. Il n'existe donc aucun chemin de code capable de
déployer, redémarrer ou détruire quoi que ce soit — un outil d'écriture exigerait d'ouvrir ce
transport, ce qui se voit en revue.

STDLIB SEULE : pas de paquet `mcp`. Le venv est partagé avec le produit et une dépendance n'y
entre pas pour de l'outillage. Le protocole stdio est du JSON-RPC 2.0 délimité par des sauts de
ligne — 150 lignes suffisent, et on ne subit pas le versionnement d'un tiers.

AUTHENTIFICATION : un JETON D'API, porté par un compte Bobi.Studio. Le jeton emprunte les
habilitations de son compte (`auth.current_user`), donc pour un accès en lecture seule on lui
donne un compte en lecture seule — le jeton ne porte pas de droits propres. Il se crée et se
révoque depuis l'API (`/api/api-tokens`, permission `settings.edit`) ou `tools/jeton_api.py`.
Conséquence heureuse : ce fichier n'émet PLUS AUCUN POST, le périmètre de lecture n'est plus
seulement une discipline mais une propriété du code.

⚠ Un jeton voyage comme un mot de passe. En mode web `http` (le défaut), le `:5000` est en
CLAIR : à réserver à un réseau maîtrisé. En mode `tls` (Réglages → Sécurité → Accès web), viser
l'écoute HTTPS — `BOBI_URL=https://<contrôleur>:443` — avec `BOBI_CA` pointant le certificat de
la CA interne (`tls/ca.crt` du contrôleur), qu'aucun système ne connaît d'office. Une
REDIRECTION n'est jamais suivie : en tls, le `:5000` renvoie vers HTTPS, et la suivre aurait
d'abord envoyé le jeton en clair, puis l'aurait renvoyé. On s'arrête en nommant la bonne
adresse. (Le mTLS du plan de contrôle `:9100` est un autre canal, par lequel aucun jeton ne
passe.)

CONFIGURATION par l'environnement (jamais dans le dépôt) :
    BOBI_URL    défaut http://127.0.0.1:5000
    BOBI_CA     certificat de la CA interne, si BOBI_URL est en https (mode web tls)
    BOBI_TOKEN  jeton d'API (« bobi_… ») d'un compte dédié, de préférence en lecture seule

ENREGISTREMENT (à faire par un humain — accorder un accès n'est pas à l'agent de le faire) :
    claude mcp add bobi --env BOBI_URL=http://192.0.2.10:5000 \\
      --env BOBI_TOKEN='bobi_…' \\
      -- /opt/bobistudio/venv/bin/python /opt/bobistudio/tools/mcp_bobi.py

GARDE (hors ligne, aucun réseau) :
    ./venv/bin/python tests/verif_mcp_bobi.py
"""
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.1.0"
PROTOCOLES = ("2025-06-18", "2025-03-26", "2024-11-05")

BASE = (os.environ.get("BOBI_URL") or "http://127.0.0.1:5000").rstrip("/")
JETON = os.environ.get("BOBI_TOKEN") or ""
CA = os.environ.get("BOBI_CA") or ""


class _PasDeRedirection(urllib.request.HTTPRedirectHandler):
    """Une redirection n'est JAMAIS suivie (cf. l'en-tête du fichier) : on la rend en erreur."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(
            "l'orchestrateur redirige vers %s — il est en mode web tls. Visez cette adresse "
            "(BOBI_URL) avec BOBI_CA = certificat de sa CA interne. Le jeton vient de passer EN "
            "CLAIR une fois : s'il a traversé un réseau non maîtrisé, révoquez-le." % newurl)


def _ouvreur():
    ctx = ssl.create_default_context(cafile=CA) if CA else None
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx),
                                       _PasDeRedirection())

# ─── Surface exposée ─────────────────────────────────────────────────────────
# Un outil = un nom, une description, un schéma d'entrée, et UN chemin de l'API de lecture.
# Les descriptions sont ce que l'agent lit pour choisir : elles disent à quoi sert la donnée,
# pas seulement ce qu'elle contient — un libellé « liste les nœuds » ne dit pas quand s'en
# servir. Les paramètres optionnels deviennent une query string.
_SANS_PARAM = {"type": "object", "properties": {}, "additionalProperties": False}

OUTILS = {
    "noeuds": {
        "chemin": "/api/nodes",
        "description": "Les nœuds enrôlés : nom, hôte, état, réseau Docker, montage MXL, "
                       "identité du domaine MXL. À lire d'abord pour savoir sur quoi on "
                       "travaille — les vmid et les hostnames des autres outils s'y rattachent.",
        "schema": _SANS_PARAM,
    },
    "sante_noeuds": {
        "chemin": "/api/nodes/health",
        "description": "Santé échantillonnée des nœuds : CPU, RAM, disque, PTP, GPU, RDMA, "
                       "capteurs. C'est la vue AGRÉGÉE tenue par le contrôleur, donc la même "
                       "que celle des pages — préférer ceci à une lecture de /proc sur le nœud.",
        "schema": _SANS_PARAM,
    },
    "conteneurs": {
        "chemin": "/api/containers",
        "description": "Les conteneurs managés : vmid, hostname, type de plugin, nœud, statut "
                       "Docker, fps. Un statut `script_stopped` signifie conteneur debout mais "
                       "script arrêté — ce n'est pas la même panne qu'un conteneur tombé.",
        "schema": _SANS_PARAM,
    },
    "alertes": {
        "chemin": "/api/alerts",
        "description": "Les alertes récentes, les plus fraîches d'abord. Filtrables par vmid, "
                       "node_id ou kind. Première chose à lire devant un symptôme : la plupart "
                       "des pannes du cluster y ont déjà déposé une ligne, souvent datée.",
        "schema": {
            "type": "object",
            "properties": {
                "vmid": {"type": "integer", "description": "n'garder que ce conteneur"},
                "node_id": {"type": "integer", "description": "n'garder que ce nœud"},
                "kind": {"type": "string", "description": "catégorie (vocabulaire fermé "
                                                          "database.ALERT_KINDS)"},
                "limit": {"type": "integer", "description": "nombre de lignes (défaut 1000)"},
            },
            "additionalProperties": False,
        },
    },
    "topologie": {
        "chemin": "/api/home/summary",
        "description": "Le câblage vivant : qui produit quel flux MXL, qui le consomme, par "
                       "nœud. C'est la source du schéma de la page d'accueil. À lire pour "
                       "comprendre une chaîne avant d'incriminer un maillon.",
        "schema": _SANS_PARAM,
    },
    "reseaux_2110": {
        "chemin": "/api/media_networks",
        "description": "Les réseaux ST 2110 et leur horloge : domaine PTP, grandmaster, verrou, "
                       "offset. Rouge et bleu sont deux legs d'UN réseau, pas deux réseaux.",
        "schema": _SANS_PARAM,
    },
    "ptp": {
        "chemin": "/api/ptp/status",
        "description": "État PTP détaillé par nœud et par domaine : verrou, offset, mean path "
                       "delay, source de l'horloge. Un nœud à moteur 2110 tient son horloge par "
                       "libmtl, pas par ptp4l — les deux ne se lisent pas au même endroit.",
        "schema": _SANS_PARAM,
    },
    "journal_exploitation": {
        "chemin": "/api/ops-journal",
        "description": "Qui a fait quoi : les opérations enregistrées avec leur AUTEUR (humain, "
                       "macro, surface, déclencheur, ou « automatique » nommé). Couvre le cycle "
                       "de vie des conteneurs (création, déploiement, redémarrage, recréation, "
                       "destruction), les réglages de plugin et les événements. À lire AVANT de "
                       "demander à quiconque s'il a touché à quelque chose — la réponse y est, "
                       "datée. Filtrer par `vmid` pour l'histoire d'un conteneur, par `actor` "
                       "pour celle d'un opérateur, `category=lifecycle` pour les seuls gestes "
                       "de cycle de vie.",
        "schema": {
            "type": "object",
            "properties": {
                "vmid": {"type": "integer", "description": "n'garder que ce conteneur"},
                "instance_uuid": {"type": "string", "description": "identité d'INSTANCE, qui "
                                                                   "survit à une recréation"},
                "actor": {"type": "string", "description": "nom de l'auteur (login, macro…)"},
                "actor_kind": {"type": "string", "description": "user | macro | trigger | "
                                                                "surface | plugin | public | auto"},
                "category": {"type": "string", "description": "catégorie (vocabulaire fermé ; "
                                                              "`lifecycle` pour les gestes de "
                                                              "cycle de vie)"},
                "since": {"type": "string", "description": "borne basse (horodatage)"},
                "until": {"type": "string", "description": "borne haute (horodatage)"},
                "q": {"type": "string", "description": "recherche plein texte"},
                "before_id": {"type": "integer", "description": "pagination : lignes plus "
                                                                "anciennes que cet id"},
                "limit": {"type": "integer", "description": "nombre de lignes (défaut 300, "
                                                            "plafond 5000)"},
            },
            "additionalProperties": False,
        },
    },
    "journaux_conteneur": {
        # ★ Le vmid est dans le CHEMIN, pas dans la query — d'où `chemin_args`. Cf. le commentaire
        # de `Orchestrateur.get` sur ce que la surface déclarée garantit encore.
        "chemin": "/api/containers/{vmid}/logs",
        "chemin_args": ("vmid",),
        "description": "Le journal DURABLE d'un conteneur, servi par `journalctl` sur l'hôte du "
                       "nœud — il survit donc à la recréation du conteneur, contrairement à "
                       "`docker logs`. C'est ici qu'on lit la cause d'un plantage, d'une boucle "
                       "de redémarrage ou d'un format refusé. Le champ `source` vaut `journald` "
                       "(durable) ou `docker` (repli : conteneur pas encore migré, ses lignes "
                       "disparaîtront à la prochaine recréation). ⚠ Demande la permission "
                       "`containers.deploy` sur le compte du jeton, à la différence des autres "
                       "outils d'ici.",
        "schema": {
            "type": "object",
            "properties": {
                "vmid": {"type": "integer", "description": "le conteneur (obligatoire)"},
                "lines": {"type": "integer", "description": "nombre de lignes (plafond 2000)"},
                "since": {"type": "string", "description": "format journalctl : « -2h », "
                                                           "« today », « 2026-07-25 10:00:00 »"},
                "until": {"type": "string", "description": "idem, borne haute"},
                "priority": {"type": "string", "description": "0-7, « err » = stderr du "
                                                              "conteneur, « 3..4 » pour une plage"},
                "grep": {"type": "string", "description": "motif, insensible à la casse"},
                "boot": {"type": "string", "description": "index négatif ou boot-id ; `-1` = "
                                                          "boot précédent du NŒUD"},
            },
            "required": ["vmid"],
            "additionalProperties": False,
        },
    },
    "export_journaux": {
        "chemin": "/api/journaux/export",
        "description": "Un journal entier en CSV : `source` = `alertes`, `ptp` ou `sonde`. Sert "
                       "à compter et à corréler sur une longue période, là où les outils "
                       "ci-dessus rendent une fenêtre. ⚠ Compter des LIGNES d'alerte ne mesure "
                       "pas un taux : l'anti-rebond et le regroupement en déposent une pour "
                       "plusieurs occurrences. Refusé à un compte restreint à un projet — un "
                       "export sort du produit.",
        "schema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "alertes | ptp | sonde "
                                                            "(défaut alertes)"},
                "q": {"type": "string", "description": "recherche plein texte"},
                "niveau": {"type": "string", "description": "alertes : info | warning | error"},
                "vmid": {"type": "integer", "description": "alertes, sonde"},
                "node_id": {"type": "integer", "description": "alertes, ptp"},
                "network_id": {"type": "integer", "description": "ptp"},
                "kind": {"type": "string", "description": "alertes (vocabulaire fermé), sonde"},
                "flow": {"type": "string", "description": "sonde"},
                "severite": {"type": "string", "description": "sonde"},
                "limit": {"type": "integer", "description": "nombre de lignes"},
                "sep": {"type": "string", "description": "séparateur CSV : « ; » (défaut) ou « , »"},
            },
            "additionalProperties": False,
        },
    },
}



def _gabarits():
    """Les chemins à trou de `OUTILS`, compilés — trou = chiffres SEULEMENT.

    Pourquoi un gabarit et pas une concaténation libre : la garde du transport est une propriété
    du code, pas une discipline (cf. l'en-tête). Si le trou acceptait n'importe quoi, un appelant
    pourrait viser `/api/containers/1/logs/../../deploy` et la surface ne voudrait plus rien dire.
    """
    out = []
    for o in OUTILS.values():
        if "{" not in o["chemin"]:
            continue
        motif = "".join(r"[0-9]+" if m.startswith("{") else re.escape(m)
                        for m in re.split(r"(\{[a-z_]+\})", o["chemin"]))
        out.append(re.compile("^" + motif + "$"))
    return out


_GABARITS = _gabarits()

# ─── Transport ───────────────────────────────────────────────────────────────

class Orchestrateur:
    """Accès HTTP en lecture à l'orchestrateur, par jeton d'API.

    Il n'y a PLUS DE SESSION à ouvrir : chaque requête porte son en-tête `Authorization`. Donc
    plus de cookie à garder, plus de reprise sur session expirée, et surtout plus de POST dans
    ce fichier — la lecture seule devient une propriété du code et non une discipline.

    Le jeton reste en mémoire et n'est JAMAIS journalisé, même tronqué : un préfixe suffit à
    rapprocher deux traces, et une trace est faite pour être lue."""

    def get(self, chemin, params=None):
        """GET sur un chemin de `OUTILS`. SEUL transport du fichier.

        Le chemin est confronté à la surface déclarée : même si un appelant futur calculait un
        chemin, il ne pourrait pas atteindre une route d'écriture. Un chemin À TROU
        (`/api/containers/{vmid}/logs`) est accepté par son GABARIT, dont le trou ne reçoit que
        des chiffres — un chemin fabriqué par concaténation ne passe donc pas davantage."""
        permis = {o["chemin"] for o in OUTILS.values() if "{" not in o["chemin"]}
        if chemin not in permis and not any(g.match(chemin) for g in _GABARITS):
            raise RuntimeError("chemin %r hors de la surface déclarée" % chemin)
        if not JETON:
            raise RuntimeError(
                "BOBI_TOKEN absent de l'environnement — ce serveur n'invente pas d'accès. "
                "Créez un jeton (Réglages, ou tools/jeton_api.py) et passez-le à "
                "`claude mcp add` ; voir l'en-tête de ce fichier.")
        url = BASE + chemin
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method="GET",
                                     headers={"Authorization": "Bearer " + JETON,
                                              "Accept": "application/json"})
        try:
            with _ouvreur().open(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # On NOMME la cause probable : un 401 sur un jeton, c'est révoqué ou faux ; un
                # 403, c'est le compte qui n'a pas le droit. Les confondre fait chercher au
                # mauvais endroit pendant longtemps.
                quoi = ("jeton refusé (inconnu ou révoqué)" if e.code == 401 else
                        "compte sans le droit requis pour " + chemin)
                raise RuntimeError("accès refusé par l'orchestrateur : %s" % quoi)
            raise RuntimeError("HTTP %s sur %s — %s"
                               % (e.code, chemin, e.read(200).decode("utf-8", "replace")))
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError):
                raise RuntimeError(
                    "certificat de l'orchestrateur non reconnu (%s). En mode web tls, passez "
                    "BOBI_CA = chemin du certificat de sa CA interne (tls/ca.crt)."
                    % (e.reason.verify_message or e.reason))
            raise
        except urllib.error.URLError as e:
            raise RuntimeError("orchestrateur injoignable sur %s — %s" % (BASE, e.reason))


# ─── Protocole MCP (JSON-RPC 2.0 sur stdio, messages délimités par \n) ───────

def _reponse(ident, resultat):
    return {"jsonrpc": "2.0", "id": ident, "result": resultat}


def _erreur(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def _liste_outils():
    return {"tools": [
        {"name": nom, "description": o["description"], "inputSchema": o["schema"]}
        for nom, o in OUTILS.items()]}


def _appel(orch, params):
    nom = (params or {}).get("name")
    o = OUTILS.get(nom)
    if o is None:
        return {"content": [{"type": "text", "text": "outil inconnu : %r" % nom}],
                "isError": True}
    args = {k: v for k, v in ((params or {}).get("arguments") or {}).items() if v is not None}
    chemin = o["chemin"]
    # Les arguments déclarés dans `chemin_args` vont dans le CHEMIN, pas dans la query string.
    for nom_arg in o.get("chemin_args", ()):
        valeur = args.pop(nom_arg, None)
        try:
            valeur = int(valeur)
        except (TypeError, ValueError):
            return {"content": [{"type": "text",
                                 "text": "%s : paramètre %r requis, entier" % (nom, nom_arg)}],
                    "isError": True}
        chemin = chemin.replace("{%s}" % nom_arg, str(valeur))
    try:
        data = orch.get(chemin, args or None)
    except Exception as e:
        # L'échec revient comme RÉSULTAT en erreur, pas comme erreur JSON-RPC : l'agent doit
        # pouvoir lire la cause et enchaîner, pas voir sa requête rejetée par le protocole.
        return {"content": [{"type": "text", "text": "%s" % e}], "isError": True}
    return {"content": [{"type": "text",
                         "text": json.dumps(data, ensure_ascii=False, indent=1)}]}


def traite(msg, orch):
    """Un message → une réponse, ou None pour une notification (qui n'en attend aucune)."""
    ident = msg.get("id")
    methode = msg.get("method")
    if ident is None:
        return None                              # notifications/initialized, cancelled…
    if methode == "initialize":
        demande = ((msg.get("params") or {}).get("protocolVersion") or "")
        return _reponse(ident, {
            "protocolVersion": demande if demande in PROTOCOLES else PROTOCOLES[-1],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "bobi", "version": VERSION},
            "instructions": "Surface de LECTURE de l'orchestrateur Bobi.Studio. Préférer ces "
                            "outils à un ssh ou un curl vers un nœud : la donnée est celle que "
                            "le contrôleur tient déjà, et l'accès passe par un compte du "
                            "produit. Aucune écriture n'est possible ici.",
        })
    if methode == "tools/list":
        return _reponse(ident, _liste_outils())
    if methode == "tools/call":
        return _reponse(ident, _appel(orch, msg.get("params")))
    if methode == "ping":
        return _reponse(ident, {})
    return _erreur(ident, -32601, "méthode non gérée : %s" % methode)


def boucle(entree=None, sortie=None):
    entree = entree or sys.stdin
    sortie = sortie or sys.stdout
    orch = Orchestrateur()
    for ligne in entree:
        ligne = ligne.strip()
        if not ligne:
            continue
        try:
            msg = json.loads(ligne)
        except ValueError:
            # Pas d'id à qui répondre : on le dit sur stderr (que le client journalise) et on
            # continue. Tuer le serveur sur un message malformé coûterait toute la session.
            print("mcp_bobi: message illisible, ignoré", file=sys.stderr)
            continue
        rep = traite(msg, orch)
        if rep is not None:
            sortie.write(json.dumps(rep, ensure_ascii=False) + "\n")
            sortie.flush()


if __name__ == "__main__":
    boucle()
