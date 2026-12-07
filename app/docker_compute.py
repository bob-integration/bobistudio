# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Driver Docker « compute » — fait tourner un plugin de calcul (color_corrector, mixer, split,
multiview, avsync…) en conteneur Docker sur un nœud du cluster.

Différent du chemin MTL (`docker_driver.py`) : pas de --privileged, pas de hugepages, pas de
DPDK/XDP, pas de NMOS, pas de limite 1/nœud. Le conteneur embarque l'AGENT générique
(plugins/_compute_runtime, qui exécute script_templates/agent.py) → il expose le MÊME contrat
:8081 deploy/start/stop/status qu'un LXC. Réseau macvlan/ipvlan : IP propre par conteneur, donc
:8080/:8081/:8082 fixes. /dev/shm bind-monté → le conteneur rejoint le pipeline MXL.

Astuce centrale : `deploy_compute()` ne fait QUE garantir un conteneur up avec son IP + l'agent ;
le rendu/poussée du script.py est ensuite assuré par le **chemin agent standard** de
`deploy.deployer_script` (get_container_ip → POST :8081/deploy + /start), exactement comme un LXC.

IDEMPOTENCE (correctif boucle de recréation) : `deploy_compute` est appelé par `deployer_script`
à CHAQUE (re)déploiement de script. Or la création côté agent-nœud est un `docker rm -f` + `docker
run` INCONDITIONNEL → chaque poussée de script RECRÉAIT le conteneur, ce qui :
  1. coupait la sortie live (le mur/streamer repart de zéro à chaque changement de paramètre) ;
  2. VIDAIT le rootfs éphémère (/opt/script) — donc l'agent répondait `running:false, path:null`,
     signature que la boucle de surveillance (metrics) interprète comme « script perdu » et
     répare par… un redéploiement complet → qui recrée le conteneur → qui revide le rootfs.
     Boucle auto-entretenue (180 recréations mesurées sur une matinée).
