# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Registre des services infrastructure + versioning/export/import.

Scanne `services/` à la racine du repo : chaque sous-dossier contenant un
`manifest.json` valide est un service. Même principe que app/plugins.py
pour les container plugins.
"""
import datetime
import importlib
import json
import logging
import os
import re
import shutil
import sys

from . import version as _v
from . import remote_cmd as _rc

log = logging.getLogger(__name__)

SERVICES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "services")

_SAFE_ID     = re.compile(r'^[A-Za-z0-9_-]+$')
_REQUIRED    = {"id", "label", "version", "nav_tab", "tab_template", "settings_keys"}

_registry = None  # cache : dict id → {"manifest": ..., "module": ..., "dir": ...}
# Registre EN COURS de construction, visible seulement pendant un scan (cf. `scan`).
_scan_en_cours = None


# ─── Scan & reload ───────────────────────────────────────────────────────────

def scan() -> dict:
    """Registre des services du cœur, mis en cache.

    ⚠ `scan()` est RÉENTRANT : il importe chaque service, et un service peut appeler `scan()`
    depuis son propre import. Le registre n'est donc publié dans `_registry` qu'une fois
    COMPLET, et une réentrance reçoit le registre partiel (`_scan_en_cours`).

    Publier le dict vide avant de le remplir, comme on le faisait jusqu'au 2026-10-25, donnait
    à l'appelant un dict qui GROSSISSAIT sous ses pieds :
    `RuntimeError: dictionary changed size during iteration` dans `register_all_routes`, au
    simple `import main` — donc tout le produit mort au boot. Mesuré sur un processus neuf au
    premier run vert de la CI (run 40187687253) ; invisible ici, où le cache est déjà peuplé
    par un import antérieur quand ce chemin est atteint.

    Rendre `_registry` seulement à la fin SANS `_scan_en_cours` ne suffirait pas : la
    réentrance verrait `None` et relancerait un scan complet — récursion sans fond.
    """
    global _registry, _scan_en_cours
    if _registry is not None:
        return _registry
    if _scan_en_cours is not None:
        # Réentrance : le scan extérieur est suspendu sur un `import_module`, donc ce dict ne
        # bouge pas le temps que l'appelant s'en serve.
        return _scan_en_cours
    _scan_en_cours = {}
    try:
        if not os.path.isdir(SERVICES_DIR):
            log.warning(f"core_plugins: dossier services/ introuvable ({SERVICES_DIR})")
            _registry, _scan_en_cours = _scan_en_cours, None
            return _registry
        for name in sorted(os.listdir(SERVICES_DIR)):
            svc_dir = os.path.join(SERVICES_DIR, name)
            if not os.path.isdir(svc_dir):
                continue
            manifest_path = os.path.join(svc_dir, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    manifest = json.load(f)
            except Exception as e:
                log.warning(f"core_plugins: {name}/manifest.json illisible : {e}")
                continue
            missing = _REQUIRED - set(manifest.keys())
            if missing:
                log.warning(f"core_plugins: {name}/manifest.json incomplet ({missing}), skipped")
                continue
            _signal_if_core_too_old(name, manifest)
            try:
                mod = importlib.import_module(f"services.{name}")
            except Exception as e:
                log.warning(f"core_plugins: import services.{name} échoué : {e}, skipped")
                continue
            _scan_en_cours[manifest["id"]] = {"manifest": manifest, "module": mod, "dir": svc_dir}
        # Publication ATOMIQUE : à partir d'ici seulement, les appelants reçoivent un dict figé.
        _registry, _scan_en_cours = _scan_en_cours, None
        return _registry
    finally:
        # Un scan qui part en exception (listdir illisible, service qui lève hors des
        # `except` ci-dessus) laisserait sinon `_scan_en_cours` posé À VIE : tous les
        # appels suivants rendraient un registre partiel, sans rien dire.
        _scan_en_cours = None



def _manifest_of(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except (ValueError, OSError):
        return {}


def _core_too_old(manifest):
    """The `core_min` this manifest needs when THIS core is below it, else "". « Unknown »
    (nothing declared, or a value the comparator cannot read) never counts as too old."""
    cmin = _v.core_min_de(manifest or {})
    if cmin and _v.comparable(_v.VERSION, cmin) and not _v.au_moins(_v.VERSION, cmin):
        return cmin
    return ""


_core_too_old_signalled = set()


def _signal_if_core_too_old(name, manifest):
    """A service needing a newer core is LOADED anyway, and said loudly (2026-11-09).

    Not loading it was the first idea, and it does not hold: the core imports several services
    by name (`from services import nmos` in main.py, deploy.py, metrics.py…), so leaving one out
    of this registry would only remove its routes and menu while its code still runs — half a
    service, worse than a whole one. It only happens after a core rollback (the update itself
    refuses such a package), and the remedy is the operator's: reinstall a compatible version,
    or update the core. Once per process and per service: `reload()` rescans often."""
    cmin = _core_too_old(manifest)
    if not cmin or name in _core_too_old_signalled:
        return
    _core_too_old_signalled.add(name)
    log.warning("core_plugins: service %s %s needs core >= %s, running %s — loaded anyway",
                name, manifest.get("version"), cmin, _v.VERSION)
    try:
        from .database import db_add_alert
        db_add_alert("alert.service.core_too_old", "error", kind="deploy",
                     params={"id": manifest.get("id") or name, "ver": manifest.get("version") or "?",
                             "cmin": cmin, "core": _v.VERSION})
    except Exception as e:                          # scan can run before the database exists
        log.warning("core_plugins: alert for %s not written: %s", name, e)


def reload():
    """Invalide le cache du registre et re-scanne les manifestes services depuis le disque.

    NE supprime PAS les modules services.* de sys.modules : ils possèdent des blueprints Flask
    enregistrés UNE FOIS au boot (main.py) + de l'état runtime vivant (registre NMOS _receivers,
    tally TSL, arbres Ember+, connexions panneaux Skaarhoj…). Les réimporter dédoublerait
    l'objet-module → l'état peuplé/servi par les routes (ancien module) divergerait de celui lu
    par le code applicatif via `from services import x` (nouveau module vide). C'était la cause
    du bug « page Sources 2110 vide alors que les Câbles montrent les entrées » : IS-04 voyait le
    registre peuplé, `_compute_receivers_detail` un registre vide.

    Les versions rapportées à un pair (raison d'être de ce reload, cf. updater.py) viennent des
    manifest.json relus par scan(), PAS du module Python — un re-scan suffit. Un vrai changement
    de CODE service exige un redémarrage (convention projet)."""
    global _registry, _scan_en_cours
    _registry = None
    _scan_en_cours = None
    scan()


# ─── Helpers registre ────────────────────────────────────────────────────────

def _entry(service_id):
    return next((e for e in list(scan().values()) if e["manifest"]["id"] == service_id), None)


def is_service(service_id) -> bool:
    return _entry(service_id) is not None


# ─── Fournisseurs d'actions du CŒUR ──────────────────────────────────────────
# Une fonction de l'orchestrateur qui n'est ni un plugin (pas de conteneur) ni un service (pas de
# sous-module) doit pourtant être pilotable par les macros — sinon elle est « morte » pour
# l'automatisation (cf. CLAUDE.md, « Exposer aux macros »). Elle se déclare ici : son module porte
# `MACRO_PROVIDER` = {id, label, actions: [...], states: [...]} (même forme d'actions qu'un
# manifeste de service), `run_action(action_id, params, ctx)`, et au besoin `action_options`,
# `read_state(state_id, ctx)`, `macro_available()`. Elle apparaît alors dans les catalogues et
# s'exécute EXACTEMENT comme une action de service : l'éditeur de macros, les shotbox et les
# scénarios n'ont rien de particulier à savoir. Liste FERMÉE : c'est du code du cœur, pas un
# point d'extension pour des tiers (eux ont les services).
#
# `services.audio.afv` (audio follows video) moved to the audio service on 2026-10-23 but STAYS a provider here:
# its id `afv` is what the stored macros name, and the service id is `audio`. The service may be absent on an
# instance: then the provider is simply not offered (no warning).
CORE_PROVIDERS = ("app.transcode_farm", "app.media_registry", "app.monitor", "app.media_sharing", "services.audio.afv",
                  "app.ops_journal", "app.playout_groups", "app.sync_groups", "app.container_net",
                  "app.project_routing", "app.cpu_weight")
OPTIONAL_PROVIDERS = ("services.audio.afv",)


def _core_entries():
    out = []
    for modname in CORE_PROVIDERS:
        try:
            mod = importlib.import_module(modname)
        except ModuleNotFoundError as e:
            if modname in OPTIONAL_PROVIDERS and (e.name or "").startswith("services.audio"):
                continue          # audio service not installed on this instance
            log.warning(f"core_plugins: fournisseur du cœur {modname} : {e}")
            continue
        except Exception as e:
            log.warning(f"core_plugins: fournisseur du cœur {modname} : {e}")
            continue
        m = getattr(mod, "MACRO_PROVIDER", None)
        avail = getattr(mod, "macro_available", None)
        if not m or (callable(avail) and not avail()):
            continue
        out.append({"manifest": m, "module": mod, "dir": None})
    return out


def _action_entry(service_id):
    """Service OU fournisseur du cœur qui porte `service_id` (même espace de noms)."""
    return _entry(service_id) or next((e for e in _core_entries() if e["manifest"]["id"] == service_id), None)


def service_actions(availability=None, pid=None):
    """Catalogue des ACTIONS DE SERVICES (chantier 6) : les manifestes de services
    déclarent `actions: [{id, label, params, availability: project|system}]`. Les
    options dynamiques d'un param (panels, presets, sources, colonnes…) sont résolues
    via le hook optionnel `action_options(action_id, key[, pid])` du module — un param
    porte `options_hook: true` pour la déclencher. Le `pid` (contexte projet) est passé
    au hook s'il l'accepte (signature à 3 args) → listes bornées au projet.
    `availability="project"` ne renvoie que les actions utilisables par les macros de PROJET."""
    import inspect
    out = []
    for entry in list(scan().values()) + _core_entries():
        m = entry["manifest"]
        acts = m.get("actions") or []
        states = m.get("states") or []
        if not acts and not states:
            continue
        hook = getattr(entry["module"], "action_options", None)
        try:
            hook_nargs = len(inspect.signature(hook).parameters) if callable(hook) else 0
        except (TypeError, ValueError):
            hook_nargs = 2
        resolved = []
        for a in acts:
            avail = a.get("availability") or "system"
            if availability and avail != availability:
                continue
            a = dict(a)
            params = []
            for p in (a.get("params") or []):
                p = dict(p)
                if p.get("options_hook") and callable(hook):
                    try:
                        p["options"] = (hook(a["id"], p["key"], pid) if hook_nargs >= 3
                                        else hook(a["id"], p["key"])) or []
                    except Exception as e:
                        log.debug(f"core_plugins: action_options {m['id']}.{a['id']}.{p['key']}: {e}")
                        p["options"] = []
                params.append(p)
            a["params"] = params
            resolved.append(a)
        if resolved or states:
            out.append({"service": m["id"], "label": m.get("label") or m["id"],
                        "actions": resolved, "states": states})
    return out


def run_service_action(service_id, action_id, params, ctx=None):
    """Exécute une action de service (in-process — les services SONT l'orchestrateur).
    Valide contre le manifeste (id + availability selon ctx.project_id) puis délègue
    au hook `run_action(action_id, params, ctx)` du module. Lève sur erreur."""
    entry = _action_entry(service_id)
    if not entry:
        raise RuntimeError(f"service inconnu : {service_id}")
    act = next((a for a in (entry["manifest"].get("actions") or [])
                if a.get("id") == action_id), None)
    if not act:
        raise RuntimeError(f"action « {action_id} » inconnue pour le service {service_id}")
    ctx = ctx or {}
    if ctx.get("project_id") and (act.get("availability") or "system") != "project":
        raise RuntimeError(f"{service_id}.{action_id} est réservée aux macros système")
    fn = getattr(entry["module"], "run_action", None)
    if not callable(fn):
        raise RuntimeError(f"le service {service_id} n'expose pas run_action")
    return fn(action_id, params or {}, ctx)


def read_service_state(service_id, state_id, ctx=None):
    """Valeur d'un ÉTAT de service / fournisseur du cœur, pour une condition de macro ou de
    déclencheur. Lève si l'état n'est pas déclaré."""
    entry = _action_entry(service_id)
    if not entry:
        raise RuntimeError(f"service inconnu : {service_id}")
    if not any(st.get("id") == state_id for st in (entry["manifest"].get("states") or [])):
        raise RuntimeError(f"état « {state_id} » inconnu pour {service_id}")
    fn = getattr(entry["module"], "read_state", None)
    if not callable(fn):
        raise RuntimeError(f"{service_id} n'expose pas read_state")
    return fn(state_id, ctx or {})


def register_all_routes(bp):
    for entry in list(scan().values()):
        fn = getattr(entry["module"], "register_routes", None)
        if callable(fn):
            try:
                fn(bp)
            except Exception as e:
                log.error(f"core_plugins: register_routes({entry['module'].__name__}) : {e}")


def all_settings_defaults() -> dict:
    defaults = {}
    for entry in list(scan().values()):
        for key, spec in entry["manifest"].get("settings_keys", {}).items():
            defaults[key] = spec.get("default")
    return defaults


def settings_schema() -> dict:
    """Schéma ENRICHI de tous les réglages déclarés par les services, pour le RENDU GÉNÉRIQUE de la
    page Réglages (refonte IA). key → {type, default, label, scope, group, help, min, max, step,
    options, service}. Fallbacks : label = clé humanisée, scope='global' (override par-nœud =
    'node'), group = tab_group|service. Source unique « ce qui dépend d'un plugin vit dans le
    plugin » → on étend simplement `settings_keys` du manifeste (rétrocompatible : un spec minimal
    {type, default} marche ; les champs optionnels enrichissent le rendu)."""
    out = {}
    for entry in list(scan().values()):
        m = entry["manifest"]
        svc = m.get("id")
        for key, spec in (m.get("settings_keys") or {}).items():
            s = dict(spec or {})
            s.setdefault("label", key.replace("_", " ").strip().capitalize())
            s.setdefault("scope", "global")
            s.setdefault("group", m.get("tab_group") or svc)
            s["service"] = svc
            out[key] = s
    return out


def manifest_list() -> list:
    reg = scan()
    result = []
    for name in (sorted(os.listdir(SERVICES_DIR)) if os.path.isdir(SERVICES_DIR) else []):
        for entry in reg.values():
            if entry["module"].__name__ == f"services.{name}":
                result.append(entry["manifest"])
                break
    return result


def tab_groups() -> list:
    reg = scan()
    groups, order = {}, []
    entries = [(e["manifest"].get("order", 99), name, e)
               for name, e in ((n, next((x for x in reg.values()
                                         if x["module"].__name__ == f"services.{n}"), None))
                                for n in (sorted(os.listdir(SERVICES_DIR))
                                          if os.path.isdir(SERVICES_DIR) else []))
               if e is not None]
    entries.sort(key=lambda x: (x[0], x[1]))
    for _, name, entry in entries:
        m = entry["manifest"]
        if not m.get("tab_template"):
            # No Settings tab of its own (services/audio: its LV2 tab is a fixed tab of the Signal group, and
            # `nav_tab` only names where the Services list sends « Configure »).
            continue
        tg = m.get("tab_group")
        if tg:
            if tg not in groups:
                groups[tg] = []
                order.append(("group", tg))
            groups[tg].append(m)
        else:
            order.append(("standalone", m))
    result, seen = [], set()
    for kind, val in order:
        if kind == "group" and val not in seen:
            seen.add(val)
            sub = sorted(groups[val], key=lambda x: x.get("tab_order", 99))
            result.append({"nav_tab": val, "label": _libelle_groupe(val),
                           "sub_tabs": [{"id": s["id"], "label": _libelle(s["id"], s["label"]),
                                          "tab_template": s["tab_template"]} for s in sub]})
        elif kind == "standalone":
            m = val
            result.append({"id": m["id"], "nav_tab": m["nav_tab"],
                           "label": _libelle(m["id"], m["label"]),
                           "tab_template": m["tab_template"], "sub_tabs": None})
    return result


# ─── Libellés d'onglet traduits ──────────────────────────────────────────────
# Par CONVENTION DE CLÉ, comme pour les plugins : le manifeste d'un sous-module reste en
# français et n'a rien à savoir de l'i18n. Sans clé au catalogue, on rend le manifeste.

def install_offers() -> list:
    """Services que l'INSTALLATION propose d'allumer : [{id, label, key, on, why}], ordre stable.

    ★ POURQUOI (2026-11-08). Les dix services qui portent une clé `*_enabled` sont TOUS éteints
    par défaut, et un service éteint est retiré des onglets de Réglages : rien, dans le parcours
    d'installation, ne dit qu'ils existent. La passerelle WebRTC en est l'exemple coûteux — sans
    elle le panneau de monitoring reste noir sur toutes les pages, et une destination WebRTC de
    flux part dans le vide.

    ★ CE N'EST PAS « LES ALLUMER PAR DÉFAUT ». Plusieurs de ces services PARLENT sur le réseau
    dès l'allumage (annonces mDNS pour NMOS, annonces SDP pour SAP, agent SNMP en écoute) : les
    activer sans que personne ne l'ait demandé change le comportement réseau d'un site, et c'est
    une décision d'exploitation. On PROPOSE, à la fin de l'installation, au seul moment où on
    est sûr que quelqu'un regarde.

    ★ C'EST LE SERVICE QUI SE DÉCLARE, PAS L'INSTALLEUR QUI LISTE. Champ `install_offer` du
    manifeste : "on" (proposé et pré-coché), "off" (proposé, à cocher), absent (non proposé —
    cas des intégrations qui exigent du matériel : Ember+, ATEM, Skaarhoj, Dyvi, RDMA, ou des
    identifiants : SNMP). Une liste tenue dans l'installeur aurait péri au premier service
    ajouté, comme toutes celles que ce dépôt a déjà vues périmer.
    """
    out = []
    for sid, entry in sorted(scan().items()):
        m = entry["manifest"]
        offre = (m.get("install_offer") or "").strip().lower()
        if offre not in ("on", "off"):
            continue
        cle = next((k for k in (m.get("settings_keys") or {}) if k.endswith("_enabled")), None)
        if not cle:
            # Proposer d'allumer ce qui n'a pas d'interrupteur n'aurait aucun effet : on le DIT
            # plutôt que de présenter une case qui ne fait rien.
            log.warning("install_offers: le service %s déclare `install_offer` sans clé "
                        "`*_enabled` — ignoré", sid)
            continue
        out.append({"id": sid, "label": _libelle(sid, m.get("label") or sid),
                    "key": cle, "on": offre == "on",
                    "why": f"service.{sid}.install_why"})
    return out


def _libelle(sid, defaut):
    from . import i18n
    cle = f"service.{sid}.label"
    v = i18n.t(cle)
    return defaut if v == cle else v


def _libelle_groupe(nav_tab):
    from . import i18n
    cle = f"service.group.{nav_tab}"
    v = i18n.t(cle)
    return nav_tab.capitalize() if v == cle else v


# ─── Versioning ──────────────────────────────────────────────────────────────

def _ver_key(v):
    try:
        return (0, tuple(int(x) for x in str(v).split(".")))
    except (ValueError, AttributeError):
        return (1, (str(v),))


def versions(service_id) -> list:
    """Versions disponibles : courante en tête, archivées décroissantes."""
    entry = _entry(service_id)
    if not entry:
        return []
    cur = entry["manifest"].get("version")
    out = [cur]
    vdir = os.path.join(entry["dir"], "versions")
    if os.path.isdir(vdir):
        archived = [d for d in os.listdir(vdir)
                    if os.path.isdir(os.path.join(vdir, d)) and
                    os.path.isfile(os.path.join(vdir, d, "manifest.json"))]
        for v in sorted(archived, key=_ver_key, reverse=True):
            if v not in out:
                out.append(v)
    return out


def _read_meta(path) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def versions_meta(service_id) -> list:
    entry = _entry(service_id)
    if not entry:
        return []
    cur = entry["manifest"].get("version")
    result = []
    for v in versions(service_id):
        if v == cur:
            meta = _read_meta(os.path.join(entry["dir"], "meta.json"))
        else:
            meta = _read_meta(os.path.join(entry["dir"], "versions", v, "meta.json"))
        # Même lecteur que les plugins (app/plugins.parse_meta_changes) : les services titrent
        # eux aussi leurs sections librement (« Corrections (0.3.1) », « Nouveautés (0.1.12) »),
        # et ne lire que les trois clés nues rendait un changelog vide ou périmé.
        from .plugins import parse_meta_changes
        secs, ch_, fx_, kb_ = parse_meta_changes(meta.get("changes"), v)
        # Exigence de cœur de CETTE version : le manifeste vivant pour la courante, celui de
        # l'archive sinon — et None quand l'archive n'en a pas, parce que « on ne sait pas » ne
        # doit pas s'afficher « compatible » (même règle que les plugins).
        if v == cur:
            _cmin = _v.core_min_de(entry["manifest"])
        else:
            _mp = os.path.join(entry["dir"], "versions", v, "manifest.json")
            _cmin = None
            if os.path.isfile(_mp):
                try:
                    with open(_mp, encoding="utf-8") as _f:
                        _cmin = _v.core_min_de(json.load(_f) or {})
                except (ValueError, OSError):
                    _cmin = None
        if _cmin is None:
            _cok = None
        elif not _cmin:
            _cok = True
        elif not _v.comparable(_v.VERSION, _cmin):
            _cok = None
        else:
            _cok = bool(_v.au_moins(_v.VERSION, _cmin))
        result.append({
            "version":      v,
            "current":      v == cur,
            "published_at": meta.get("published_at") or meta.get("date"),
            "imported_at":  meta.get("imported_at"),
            "core_min":     _cmin,
            "core_ok":      _cok,
            "sections":     secs,
            "changes":      ch_,
            "fixes":        fx_,
            "known_bugs":   kb_,
        })
    return result


# ─── Validation & install ─────────────────────────────────────────────────────

def validate_package(src_dir) -> tuple:
    """Valide un dossier service extrait. Retourne (manifest, None) ou (None, raison)."""
    mp = os.path.join(src_dir, "manifest.json")
    if not os.path.isfile(mp):
        return None, "manifest.json manquant"
    try:
        with open(mp, encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception as e:
        return None, f"manifest.json invalide : {e}"
    missing = _REQUIRED - set(manifest.keys())
    if missing:
        return None, f"clés manquantes : {', '.join(sorted(missing))}"
    # ★ EXIGENCE DE VERSION DU CŒUR — même garde que pour les plugins, au même endroit : la
    # fonction de validation, par où passent TOUTES les voies d'installation. Un service peut
    # avoir besoin d'un orchestrateur récent (`services/tsl` importe `app.tally`) ; installé sur
    # un cœur trop ancien, il casse à l'import et ne démarre pas.
    _cmin = _v.core_min_de(manifest)
    if _cmin and not _v.au_moins(_v.VERSION, _cmin):
        return None, ("exige Bobi.Studio >= %s (cette instance est en %s)" % (_cmin, _v.VERSION))
    if _cmin and not _v.comparable(_v.VERSION, _cmin):
        log.warning("paquet : exigence de coeur non comparable (exigee %s, courante %s) — "
                    "controle IGNORE", _cmin, _v.VERSION)
    if not _SAFE_ID.match(str(manifest.get("id", ""))):
        return None, "id invalide (autorisé : lettres, chiffres, _ et -)"
    # The version names a directory (`versions/<version>/`): same strictness as the id.
    if _rc.safe_version(manifest.get("version")) is None:
        return None, "version invalide (autorisé\u00a0: lettres, chiffres, . _ + -\u00a0; sans « .. »)"
    if not os.path.isfile(os.path.join(src_dir, "__init__.py")):
        return None, "__init__.py manquant"
    return manifest, None


def stamp_imported_at(src_dir):
    p = os.path.join(src_dir, "meta.json")
    data = _read_meta(p)
    data["imported_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _flat_names(d):
    """Comme `plugins._flat_names` : `.git` en est exclu, et pour la même raison — les services
    sont des sous-modules, et `_clear_flat` effaçait leur dépôt à chaque activation (31/10)."""
    return [n for n in os.listdir(d)
            if n not in ("versions", ".git") and not n.startswith("__pycache__")]


def _copy_into(src_dir, dst_dir, names):
    os.makedirs(dst_dir, exist_ok=True)
    for name in names:
        s = os.path.join(src_dir, name)
        d = os.path.join(dst_dir, name)
        if os.path.isfile(s):
            shutil.copy2(s, d)
        elif os.path.isdir(s):
            if os.path.exists(d):
                shutil.rmtree(d)
            shutil.copytree(s, d)


def _clear_flat(d):
    for name in _flat_names(d):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            os.remove(p)
        elif os.path.isdir(p):
            shutil.rmtree(p)


def _version_dir(svc_dir, version):
    """`<svc_dir>/versions/<version>`. `version` becomes a directory name, and it comes from a
    package manifest or a request: anything that is not a plain version string is refused
    (ValueError), never joined."""
    if _rc.safe_version(version) is None:
        raise ValueError("version invalide\u00a0: %.40r (lettres, chiffres, . _ + -)" % (version,))
    return os.path.join(svc_dir, "versions", version)


def _archive_current(svc_dir, cur_ver):
    dest = _version_dir(svc_dir, cur_ver)
    os.makedirs(dest, exist_ok=True)
    for name in _flat_names(svc_dir):
        s = os.path.join(svc_dir, name)
        d = os.path.join(dest, name)
        if os.path.isfile(s):
            shutil.copy2(s, d)
        elif os.path.isdir(s):
            if os.path.exists(d):
                shutil.rmtree(d)
            shutil.copytree(s, d)


def _merge_versions(src_dir, dst_dir):
    src_vdir = os.path.join(src_dir, "versions")
    if not os.path.isdir(src_vdir):
        return
    dst_vdir = os.path.join(dst_dir, "versions")
    for ver in os.listdir(src_vdir):
        s = os.path.join(src_vdir, ver)
        if _rc.safe_version(ver) is None:
            continue
        d = os.path.join(dst_vdir, ver)
        if os.path.isdir(s) and not os.path.isdir(d):
            shutil.copytree(s, d)


def install_package(src_dir, *, activate: bool) -> dict:
    """Installe un paquet dans services/<id>/.
    activate=True → version courante ; activate=False → archivée dans versions/<ver>/."""
    man, err = validate_package(src_dir)
    if err:
        raise ValueError(err)
    svc_id, ver = man["id"], man["version"]
    tdir = os.path.join(SERVICES_DIR, svc_id)
    entry = _entry(svc_id)
    cur = entry["manifest"].get("version") if entry else None
    if activate:
        os.makedirs(tdir, exist_ok=True)
        if cur and cur != ver:
            _archive_current(tdir, cur)
        _clear_flat(tdir)
        _copy_into(src_dir, tdir, _flat_names(src_dir))
        _merge_versions(src_dir, tdir)
    else:
        dest = _version_dir(tdir, ver)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        _copy_into(src_dir, dest, _flat_names(src_dir))
        _merge_versions(src_dir, tdir)
    reload()
    return {"id": svc_id, "version": ver}


def activate_version(service_id, version) -> dict:
    """Promeut une version archivée en version courante (redémarrage requis)."""
    entry = _entry(service_id)
    if not entry:
        raise ValueError("service inconnu")
    tdir = entry["dir"]
    cur = entry["manifest"].get("version")
    if version == cur:
        return {"id": service_id, "version": version}
    vdir = _version_dir(tdir, version)
    if not os.path.isdir(vdir):
        raise ValueError(f"version {version} introuvable")
    # Same rule as installation: refused when that version needs a newer core (2026-11-09).
    _cmin = _core_too_old(_manifest_of(os.path.join(vdir, "manifest.json")))
    if _cmin:
        raise ValueError("exige Bobi.Studio >= %s (cette instance est en %s)" % (_cmin, _v.VERSION))
    _archive_current(tdir, cur)
    _clear_flat(tdir)
    _copy_into(vdir, tdir, os.listdir(vdir))
    mp = os.path.join(tdir, "manifest.json")
    if os.path.isfile(mp):
        with open(mp, encoding="utf-8") as f:
            man = json.load(f)
        if man.get("version") != version:
            man["version"] = version
            with open(mp, "w", encoding="utf-8") as f:
                json.dump(man, f, ensure_ascii=False, indent=2)
    reload()
    return {"id": service_id, "version": version}


# ─── Export ───────────────────────────────────────────────────────────────────

def export_dir(service_id):
    """Dossier du service à zipper pour l'export complet. None si inconnu."""
    entry = _entry(service_id)
    return entry["dir"] if entry else None


def export_version_dir(service_id, version):
    """Dossier source pour zipper UNE version. Retourne (dir, version) ou (None, None)."""
    entry = _entry(service_id)
    if not entry or version not in versions(service_id):
        return None, None
    cur = entry["manifest"].get("version")
    if version == cur:
        return entry["dir"], version
    return _version_dir(entry["dir"], version), version