On ne recrée donc le conteneur QUE s'il n'est pas en marche OU si sa spec `docker run` a
réellement changé (image, réseau, IP, mounts, ressources/cpuset, GPU) — comparaison par
SIGNATURE persistée (`containers.runtime_spec_sig`). Un simple push de script ne touche plus au
conteneur. Les appelants qui veulent VRAIMENT un conteneur neuf passent `force=True`.
"""

import hashlib
from .numerotation import cle_input, cle_input_v, cle_input_a
import json
import logging
import math
import os
import shlex
import time

import requests

from .host_ops import ssh_run
from .database import (db_update_container_image,
                       db_get_container, db_get_node, db_get_nodes, db_get_containers,
                       db_upsert_container_docker, db_update_status, db_update_docker_ip,
                       db_update_node, db_delete_container, db_add_alert, db_get_project,
                       db_update_deploy_config, db_update_resources, db_update_spec_sig)
from . import plugins
from . import journal as _journal
from . import allocations
from . import cpu_weight
from . import realtime

log = logging.getLogger(__name__)
_CAPS_ALLOWED = ("SYS_NICE",)   # capacités qu'un manifeste peut demander (cf. ensure_container)


# ─── Prédicats de routage ────────────────────────────────────────────
def is_mtl_type(type_):
    """Vrai si le type est un plugin matériel MTL (chemin docker_driver, --network host,
    controller bâti dans l'image). Faux pour un plugin de calcul générique."""
    return bool(type_) and plugins.needs_dpdk(type_)


def is_compute_container(vmid_or_row):
    """Vrai si le container est un Docker « compute » — c'est-à-dire de type non-MTL. Tout
    conteneur est un conteneur Docker (le backend LXC est retiré), donc le seul discriminant
    restant est le TYPE. Prédicat utilisé par deploy/metrics/routes pour brancher ce chemin."""
    c = vmid_or_row if isinstance(vmid_or_row, dict) else db_get_container(vmid_or_row)
    if not c:
        return False
    return not is_mtl_type(_type_of(c))


def _type_of(c):
    """Type de plugin déployé (depuis deploy_config), '' si inconnu."""
    import json
    try:
        return (json.loads(c.get("deploy_config") or "{}") or {}).get("type") or ""
    except Exception:
        return ""


def _params_of(c):
    """Params déployés (depuis deploy_config), {} si absent/illisible."""
    import json
    try:
        return (json.loads(c.get("deploy_config") or "{}") or {}).get("params") or {}
    except Exception:
        return {}


def _agent_version_lt(node, ref):
    """L'agent-nœud est-il antérieur à `ref` ? Version inconnue → on ne présume rien (False)."""
    v = str((node or {}).get("agent_version") or "")
    try:
        return tuple(int(x) for x in v.split(".")[:3]) < tuple(int(x) for x in ref.split("."))
    except ValueError:
        return False


def _name(vmid):
    return f"bobi-cmp-{vmid}"


def _veut_gpu_instance(deploy_type, c, params=None):
    """Cette INSTANCE doit-elle se voir allouer un GPU ?

    `params` = les paramètres EN COURS DE DÉPLOIEMENT. Ils priment sur `deploy_config`, qui n'est
    persisté qu'APRÈS ce point : sans cela la décision GPU accuse un déploiement de retard —
    basculer un split de `render=cpu` à `render=gpu` gardait l'image CPU (et, en `render=auto`,
    serait retombé sur le CPU sans que rien ne le dise).

    Deux cas. Le type qui DÉCLARE un besoin (`resources.gpu`) : toujours oui, comportement
    historique. Le type seulement CAPABLE (`resources.gpu_optional`, ex. `streamer`) : oui
    seulement si ses params le demandent — `video.encoder` valant `nvenc` (exigé) ou `auto`
    (préféré). Un streamer en x264 ne réserve donc rien, ce qui évite qu'il immobilise une des
    quatre cartes exploitables du parc.

    ⚠ `auto` demande la carte SANS l'exiger : si l'allocation échoue (aucune libre) ou si le nœud
    n'a pas de GPU, le déploiement se poursuit et le script retombe sur x264 EN LE DISANT. C'est
    `nvenc` qui doit échouer bruyamment — cf. `plugins/streamer/script.py`."""
    from . import plugins
    if plugins.wants_gpu(deploy_type):
        return True
    if not plugins.gpu_optional(deploy_type):
        return False
    if not isinstance(params, dict):
        try:
            params = (json.loads((c or {}).get("deploy_config") or "{}") or {}).get("params") or {}
        except (ValueError, AttributeError):
            return False
    # Règle DÉCLARÉE par le manifeste (chemin pointé + valeurs acceptées). C'est la voie normale
    # pour tout nouveau plugin GPU-capable : sans elle, l'orchestrateur accumulerait un `if` par
    # plugin, chacun connaissant le nom d'un paramètre qui ne le regarde pas.
    rule = plugins.gpu_instance_rule(deploy_type)
    if rule:
        cur = params
        for seg in rule["param"].split("."):
            cur = (cur or {}).get(seg) if isinstance(cur, dict) else None
        return str(cur or "").lower() in rule["values"]
    # Repli historique (streamer, manifeste sans règle) : NVENC exigé ou préféré.
    try:
        enc = str(((params.get("video") or {}).get("encoder") or "cpu")).lower()
    except AttributeError:
        return False
    return enc in ("nvenc", "auto")


_reseau_alerte = {}          # node_id → dernier motif alerté (anti-répétition)


def _alerter_reseau(node, etat):
    """Alerte UNE fois par motif : la boucle de placement passe souvent, l'exploitant une seule."""
    motif = "derive" if etat.get("derive") else "sans_lien"
    nid = node.get("id")
    if _reseau_alerte.get(nid) == motif:
        return
    _reseau_alerte[nid] = motif
    from .database import db_add_alert
    if motif == "derive":
        db_add_alert("alert.node.reseau_derive", "warning", node_id=nid, kind="net",
                     params={"n": node.get("name"), "reel": etat.get("reel") or "?",
                             "declare": etat.get("declare")})
    else:
        db_add_alert("alert.node.reseau_sans_lien", "warning", node_id=nid, kind="net",
                     params={"n": node.get("name"),
                             "carte": etat.get("reel") or etat.get("declare") or "?"})


def _reseau_retabli(node):
    """Le réseau conteneurs est REDEVENU sain : lever l'écart, et le DIRE.

    Sans ça, `_reseau_alerte` gardait le motif pour toujours : l'exploitant restait devant un
    « r620-3 écarté des déploiements » qui n'était plus vrai (l'éligibilité, elle, est réévaluée à
    chaque passage — le nœud reprenait des conteneurs en silence), et surtout une RÉCIDIVE ne
    réalertait plus JAMAIS, puisque le motif mémorisé était déjà le bon. Une alarme qui ne peut
    plus se redéclencher est pire que pas d'alarme : elle donne le sentiment d'être surveillé.
    Constaté le 2026-08-02 sur r620-3 — alerte de dérive à 22h07:58, état sain relu à 23h20, aucun
    message entre les deux. Même convention que la boucle de surveillance, qui annonce déjà son
    « durée redevenue normale ».
    """
    nid = node.get("id")
    if _reseau_alerte.pop(nid, None) is None:
        return                      # aucun écart n'avait été signalé : rien à lever
    from .database import db_add_alert
    db_add_alert("alert.node.reseau_retabli", "info", node_id=nid, kind="net",
                 params={"n": node.get("name")})


def compute_eligible(n):
    """Can node `n` host a compute container (image, network, up, container network alive)?
    Shared by `pick_compute_node` and the project start planner (`projects.plan_placement`)."""
    if not (n and n.get("compute_image") and n.get("docker_network")
            and (n.get("status") or "") != "down"):
        return False
    # ⚠ Un nœud dont le RÉSEAU CONTENEURS est mort reste « éligible » à tous les autres titres :
    # image présente, réseau déclaré, statut up, agent joignable. Ses conteneurs y démarrent,
    # prennent leur IP, lancent leur agent — et personne ne peut jamais leur parler, avec un
    # statut Docker « running » parfaitement vert. Constaté sur r620-3 le 2026-08-02 : un
    # monitor y a été placé (par ce même classement, qui répartit enfin la charge) sur un
    # macvlan accroché à une carte sans porteuse. On l'écarte, et on DIT pourquoi.
    try:
        from . import node_driver
        e = node_driver.etat_reseau_conteneurs(n)
        if e.get("derive") or e.get("sans_lien"):
            _alerter_reseau(n, e)
            return False
        _reseau_retabli(n)
    except Exception as exc:
        log.debug("état réseau conteneurs %s: %s", n.get("name"), exc)
    return True


def node_image(node, deploy_type):
    """Image tag a container of `deploy_type` would get on `node`, before any GPU swap — None when
    the node cannot carry that image at all (no 'gui'/'decklink' capability, nothing built).

    Mirrors the choice made in `deploy_compute`; used where no container is being created yet
    (migration plan, placement, the plugin manager) to compare against `requires.image_min`."""
    if not node:
        return None
    variant = plugins.image_variant(deploy_type) if deploy_type else "compute"
    if variant == "media":
        return node.get("media_image") or None
    if variant in ("gui", "decklink"):
        from . import node_driver, settings as _st
        if variant not in node_driver.node_capabilities(node):
            return None
        _reglage = "gui_image" if variant == "gui" else "decklink_image"
        return node.get(_reglage) or (_st.get(_reglage) or "").strip() or None
    return node.get("compute_image") or None


def image_too_old(node, deploy_type):
    """(image, minimum) when `node` holds an image older than `deploy_type` requires, else None.
    An image that cannot be compared is NOT too old: the check never refuses on a guess."""
    minimum = plugins.image_min(deploy_type) if deploy_type else ""
    img = node_image(node, deploy_type) if minimum else None
    if img and plugins.image_meets(img, minimum) is False:
        return img, minimum
    return None


def eligible_compute_nodes():
    return [n for n in db_get_nodes() if compute_eligible(n)]


def pick_compute_node(prefer_id=None, deploy_type=None):
    """Choisit un nœud pour un conteneur compute. `prefer_id` honoré s'il est éligible.

    Éligibilité inchangée : `compute_image` ET `docker_network` renseignés, statut ≠ down.
    Ce qui change, c'est le CLASSEMENT des éligibles — il n'y en avait aucun.

    ⚠ AVANT : « le premier nœud éligible », c'est-à-dire le premier par IDENTIFIANT. Aucun rapport
    avec la capacité. Sur ce parc, tout monitor atterrissait donc sur dl360-1 — 42 CPU isolés sur
    48, moteur 2110 à 9,3 cœurs, pool de 2 cœurs physiques — pour un `streamer` qui en coûte 3,
    pendant que dell-1 (88 CPU, sans moteur) restait inutilisé.

    Deux critères, dans cet ordre :

    **1. Affinité GPU, dans les DEUX SENS.** Un type qui sait exploiter une carte
    (`plugins.gpu_capable`) préfère un nœud qui en a une de LIBRE. Un type qui ne sait pas
    l'ÉVITE tant qu'un autre nœud convient — sinon un monitor occupe la seule T4 que cherche un
    multiview. L'attirance seule ne protège pas la ressource rare ; la répulsion seule empêche un
    type GPU d'aller la chercher.

    **2. Cœurs physiques ORDONNANÇABLES libres** (`core_pool.capacite_placement`), qui traite
    l'absence de pool comme « toute la machine » et non comme « aucune capacité ».

    À égalité, l'identifiant tranche : le choix reste déterministe (utile aux tests et à
    l'explication d'un placement)."""
    from . import core_pool, gpu_pool
    gpu_utile = bool(deploy_type) and plugins.gpu_capable(deploy_type)

    def _eligible(n):
        # A node whose image is older than the plugin requires would refuse the deploy anyway:
        # placing there would only turn a choice into an error.
        return compute_eligible(n) and not image_too_old(n, deploy_type)

    if prefer_id:
        n = db_get_node(prefer_id)
        if _eligible(n):
            return n["id"]

    candidats = [n for n in db_get_nodes() if _eligible(n)]
    if not candidats:
        return None

    def _score(n):
        try:
            st = gpu_pool.gpu_status(n["id"]) or {}
            libres_gpu = max(0, int(st.get("count") or 0) - int(st.get("used") or 0))
        except Exception:
            libres_gpu = 0
        affinite = (1 if libres_gpu > 0 else 0) if gpu_utile else (0 if libres_gpu > 0 else 1)
        try:
            libres = core_pool.capacite_placement(n["id"])["libres"]
        except Exception as e:
            log.debug("pick_compute_node: capacité illisible pour %s (%s)", n.get("name"), e)
            libres = 0
        return (affinite, libres, -int(n["id"]))

    meilleur = max(candidats, key=_score)
    if len(candidats) > 1:
        log.info("pick_compute_node(%s) → %s (%s)", deploy_type or "?", meilleur.get("name"),
                 " · ".join("%s:aff=%d,libres=%d" % (n.get("name"), _score(n)[0], _score(n)[1])
                            for n in candidats))
    return meilleur["id"]


# ─── Cycle de vie ────────────────────────────────────────────────────
def creer_container_compute(node_id, deploy_type, hostname=None, actor=None):
    """Alloue un vmid synthétique (unicité globale → topologie/câblage inchangés) et enregistre
    une ligne backend='docker' rattachée au nœud. Pas de `docker run` ici (vient au deploy).

    `actor` : auteur du geste, résolu dans le fil de la REQUÊTE par la vue (la création est
    dispatchée dans un thread) — cf. `ops_journal.record_lifecycle`."""
    node = db_get_node(node_id)
    if not node:
        db_add_alert("alert.deploy.compute.noeud_introuvable", "error", node_id=node_id,
                     kind="deploy", params={"node_id": node_id})
        return None
    # The WebRTC gateway runs bobi-webrtc, not bobi-compute (cf. `deploy_compute`), and
    # its deploy checks that image on the node itself. Requiring compute_image refused the gateway on
    # an all-in-one install that had only built bobi-webrtc (aio bench, 2026-11-18).
    if deploy_type != "webrtc_gateway" and not node.get("compute_image"):
        db_add_alert("alert.deploy.compute.sans_image", "error", node_id=node_id,
                     kind="deploy", params={"n": node["name"]})
        return None
    if not node.get("docker_network"):
        db_add_alert("alert.deploy.compute.sans_reseau", "error", node_id=node_id,
                     kind="deploy", params={"n": node["name"]})
        return None

    vmid = allocations.next_free_vmid()
    if vmid is None:
        return None   # plage de VMID épuisée → alerte déjà émise par next_free_vmid ; pas de ligne vmid=None
    if not hostname:
        hostname = f"mxl{vmid}"
    db_upsert_container_docker(vmid, hostname, node_id, _name(vmid), status="created")
    # Persiste le type DÈS la création : si le push d'agent (:8081/deploy) échoue ensuite
    # (ex. IP macvlan en collision avec un équipement LAN), le container reste TYPÉ et
    # reprenable plutôt que de devenir un fantôme deploy_config=None invisible dans l'UI.
    if deploy_type:
        # Format de sortie d'un multiview = défaut SYSTÈME (jamais un littéral en dur). Les autres
        # types compute adaptent leur entrée → pas de format fixe à semer.
        _seed = {}
        if deploy_type == "multiview":
            from .scripts import multiview_output_format_defaults
            _seed = multiview_output_format_defaults()
        db_update_deploy_config(vmid, deploy_type, _seed)
    db_update_node(node_id, status="up")
    # `h` = hostname : le suivi de création par lot s'y accroche par comparaison EXACTE
    # (cf. `_lastAlertFor` dans static/scripts.js). Ne pas renommer ce paramètre sans migrer le JS.
    db_add_alert("alert.deploy.compute.cree", "info", vmid=vmid, node_id=node_id, kind="deploy",
                 params={"h": hostname, "vmid": vmid, "n": node["name"], "t": deploy_type})
    from . import ops_journal
    ops_journal.record_lifecycle("create", vmid, actor=actor, plugin_type=deploy_type,
                                 node_id=node_id)
    return vmid


# ─── Certificat mTLS du conteneur ────────────────────────────────────
# Le trio PEM est produit par le CONTRÔLEUR à chaque `docker run` et injecté dans la spec ; la clé
# privée n'est JAMAIS persistée sur le nœud (hygiène délibérée : elle vit en tmpfs, /run/bobi-tls,
# et meurt avec le nœud). Corollaire ASSUMÉ : un reboot de nœud efface le matériel → il faut le
# RE-PROVISIONNER (cf. app/node_recovery.py), pas le persister.
_CERT_TENTATIVES = 3
_CERT_BACKOFF_S = 1.0


class CertConteneurIndisponible(RuntimeError):
    """La CA interne est installée mais on n'a PAS pu émettre le cert du conteneur. Bloquant :
    créer le conteneur quand même donnerait un agent en clair, donc injoignable."""


def _ca_dir_hint():
    from . import ca as _ca
    try:
        return f"le matériel de CA dans {_ca.paths()['ca_cert']} (droits, disque, HA)"
    except Exception:
        return "le matériel de CA (config.TLS_DIR)"


def _cert_mtls_conteneur(vmid):
    """Trio PEM {cert,key,ca} pour ce conteneur, ou None si la CA interne n'est PAS installée
    (flotte historique en http — rétro-compat explicite, pas un échec).
    Lève CertConteneurIndisponible si la CA est là mais l'émission échoue après N tentatives."""
    from . import ca as _ca
    try:
        dispo = _ca.ca_available()
    except Exception as e:
        raise CertConteneurIndisponible(f"CA interne illisible : {e}") from e
    if not dispo:
        return None
    derniere = None
    for i in range(_CERT_TENTATIVES):
        try:
            cert_pem, key_pem = _ca.generate_leaf(
                common_name=f"mxl{vmid}", node_id=None, uri=f"bobi://container/{vmid}")
            return {"cert": cert_pem.decode(), "key": key_pem.decode(),
                    "ca": _ca.ca_cert_pem().decode()}
        except Exception as e:
            derniere = e
            log.warning("compute %s : émission cert mTLS ratée (essai %d/%d) : %s",
                        vmid, i + 1, _CERT_TENTATIVES, e)
            if i + 1 < _CERT_TENTATIVES:
                time.sleep(_CERT_BACKOFF_S)
    raise CertConteneurIndisponible(str(derniere))


def _env_identite_client():
    """Échappatoire d'exploitation pour la vérification d'identité du client mTLS faite par l'agent
    conteneur (script_templates/agent.py) : il n'accepte que le CN du contrôleur. Si une
    installation a un CN différent (CA reprise, cert regénéré à la main), un déploiement d'image
    la rendrait injoignable — d'où DEUX réglages, hors DEFAULTS (usage exceptionnel) :
      · `agent_tls_client_cn`        → CN attendu (défaut agent : bobi-controller) ;
      · `agent_tls_verify_client_cn` → « 0 » pour DÉSACTIVER la vérification (retour au
                                        comportement historique : signé-par-la-CA suffit).
    Rien n'est injecté tant que les réglages sont aux valeurs par défaut : la spec (donc la
    signature, donc la recréation des conteneurs) ne bouge pas pour la flotte."""
    from . import settings as _st
    env = {}
    cn = (_st.get("agent_tls_client_cn", "") or "").strip()
    if cn:
        env["MXL_TLS_CLIENT_CN"] = cn
    verif = _st.get("agent_tls_verify_client_cn", None)
    if verif is not None and str(verif).strip().lower() in ("0", "false", "off", "no"):
        env["MXL_TLS_VERIFY_CLIENT_CN"] = "0"
    return env


def granted_caps(deploy_type):
    """(cap_add, ulimits) granted to a container of this type → (["SYS_NICE"], {"rtprio": "20:20"}) or ([], {}).

    Capacités DÉCLARÉES par le manifeste (`resources.cap_add`, `resources.ulimits`) — LISTE BLANCHE : seule
    SYS_NICE (ordonnancement temps réel, décidé 2026-10-17) ; toute autre est ignorée et journalisée, jamais
    accordée. Agent-nœud ≥ 0.10.0 (`cap_add` / `ulimits`). A declared real-time ROLE (`resources.realtime`,
    app/realtime.py) brings its own grant: the product decides it, the manifest need not spell it out, and
    an explicit rtprio limit never goes below what the role needs."""
    man = (plugins.get(deploy_type) or {}) if deploy_type else {}
    res = man.get("resources") or {}
    rt_caps, rt_ul = realtime.container_grants(man)
    caps = [c for c in (res.get("cap_add") or []) if c in _CAPS_ALLOWED]
    if len(caps) != len(res.get("cap_add") or []):
        log.warning("docker_compute: %s requests capabilities outside the allow-list %s, ignored",
                    deploy_type, sorted(set(res.get("cap_add") or []) - set(_CAPS_ALLOWED)))
    caps += [c for c in rt_caps if c not in caps]
    if not caps:
        return [], {}
    ul = {k: v for k, v in dict(rt_ul, **(res.get("ulimits") or {})).items()
          if k == "rtprio" and isinstance(v, int) and 0 < v <= 99}
    if rt_ul and ul.get("rtprio", 0) < rt_ul["rtprio"]:
        ul["rtprio"] = rt_ul["rtprio"]
    return caps, {k: "%d:%d" % (v, v) for k, v in ul.items()}


def effective_resources(deploy_type, c):
    """Profil de ressources APPLIQUÉ au `docker run` d'un conteneur compute/média.

    Base : `plugin.json:resources` du type (cores/memory/pin/priority…). Les colonnes
    `cores_override`/`memory_override` du conteneur, quand elles sont posées (PATCH
    /api/containers/<vmid>/resources), priment pour CE conteneur seulement — un player UHD peut
    avoir 4 Go sans relever tous les players du parc. NULL = le manifeste fait foi.

    Ne lit PAS `cores`/`memory` : ces colonnes portent des défauts d'insertion (2/2048), pas une
    intention. Renvoie une COPIE (le registre des plugins n'est jamais modifié)."""
    res = dict(((plugins.get(deploy_type) or {}).get("resources") or {}) if deploy_type else {})
    c = c or {}
    # `cores_override = 0` is an explicit « no CPU cap » (2026-11-07): read only for a SHARED
    # container, where `cores` is a `--cpus` quota — the manifest may set one (streamer: 4), so
    # NULL (« follow the manifest ») could not say it. For a dedicated container (or node I/O) a 0
    # never means 0 cores: it is ignored, the manifest's cores apply (1 when it has none).
    no_cap = False
    if c.get("cores_override") is not None:
        if int(c["cores_override"]) > 0:
            res["cores"] = int(c["cores_override"])
        else:
            no_cap = True
    if c.get("memory_override") is not None:
        res["memory"] = int(c["memory_override"])
    # ★ THE PLACE FOLLOWS THE LEVEL (decided with Cyril on 2026-11-07): « Dédié » (`dedicated`, « Antenne » / `onair` until the
    # same day) means
    # DEDICATED cores, every other level the shared pool. Until then the place (`pin`, the
    # `cpu_mode` override) and the weight were two settings, and a type got dedicated cores because
    # its plugin author had asked for them — a multiview or a recorder had some, a colour corrector
    # on the on-air path had none. Now one setting, per container:
    #   level = the container's own > the manifest's `cpu_weight` > `batch` for the old
    #           `priority: batch` > `dedicated` for a type whose manifest asks for `pin` (so that
    #           nothing already dedicated loses its cores) > `normal`;
    #   dedicated → pin, with the manifest `cores` (1 when it has none); otherwise no pin.
    # Node I/O (`node_io`, a DeckLink card) keeps its own whole cores whatever its level: it is
    # the node's input/output, not a processing of the project.
    # The weight still matters among the shared ones (shared / background). Background carries
    # the former Batch behaviour (`priority: batch`: never pinned, never real time, quota) since
    # the two levels were merged on 2026-11-23.
    # `cpu_mode_override` is no longer written (migrated to the level at boot); a row that still
    # carries « reserved » is read as dedicated.
    from . import cpu_weight as _cw
    lvl = _cw.normalize(c.get("cpu_weight_override"))
    if lvl not in _cw.WEIGHTS and c.get("cpu_mode_override") == "reserved":
        lvl = "dedicated"
    if lvl not in _cw.WEIGHTS:
        lvl = _cw.normalize(res.get("cpu_weight"))
    if lvl not in _cw.WEIGHTS:
        lvl = ("background" if str(res.get("priority") or "").strip().lower() == "batch"
               else "dedicated" if res.get("pin") else _cw.DEFAULT)
    res["cpu_weight"] = lvl
    if res.get("node_io"):
        pass
    elif lvl == "dedicated":
        res.pop("priority", None)
        res["pin"] = True
        if not res.get("cores"):
            res["cores"] = 1
    else:
        res.pop("pin", None)
        if lvl == "background":
            res["priority"] = "batch"
        if no_cap:
            res.pop("cores", None)
    return res


def preflight_rt_shared(node_id, deploy_type, dedicated_ok=True):
    """Would a NEW container of this type keep the shared pool's FIFO load within its budget?
    (cf. `core_pool.admission_rt`). Measured, changes NOTHING.

    It lands on the shared pool when its level is not Dedicated, or when it is but no core can be
    dedicated and the user chose to create it anyway (`dedicated_ok=False`). Only a plugin with a
    real-time role counts: the others never run in FIFO. → the `admission_rt` dict, plus `role`."""
    from . import core_pool, plugins, realtime
    role = realtime.role_of(plugins.get(deploy_type) or {}) if deploy_type else ""
    res = effective_resources(deploy_type, {})
    dedicated = bool(res.get("pin")) and str(res.get("priority") or "").lower() != "batch"
    demande = 0.0
    if role and not (dedicated and dedicated_ok):
        demande, _ = core_pool.rt_load_of(None, False, res.get("cores"))
    out = core_pool.admission_rt(node_id, demande)
    out["role"] = role
    return out


def preflight_dedication(node_id, deploy_type, params=None):
    """Un conteneur NEUF de ce type obtiendrait-il, sur ce nœud et MAINTENANT, les cœurs dédiés
    que son profil demande ? Mesuré, et ne change RIEN (aucune réservation, aucune ligne).

    ★ POURQUOI AVANT LA CRÉATION, pas après (arbitrage du 2026-11-07). Banc du 07/11 sur dl360-1 :
    une console audio créée alors qu'aucun cœur n'était plus dédiable a été placée en PARTAGÉ
    (43-45,47) sans aucun signal. Le repli partagé est délibéré et il reste le bon défaut — un
    conteneur sans cpuset flotterait sur les lcores du moteur 2110 — mais il est SILENCIEUX :
    `effective_cpuset` n'alerte que si le pool partagé est lui-même entièrement dédié, ce qui
    n'était pas le cas. On avait donc un conteneur temps réel qui croit tenir des cœurs dédiés,
    n'en a aucun, et dont aucun compteur de charge ne dit rien. L'exploitant doit pouvoir choisir
    AVANT : créer quand même, ou libérer des cœurs d'abord — après, la ligne existe et il faut
    nettoyer un conteneur qui n'aurait pas dû naître (même raison que `one_per_node`).

    → dict : demande, capacite, suffisant, raison, physique, proprietaires
    [{vmid, hostname, coeurs}], noeud, pool. `demande == 0` (type partagé, `batch`, ou sans
    profil) ⇒ rien à promettre, donc `suffisant` vaut True : on n'avertit JAMAIS un conteneur qui
    n'a jamais demandé de dédié.

    ⚠ ON S'ABSTIENT SUR UN NŒUD SANS POOL DE CALCUL (`compute_cpuset` vide). « Le pool est plein »
    et « il n'y a pas de pool » donnent la même capacité — zéro — et ce sont deux situations
    opposées : la seconde est un nœud jamais préparé (`ensure_compute_cpuset` le remplit à
    l'enrôlement), elle a déjà son propre avertissement dans `core_pool.effective_cpuset`, et
    avertir dessus ferait crier la porte sur toute installation neuve. Mesuré le 2026-11-07 : sans
    cette distinction la porte se déclenchait sur le nœud de banc de `verif_mixer_assistant`, qui
    n'a pas de pool du tout.

    ⚠ LA DEMANDE MESURÉE EST CELLE DU MANIFESTE (`effective_resources` sur un conteneur qui
    n'existe pas encore : ni `cores_override`, ni niveau par conteneur, ni réglage d'instance).
    Un type dimensionné à chaud — `cores_per_1080p_input`, `extra_cores_param`, ou par connecteurs
    actifs (`items_cores`) — peut en demander un autre nombre à son premier déploiement. C'est
    assumé et c'est dit : ce qui compte ici est « ce nœud peut-il encore dédier quoi que ce soit »,
    et à zéro de capacité la réponse ne dépend d'aucun de ces réglages.
    """
    from . import core_pool                     # import paresseux, comme partout dans ce module
    res = effective_resources(deploy_type, {})
    want = 0
    if res.get("pin") and res.get("cores") and str(res.get("priority") or "").lower() != "batch":
        want = int(res["cores"])
    physique = bool(res.get("physical_cores"))
    out = {"demande": want, "capacite": None, "suffisant": True, "raison": "", "physique": physique,
           "proprietaires": [], "noeud": "", "pool": ""}
    if want <= 0:
        out["raison"] = "shared type"
        return out
    node = db_get_node(node_id) or {}
    out["noeud"] = node.get("name") or str(node_id)
    out["pool"] = (node.get("compute_cpuset") or "").strip()
    if not out["pool"]:
        out["raison"] = "no compute pool on this node"
        return out
    # La MÊME règle stricte que `allocate_cores` (aucun frère HT tenu par un autre dédié) : lui
    # donner le compte logique libre ferait promettre des cœurs que l'allocateur refuse ensuite.
    # `vmid=None` : le conteneur n'existe pas, il ne possède donc rien à récupérer.
    out["capacite"] = core_pool.free_dedicated_capacity(node_id, None, physical=physique)
    out["suffisant"] = out["capacite"] >= want
    out["raison"] = "measured"
    if not out["suffisant"]:
        # Qui les tient, nommément : « libérer des cœurs » n'est actionnable que si l'exploitant
        # sait LESQUELS détruire ou redimensionner.
        for v, cores in sorted(core_pool.allocations_by_vmid(node_id).items()):
            cc = db_get_container(v) or {}
            out["proprietaires"].append({"vmid": v,
                                         "hostname": cc.get("hostname") or ("#%s" % v),
                                         "coeurs": core_pool.fmt_cpuset(sorted(cores))})
    return out


def cores_forced(c):
    """True when the container sets its own NUMBER of cores (`cores_override` > 0). The explicit
    « no cap » (0) is not a number of cores: a dedicated container then follows its manifest."""
    try:
        return int((c or {}).get("cores_override") or 0) > 0
    except (TypeError, ValueError):
        return False


CPU_MODES = ("shared", "reserved")


def cpu_mode_of(res):
    """Place of an EFFECTIVE profile as the deploy palette shows it for a `reservable` type:
    'reserved' (dedicated cores — level on air) or 'shared'; None for the other types, whose
    place is set by their level in the Resources window. Derived, never stored (2026-11-07)."""
    if not res.get("reservable"):
        return None
    return "reserved" if res.get("pin") else "shared"


def project_media_dir(node, project_id):
    """Dossier, sur l'HÔTE du nœud, que voit un conteneur de `project_id` sous /mnt/media : le
    volume local du nœud, réduit au sous-dossier du projet s'il en a un. Source unique : le bind
    du `docker run` et la ferme de transcodage (qui lit et écrit ces fichiers depuis l'hôte)."""
    media_root = (node or {}).get("media_mount") or "/srv/mxl-media"
    proj = db_get_project(project_id) if project_id else None
    if proj and proj.get("media_path"):
        return media_root.rstrip("/") + "/" + os.path.basename(proj["media_path"].rstrip("/"))
    return media_root


def _signature_spec(spec):
    """Signature stable de la spec `docker run` (dict sérialisable). Deux specs identiques →
    même signature → le conteneur en marche est DÉJÀ celui qu'on veut, inutile de le recréer.
    Le CONTENU du certificat mTLS (`tls`) est EXCLU : il est régénéré à chaque appel (donc
    différent à chaque fois) alors qu'il ne change pas ce qu'EST le conteneur — l'inclure
    rendrait la signature toujours différente et remettrait la recréation systématique. En
    revanche sa PRÉSENCE est signée : l'activation de la CA interne (http → mTLS) doit bien
    provoquer la recréation du conteneur (c'est ainsi que la flotte bascule en HTTPS)."""
    net = {k: v for k, v in (spec or {}).items() if k != "tls"}
    net["_tls"] = bool((spec or {}).get("tls"))
    # Le POIDS CPU (`resources.cpu_shares`) est EXCLU : il s'applique à chaud (`docker update
    # --cpu-shares`, cf. app/cpu_weight.py) et ne change pas ce qu'EST le conteneur. L'y laisser
    # ferait recréer le conteneur au déploiement suivant — une coupure d'antenne différée, et
    # donc imprévisible, pour un geste d'intendance déjà appliqué. En échange, le poids POSÉ est
    # MESURÉ (sonde de `placement`) et confronté au voulu dans la vue des cœurs : un `docker
    # update` manqué se VOIT, au lieu d'être rattrapé par une recréation surprise.
    if isinstance(net.get("resources"), dict):
        net["resources"] = {k: v for k, v in net["resources"].items() if k != "cpu_shares"}
    return hashlib.sha1(
        json.dumps(net, sort_keys=True, default=str).encode()).hexdigest()


def _conteneur_deja_conforme(vmid, sig, force):
    """True si le conteneur tourne DÉJÀ avec exactement cette spec → ne pas le recréer.
    `force=True` (recréation explicitement voulue : changement de bind média, réparation d'un
    conteneur incohérent) court-circuite la garde."""
    if force or not sig:
        return False
    c = db_get_container(vmid) or {}
    if (c.get("runtime_spec_sig") or "") != sig:
        return False          # spec changée (image, cpuset, mounts, IP…) → recréation légitime
    return status_compute(vmid) == "running"


def _read_container_ip(host, name, network):
    """IP attribuée par l'IPAM macvlan, lue via `docker inspect`. '' si indisponible.
    Le nom de réseau doit être un LITTÉRAL CHAÎNE Go (entre guillemets) dans `index` — sans quoi
    le template l'interprète comme une fonction (« function ... not defined ») et ne renvoie rien."""
    fmt = '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}'
    rc, out, _ = ssh_run(
        host, f"docker inspect -f {shlex.quote(fmt)} {shlex.quote(name)} 2>/dev/null",
        timeout=10)
    ip = (out or "").strip()
    return ip if (rc == 0 and ip and ip != "<no value>") else ""


def _still_on_node(host, name):
    """True if the container still exists on the node, False if it is gone, None if the node
    could not tell (agent or SSH unreachable)."""
    rc, out, _ = ssh_run(
        host, f"docker inspect {shlex.quote(name)} >/dev/null 2>&1 && echo present || echo absent",
        timeout=15)
    out = (out or "").strip()
    if rc != 0 or out not in ("present", "absent"):
        return None
    return out == "present"


def ips_held_on_node(node, network):
    """{ip: docker name} of the containers Docker has attached to `network` on this node — the
    node's own view, which an orphan the database forgot is still part of. {} if unreadable."""
    from . import container_net
    try:
        net = container_net.inspect_reseau(node, network) or {}
    except Exception as e:
        log.warning("IPs held on %s/%s unreadable: %s", (node or {}).get("name"), network, e)
        return {}
    held = {}
    for a in (net.get("Containers") or {}).values():
        ip = str(a.get("IPv4Address") or "").split("/")[0]
        if ip:
            held[ip] = a.get("Name") or ""
    return held


def ips_held_on_other_nodes(node):
    """{ip: "docker name (node name)"} held by Docker on every OTHER node's container network.

    On a site range the address space is shared by the whole cluster: an orphan another node still
    runs keeps its IP on the LAN, and the database no longer counts it. Seen on 2026-12-06: a
    container whose destroy could not be verified (node frozen) survived the node's reboot with its
    IP, and a container created on another node got the same address. Nodes are read in parallel;
    an unreachable one gives nothing (its IPs stay unknown, as before)."""
    from concurrent.futures import ThreadPoolExecutor
    others = [n for n in (db_get_nodes() or [])
              if n.get("id") != (node or {}).get("id") and n.get("docker_network")]
    if not others:
        return {}

    def _one(n):
        return n, ips_held_on_node(n, n["docker_network"])

    held = {}
    with ThreadPoolExecutor(max_workers=min(8, len(others))) as ex:
        for n, ips in ex.map(_one, others):
            for ip, nm in ips.items():
                held[ip] = "%s (%s)" % (nm or "?", n.get("name") or n.get("id"))
    return held


def _diagnose_container(host, name):
    """Diagnostic court quand le conteneur ne donne pas d'IP : état + code de sortie + fin des logs.
    Aide à distinguer crash au démarrage (image/agent) d'un échec d'IPAM macvlan."""
    rc, out, _ = ssh_run(
        host, f"docker inspect -f '{{{{.State.Status}}}} {{{{.State.ExitCode}}}}' {shlex.quote(name)} 2>/dev/null",
        timeout=10)
    state = (out or "").strip() or "introuvable"
    rc, logs, _ = ssh_run(host, f"docker logs --tail 6 {shlex.quote(name)} 2>&1 | tail -6", timeout=10)
    logs = " | ".join(l.strip() for l in (logs or "").splitlines() if l.strip())[:300]
    return f"état={state}" + (f" · logs: {logs}" if logs else "")


_REF_PIXELS = 1920 * 1080   # référence « 1080p » pour le dimensionnement pondéré


def coeurs_dedies_voulus(base, per, load, libres, miens=0):
    """Cœurs DÉDIÉS visés : plancher + ratio × charge, borné par ce que le pool peut rendre.

    Extrait du corps de `creer_container_compute` pour être MESURABLE (tests/verif_pyramide_coeurs
    .py) : c'est la formule qui a fait réserver 10 cœurs à un conteneur qui en consomme 1,4, et une
    formule qu'aucune garde ne peut exécuter dérive sans que personne ne le voie.

    `miens` = cœurs déjà réservés à ce conteneur : ils s'ajoutent au libre, puisqu'un resize les
    rend d'abord. Le plancher n'est JAMAIS rogné par le manque de place (mieux vaut un conteneur
    sur-souscrit, alerté, qu'un conteneur dimensionné en douce sous son besoin)."""
    return min(max(int(base), int(base) + math.ceil(float(per) * float(load))),
               max(int(base), int(libres) + int(miens)))


def active_items(spec, params):
    """Active items counted by a `resources.cores_per_item` spec: the entries of each list named in
    `lists`, plus one per entry carrying `pair_key` (a DeckLink fill & key output drives TWO
    connectors). Malformed lists count as empty — a sizing rule never breaks a deployment."""
    params = params or {}
    n = 0
    for name in (spec.get("lists") or []):
        items = params.get(name)
        if not isinstance(items, list):
            continue
        n += len(items)
        pk = spec.get("pair_key")
        if pk:
            n += sum(1 for it in items if isinstance(it, dict) and it.get(pk))
    return n


def items_cores(res, params):
    """Dedicated cores sized by ACTIVE ITEMS (`resources.cores_per_item` of the manifest), or None
    when the type has no such rule.

    cores = ceil((base + per × items) × peak), at least `min` (1). The DeckLink card: 0.49 core per
    active connector plus 0.1, peak/mean 1.22 (measured, plugins/decklink_io/README.md) → 1
    connector = 1 core, 4 = 3, 8 = 5. Activating a connector changes the count, hence the cpuset,
    hence a recreation — accepted (decision of 07/11): a card uses only what its connectors cost."""
    spec = (res or {}).get("cores_per_item")
    if not isinstance(spec, dict):
        return None
    try:
        base, per = float(spec.get("base") or 0), float(spec.get("per") or 0)
        peak, floor = float(spec.get("peak") or 1), int(spec.get("min") or 1)
    except (TypeError, ValueError):
        return None
    n = active_items(spec, params)
    # 1e-9: (0.1 + 0.49 × 8) × 1.22 is 4.9044, but a product landing on an integer must not round up.
    return max(floor, math.ceil((base + per * n) * peak - 1e-9))


def item_cores_estimate(c, params):
    """What a change of active items would cost a container sized by `resources.cores_per_item`
    (DeckLink connectors), BEFORE applying it — the page shows « 3 → 4 cores » and refuses rather
    than starting the card on the shared pool. None for a type without such a rule.

    `available` is what a reservation of this container could hold today under the strict HT rule
    (its own cores included: a resize releases them first), counted in whole physical cores when
    the type takes them whole. `holders` names the other reservations of the node, for the refusal."""
    from . import core_pool
    res = effective_resources(_type_of(c), c)
    spec = res.get("cores_per_item")
    if not isinstance(spec, dict):
        return None
    forced = cores_forced(c)
    wanted = int(res.get("cores") or 0) if forced else items_cores(res, params)
    vmid, nid = c.get("vmid"), c.get("node_id")
    current = core_pool.allocated_for(nid, vmid) if nid else 0
    available = (core_pool.free_dedicated_capacity(nid, vmid, physical=bool(res.get("physical_cores")))
                 if nid else 0)
    holders = []
    for v, cores in sorted((core_pool.allocations_by_vmid(nid) if nid else {}).items()):
        if v != vmid:
            holders.append({"vmid": v, "hostname": (db_get_container(v) or {}).get("hostname"),
                            "cores": len(cores)})
    return {"items": active_items(spec, params), "current": current, "wanted": wanted,
            "available": available, "fits": wanted <= available, "forced": forced,
            "holders": holders}


def apply_place_hot(vmid):
    """Give a RUNNING container the place its level now says, without recreating it (2026-11-07:
    the place follows the level). → (ok, detail).

    On air → its dedicated cores are reserved and set with `docker update --cpuset-cpus`; any
    other level → its cores are released and it is put back on the shared pool. Same hot gesture
    as a calibration guarantee (`etalonnage.garantir`): changing a level must not cut a live
    signal. Refused, and nothing changed, when the node cannot give the cores — the message says
    how many are free, the container keeps its place. A stopped container is left alone: its next
    deployment builds its place from the level. The cpuset is part of the spec signature, so the
    next deployment recreates the container — as after a guarantee."""
    from . import core_pool, node_driver
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id")) if c.get("node_id") else None
    if not c or not node:
        return False, "container or node unknown"
    name = (c.get("docker_name") or "").strip()
    if c.get("status") != "running" or not name:
        return True, "deferred"
    t = _type_of(c)
    if is_mtl_type(t):
        return True, "engine"
    res = effective_resources(t, c)
    nid = node["id"]
    have = core_pool.allocated_for(nid, vmid)
    if res.get("pin") and res.get("cores") and str(res.get("priority") or "") != "batch":
        n = items_cores(res, _params_of(c)) or int(res["cores"])
        if have == n:
            return True, "unchanged"
        if have:
            core_pool.release_cores(vmid)
        cpuset = core_pool.allocate_cores(nid, vmid, n, physical=bool(res.get("physical_cores")))
        if not cpuset:
            return False, {"error": "no_room", "name": node.get("name"), "need": n,
                           "available": core_pool.free_dedicated_capacity(nid, vmid)}
        rc, out, err = node_driver.host_exec(
            node, "docker update --cpuset-cpus=%s %s" % (shlex.quote(cpuset), shlex.quote(name)), timeout=60)
        if rc != 0:
            core_pool.release_cores(vmid)       # never a reservation counted but not set
            return False, ((err or out) or "docker update rc=%s" % rc).strip()[-200:]
        db_update_resources(vmid, pinned_cores=cpuset)
        core_pool.reapply_shared_after_reservation(nid, vmid, cpuset)
        return True, cpuset
    if not have:
        return True, "unchanged"
    core_pool.release_cores(vmid)
    free, _ = core_pool.partage_disponible(nid, exclure_vmid=vmid)
    cpuset = core_pool.fmt_cpuset(free) or (node.get("compute_cpuset") or "")
    if cpuset:
        rc, out, err = node_driver.host_exec(
            node, "docker update --cpuset-cpus=%s %s" % (shlex.quote(cpuset), shlex.quote(name)), timeout=60)
        if rc != 0:
            log.warning("apply_place_hot %s: shared cpuset not set (%s)", vmid, (err or out or "")[-200:])
    db_update_resources(vmid, pinned_cores="")
    core_pool.after_cores_released(nid)
    return True, cpuset


def pyramide_input_load(params):
    """(count, load_1080p) des sources CÂBLÉES d'un conteneur (input_0..input_{n_inputs-1} non vides).
    `load` = Σ(w*h)/(1920*1080) — pondération PAR RÉSOLUTION : un worker sur 4K pèse ~4× un 1080p.
    Dimensions résolues via `monitor._shm_fmt` (lecture DB du format du PRODUCTEUR — jamais de
    devinette SHM). Fallback poids 1.0 si le format est introuvable (producteur pas encore en DB).
    Compte tous les input_i quel que soit le type amont (2110, player, mélangeur…)."""
    from .monitor import _shm_fmt   # import paresseux : monitor n'importe pas docker_compute (pas de cycle)
    p = params or {}
    try:
        n = int(p.get("n_inputs") or 8)
    except (TypeError, ValueError):
        n = 8
    count = 0
    load = 0.0
    for i in range(n):
        src = p.get(cle_input(i))
        if not src:
            continue
        count += 1
        try:
            f = _shm_fmt(src)
        except Exception:
            f = None
        if f and f.get("w") and f.get("h"):
            load += (int(f["w"]) * int(f["h"])) / _REF_PIXELS
        else:
            load += 1.0
    return count, load


def deploy_compute(vmid, params=None, deploy_type=None, force=False):
    """Garantit un conteneur compute up (docker run de l'image agent générique) + son IP.
    NE rend PAS le script ici : `deploy.deployer_script` poursuit sur le chemin agent standard.
    Retourne True si le conteneur tourne et que l'agent :8081 répond.

    IDEMPOTENT (cf. en-tête du module) : si le conteneur tourne DÉJÀ avec exactement la spec
    demandée, on ne le recrée PAS (pas de `rm -f`/`run`) — la sortie live et le script déployé
    sont préservés. `force=True` impose la recréation (bind média changé, réparation).

    `deploy_type` → profil de ressources du manifeste (resources.cores/memory/pin) appliqué au
    `docker run` : --cpus (quota CPU, même rôle que les cœurs LXC), --memory, et --cpuset-cpus si
    `pin` ET le nœud expose un pool de cœurs compute (node.compute_cpuset). Cohérent avec le préréglage
    LXC (cf. routes création) : un streamer demande 4 cœurs des deux côtés."""
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    if not node:
        db_add_alert("alert.deploy.compute.deploy_noeud_introuvable", "error", vmid=vmid,
                     kind="deploy", params={"vmid": vmid})
        return False
    from . import plugins, core_pool, gpu_pool, node_driver
    from . import deploy as _deploy      # import tardif : deploy importe docker_compute (circulaire)
    # Image selon la variante déclarée par le plugin : 'media' (bobi-media, GStreamer+ffmpeg) →
    # node.media_image ; sinon 'compute' (bobi-compute) → node.compute_image.
    variant = plugins.image_variant(deploy_type) if deploy_type else "compute"
    _refus_capacite = None     # clé d'alerte à rendre SI l'on va créer — cf. le pavé plus bas
    image = node.get("media_image") if variant == "media" else node.get("compute_image")
    # Variante 'gui' (plugin_gui : interfaces natives LV2) : fine couche bobi-gui sur bobi-compute, construite
    # sur le nœud qui la porte (node_only) ; tag commun dans le réglage `gui_image`. Absent : refus explicite
    # plus bas (« sans image »), jamais un repli sur bobi-compute qui démarrerait sans pile graphique.
    # Variant 'decklink' (2026-11-01): exactly the same shape — a thin bobi-decklink layer carrying
    # the Blackmagic data-path binaries, which lived in bobi-compute until then. Both variants are
    # therefore handled together; splitting them would make two copies of one rule, bound to diverge.
    if variant in ("gui", "decklink"):
        from . import settings as _st
        # Le tag est COMMUN (réglage) mais l'image n'existe que sur les nœuds qui ont la capacité (cible
        # du build node_only). Ailleurs, un `docker run bobi-gui:x` échouerait sur « image introuvable », sans
        # nommer la cause. La route de création refuse déjà ; ceci couvre un redéploiement ou une migration.
        #
        # ⚠ Both alert keys are written IN FULL here, never assembled: an i18n key built by
        # concatenation escapes the key-scope check (CI) — it would be missing from the catalogue
        # with nothing to say so, and the alert would show up as its raw code.
        _cle, _reglage = (("alert.deploy.compute.sans_capacite_gui", "gui_image") if variant == "gui"
                          else ("alert.deploy.compute.sans_capacite_decklink", "decklink_image"))
        # ⚠⚠ LE REFUS EST *DIFFÉRÉ* JUSQU'À SAVOIR SI L'ON CRÉE VRAIMENT (2026-11-02). Rendu ici,
        #    il tombait 440 lignes AVANT `_conteneur_deja_conforme` — donc aussi sur un simple
        #    repush de script vers un conteneur qui tourne déjà avec la bonne spec, où aucune
        #    image n'est utilisée et où il n'y a par construction rien à refuser. Conséquence
        #    mesurée sur la Z8 (le testeur, 2026-11-02) : tout changement de source d'une sortie SDI
        #    était rejeté sur un nœud sans la capacité, alors que le conteneur tournait.
        #    La capacité conditionne l'IMAGE ; elle ne conditionne donc que le `docker run`.
        _refus_capacite = _cle if variant not in node_driver.node_capabilities(node) else None
        image = node.get(_reglage) or (_st.get(_reglage) or "").strip() or None
    # Cas spécial passerelle WebRTC : image dédiée bobi-webrtc (MediaMTX pré-baké). Ce n'est pas un
    # plugin du registre (donc pas de variante) → image lue du setting `webrtc_image` (défaut
    # bobi-webrtc:0.1), avec repli sur node.webrtc_image si la colonne existe.
    if deploy_type == "webrtc_gateway":
        from . import settings as _st
        image = node.get("webrtc_image") or _st.get("webrtc_image") or "bobi-webrtc:0.1"
    # GPU : un plugin GPU-capable (manifest.resources.gpu) sur un nœud GPU-capable (gpu_capable +
    # compute_gpu_image buildée) prend l'image GPU + un sélecteur --gpus alloué (round-robin).
    # Sinon repli TRANSPARENT sur l'image compute CPU : le script.py auto-détecte l'absence de cupy
    # → numpy (aucune erreur). gpu_sel propagé aux DEUX chemins (spec agent + ssh legacy) ci-dessous.
    gpu_sel = None
    if deploy_type and node.get("gpu_capable") and _veut_gpu_instance(deploy_type, c, params):
        if variant == "media":
            # ★ Un plugin MÉDIA porte déjà ses encodeurs (ffmpeg/NVENC est dans bobi-media) : on
            # garde SON image et on n'alloue que la carte. Basculer sur compute_gpu_image le
            # priverait de ffmpeg — ce chemin visait les plugins compute (cupy), pas ceux-ci.
            gpu_sel = gpu_pool.allocate_gpu(node["id"], vmid)
        elif node.get("compute_gpu_image"):
            image = node.get("compute_gpu_image")
            gpu_sel = gpu_pool.allocate_gpu(node["id"], vmid)   # ex. "device=0"
        if not gpu_sel:
            # Le conteneur PARTIRA sans carte. Sans cette alerte, un `encoder: nvenc` refusé faute
            # de GPU libre se manifesterait seulement par un ffmpeg qui échoue en boucle, avec un
            # « Invalid argument » qui ne nomme rien. On dit ici ce que le déploiement a fait.
            db_add_alert("alert.deploy.compute.gpu_indisponible", "warning", vmid=vmid,
                         node_id=node.get("id"), kind="resource",
                         params={"vmid": vmid, "t": deploy_type, "n": node.get("name")})
    # ── EXIGENCE DE VERSION D'IMAGE ────────────────────────────────────────────────────────
    # Deux trains de version indépendants : le script d'un plugin est POUSSÉ (rapide, par
    # conteneur), tandis que `bobimxl.py` et les noyaux C vivent dans l'IMAGE (lente, par nœud,
    # à l'échelle du parc). Un plugin récent peut donc atterrir sur un nœud en retard, et
    # découvrir à l'exécution que la fonction qu'il appelle n'existe pas — boucle de
    # redémarrage, dont la cause n'apparaît nulle part.
    # Un plugin déclare donc `requires.image_min` dans son manifeste, et on REFUSE ici plutôt
    # que de laisser partir un conteneur qui ne peut pas fonctionner. Refuser est brutal, mais
    # l'alerte NOMME la version attendue et celle du nœud : c'est réparable en une lecture.
    #
    # Ce contrôle juge l'image du NŒUD, celle que prendrait un `docker run`. Un conteneur qui
    # n'est pas recréé garde la sienne : second contrôle plus bas, sur `containers.image`.
    # Le placement (`pick_compute_node`) et la migration écartent déjà un nœud trop ancien.
    _min = plugins.image_min(deploy_type) if deploy_type else ""
    if _min and image:
        _ok = plugins.image_meets(image, _min)
        if _ok is None:
            log.warning("deploy %s: version non comparable (nœud %s, exigence %s) — "
                        "contrôle d'image IGNORÉ", vmid, image, _min)
        elif not _ok:
            db_add_alert("alert.deploy.compute.image_trop_ancienne", "error", vmid=vmid,
                         node_id=node.get("id"), kind="deploy",
                         params={"vmid": vmid, "t": deploy_type, "n": node.get("name"),
                                 "img": image, "min": _min, "build_link": 1})
            log.error("deploy %s: %s exige %s, le nœud %s est en %s — déploiement refusé",
                      vmid, deploy_type, _min, node.get("name"), image)
            return False

    network = node.get("docker_network")
    mxl = node.get("mxl_mount") or "/dev/shm"
    # ★ ONE MESSAGE FOR THREE CAUSES, AND IT TALKED ABOUT DOCKER (2026-11-13). `sans_image_ou_reseau`
    # read « node N has no <what> image or Docker network » — an *or* between two unrelated failures,
    # and it fired on a THIRD cause it never named: a node that has not been given the capability has
    # no image tag recorded either, so the operator was told to go and look at a Docker network that
    # was perfectly fine. Measured on the testing instance: the operator added the `decklink`
    # capability, which was the actual fix, after having been sent to Docker.
    # Worse, this guard ran BEFORE the deferred capability refusal (`_refus_capacite`, ~400 lines
    # below), so `alert.deploy.compute.sans_capacite_decklink` — the one precise message — was
    # UNREACHABLE whenever the tag setting was empty. The precise message existed and could not
    # be reached: that is the silent-failure antipattern with a translation.
    # Three causes, three messages, in order of truth:
    #   1. the capability is not declared → the deferred refusal below (it alone knows whether we
    #      are really creating a container; see the 2026-11-02 block above), so we do NOT refuse here;
    #   2. no container network on the node → that is a node-level setup gap;
    #   3. no image tag recorded → name the SETTING to fill, not Docker.
    # `alert.deploy.compute.sans_image_ou_reseau` STAYS in the catalogue: alerts persist their key,
    # and rows written before today would otherwise render as a raw code.
    _reglage_img = ("media_image" if variant == "media" else "gui_image" if variant == "gui"
                    else "decklink_image" if variant == "decklink" else "compute_image")
    if not network:
        db_add_alert("alert.deploy.compute.sans_reseau_conteneurs", "error", vmid=vmid,
                     node_id=node.get("id"), kind="net",
                     params={"vmid": vmid, "n": node["name"]})
        return False
    if not image and not _refus_capacite:
        db_add_alert("alert.deploy.compute.image_non_enregistree", "error", vmid=vmid,
                     node_id=node.get("id"), kind="deploy",
                     params={"vmid": vmid, "n": node["name"], "r": _reglage_img})
        return False

    name = c.get("docker_name") or _name(vmid)
    # B2-2 : IPAM CENTRALISÉ du plan conteneurs (orchestrateur) si requis (topologie séparée OU
    # multi-nœud) → on alloue l'IP ici et on la passe en `docker run --ip`. Sinon (simple + mono-nœud)
    # : IPAM Docker (comportement actuel, l'IP est relue après le run).
    from . import allocations
    alloc_ip = None
    if network != "host" and allocations.centralized_ipam(node["id"]):
        alloc_ip = allocations.allocate_container_ip(
            vmid, node_id=node["id"],
            held_on_node={ip: nm for ip, nm in ips_held_on_node(node, network).items() if nm != name},
            held_elsewhere=(None if allocations.node_ip_bounds(node["id"])[2] == "interne"
                            else ips_held_on_other_nodes(node)))
        if not alloc_ip:
            db_update_status(vmid, "stopped")
            return False
    # Profil de ressources par type (cohérent avec le préréglage cœurs LXC) : --cpus = quota CPU
    # (≈ cœurs), --memory, et --cpuset-cpus si pin + pool de cœurs déclaré sur le nœud. La priorité
    # 'batch' (transcoder, fichier non temps réel) → --cpu-shares bas + pas de pin → cède aux
    # plugins temps réel (player/recorder, pinnés).
    # Profil EFFECTIF : manifeste, sauf cœurs/mémoire réglés pour CE conteneur (cf. effective_resources).
    res = effective_resources(deploy_type, c)
    _cores_force = cores_forced(c)
    # Profil de ressources : on construit À LA FOIS la chaîne d'options legacy (ssh_run) ET le
    # dict structuré (agent-nœud), à partir de la même logique → pas de divergence.
    resources = {}
    is_batch = str(res.get("priority") or "").lower() == "batch"
    want = 0
    want_floor = 0          # sans les cœurs EN PLUS (extra_cores_param) : repli si le pool ne les a pas
    # What the container holds BEFORE it is resized below (a resize releases first): a refused
    # change gives it back (cf. the refusal after `effective_cpuset`).
    held_before = core_pool.allocated_for(node["id"], vmid)
    if res.get("pin") and res.get("cores") and not is_batch:
        # Vrai pinning : cœurs DÉDIÉS non chevauchants demandés au pool du nœud (idempotent).
        base = int(res["cores"])
        # Dimensionnement DYNAMIQUE optionnel : `cores_per_1080p_input` (override par conteneur dans
        # params, sinon défaut manifeste) → cœurs = clamp(plancher + ratio*charge, plancher, pool libre).
        # `base` reste un PLANCHER. Absent ⇒ per=0 ⇒ comportement legacy (cœurs fixes).
        _p = params if params is not None else _params_of(c)
        try:
            per = float(_p.get("cores_per_1080p_input") or res.get("cores_per_1080p_input") or 0)
        except (TypeError, ValueError):
            per = 0.0
        want = base
        # Cœurs EN PLUS demandés par un réglage de l'instance (`extra_cores_param` du manifeste, borné par
        # `extra_cores_max`) : la console audio y met ses cœurs dédiés aux plugins tiers (2026-10-18). Réservés
        # au pool comme les autres (exclusifs). Le nombre change → libérer d'abord : `allocate_cores` est
        # idempotent et rendrait l'ancienne réservation ; le cpuset change, donc la signature, donc le
        # conteneur est recréé (c'est le coût annoncé par le réglage).
        _xk = res.get("extra_cores_param")
        want_floor = want
        if _xk:
            try:
                extra = int(_p.get(_xk) or 0)
            except (TypeError, ValueError):
                extra = 0
            want = base + max(0, min(extra, int(res.get("extra_cores_max") or 0)))
            _mine = core_pool.allocated_for(node["id"], vmid)
            if _mine and _mine != want:
                core_pool.release_cores(vmid)
        _by_items = None if _cores_force else items_cores(res, _p)
        if _by_items is not None:
            # Sized by active items (DeckLink connectors). Same release rule as above: the count
            # changed, the old reservation must go before `allocate_cores` (idempotent) is asked.
            want = want_floor = _by_items
            _mine = core_pool.allocated_for(node["id"], vmid)
            if _mine and _mine != want:
                core_pool.release_cores(vmid)
        elif per > 0:
            _, load = pyramide_input_load(_p)
            mine = core_pool.allocated_for(node["id"], vmid)
            # Capacité sous la règle STRICTE (aucun frère HT d'un autre dédié, 30/10), les cœurs
            # du conteneur compris — d'où `miens=0`. Le compte logique `cores_status.free` faisait
            # viser des cœurs qu'`allocate_cores` refuse désormais : repli partagé du conteneur.
            free = core_pool.free_dedicated_capacity(node["id"], vmid)
            want = coeurs_dedies_voulus(base, per, load, free, 0)
            # Le cpuset Docker n'est PAS modifiable à chaud → un resize impose release+realloc (on
            # n'arrive ici, avec un resize, que lors d'un vrai (re)déploiement qui recréera le conteneur).
            if mine and mine != want:
                core_pool.release_cores(vmid)
        elif _cores_force:
            # Même raison que ci-dessus : `allocate_cores` est idempotent par vmid et RENDRAIT
            # l'ancienne allocation — un réglage de cœurs par conteneur resterait sans effet sur
            # le cpuset dédié. Restreint au réglage explicite : un conteneur qui suit le manifeste
            # garde son allocation telle quelle (pas de ré-allocation du parc au redéploiement).
            mine = core_pool.allocated_for(node["id"], vmid)
            if mine and mine != want:
                core_pool.release_cores(vmid)
    # CAUSE RACINE corrigée (2026-07-13, nœud 30) : `effective_cpuset` ne renvoie JAMAIS "vide" tant
    # que le nœud a un `compute_cpuset` — que le type n'ait AUCUN profil `resources` (mixer, avsync,
    # color_corrector, delay, split, stills, udc, v210_bridge, probe_2110, webrtc_gateway — pas de
    # plugin.json/manifest « resources » du tout → `res == {}` ci-dessus, `want` reste 0), qu'il
    # demande un pin mais que le pool DÉDIÉ soit plein (`want>0` mais `allocate_cores` échoue), ou
    # qu'il soit `batch` (want=0 volontaire) : dans TOUS les cas on retombe sur le POOL PARTAGÉ du
    # nœud (non-exclusif, mais TOUJOURS hors des lcores busy-poll du moteur 2110 — jamais un
    # conteneur sans cpuset flottant librement, cf. mémoire mtl-tx-frozen-uint64-race / node30-cpu-
    # contention-canary). `dedicated=True` seulement si `n` cœurs EXCLUSIFS ont été obtenus.
    # `effective_cpuset` ALERTE désormais (table alerts, propriétaires nommés) quand il installe le
    # conteneur par-dessus un pool déjà entièrement dédié, et LÈVE `PoolSature` si l'exploitant a
    # activé le refus (`compute_refuse_oversubscribed`) — un mur 50 fps qui n'a nulle part où tourner
    # ne rend service à personne, mais le REFUS reste opt-in : la boucle de surveillance recrée les
    # conteneurs, et refuser par défaut transformerait un pool saturé en panne totale du nœud.
    # NUMA : sur un bi-socket, le GPU appartient à UN socket. Un conteneur GPU épinglé de l'autre
    # côté paie chaque lecture de shm amont et chaque upload H2D au prix du lien inter-socket —
    # mesuré en prod (Horace, mur `multiview-vision` sur nœud NUMA 0 / T4 sur le nœud 1) : segment
    # `inputs` du compositing à 21,9 ms au lieu de 11,1 ms, 25-37 fps au lieu de 50. `prefer_numa`
    # est None quand il n'y a pas de GPU (ou pas de NUMA lisible) : `allocate_cores` garde alors sa
    # règle générale (ne jamais mettre un conteneur à cheval sur deux sockets).
    # Sans GPU, la préférence n'est pas nulle pour autant : un type qui lit les flux RX 2110 en
    # pleine résolution doit viser le socket de la CARTE MÉDIA (c'est elle qui DMA les trames, donc
    # les shm vivent là). Liste FERMÉE (`PREFERE_SOCKET_MEDIA`) et non heuristique : préférer la
    # carte pour tout le compute entasserait le parc sur un seul socket.
    prefer_numa = core_pool.numa_of_gpu(node["id"], gpu_sel)
    # `deploy_type` est un argument OPTIONNEL de cette fonction : le type qui fait foi ici est celui
    # de la base quand l'appelant ne l'a pas passé (sinon la préférence sauterait en silence).
    _t_eff = deploy_type or _type_of(c)
    if prefer_numa is None and _t_eff in core_pool.PREFERE_SOCKET_MEDIA:
        prefer_numa = core_pool.numa_of_media_nic(node["id"])
    if prefer_numa is None and res.get("io_pci_vendor"):
        # Node I/O (DeckLink): on the socket of ITS card, which DMAs the frames there.
        prefer_numa = core_pool.numa_of_pci_vendor(node["id"], res["io_pci_vendor"])
    _physical = bool(res.get("physical_cores"))
    if want <= 0 and core_pool.allocated_for(node["id"], vmid):
        # No dedicated cores wanted any more (switched to shared, guarantee reset to the manifest):
        # `allocate_cores` is not called, so the old reservation would stay counted to this
        # container — reserved for nobody, refused to everyone else. Release it before computing
        # the shared pool. Was limited to `batch` until 2026-11-07, which left a reset guarantee
        # orphaned.
        core_pool.release_cores(vmid)
    # Refused below unless « au mieux »: checked FIRST, so the shared pool's alerts (« deployed OVER
    # dedicated cores ») are not raised for a container that will not be deployed. Same strict rule
    # as `allocate_cores`; the base must fit, extra cores have their own fallback. A node without a
    # compute pool is abstained on, as in `preflight_dedication`: never prepared, not full.
    refuse_shared = (want > 0 and not c.get("dedicated_fallback_ok")
                     and bool((node.get("compute_cpuset") or "").strip()))
    if refuse_shared and core_pool.free_dedicated_capacity(
            node["id"], vmid, physical=_physical) < (want_floor or want):
        cpuset, dedicated = "", False
    else:
        try:
            cpuset, dedicated = core_pool.effective_cpuset(node["id"], vmid, want,
                                                           prefer_numa=prefer_numa,
                                                           physical=_physical)
            if not dedicated and want_floor and want > want_floor:
                # Les cœurs EN PLUS n'existent pas dans le pool : garder au moins le cœur dédié de base plutôt que de
                # replier tout le conteneur sur le pool partagé (pire qu'avant le réglage). Dit, pas tu : le conteneur
                # publie aussi `cpuset_mismatch` (la console garde ses plugins sur son cœur).
                db_add_alert("alert.deploy.compute.extra_cores_indisponibles", "warning", vmid=vmid,
                             node_id=node.get("id"), kind="resource",
                             params={"vmid": vmid, "n": node["name"], "want": want, "base": want_floor})
                cpuset, dedicated = core_pool.effective_cpuset(node["id"], vmid, want_floor,
                                                               prefer_numa=prefer_numa,
                                                               physical=_physical)
        except core_pool.PoolSature as e:
            db_add_alert("alert.deploy.compute.pool_sature", "error", vmid=vmid,
                         node_id=node.get("id"), kind="deploy",
                         params={"vmid": vmid, "n": node["name"], "e": str(e)})
            db_update_status(vmid, "stopped")
            return False
    if refuse_shared and not dedicated:
        # REFUSE INSTEAD OF FALLING BACK (decided with Cyril, 2026-11-23). A Dedicated container
        # whose cores are missing used to be put on the shared pool with a warning: it believed it
        # held cores, held none, and no counter said so. It now runs shared only by the user's
        # explicit choice (« au mieux », `dedicated_fallback_ok`, set at creation or in its panel).
        # A container that held cores before a resize keeps them: only the change is refused.
        _p = {"vmid": vmid, "noms": c.get("hostname") or vmid, "n": node["name"], "want": want,
              "libres": core_pool.free_dedicated_capacity(node["id"], vmid,
                                                          physical=_physical)}
        kept = held_before and core_pool.allocate_cores(node["id"], vmid, held_before,
                                                        prefer_numa=prefer_numa,
                                                        physical=_physical)
        if kept:
            db_add_alert("alert.deploy.compute.dedie_changement_refuse", "error", vmid=vmid,
                         node_id=node.get("id"), kind="resource", params={**_p, "have": held_before})
            return False
        db_add_alert("alert.deploy.compute.dedie_sans_coeurs", "error", vmid=vmid,
                     node_id=node.get("id"), kind="resource", params=_p)
        db_update_status(vmid, "stopped")
        return False
    # POIDS CPU : toujours posé, et par NIVEAU (cf. app/cpu_weight.py). Avant, seul le profil
    # `batch` posait un poids (128 en dur) et tout le reste héritait du défaut Docker — il n'y
    # avait donc aucun moyen de faire passer un conteneur d'antenne devant un aperçu.
    resources["cpu_shares"] = cpu_weight.value(cpu_weight.level_of(res))
    if is_batch:
        if res.get("cores"):
            resources["cpus"] = int(res["cores"])            # plafond optionnel
    elif res.get("cores") and not dedicated:
        # Pas de pinning dédié (non demandé, ou pool dédié plein) → quota --cpus EN PLUS du cpuset
        # partagé ci-dessous (le cpuset borne la PLACE, --cpus borne la PART de CPU dans cette place).
        resources["cpus"] = int(res["cores"])
    if cpuset:
        resources["cpuset"] = cpuset
    if res.get("memory"):
        resources["memory_mb"] = int(res["memory"])
    # `containers.pinned_cores` ne reflète QUE le pinning DÉDIÉ/exclusif (celui que `cpu_map`, cf.
    # routes/__init__.py, utilise pour détecter des CONFLITS de cœurs entre containers) — le repli
    # « pool partagé » est INTENTIONNELLEMENT non-exclusif (plusieurs containers dessus n'est pas un
    # conflit) et ne doit donc pas s'y confondre. On efface une valeur pinned_cores devenue stale
    # (ex. l'allocation dédiée précédente a été libérée par un resize) plutôt que de la laisser mentir.
    try:
        db_update_resources(vmid, pinned_cores=(cpuset if dedicated else ""))
    except Exception as _e:
        log.warning("compute %s: maj pinned_cores échouée: %s", vmid, _e)

    # Volume média : les plugins qui le déclarent (media_volume) reçoivent un bind du stockage
    # LOCAL du nœud → /mnt/media, scopé au sous-dossier du projet si le container y est rattaché.
    mounts = [{"host": mxl, "container": "/dev/shm"}]
    media_host_dir = None
    if deploy_type and plugins.wants_media_volume(deploy_type):
        media_host_dir = project_media_dir(node, c.get("project_id"))
        mounts.append({"host": media_host_dir, "container": "/mnt/media"})
        # Partages réseau (service storage) : les dossiers accordés au projet du conteneur (et
        # ceux accordés à tous) sous /mnt/ext, en `ro,rslave` — un accès donné après le
        # démarrage y apparaît sans recréer. Service absent → rien (le plugin n'en dépend pas).
        try:
            from services import storage as _storage
            _ext = _storage.container_mount(node, c.get("project_id"))
        except ImportError:
            _ext = None
        if _ext:
            if _agent_version_lt(node, "0.22.0"):
                db_add_alert("alert.deploy.compute.agent_sans_options_montage", "warning", vmid=vmid,
                             node_id=node.get("id"), kind="deploy",
                             params={"n": node.get("name"), "v": node.get("agent_version") or "?"})
            mounts.append(_ext)

    # Plugins LV2 distribués par l'orchestrateur (services/audio/lv2_plugins.py) : LECTURE SEULE — l'hôte de plugins tiers
    # de la console les charge dans son bac à sable, il n'a rien à y écrire. Synchronisés à part : un plugin
    # ajouté apparaît sans recréer le conteneur.
    # Un dossier PAR FORMAT (LV2, CLAP, VST3 — 2026-10-18) : lilv prend chaque entrée de son dossier pour un bundle LV2.
    if deploy_type and plugins.wants_lv2_volume(deploy_type):
        try:
            from services.audio import lv2_plugins as _lv2
        except ImportError:
            _lv2 = None
            log.warning("deploy: %s wants the LV2 volume but the audio service is absent — no plugin library mounted",
                        deploy_type)
        if _lv2 is not None:
            mounts.extend(_lv2.container_mounts(node))

    # Volume d'état : dossier persistant par container (hôte → /var/lib/bobi). Le rootfs est
    # recréé à chaque déploiement ET au boot du nœud ; ce qui doit survivre (journaux
    # d'exploitation) s'écrit ici. Scopé au hostname : deux instances ne se marchent pas dessus.
    state_host_dir = None
    if deploy_type and plugins.wants_state_volume(deploy_type):
        state_host_dir = "/var/lib/bobi/state/" + (c.get("hostname") or f"vmid{vmid}")
        mounts.append({"host": state_host_dir, "container": "/var/lib/bobi"})

    # Matériel Blackmagic : le plugin déclare la CAPACITÉ `needs_decklink`, et c'est
    # l'orchestrateur qui décide ce qu'elle recouvre — jamais le manifeste (cf. plugins.py).
    #
    # ★ Les nœuds `/dev/blackmagic/*` n'existent QUE si une carte est présente et son module
    #   chargé : on les ÉNUMÈRE sur le nœud au lieu de les supposer. Un chemin codé en dur
    #   donnerait un `docker run` qui échoue, ou pire un conteneur qui démarre et ne voit rien.
    decklink_devs = []
    if deploy_type and plugins.needs_decklink(deploy_type):
        # TWO causes, told apart (2026-11-23): an EMPTY listing is « no device »; a listing that
        # could not be READ (timeout, agent) is not. On dell-1 a card whose command gate stayed
        # held after a driver Oops made the 20 s listing time out, and the message said « no
        # Blackmagic device » while `ls` by hand showed io0..io3 — the wrong lead. And the
        # exception reached no screen: each cause is now an alert too.
        _listed, _why = False, ""
        try:
            _rc, _out, _err = node_driver.host_exec(
                node, "ls -1 /dev/blackmagic/ 2>/dev/null; true", timeout=20)
            if _rc == 0:
                _listed = True
                decklink_devs = ["/dev/blackmagic/" + x.strip()
                                 for x in (_out or "").splitlines() if x.strip()]
            else:
                _why = ("rc=%s %s" % (_rc, (_err or _out or "").strip()))[:200]
        except Exception as _e:
            _why = str(_e)[:200]
            log.warning("decklink %s: device listing failed: %s", vmid, _e)
        if not decklink_devs:
            # ÉCHEC BRUYANT. Créer le conteneur quand même donnerait un plugin qui démarre,
            # n'énumère aucune carte et n'explique rien — la panne la plus coûteuse à
            # diagnostiquer, parce qu'elle ne ressemble pas à une panne.
            _n = node.get("name") or node.get("host")
            if _listed:
                db_add_alert("alert.deploy.decklink_aucun_peripherique", "error", vmid=vmid,
                             node_id=node.get("id"), kind="deploy", params={"vmid": vmid, "n": _n})
                raise RuntimeError(
                    "no Blackmagic device on %s: /dev/blackmagic is empty or missing. Card present? "
                    "Desktop Video driver installed and module loaded (modprobe blackmagic "
                    "blackmagic-io)? Firmware up to date (DesktopVideoUpdateTool --list)?" % _n)
            db_add_alert("alert.deploy.decklink_liste_illisible", "error", vmid=vmid,
                         node_id=node.get("id"), kind="deploy", params={"vmid": vmid, "n": _n, "e": _why})
            raise RuntimeError("Blackmagic devices on %s could not be listed (%s): not « no device » — "
                               "often a card whose driver is stuck (processes in D state); see the "
                               "node before redeploying" % (_n, _why))
        # La bibliothèque du pilote vient de l'HÔTE : le pilote s'installe à la main et rien de
        # Blackmagic n'entre dans nos images (décision §5 du chantier DECKLINK).
        mounts.append({"host": "/usr/lib/libDeckLinkAPI.so",
                       "container": "/usr/lib/libDeckLinkAPI.so", "ro": True})

    # ─── Chemin AGENT (node.agent_url) vs LEGACY (ssh_run) ───────────────────────
    if node_driver.has_agent(node):
        spec = {
            "name": name, "image": image, "network": network,
            "privileged": False, "autoremove": False, "restart_policy": "unless-stopped",
            "mounts": mounts, "resources": resources,
            # Journal DURABLE (cf. app/journal.py) : EXTENSION DE CONTRAT AGENT — `log` =
            # {driver, opts} → `docker run --log-driver … --log-opt …`. Un agent-nœud ANTÉRIEUR
            # à 0.17.0 ignore la clé : le conteneur retombe sur le pilote par défaut du daemon
            # (json-file, non durable) — dégradé mais pas cassé, et la route de journal l'annonce
            # explicitement (`source: "docker"`). Mettre les agents à jour (Réglages → Nœuds).
            "log": _journal.log_opts(name),
        }
        if alloc_ip:
            spec["ip"] = alloc_ip   # B2-2 : IPAM centralisé → l'agent ajoute --ip
        # ─── Ports publiés (mode « réseau interne » uniquement) ──────────────────
        # Déclarés par le MANIFESTE et résolus d'après la config de CETTE instance
        # (cf. app/container_net.py et docs/chantiers/RESEAU_CONTENEURS.md) : la même image
        # publie un port ou non selon son réglage — `stream_in` en écoute oui, en appel non.
        # Rien en mode site : le conteneur y a déjà son IP sur le LAN.
        from . import container_net as _cnet
        _ports = _cnet.ports_a_publier(deploy_type, params if params is not None else _params_of(c),
                                       node=node)
        if _ports:
            # ★ CONFLIT ANNONCÉ, PAS SUBI. Docker refuserait par « port is already allocated »,
            # ce qui est vrai et inutilisable : ça ne dit pas QUI détient le port. Deux
            # `stream_in` en écoute sur 9000 est la configuration la plus naturelle du monde,
            # et l'exploitant doit s'entendre dire lequel l'occupe.
            _conf = _cnet.conflits_de_ports(node["id"], vmid, _ports)
            if _conf:
                db_add_alert("alert.net.port_deja_publie", "error", vmid=vmid,
                             node_id=node.get("id"), kind="deploy",
                             params={"vmid": vmid, "port": _conf[0][0], "proto": _conf[0][1],
                                     "autre": _conf[0][3] or _conf[0][2], "n": node.get("name")})
                log.error("deploy %s: port %s/%s déjà publié par %s sur %s — déploiement refusé",
                          vmid, _conf[0][0], _conf[0][1], _conf[0][3], node.get("name"))
                db_update_status(vmid, "stopped")
                return False
            spec["ports"] = _ports
        if decklink_devs:
            # EXTENSION DE CONTRAT AGENT : `devices` → `docker run --device` (agent ≥ 0.10.0,
            # chantier RDMA). Un agent plus ancien IGNORE la clé → conteneur sans carte ; le
            # plugin le dira (`sdk_absent` / aucune carte énumérée) plutôt que de tourner à vide.
            spec["devices"] = list(decklink_devs)
        _caps, _ul = granted_caps(deploy_type)
        if _caps:
            spec["cap_add"] = _caps
            if _ul:
                spec["ulimits"] = _ul
        if gpu_sel:
            # EXTENSION DE CONTRAT AGENT : l'agent-nœud doit traduire spec["gpus"] en `docker run
            # --gpus "<sel>"` (cf. NODE_AGENT.md). Un agent qui l'ignore → conteneur sans GPU →
            # cupy absent → repli numpy (dégradation silencieuse, pas de crash).
            spec["gpus"] = gpu_sel
        # mTLS du plan de contrôle (chantier feat/mtls) : quand la CA interne est dispo, le CONTRÔLEUR
        # génère un cert conteneur éphémère (signé CA, EKU serveur+client) et l'injecte au run. L'agent-
        # nœud écrit ces PEM dans le conteneur sous /etc/bobi-tls/{cert.pem,key.pem,ca.pem} (bind-mount) →
        # script_templates/agent.py sert :8081 en HTTPS. Le contrôleur (deploy/metrics) valide contre la CA
        # (hostname off). CA absente → clé omise → agent en http (rétro-compat).
        #
        # ÉCHEC D'ÉMISSION = ARRÊT. Auparavant l'exception était avalée en `log.warning` : on créait
        # sciemment un conteneur STRUCTURELLEMENT INJOIGNABLE (agent en clair, contrôleur en https),
        # qui tourne et consomme des ressources sans jamais répondre — l'anti-patron n°1 du projet.
        try:
            _tls = _cert_mtls_conteneur(vmid)
        except CertConteneurIndisponible as _e:
            db_add_alert(
                "alert.deploy.compute.cert_mtls_echoue", "error",
                vmid=vmid, node_id=node["id"], kind="deploy",
                params={"vmid": vmid, "n": node["name"], "tentatives": _CERT_TENTATIVES,
                        "e": str(_e), "hint": _ca_dir_hint()})
            db_update_status(vmid, "stopped")
            db_update_spec_sig(vmid, None)   # état inconnu → recréation franche au prochain coup
            return False
        if _tls:
            spec["tls"] = _tls
            _env_tls = _env_identite_client()
            if _env_tls:
                spec.setdefault("env", {}).update(_env_tls)
        # Auth de l'agent conteneur (:8081) — SECOND FACTEUR, indépendant du mTLS ci-dessus (qui ne
        # prouve que « signé par la CA » + CN du contrôleur). L'agent (script_templates/agent.py)
        # n'EXIGE l'en-tête X-MXL-Agent-Token que si MXL_AGENT_TOKEN est posé dans son environnement :
        # c'est ICI (et dans le chemin ssh plus bas, et dans docker_driver) que le contrôle devient
        # effectif. Sans cette ligne, le token existait des deux côtés du code et n'était jamais
        # appliqué nulle part. Le token entre dans la SIGNATURE de spec → un conteneur créé sans
        # token est recréé (avec) au prochain déploiement : c'est la bascule au fil de l'eau.
        _tok = _deploy.token_a_injecter(vmid)
        if _tok:
            spec.setdefault("env", {})["MXL_AGENT_TOKEN"] = _tok
        # ★ Lot de synchronisation RDMA (`maxSyncBatchSizeHint`), lu par `bobimxl._flow_options()`.
        # UN SEUL point d'injection pour toute la flotte : c'est une option de FLUX, posée à la
        # création, donc invisible pour les plugins — inutile de la propager plugin par plugin.
        # Mesuré le 2026-08-09 : au défaut du SDK (= totalSlices) l'initiateur RDMA attend la trame
        # ENTIÈRE avant de transférer — la 1ʳᵉ bande n'est lisible sur la réplique qu'à 22,63 ms.
        # À 2 tranches : 0,54 ms. Débit et paquets identiques, seul le CPU des initiateurs monte
        # (15 % → 44 % cumulés sur 12 conteneurs). Vide = comportement historique.
        # ⚠ N'agit que sur les flux CRÉÉS ENSUITE : un producteur qui se rattache garde son lot.
        try:
            from . import settings as _st_sb
            _sb = str(_st_sb.get("mxl_sync_batch") or "").strip()
        except Exception:
            _sb = ""
        if _sb:
            spec.setdefault("env", {})["MXL_SYNC_BATCH"] = _sb
        # ★ Capacités du pilote NVIDIA. `--gpus` seul n'accorde que `compute,utility` : le toolkit
        # n'injecte PAS `libnvidia-encode.so`, et ffmpeg échoue alors sur « Invalid argument (-22) »
        # — un message qui ne dit rien de la cause (vérifié au banc, ~20 min pour le comprendre).
        # `video` est ce qui rend NVENC/NVDEC utilisables ; on garde compute/utility pour ne pas
        # priver les plugins cupy qui partagent ce chemin.
        if decklink_devs:
            # EXTENSION DE CONTRAT AGENT : `devices` → `docker run --device` (agent ≥ 0.10.0,
            # chantier RDMA). Un agent plus ancien IGNORE la clé → conteneur sans carte ; le
            # plugin le dira (`sdk_absent` / aucune carte énumérée) plutôt que de tourner à vide.
            spec["devices"] = list(decklink_devs)
        if gpu_sel:
            spec.setdefault("env", {})["NVIDIA_DRIVER_CAPABILITIES"] = "video,compute,utility"
        sig = _signature_spec(spec)
        if _conteneur_deja_conforme(vmid, sig, force):
            # Cas NOMINAL d'un simple (re)push de script : le conteneur tourne déjà avec cette
            # spec exacte. Le recréer viderait son rootfs éphémère (script perdu) et couperait
            # la sortie — c'est ce qui entretenait la boucle de recréation. On ne touche à rien.
            recree = False
            # ── CONTRÔLE D'IMAGE SUR CE QUI TOURNE VRAIMENT ──────────────────────────
            # Le conteneur n'est PAS recréé : il gardera l'image posée à son `docker run`,
            # qui peut être antérieure à celle du nœud si celui-ci a été promu depuis. Le
            # contrôle d'entrée, lui, a jugé l'image du NŒUD — c'est-à-dire la mauvaise.
            # Sans ce second contrôle, un plugin exigeant 0.32 se déployait sur un conteneur
            # tournant en 0.29, et la panne n'apparaissait qu'à l'exécution.
            _img_reelle = (c or {}).get("image")
            if _min and _img_reelle:
                if plugins.image_meets(_img_reelle, _min) is False:
                    db_add_alert("alert.deploy.compute.image_conteneur_ancienne", "error",
                                 vmid=vmid, node_id=node.get("id"), kind="deploy",
                                 params={"vmid": vmid, "t": deploy_type,
                                         "img": _img_reelle, "min": _min,
                                         "noeud": image})
                    log.error("deploy %s: le conteneur tourne sur %s, %s exige %s — "
                              "recréer le conteneur (le nœud est en %s)",
                              vmid, _img_reelle, deploy_type, _min, image)
                    return False
            ip = c.get("docker_ip") or alloc_ip or ""
        else:
            recree = True
            if _refus_capacite:
                # ICI, et pas au calcul de l'image : c'est le seul point où l'absence de la
                # capacité a une conséquence — l'image n'existe que sur les nœuds qui la portent
                # (cible `node_only` du build), et `docker run` échouerait sur « image
                # introuvable » sans nommer la cause.
                db_add_alert(_refus_capacite, "error", vmid=vmid,
                             node_id=node.get("id"), kind="deploy",
                             params={"vmid": vmid, "n": node.get("name"), "t": deploy_type})
                # The refusal is ALSO the container's cause (2026-11-25). An alert scrolls away;
                # the card and the plugin page read `status_cause`, and on the testeur's Z8 they
                # kept showing an older, false cause (« driver missing ») while this refusal was
                # the only thing blocking. Same code as the creation route's `error_code`.
                db_update_status(vmid, "stopped", cause="node_without_%s_capability" % variant)
                db_update_spec_sig(vmid, None)
                return False
            ok, r = node_driver.run_container(node, spec)   # docker auto-crée le dossier de bind média
            if not ok:
                db_add_alert("alert.deploy.compute.agent_echoue", "error", vmid=vmid,
                             node_id=node.get("id"), kind="deploy",
                             params={"vmid": vmid, "e": str(r)})
                db_update_status(vmid, "stopped")
                db_update_spec_sig(vmid, None)   # conteneur dans un état inconnu → forcer la recréation au prochain coup
                return False
            ip = (r or {}).get("ip") or alloc_ip or ""
            if not ip and network != "host":
                db_add_alert("alert.deploy.compute.sans_ip_macvlan", "error", vmid=vmid,
                             node_id=node.get("id"), kind="net",
                             params={"vmid": vmid, "network": network})
                db_update_spec_sig(vmid, None)
                return False
    else:
        # AGENT-NŒUD EXIGÉ (décision 2026-07-26). L'ancien chemin root-SSH construisait un
        # `docker run` à la main, en parallèle de la spec envoyée à l'agent. Deux chemins pour la
        # même chose, dont un régulièrement OUBLIÉ : il n'a jamais reçu les options de journal
        # (conteneur en json-file non durable), ni les variables mTLS (agent en HTTP clair alors
        # que le contrôleur parle HTTPS → conteneur injoignable en silence, la panne même qu'on
        # vient de corriger). Le maintenir revenait à entretenir une voie qui produit des
        # conteneurs dégradés SANS que rien ne le signale.
        #
        # Un nœud sans agent ne peut donc plus héberger de conteneur compute. C'est un REFUS
        # explicite et non un repli discret : mieux vaut ne pas créer que créer un conteneur dont
        # on sait qu'il sera à moitié configuré. `ssh_run` (host-ops : prép, vfio, images) garde
        # son repli SSH — il exécute des commandes ponctuelles, pas des conteneurs de production.
        db_add_alert(
            "alert.deploy.compute.sans_agent_noeud", "error", vmid=vmid,
            node_id=node.get("id"), kind="deploy",
            params={"vmid": vmid, "n": node.get("name") or node.get("host")})
        db_update_spec_sig(vmid, None)
        db_update_status(vmid, "stopped")
        return False

    db_update_docker_ip(vmid, ip)

    # ─── Sortie réseau du conteneur (« Sortie Internet », routage par source) ───
    # ★ À REPOSER À CHAQUE DÉPLOIEMENT, et c'est APRÈS que l'IP est connue. Les règles
    # `ip rule` portent sur l'ADRESSE SOURCE : un conteneur recréé garde son IP (allocation
    # collante), mais rien ne garantit que la règle est encore là — un nœud redémarré l'a perdue,
    # et le minuteur ne la repose que depuis la liste que nous écrivons ici. Sans ce rappel, un
    # conteneur redéployé sortirait par le site en croyant sortir par Internet, et le seul
    # symptôme serait une adresse publique inattendue à l'autre bout.
    try:
        from .database import container_egress, EGRESS_INTERNET
        if container_egress(db_get_container(vmid)) == EGRESS_INTERNET:
            _ok_s, _msg_s = _cnet.appliquer_sortie(node)
            if not _ok_s:
                db_add_alert("alert.net.sortie_non_appliquee", "warning", vmid=vmid,
                             node_id=node.get("id"), kind="net",
                             params={"vmid": vmid, "n": node.get("name"), "why": str(_msg_s)[:160]})
    except Exception as _e:
        log.warning("deploy %s: sortie Internet non appliquée : %s", vmid, _e)

    # Attendre que l'agent :8081 réponde avant de rendre la main (le chemin deploy va POSTer
    # immédiatement /deploy + /start dessus). HTTPS mTLS si la CA est dispo (agent recréé HTTPS-only),
    # sinon http — via le helper partagé de deploy.py (même session/schéma que le POST /deploy suivant).
    # L'en-tête d'auth est OBLIGATOIRE ici : depuis l'injection de MXL_AGENT_TOKEN, un agent sous
    # token répond 401 sans lui → la boucle n'aurait JAMAIS vu 200 et on aurait rendu la main après
    # 10 s en croyant l'agent muet (échec silencieux).
    from .deploy import (agent_session as _agent_session, agent_url as _agent_url,
                         agent_headers as _agent_headers)
    for _ in range(20):
        try:
            r = _agent_session().get(_agent_url(ip, "/status"), timeout=2,
                                     headers=_agent_headers(vmid))
            if r.status_code == 200:
                break
        except Exception:
            pass
        time.sleep(0.5)

    db_update_status(vmid, "running")
    if recree:
        # Signature du conteneur RÉELLEMENT en marche → les prochains push de script n'auront
        # plus rien à recréer tant que la spec ne bouge pas.
        db_update_spec_sig(vmid, sig)
        # IMAGE RÉELLEMENT POSÉE, enregistrée ICI et pas à la création de la ligne : c'est
        # au `docker run` que le tag est choisi, et le nœud a pu être promu entre-temps.
        # Sans elle, `requires.image_min` ne protégeait que la création — un conteneur créé
        # sur une image ancienne puis redéployé passait le contrôle en tournant sur
        # l'ancienne. C'est le cas qui a coûté deux recréations le 2026-08-25.
        db_update_container_image(vmid, image)
        db_add_alert("alert.deploy.compute.up", "info", vmid=vmid, node_id=node.get("id"),
                     kind="deploy", params={"h": name, "vmid": vmid, "n": node["name"], "ip": ip})
        # ★ Des cœurs DÉDIÉS viennent d'être pris (création, recréation, redimensionnement,
        # migration : tous passent ici) → les retirer aux partagés déjà en marche, qui les ont
        # encore dans leur cpuset (Z8, 29/10 : #227 sur 21-23, cinq partagés aussi).
        if dedicated:
            core_pool.reapply_shared_after_reservation(node["id"], vmid, cpuset)
    else:
        log.info("compute %s : conteneur déjà conforme (spec inchangée) — pas de recréation", vmid)
    return True


def start_compute(vmid, actor=None):
    """Le conteneur n'est pas --rm : `docker start` suffit (l'agent + le dernier script repartent).
    S'il a disparu (rm), on redéploie depuis le deploy_config. `actor` : auteur du geste, passé au
    redéploiement pour que sa ligne de journal porte le même auteur que le redémarrage."""
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    name = c.get("docker_name") or _name(vmid)
    if not node:
        return False
    from .database import db_set_desired_state
    db_set_desired_state(vmid, "running")   # intention opérateur, même si la tentative échoue
    st = status_compute(vmid)
    if st == "absent":
        # conteneur disparu → re-run complet puis re-push du script via le chemin standard
        import json
        try:
            dc = json.loads(c.get("deploy_config") or "{}")
        except Exception:
            dc = {}
        params = (dc.get("params") or {}) if isinstance(dc, dict) else {}
        from .deploy import deployer_script
        return deployer_script(vmid, dc.get("type") or _type_of(c), params, actor=actor)
    # R1 des ports : `docker start` relance le script rendu au DERNIER déploiement. Si un port a été
    # réaffecté depuis, ce script lit un flux périmé → on redéploie (le rendu relit le port).
    import json
    try:
        dc = json.loads(c.get("deploy_config") or "{}")
    except Exception:
        dc = {}
    _t = (dc.get("type") or _type_of(c)) if isinstance(dc, dict) else None
    _p = (dc.get("params") or {}) if isinstance(dc, dict) else {}
    if _t and _p:
        from . import project_ports
        if project_ports.prepare_send(vmid, _t, _p) != _p:
            from .deploy import deployer_script
            return deployer_script(vmid, _t, _p, actor=actor)
    from . import node_driver
    if node_driver.has_agent(node):
        # Through the agent's own start: from 0.32.8 it first creates the /dev/nvidia* nodes the
        # container was created with. After a reboot nvidia-modeset only appears on first use, and a
        # bare `docker start` left dell-1's 4 GPU containers down (2026-11-15).
        ok, _err = node_driver.container_action(node, name, "start")
        rc = 0 if ok else 1
    else:
        rc, out, err = ssh_run(node["host"], f"docker start {shlex.quote(name)} 2>&1", timeout=30)
    db_update_status(vmid, "running" if rc == 0 else "stopped")
    db_add_alert("alert.deploy.compute.demarre", "info" if rc == 0 else "warning", vmid=vmid,
                 node_id=node.get("id"), kind="deploy", params={"h": name, "vmid": vmid})
    return rc == 0


def stop_compute(vmid):
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    name = c.get("docker_name") or _name(vmid)
    if not node:
        return (False, "nœud introuvable")
    from .database import db_set_desired_state
    db_set_desired_state(vmid, "stopped")   # arrêt VOULU → l'auto-recovery ne le relèvera pas
    rc, out, err = ssh_run(node["host"], f"docker stop {shlex.quote(name)} 2>&1", timeout=30)
    db_update_status(vmid, "stopped")
    db_add_alert("alert.deploy.compute.arrete", "info" if rc == 0 else "warning", vmid=vmid,
                 node_id=node.get("id"), kind="deploy", params={"h": name, "vmid": vmid})
    return (rc == 0, out or err)


def status_compute(vmid):
    """running | exited | absent (docker inspect)."""
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    name = c.get("docker_name") or _name(vmid)
    if not node:
        return "absent"
    rc, out, _ = ssh_run(
        node["host"],
        f"docker inspect -f '{{{{.State.Status}}}}' {shlex.quote(name)} 2>/dev/null",
        timeout=10)
    st = (out or "").strip()
    return st if (rc == 0 and st) else "absent"


def image_courante_compute(vmid):
    """Image sur laquelle le conteneur TOURNE réellement (≠ celle que le nœud prescrit)."""
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    name = c.get("docker_name") or _name(vmid)
    if not node:
        return ""
    rc, out, _ = ssh_run(node["host"],
                         f"docker inspect -f '{{{{.Config.Image}}}}' {shlex.quote(name)} 2>/dev/null",
                         timeout=20)
    return (out or "").strip() if rc == 0 else ""


def recreer_compute(vmid, progress=None, actor=None):
    """Recrée le conteneur SUR L'IMAGE COURANTE DU NŒUD, en gardant sa ligne en base.

    RAISON D'ÊTRE (2026-08-19) : un conteneur compute ne change JAMAIS d'image tout seul.
    `start_compute` fait un `docker start` — qui repart sur l'image d'origine — et le seul chemin
    qui relit `nodes.<image>` est la branche « conteneur absent → `deployer_script` ». Il n'existait
    aucune commande pour l'emprunter : après avoir buildé de nouvelles images à Horace, il a fallu
    faire `docker rm` à la main sur chaque mur, chaque shard et la pyramide. Un geste manuel répété
    sur une installation à l'antenne finit par sauter un conteneur ou en détruire un autre.

    Ce n'est PAS `destroy_compute` : la ligne en base, l'`instance_uuid`, l'emplacement, le
    `deploy_config` et les tokens SURVIVENT. Seul le conteneur Docker est refait.

    ⚠ COUPURE : le conteneur s'arrête et se recrée (quelques secondes, plus le redéploiement du
    script). Sur un mur ou un moteur à l'antenne, c'est une fenêtre à choisir, pas un geste anodin.
    ⚠ Un MOTEUR (`2110_io`) n'a pas besoin de ceci : il tourne en `--rm` et `redemarrer_container`
    le re-`docker run` déjà depuis son `deploy_config`, donc il adopte la nouvelle image tout seul.
    """
    _p = progress or (lambda m: None)
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    name = c.get("docker_name") or _name(vmid)
    if not node:
        return (False, "nœud introuvable")
    avant = image_courante_compute(vmid)
    _p(f"arrêt de {name}…")
    # Arrêt GRACIEUX d'abord (le script a le temps de fermer ses flux MXL et de rendre ses
    # mappings) : un `rm -f` direct laisse des lecteurs accrochés à des générations mortes.
    ssh_run(node["host"], f"docker stop -t 12 {shlex.quote(name)} >/dev/null 2>&1", timeout=45)
    _p(f"retrait du conteneur {name}…")
    ssh_run(node["host"], f"docker rm -f {shlex.quote(name)} >/dev/null 2>&1", timeout=30)
    if status_compute(vmid) != "absent":
        db_add_alert("alert.deploy.compute.retrait_echoue", "error", vmid=vmid,
                     node_id=node.get("id"), kind="deploy", params={"h": name, "vmid": vmid})
        return (False, "conteneur toujours présent après rm")
    _p("redéploiement sur l'image courante…")
    # `start_compute` voit « absent » et emprunte `deployer_script`, qui relit `nodes.<image>`.
    ok = start_compute(vmid, actor=actor)
    apres = image_courante_compute(vmid) if ok else ""
    if ok:
        msg = "%s recréé : %s → %s" % (name, avant or "?", apres or "?")
        db_add_alert("alert.deploy.compute.recree_ok", "info", vmid=vmid, node_id=node.get("id"),
                     kind="deploy", params={"h": name, "avant": avant or "?", "apres": apres or "?"})
    else:
        msg = "%s : recréation ÉCHOUÉE (était sur %s)" % (name, avant or "?")
        db_add_alert("alert.deploy.compute.recree_echec", "error", vmid=vmid, node_id=node.get("id"),
                     kind="deploy", params={"h": name, "avant": avant or "?"})
    from . import ops_journal
    ops_journal.record_lifecycle("recreate", vmid, actor=actor, ok=bool(ok),
                                 detail="%s -> %s" % (avant or "?", apres or "?"))
    return (ok, msg)


def destroy_compute(vmid, progress=None):
    c = db_get_container(vmid) or {}
    node = db_get_node(c.get("node_id"))
    name = c.get("docker_name") or _name(vmid)
    if node:
        ssh_run(node["host"], f"docker rm -f {shlex.quote(name)} >/dev/null 2>&1", timeout=30)
        # The row goes only once the node CONFIRMS the container is gone (2026-11-21). A failed
        # `docker rm` used to be ignored: the row was deleted, the container kept running with its
        # IP, and the next allocation handed that IP out again — « Address already in use » on a
        # container that had nothing to do with the orphan, which nothing named.
        left = _still_on_node(node["host"], name)
        if left is True:
            db_add_alert("alert.deploy.compute.destruction_refusee", "error", vmid=vmid,
                         node_id=node.get("id"), kind="deploy",
                         params={"h": name, "vmid": vmid, "n": node.get("name")})
            if progress:
                progress(f"❌ {name} is still on {node.get('name')} after docker rm: row kept")
            return False
        if left is None:
            db_add_alert("alert.deploy.compute.destruction_non_verifiee", "warning", vmid=vmid,
                         node_id=node.get("id"), kind="deploy",
                         params={"h": name, "vmid": vmid, "n": node.get("name")})
    _sortait = False
    try:
        from .database import container_egress, EGRESS_INTERNET
        _sortait = container_egress(c) == EGRESS_INTERNET
    except Exception:
        pass
    # ★ LES RÉSERVATIONS MEURENT AVEC LE CONTENEUR, ET C'EST ICI QUE ÇA SE JOUE (28/10, Z8).
    # `containers._detruire_container_locked` libérait bien cœurs et GPU — mais seulement sur SON
    # chemin. Tout autre appelant de `destroy_compute` laissait les réservations derrière lui, et
    # une réservation dont le vmid n'existe plus en base est INVISIBLE : la carte CPU la range avec
    # les lcores des moteurs 2110, sans nom de conteneur. Sur la Z8, 12 conteneurs détruits ont
    # gardé 23 cœurs dédiés ; les conteneurs recréés se sont partagé les 2 cœurs restants, et la
    # panne a pris la forme d'un mélangeur à 22-32 fps — rien qui désigne un compteur de cœurs.
    # Les deux libérations sont des DELETE idempotents : les faire deux fois ne coûte rien, ne pas
    # les faire coûte une image.
    try:
        from . import core_pool
        core_pool.release_cores(vmid)
    except Exception as _e:
        log.warning("destroy %s: libération des cœurs échouée : %s", vmid, _e)
    try:
        from . import gpu_pool
        gpu_pool.release_gpu(vmid)
    except Exception as _e:
        log.warning("destroy %s: libération du GPU échouée : %s", vmid, _e)
    db_delete_container(vmid)
    # La règle de routage par source survivrait au conteneur : son IP sera réattribuée à un
    # AUTRE conteneur (allocation collante, mais l'adresse redevient libre), qui sortirait alors
    # par Internet sans que personne l'ait demandé. On réapplique donc la liste APRÈS la
    # suppression en base — c'est elle qui fait foi, et le script retire ce qui n'y est plus.
    if node and _sortait:
        try:
            from . import container_net as _cn
            _cn.appliquer_sortie(node)
        except Exception as _e:
            log.warning("destroy %s: liste de la Sortie Internet non rafraîchie : %s", vmid, _e)
    db_add_alert("alert.deploy.compute.detruit", "info", vmid=vmid, kind="deploy",
                 params={"h": name, "vmid": vmid})
    return True
