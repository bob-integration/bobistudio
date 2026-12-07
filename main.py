# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

import json
import logging
import os
import sys
import secrets
import threading
import time
from datetime import timedelta
from flask import Flask
from app.config import LOG_PATH, CHECK_INTERVAL
from app.database import (init_db, db_get_containers,
                      db_get_setting, db_set_setting,
                      db_update_status, db_add_alert)
from app.containers import redemarrer_container
from app.metrics import rafraichir_metrics
from app.deploy import rewire_on_restart
from app import backup
from app import liveness
from app.routes import bp

from app import logsetup
# ⚠ Le `StreamHandler` n'est posé QUE si la sortie est un TERMINAL. Il sert à voir défiler les
# lignes quand on lance `python main.py` à la main ; en service, la destination du fichier est le
# handler ci-dessous, et lui seul. La règle a d'abord été « poser la console sauf si stdout pointe
# déjà sur le fichier de journal » — juste, mais dépendante de la façon dont l'unité systemd est
# écrite : sous `StandardOutput=append:<fichier>` chaque ligne partait DEUX FOIS dans le même
# fichier (mesuré le 2026-08-15 : la moitié d'un journal de 304 Mo était des doublons exacts).
# `isatty()` ne dépend d'aucune configuration extérieure et couvre le même cas plus largement :
# aucune redirection, quelle qu'elle soit, ne peut recréer le doublon.
# ⚠ SEULEMENT QUAND `main.py` EST LE POINT D'ENTRÉE. Ce bloc posait le handler fichier À
# L'IMPORT — or 52 fichiers de `tests/` font `import main`, et chacun écrivait donc ses lignes
# dans le JOURNAL DE PRODUCTION. Trouvé le 2026-10-24 par la session Médias : des « planches
# rapatriées » revenaient en boucle dans `bobistudio.log` sans qu'aucun job ne tourne — c'étaient
# les fixtures de `tests/verif_media_storyboard.py`, et relancer ce test faisait monter le
# compteur du journal de prod de 18 à 20. Le journal cessait d'être une source : il a fallu
# dater une panne de huit jours (pyramide 1153) par l'arithmétique sur l'index MXL, faute de
# toute trace fiable. Les bancs de `tools/bancs/` et les outils de plugin importent aussi `main`.
#
# `python main.py` (c'est l'`ExecStart` de bobistudio.service, le SEUL point d'entrée du produit)
# a `__name__ == "__main__"` dès la première ligne : le service est donc journalisé exactement
# comme avant, handler fichier ET console `isatty()`. Un `import main` ne configure plus rien et
# laisse le logger racine au `lastResort` (WARNING sur stderr) — ce que veut un test.
if __name__ == "__main__":
    _handlers = [logsetup.make_handler(LOG_PATH)]   # rotation taille (prioritaire) + temps
    try:
        _console = sys.stderr is not None and sys.stderr.isatty()
    except (AttributeError, ValueError):
        _console = False
    if _console:
        _handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=_handlers,
    )
log = logging.getLogger(__name__)

from jinja2 import ChoiceLoader, FileSystemLoader
app = Flask(__name__,
            template_folder="templates",
            static_folder="static")
app.jinja_loader = ChoiceLoader([
    FileSystemLoader("templates"),
    FileSystemLoader("services"),
])
app.jinja_env.filters['from_json'] = lambda s: json.loads(s) if s else None
# Gestionnaires d'erreur : SANS EUX, toute exception non rattrapée rendait la page HTML par défaut
# de Flask, et chaque appelant du navigateur retombait sur « HTTP 500 » — un nombre qui ne dit ni
# la cause ni si elle a un rapport avec ce que l'opérateur vient de faire (cf. app/http_errors.py).
from app import http_errors as _http_errors
_http_errors.register(app)

def _asset_v(path):
    """Cache-buster pour les assets statiques servis hors blueprint Flask (référencés en dur
    par /static/...). Renvoie le mtime du fichier → l'URL change à chaque déploiement, le
    navigateur recharge sans Ctrl-F5. `path` est relatif au dossier static (ex. 'io2110.js')."""
    try:
        return int(os.path.getmtime(os.path.join("static", path)))
    except OSError:
        return 0

app.jinja_env.globals['asset_v'] = _asset_v

# GABARITS RELUS À CHAUD. Sans ça, Jinja met les gabarits en cache LRU et ne regarde jamais leur
# date : un fichier modifié n'est repris QUE s'il se fait évincer du cache — donc jamais pour
# `layout.html`, utilisé par toutes les pages, et par intermittence pour les autres. Le
# 2026-08-19/20, trois correctifs de la page Câbles ont été testés par l'utilisateur sur un
# gabarit périmé, avec le temps perdu que ça suppose. Le coût est un `stat()` par gabarit et par
# rendu — négligeable ici (les pages sont rendues à la navigation, pas au poll : les rafraîchis-
# sements de 5 s passent par /api/*, qui ne rend aucun gabarit).
# Pour revenir au comportement d'avant : passer à False et redémarrer.
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.jinja_env.auto_reload = True

# i18n : globals Jinja `t()` / `_()` (référencent des CLÉS, cf. app/i18n.py)
from app import i18n as _i18n
app.jinja_env.globals['t'] = _i18n.t
app.jinja_env.globals['_'] = _i18n.t

@app.context_processor
def inject_i18n():
    """Expose la langue courante, la liste des langues et le sous-catalogue JS
    (clés js.*/plugin.*) injecté dans window.I18N par layout.html."""
    lang = _i18n.current_lang()
    return {"lang": lang,
            "languages": _i18n.LANGUAGES,
            "js_catalog": _i18n.js_catalog(lang),
            "i18n_js_url": "/i18n/%s.%s.js" % (lang, _i18n.js_catalog_script(lang)[1])}


@app.route("/i18n/<lang>.<ver>.js")
def i18n_catalog_js(lang, ver):
    """Catalogue JS en fichier (cf. `i18n.js_catalog_script`). Adresse = empreinte du contenu :
    gardé un an par le navigateur. Une version qui n'est plus la courante (page ouverte avant une
    retouche de traduction) reçoit le catalogue COURANT, sans cache. Public, comme /login : ce
    ne sont que des libellés d'interface."""
    from flask import Response
    if lang not in _i18n.LANG_CODES:
        return Response("// unknown language\n", status=404, mimetype="application/javascript")
    body, cur = _i18n.js_catalog_script(lang)
    resp = Response(body, mimetype="application/javascript")
    resp.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if ver == cur else "no-cache")
    return resp


# ─── Compression des réponses (2026-10-18) ─────────────────────────────────────────────────────
# Rien n'était compressé : 400 Ko de liste d'alertes toutes les 5 s, ~1 Mo par page. Mesuré sur les
# vraies réponses : niveau 1 = 400 → 49 Ko en 2 ms (alertes), 37 → 5 Ko en 0,5 ms (résumé Câbles) ;
# le niveau 6 gagne peu de taille pour 2 à 3 fois le temps. Sous 2 Ko, l'en-tête coûte plus qu'il ne
# rapporte. Jamais sur un flux (SSE, téléchargement) ni sur ce qui est déjà encodé (proxy de plugin).
_GZIP_TYPES = {"text/html", "application/json", "application/javascript", "text/javascript", "text/css",
               "text/plain"}
_GZIP_MIN, _GZIP_MAX = 2048, 32 * 1024 * 1024


@app.after_request
def _gzip_response(resp):
    import gzip
    from flask import request
    try:
        if (resp.direct_passthrough or resp.is_streamed or resp.status_code < 200 or resp.status_code >= 300
                or resp.status_code == 204 or "Content-Encoding" in resp.headers
                or resp.mimetype not in _GZIP_TYPES
                or "gzip" not in (request.headers.get("Accept-Encoding") or "").lower()):
            return resp
        data = resp.get_data()
        if not _GZIP_MIN <= len(data) <= _GZIP_MAX:
            return resp
        resp.set_data(gzip.compress(data, 1))
        resp.headers["Content-Encoding"] = "gzip"
        resp.vary.add("Accept-Encoding")
    except Exception:
        pass
    return resp

# Secret key persistée en DB (générée au premier démarrage)
def _ensure_secret_key():
    init_db()
    # Les habilitations sont chargées ICI, et pas dans `__main__` : ce chemin est le seul que
    # traversent AUSSI les processus qui importent l'app sans passer par `main` (WSGI, bancs,
    # outils). Un contrôleur qui servirait des permissions par défaut alors que la base en porte
    # d'autres accorderait des droits que personne n'a donnés.
    from app.auth import recharger_habilitations
    recharger_habilitations()
    # ★ BALAYAGE DES LIGNES DE LIBELLÉ SANS CONFIGURATION. Une source CONFIGURÉE (un libellé
    # écrit, une correspondance TSL ou IS-07) se garde même quand son conteneur a disparu : il
    # reviendra peut-être. Une ligne sans rien dessus n'est que du résidu — sur ce parc,
    # dix-neuf sur soixante-huit — et il n'y a rien à décider. Best-effort : cette fonction ne
    # doit jamais empêcher un démarrage.
    try:
        from app.database import db_purger_libelles_orphelins
        db_purger_libelles_orphelins()
    except Exception as _e:
        logging.getLogger(__name__).warning("libellés : balayage impossible (%s)", _e)
    raw = db_get_setting("flask_secret_key", None)
    if not raw:
        raw = secrets.token_hex(32)
        db_set_setting("flask_secret_key", raw)
    return raw

app.secret_key = _ensure_secret_key()
app.permanent_session_lifetime = timedelta(days=30)
# Cookie sécurisé seulement quand servi via TLS (reverse-proxy)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# SESSION_COOKIE_SECURE : le cookie de session n'est émis qu'en HTTPS. Défaut FALSE : l'accès
# HTTP direct (LAN, install neuve) fonctionne d'emblée — sinon le cookie `Secure` est rejeté par
# le navigateur en HTTP et la connexion boucle EN SILENCE (login OK côté serveur, session perdue).
# À ACTIVER explicitement derrière un reverse-proxy TLS : setting `cookie_secure=True` (DB) ou
# variable d'env BOBI_COOKIE_SECURE=1.
def _cookie_secure_enabled():
    env = os.environ.get("BOBI_COOKIE_SECURE")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "no", "")
    val = db_get_setting("cookie_secure", False)
    return val in (True, 1, "1", "true", "True", "yes", "on")
# Mode d'exposition du port web (cf. app/web_mode.py), figé ICI, au démarrage : il décide si
# l'on croit les en-têtes `X-Forwarded-*`, et le cookie ci-dessous en dépend — d'où l'ordre.
from app import web_mode
web_mode.appliquer()
app.config["SESSION_COOKIE_SECURE"] = _cookie_secure_enabled() or web_mode.cookie_secure_impose()
# `ProxyFix` n'est plus monté inconditionnellement. Il l'a été jusqu'au 2026-10-10, avec
# `x_for` à 1 par défaut : `remote_addr` était réécrit depuis `X-Forwarded-For`, un en-tête que
# le CLIENT choisit, sur des installations dont AUCUNE n'avait de proxy. Le plafond d'essais de
# connexion se contournait en changeant d'en-tête à chaque essai (mesuré : 0 blocage sur 25 au
# lieu de 15), et le journal de sécurité enregistrait l'adresse choisie par l'attaquant. Le
# middleware ne monte `ProxyFix` qu'en mode `proxy` — cf. tests/verif_mode_web.py.
# Registre des requêtes en cours (app/http_connections.py) : monté AVANT `EnTetesTransmis`, donc
# DANS lui — l'adresse cliente qu'il lit est celle que le mode web a décidé de croire (ProxyFix en
# mode proxy seulement), jamais un `X-Forwarded-For` choisi par le client.
from app import http_connections
http_connections.install(app)
app.wsgi_app = web_mode.EnTetesTransmis(app.wsgi_app)
# Distributeur de flux (app/stream_hub.py) : le PLUS EXTÉRIEUR. Un flux d'état long (relais) n'y
# garde plus de fil de service : une fois la réponse construite par Flask (droits vérifiés), la
# socket du client est remise au distributeur, qui écrit les mêmes octets sur N sockets non
# bloquantes. Sans adaptateur de serveur (écoute HA, client de test), rien ne change.
from app import stream_hub
app.wsgi_app = stream_hub.Detacher(app.wsgi_app)

app.register_blueprint(bp)
# ⚠ SEUL IMPORT DE SERVICE AU NIVEAU MODULE — donc le seul qui puisse empêcher le
# DÉMARRAGE. Tous les autres sont paresseux, dans des fonctions : un service absent y
# casse un chemin, pas le produit.
#
# Il l'était aussi, et c'était une panne sèche : un `git clone` SANS `--recursive` —
# l'oubli le plus courant — donnait `ImportError: cannot import name 'nmos'` avant même
# la première page. Constaté le 2026-09-01 sur le dépôt public fraîchement publié.
#
# Or NMOS est fonctionnellement OPTIONNEL : `nmos_enabled` vaut false sur une installation
# neuve. Empêcher le démarrage pour une fonctionnalité éteinte par défaut est
# disproportionné — et le pire est que le remède (installer le service depuis la page
# Catalogue) exige que le produit TOURNE. Un cercle dont l'utilisateur ne peut pas sortir.
#
# On dégrade donc : le service manque, l'API NMOS n'existe pas, tout le reste marche, et
# l'alerte le dit en toutes lettres plutôt que de laisser deviner.
try:
    from services import nmos
    app.register_blueprint(nmos.bp)
    # IS-04 exige des en-têtes CORS sur toutes les réponses de l'API, y compris les erreurs —
    # donc au niveau de l'application, pas du blueprint (un 404 sur un chemin inconnu lui échappe).
    nmos.installer_cors(app)
except (ImportError, AttributeError) as _e:
    # ⚠ ATTRAPER AUSSI AttributeError, et ce n'est pas du zèle : un `git clone` sans
    # `--recursive` laisse un dossier services/nmos VIDE — pas absent. Python l'accepte
    # alors comme paquet-espace-de-noms, l'import RÉUSSIT, et c'est `nmos.bp` qui casse.
    # Un garde sur le seul ImportError ne se déclenche donc JAMAIS dans le cas qu'il vise.
    # Vérifié en reproduisant le clone non récursif.
    nmos = None
    logging.getLogger(__name__).warning(
        "services/nmos absent ou incomplet (%s) — l'API NMOS ne sera pas servie. Si vous "
        "avez cloné sans --recursive : `git submodule update --init services/nmos`. Sinon, "
        "installez le service depuis Réglages → Catalogue.", _e)
from app.testplan import testplan_bp
app.register_blueprint(testplan_bp)

@app.context_processor
def inject_theme():
    """Thème effectif : préférence UTILISATEUR → défaut du système → 'classic'.

    Même cascade que la langue (`i18n.current_lang`). Le setting global `theme` n'est plus
    le thème de tout le monde : c'est le défaut servi à qui n'a rien choisi (et aux pages
    hors session, login compris)."""
    from app import settings as st
    valid = {t["id"] for t in st.THEMES}
    theme = None
    try:
        from app.auth import current_user
        u = current_user()
        if u and u.get("theme") in valid:
            theme = u["theme"]
    except Exception:
        pass
    if theme is None:
        theme = st.get("theme") or "classic"
    if theme not in valid:
        theme = "classic"
    # `languages` voyage avec le thème : le menu utilisateur porte les deux, et
    # chaque page qui l'affiche en aurait sinon besoin dans son propre contexte.
    from app import i18n as _i18n
    return {"theme": theme,
            "theme_defaut": st.get("theme") or "classic",
            "themes": st.THEMES,
            # Page RECETTE : le layout doit savoir s'il affiche l'entrée de menu.
            # Un seul booléen, pas les réglages entiers — exposer tout le jeu à
            # tous les gabarits invite à s'en servir n'importe où.
            "recette_active": str(st.get("testplan_enabled", "0")).strip().lower()
                              not in ("0", "false", "off", ""),
            "languages": _i18n.LANGUAGES}

@app.context_processor
def inject_brand():
    """Identité client (personnalisation) exposée à tous les templates, EN PLUS de la
    marque produit (« Bobi.Studio ») qui reste affichée partout."""
    from app import settings as st
    return {"brand": {
        "system_name": st.get("brand_system_name") or "",
        "org_name":    st.get("brand_org_name") or "",
        "logo_url":    st.get("brand_logo_url") or "",
        "location":    st.get("brand_location") or "",
    }}

@app.context_processor
def inject_version():
    """La version du produit, dans TOUS les gabarits — y compris ceux qui ne passent par aucune
    route métier (login, premier démarrage).

    ★ Elle n'était affichée NULLE PART. `app/version.py` existe et fait autorité, deux routes
    savent la comparer au dernier tag publié — mais aucune page ne la montrait : mesuré le
    2026-09-02, la chaîne « 0.9.5 » n'apparaissait dans aucun rendu. Un exploitant au téléphone
    avec le support ne pouvait pas dire ce qu'il faisait tourner.
    """
    from app.version import VERSION
    return {"app_version": VERSION}

@app.context_processor
def inject_auth():
    """Injecte current_user et helper has_perm() dans tous les templates."""
    from app.auth import current_user, has_perm
    return {"current_user": current_user(), "has_perm": has_perm}

@app.context_processor
def inject_plugins():
    """Expose les sections de nav contribuées par les plugins (rubrique Medias…) et
    les schémas de config déclaratifs (Tier 1, rendus dans la palette)."""
    from app import plugins
    return {"plugin_sections": plugins.sections(),
            "plugin_config_schemas": plugins.config_schemas(),
            "plugin_versions": {t: plugins.versions(t) for t in plugins.REGISTRY},
            "plugin_video_format": {t: plugins.needs_video_format(m)
                                    for t, m in plugins.REGISTRY.items()},
            # Défaut 'docker' — cf. plugins.runtime() : le backend LXC est retiré, un manifeste
            # sans clé `runtime` décrit un type Docker comme tous les autres.
            "plugin_runtimes": {t: (m.get("runtime") or "docker")
                                for t, m in plugins.REGISTRY.items()},
            "plugin_image_kinds": {t: plugins.image_kind(t) for t in plugins.REGISTRY},
            # Capacité de nœud qu'exige le type ('' = aucune) : la palette grise les nœuds qui ne
            # l'ont pas, l'API les refuse (routes.creer). UNE règle, `plugins.required_capability`
            # — la palette en avait sa propre copie (média, gui) et ignorait decklink.
            "plugin_required_caps": {t: plugins.required_capability(t) or ""
                                     for t in plugins.REGISTRY},
            # Profil de ressources DÉCLARÉ (resources.cores/memory/pin/gpu…) : c'est ce que
            # `docker_compute` appliquera au `docker run`. Exposé à la palette de création pour
            # annoncer le coût AVANT de créer. Un type sans bloc `resources` renvoie {} — l'UI doit
            # dire « pool partagé », pas « 0 cœur » (cf. docker_compute.py, repli pool partagé).
            "plugin_resources": {t: (m.get("resources") or {}) for t, m in plugins.REGISTRY.items()},
            # Badge de carte : le libellé passe par le catalogue (clé `type.<id>.badge`, repli sur
            # le manifeste) — sinon la carte d'un conteneur reste étiquetée en français en anglais.
            "plugin_badges": {t: dict(m["badge"],
                                      label=plugins._traduit(f"type.{t}.badge",
                                                             m["badge"].get("label") or t))
                              for t, m in plugins.REGISTRY.items() if m.get("badge")},
            "mxl_plugins_json": plugins.manifest_summary_for_js(),
            "badge_css": plugins.badge_css_vars()}

# Mémoire de l'état précédent par vmid pour ne loguer qu'aux transitions
_prev_pve_status = {}
_fabric_tick = [0]   # throttle de l'auto-trigger du tissu de composition (gated par réglage fabric_auto)

# Monitoring pyramide (P4) : état problème par pyramide → alerte UNIQUEMENT à la transition
# OK→problème (pas de spam ; re-alerte si le problème réapparaît après résolution).
_pyr_alert_state = {}

def _check_pyramide_alerts():
    """Alerte (transition) sur le gaspillage/sous-couverture des pyramides : proxies orphelins
    (produits, lus par personne) et besoins ≥ seuil non couverts (reconcile à relancer)."""
    try:
        from app.metrics import pyramide_overview
        ov = pyramide_overview()
    except Exception as e:
        log.error(f"check pyramide alerts: {e}")
        return
    for pyr in ov.get("pyramides", []):
        vmid = pyr.get("vmid")
        orphans = int(pyr.get("orphans") or 0)
        unmet_q = [u for u in (pyr.get("unmet") or []) if u.get("would_qualify")]
        problem = bool(orphans) or bool(unmet_q)
        if problem and not _pyr_alert_state.get(vmid):
            parts = []
            if orphans:
                parts.append(f"{orphans} proxy(s) orphelin(s) (produits, lus par personne)")
            if unmet_q:
                parts.append(f"{len(unmet_q)} besoin(s) ≥ seuil non couvert(s) — lancer « Optimiser »")
            db_add_alert(f"Pyramide {pyr.get('hostname') or vmid} : " + " ; ".join(parts), "warning")
        _pyr_alert_state[vmid] = problem

# Métriques en POOL (audit B5) : un agent qui traîne ne bloque plus ni les autres conteneurs
# ni le tick suivant. Garde anti-réentrance par vmid (un rafraîchissement encore en vol n'est
# pas redoublé). NB : les caches métriques peuvent donc avoir ~1 tick de retard pour les
# consommateurs du même tick (_check_pyramide_alerts) — sans conséquence (lecture 5 s plus tard).
from concurrent.futures import ThreadPoolExecutor as _TPE
_metrics_pool = _TPE(max_workers=8, thread_name_prefix="metrics")
_metrics_inflight = set()
_metrics_lock = threading.Lock()

def _soumettre_metrics(vmid):
    with _metrics_lock:
        if vmid in _metrics_inflight:
            return
        _metrics_inflight.add(vmid)
    def _run():
        try:
            rafraichir_metrics(vmid)
        except Exception as e:
            log.error(f"Erreur métriques {vmid}: {e}")
        finally:
            with _metrics_lock:
                _metrics_inflight.discard(vmid)
    _metrics_pool.submit(_run)

# Watchdog de durée de tick (audit B5) : un tick > seuil = quelque chose traîne (agent,
# SSH legacy, DB) → alerte à transition, info au retour à la normale.
_TICK_SLOW_S = 30.0
_tick_slow = [False]
_tick_n = [0]

def _watchdog_tick(duree):
    _tick_n[0] += 1
    if _tick_n[0] == 1:
        # The FIRST pass after a start pays for cold caches (every agent, every :8080, the DB):
        # 30-40 s measured on 2026-10-20, and an alert at each of a dozen restarts that evening.
        # It is logged, not alerted; from the second pass on a slow pass is a real slowness.
        if duree > _TICK_SLOW_S:
            log.info(f"surveillance: first pass after start took {duree:.1f} s (cold caches)")
        return
    if duree > _TICK_SLOW_S and not _tick_slow[0]:
        log.warning(f"surveillance : tick lent ({duree:.1f} s)")
        db_add_alert(f"Boucle de surveillance lente ({duree:.0f} s) — un nœud/agent qui "
                     "traîne ? La détection de pannes est retardée d'autant.", "warning")
        _tick_slow[0] = True
    elif duree <= _TICK_SLOW_S and _tick_slow[0]:
        db_add_alert("Boucle de surveillance : durée redevenue normale.", "info")
        _tick_slow[0] = False

_PYR_RECONCILE_S = 120.0      # période de la réconciliation pyramide (idempotente)
_pyr_last = [0.0]             # dernier lancement (liste = mutable depuis la closure)
_pyr_encours = threading.Event()

_RDMA_RECONCILE_S = 30.0      # période de la réconciliation RDMA (idempotente)
_rdma_last = [0.0]
_rdma_encours = threading.Event()


def _rdma_reconcile_periodique():
    """Réconcilie les liens RDMA en tâche de fond.

    ★ POURQUOI CE DÉPORT (incident du 2026-08-08). Ce bloc tournait EN LIGNE dans la boucle de
    surveillance de 5 s, sous le commentaire « quasi gratuit si aucun lien actif ». Il ne l'est
    plus dès qu'il y a des liens EN ÉCHEC : chaque démarrage de target attend son `target-info`
    pendant 25 s, et le parc en comptait 32 bloqués. La boucle qui surveille les conteneurs,
    rafraîchit les métriques et déclenche le tissu se retrouvait bloquée derrière — **tick mesuré
    à 63 s** (le pire jamais relevé ; le record précédent était 41 s), orchestrateur à 154 % de CPU
    et interface qui ne répondait plus, jusqu'à l'arrêt manuel du service.

    C'est exactement le raisonnement déjà écrit deux lignes plus haut pour la PYRAMIDE (« elle
    interroge le :8080 de chaque consommateur → JAMAIS dans cette boucle de 5 s ») et appliqué au
    TISSU (dispatché en threads). Le bloc RDMA était le seul à enfreindre la règle. On copie donc
    le motif éprouvé : thread détaché, jamais deux en vol (`_rdma_encours`), période bornée.

    Conséquence assumée : les liens sont réconciliés au plus toutes les `_RDMA_RECONCILE_S`, au
    lieu de « à chaque tick quand la passe précédente a fini ». C'est plus lent SUR LE PAPIER et
    plus rapide EN VRAI — une passe qui bloquait 60 s ne réconciliait rien de plus, elle empêchait
    juste le reste de tourner."""
    import time as _t
    if _rdma_encours.is_set() or (_t.monotonic() - _rdma_last[0]) < _RDMA_RECONCILE_S:
        return
    _rdma_last[0] = _t.monotonic()
    _rdma_encours.set()

    def _run():
        try:
            from services import rdma
            # Marque 'error' + alerte (transition) les liens dont un conteneur target/initiator
            # n'est plus up.
            rdma.verifier_liens()
            # Liens dont une extrémité a été supprimée : ils ne peuvent PAS aboutir et leurs
            # retentatives noient le journal. Purge avant la réconciliation, pour ne pas les
            # recompter comme du travail à faire.
            rdma.purger_liens_orphelins()
            # Pendant du précédent : liens dont le NŒUD existe toujours mais dont plus AUCUN
            # conteneur ne lit le flux. Le teardown événementiel (release_cable_link) ne couvre
            # que le décâblage et la destruction ; un consommateur déplacé ou reconfiguré autrement
            # laissait ses liens à vie. Relevé le 2026-08-07 : 86 liens pour ~21 nécessaires.
            # Passe AVANT reconcilier_cables, qui recrée ce qui manque : les deux prédicats sont
            # le même (le câblage dérivé), donc ils ne peuvent pas se contredire.
            rdma.purger_liens_sans_consommateur()
            # Conteneurs de réplication dont le lien n'existe plus (vus orphelins deux passes de
            # suite, à 10 min d'écart) : un orphelin actif tient un port et une connexion RDMA.
            rdma.ramasser_orphelins_periodique()
            # Câble inter-nœud sans lien de réplication : on le provisionne. `_apply_wire` le fait
            # déjà à la pose, mais tous les câbles ne passent pas par lui (composeur multiview,
            # restauration de snapshot, câblages antérieurs à la fonctionnalité) — ceux-là
            # n'obtenaient rien et le flux n'arrivait jamais.
            rdma.reconcilier_cables()
            # Flux LUS mais plus ÉCRITS. Rien à voir avec l'état des liens : un flux MXL survit à
            # la mort de son producteur et continue de servir ses lecteurs (tête collée à la grille
            # TAI, cadence nominale, anneau périmé rejoué). Passe APRÈS la réconciliation, pour ne
            # pas juger un flux que la passe est justement en train de rétablir.
            rdma.verifier_fraicheur_flux()
            rdma.echantillonner_stats_all()
        except Exception as _e:
            log.error(f"Erreur vérification liens RDMA: {_e}")
        finally:
            _rdma_encours.clear()

    threading.Thread(target=_run, daemon=True, name="rdma-reconcile").start()


def _pyramide_reconcile_periodique():
    """Réconcilie les tailles de pyramide de tous les nœuds qui en portent une, en tâche de fond.

    Le travail est déporté dans un thread parce qu'il interroge le `:8080` de chaque consommateur
    (1 s de timeout chacun) : inline, il bloquerait la boucle de surveillance et retarderait la
    détection des conteneurs tombés. `_pyr_encours` garantit qu'il n'y en a jamais deux en vol —
    sur un parc lent, deux passes concurrentes se disputeraient les mêmes hot-applies."""
    import time as _t
    if _pyr_encours.is_set() or (_t.monotonic() - _pyr_last[0]) < _PYR_RECONCILE_S:
        return
    _pyr_last[0] = _t.monotonic()
    _pyr_encours.set()

    def _run():
        try:
            import json as _json
            from app.deploy import reconcile_pyramide_sizes
            from app.database import db_get_containers
            noeuds = sorted({c.get("node_id") for c in db_get_containers()
                             if c.get("node_id") is not None
                             and (_json.loads(c.get("deploy_config") or "{}") or {}).get("type")
                             == "pyramide"})
            for n in noeuds:
                try:
                    _ch = (reconcile_pyramide_sizes(n) or {}).get("changed") or []
                    if _ch:
                        log.info("réconciliation pyramide (périodique) nœud %s : %s", n, _ch)
                except Exception as _e:
                    log.warning("réconciliation pyramide nœud %s : %s", n, _e)
        except Exception as _e:
            log.warning("réconciliation pyramide périodique : %s", _e)
        finally:
            _pyr_encours.clear()

    threading.Thread(target=_run, daemon=True).start()


def surveillance():
    while True:
        _t0 = time.monotonic()
        _tick_ok = True     # liveness: the beat is withheld when the tick could not do its work
        # db_get_containers() sous garde : une seule OperationalError (DB busy) hors try
        # tuait le thread pour toujours (plus de surveillance/métriques/backup, sans alerte).
        try:
            containers = db_get_containers()
        except Exception as e:
            log.error(f"Erreur surveillance (lecture containers): {e}")
            containers = []
            _tick_ok = False
        # Inventaire docker PAR NŒUD, en parallèle (audit B5) : un appel agent par nœud
        # remplace un `docker inspect` par conteneur — un nœud lent n'aveugle plus la boucle.
        from app import fleet_status
        try:
            _states, _unreach, _sans_agent = fleet_status.poll_nodes()
        except Exception as e:
            log.error(f"Erreur inventaire flotte: {e}")
            _states, _unreach, _sans_agent = {}, set(), set()
            _tick_ok = False
        # NŒUD TOMBÉ : `_unreach` était calculé à chaque tour et JETÉ — il ne servait qu'à
        # empêcher les transitions de conteneurs. Rien n'écrivait jamais `nodes.status="down"`
        # (la seule fonction qui le fait, node_driver.refresh, n'a aucun appelant), donc rien
        # ne signalait un nœud mort et `_eligible()` continuait de lui envoyer des déploiements.
        try:
            _noeuds_ko = fleet_status.evaluer_noeuds(_states, _unreach)
        except Exception as e:
            log.error(f"Erreur évaluation des nœuds: {e}")
            _noeuds_ko = {}
        for c in containers:
            vmid = c["vmid"]
            try:
                # Full-Docker : liveness via l'inventaire par-nœud (repli docker inspect pour
                # un nœud sans agent), et PAS de redemarrer_container automatique (--rm → un
                # exited est supprimé ; auto-restart = restart-storm). Alerte à la transition.
                st = fleet_status.status_of(_states, _unreach, _sans_agent, c)
                if st is None:
                    # Nœud injoignable. Ne PAS fabriquer un « stopped » (un timeout d'agent n'en
                    # est pas un) — mais ne pas laisser croire que tout va bien non plus : ce
                    # `continue` sautait aussi `_soumettre_metrics`, donc toute la machinerie
                    # `unreachable` de metrics, et le conteneur restait affiché `running` avec
                    # sa dernière cadence, indéfiniment. On dit ce qu'on sait : rien.
                    fleet_status.marquer_absent(c, _noeuds_ko)
                    continue
                fleet_status.oublier_absent(vmid)
                if st == "fallback":  # nœud legacy sans agent → chemin historique par-vmid
                    from app import docker_driver
                    st = docker_driver.status_docker(vmid)
                if st != "running" and c.get("desired_state") == "awaiting_driver":
                    continue    # jamais lancé, il attend son pilote hôte : « stopped » serait faux
                db_update_status(vmid, "running" if st == "running" else "stopped")
                prev = _prev_pve_status.get(vmid)
                if st == "running":
                    if prev is not None and prev != "running":
                        threading.Thread(target=rewire_on_restart, args=(vmid,), daemon=True).start()
                    _soumettre_metrics(vmid)
                elif prev == "running":
                    db_add_alert(f"Conteneur Docker {vmid} arrêté ({st}) — "
                                 "relancer depuis l'UI si besoin", "warning")
                _prev_pve_status[vmid] = "running" if st == "running" else "stopped"
            except Exception as e:
                log.error(f"Erreur surveillance {vmid}: {e}")
        # Réconciliation DB↔réalité (audit B2) : disparus (desired running absents de docker ps)
        # + orphelins (bobi-* inconnus de la DB). Nœuds injoignables exclus (pas de faux positifs).
        try:
            fleet_status.reconcile(_states, _unreach)
            liveness.beat("surveillance.fleet-reconcile")
        except Exception as e:
            log.error(f"Erreur réconciliation flotte: {e}")
        # Alertes pyramide (gaspillage / sous-couverture) — lit les caches fraîchement rafraîchis.
        try:
            _check_pyramide_alerts()
        except Exception as e:
            log.error(f"Erreur alertes pyramide: {e}")
        # Bande passante mémoire par nœud (canary memcpy, throttlé ~60 s) — le compositing est
        # memory-bandwidth bound ; alerte par transition quand le bus RAM sature.
        try:
            from app import membw
            membw.sample_all()
            liveness.beat("surveillance.membw")
        except Exception as e:
            log.error(f"Erreur mesure bande passante mémoire: {e}")
        # Télémétrie GPU par nœud (NVIDIA : util/VRAM + échange PCIe RAM↔GPU, throttlé ~5 s) —
        # le compositing accéléré est borné par le transfert PCIe ; fusionnée dans node_health.
        try:
            from app import gpu
            gpu.sample_all()
            liveness.beat("surveillance.gpu")
        except Exception as e:
            log.error(f"Erreur télémétrie GPU: {e}")
        # Santé matérielle des nœuds + contrôleur (CPU/RAM/disque/versions, throttlé ~5 s) —
        # remplace la console Proxmox sur les nœuds sans hyperviseur. Fusionne membw + gpu (ci-dessus).
        try:
            from app import node_health
            node_health.sample_all()
            liveness.beat("surveillance.node-health")
        except Exception as e:
            log.error(f"Erreur santé nœuds: {e}")
        # Horloges du cluster : relevé throttlé (~20 s) qui alimente l'historique de la page
        # Réglages → Réseau → Horloges. Sans ce tick, la courbe ne se remplirait que pendant qu'un
        # opérateur regarde la page — donc jamais quand ça compte, et l'écart d'un nœud qui part à
        # la dérive n'aurait aucune trace.
        try:
            from app import clocks
            clocks.etat()
            liveness.beat("surveillance.clocks")
        except Exception as e:
            log.error(f"Erreur horloges: {e}")
        # Réconciliation du pinning MOTEUR : le cpuset réellement posé (docker inspect) fait foi et
        # est réenregistré dans core_pool + retiré du pool de calcul (throttlé 60 s/nœud, lecture
        # seule côté nœud). Sans ça, une dérive née d'un changement de réglage reste invisible.
        try:
            from app import docker_driver as _dd
            from app.database import db_get_nodes as _dgn2
            from app import core_pool as _cp
            for _n in _dgn2():
                # En THREAD : un `docker inspect` sur un nœud qui traîne ne doit pas allonger le tick.
                threading.Thread(target=_dd.reconcile_engine_pinning, args=(_n["id"],),
                                 daemon=True).start()
                # Dérive de DIMENSIONNEMENT du moteur (lcores/quota/format/cap de files) : l'env est
                # figé au `docker run`, un réglage changé ensuite ne s'applique qu'au redéploiement.
                # Lecture seule + throttlé 300 s/nœud ; signale, ne coupe rien.
                threading.Thread(target=_dd.reconcile_engine_sizing, args=(_n["id"],),
                                 daemon=True).start()
                _cp.verifier_capacite(_n["id"])   # sur-souscription du pool → alerte à la transition
        except Exception as e:
            log.error(f"Erreur réconciliation pinning moteur: {e}")
        # CONSTAT du placement RÉEL (cf. app/placement.py) : le pendant de tout ce qui précède.
        # `core_pool` CALCULE un placement, `reconcile_engine_pinning` recale la base sur le cpuset
        # posé — mais rien ne regardait ce que le NŒUD en fait. C'est ainsi qu'un moteur pinné sur
        # 16 cœurs dont 15 ISOLÉS a tourné avec 274 threads sur un seul cœur sans qu'aucune alarme
        # ne s'en émeuve (dl360-1, 2026-08-01). En THREAD (sonde = un exec par nœud) et throttlé à
        # 120 s côté module : lecture seule, ne déplace rien, alerte à la transition.
        try:
            from app import placement as _pl
            threading.Thread(target=_pl.verifier_tous, daemon=True).start()
        except Exception as e:
            log.error(f"Erreur constat de placement CPU: {e}")
        # Coût CPU MESURÉ par type (cf. app/cpu_profiles.py) : accumule ce que l'agent remonte déjà
        # dans `containers.cpu_percent`. Sans cette accumulation, le seul chiffre disponible pour
        # dimensionner reste le `resources.cores` du manifeste, que rien ne confronte à la réalité.
        # Auto-throttlé à 60 s, aucune I/O réseau, aucune alerte : il OBSERVE.
        try:
            from app import cpu_profiles as _cprof
            _cprof.echantillonner()
        except Exception as e:
            log.error(f"Erreur profils CPU par type: {e}")
        # Pression CPU (PSI) par nœud ET par conteneur (throttlé ~10 s) — LE détecteur de famine :
        # un cpu_pct « au vert » (moyenne sur 48 cœurs) noie une famine confinée aux 5 cœurs du pool
        # de calcul. PSI mesure le temps passé BLOQUÉ en attente de CPU → alerte par transition.
        try:
            from app import cpu_pressure
            cpu_pressure.sample_all()
            liveness.beat("surveillance.cpu-pressure")
        except Exception as e:
            log.error(f"Erreur pression CPU (PSI): {e}")
        # Épisodes de cadence : purge des conteneurs disparus (auto-throttlée à 5 min côté metrics).
        # Un vmid recyclé qui hériterait d'un épisode « déjà alerté » resterait SILENCIEUX sur sa
        # propre sous-cadence — cf. metrics.purger_episodes_cadence.
        try:
            from app import metrics as _mx
            _mx.purger_episodes_cadence()
            # Slots « signal » déclarés instables : lever le silence de ceux qui se sont stabilisés
            # (un silence qui ne se lève jamais est une alarme perdue, pas une alarme calme).
            _mx._signal_purger_mutes()
        except Exception as e:
            log.error(f"Erreur purge épisodes cadence/signal: {e}")
        # Sonde ST 2110 (probe_2110) : moteur d'événements longue durée — poll :8080 des sondes
        # (+ receivers 2110_io surveillés) → seuils → probe_events + alertes (throttlé ~5 s).
        # No-op tant qu'aucune sonde n'est déployée ni aucun signal marqué surveillé.
        try:
            from app import probe_monitor
            probe_monitor.sample_all()
            liveness.beat("surveillance.probe-monitor")
        except Exception as e:
            log.error(f"Erreur sonde 2110 (monitoring): {e}")
        # Occupation des JOURNAUX (throttlé 5 min) : place disque restante, et surtout écart entre
        # ce qu'occupent les journaux et ce que les réglages de rotation PROMETTENT. Personne ne
        # surveillait ça : un `bobistudio.log` de 291 Mo et 3,7 Go d'archives figées au 11 juillet
        # ont vécu des semaines sans un mot, alors qu'un journal non tourné a déjà tué un nœud.
        try:
            logsetup.verifier()
        except Exception as e:
            log.error(f"Erreur contrôle d'occupation des journaux: {e}")
        # Liens RDMA (service mxl-fabrics) : DÉPORTÉ dans un thread — cf. _rdma_reconcile_periodique.
        try:
            _rdma_reconcile_periodique()
        except Exception as e:
            log.error(f"Erreur vérification liens RDMA: {e}")
        # Télémétrie nœud/contrôleur vers les murs qui l'AFFICHENT (%cpu_noeud%, %cpu_orch%…).
        # Un conteneur ne voit que son cgroup : sans cette poussée, ces variables resteraient à
        # « — ». Filtrée sur les murs concernés, donc gratuite pour un parc qui ne s'en sert pas.
        try:
            from app.deploy import pousser_telemetrie
            pousser_telemetrie()
        except Exception as e:
            log.error(f"Erreur poussée de télémétrie : {e}")
        # Tailles de la pyramide : réconciliation PÉRIODIQUE. Jusqu'ici elle n'était déclenchée que
        # par un ÉVÉNEMENT (déploiement, câblage, route manuelle) — une pyramide dont rien ne bouge
        # restait donc inerte indéfiniment, alors que la demande, elle, change sans événement : un
        # mur redimensionne ses fenêtres à chaud, un consommateur arrive sur un autre nœud, un lien
        # de réplication s'établit enfin. Idempotente (no-op si rien ne change) mais elle interroge
        # le :8080 de chaque consommateur → JAMAIS dans cette boucle de 5 s : un thread détaché,
        # au plus un à la fois, toutes les _PYR_RECONCILE_S.
        try:
            _pyramide_reconcile_periodique()
        except Exception as e:
            log.error(f"Erreur réconciliation périodique pyramide: {e}")
        # Sauvegarde quotidienne de la DB (vérif quasi gratuite ; ne tourne qu'1×/jour).
        try:
            backup.maybe_daily_backup()
            liveness.beat("surveillance.backup-check")
        except Exception as e:
            log.error(f"Erreur backup quotidien: {e}")
        # Auto-trigger du tissu de composition (gated par réglage `fabric_auto` ; throttlé ~30 s).
        # reconcile_fabric_node court-circuite immédiatement si le réglage est off → quasi gratuit.
        try:
            _fabric_tick[0] += 1
            if _fabric_tick[0] % 6 == 0:
                from app.deploy import reconcile_fabric_node
                from app.database import db_get_nodes
                for _n in db_get_nodes():
                    threading.Thread(target=reconcile_fabric_node, args=(_n["id"],), daemon=True).start()
        except Exception as e:
            log.error(f"Erreur auto-trigger fabric: {e}")
        # `_watchdog_tick` writes an alert: a locked base raised here, OUTSIDE any try, and ended
        # this thread for good — no supervision, no metrics, no backup, and no word about it.
        try:
            _watchdog_tick(time.monotonic() - _t0)
            if _tick_ok:
                liveness.beat("surveillance")    # after the work, never before
        except Exception as e:
            liveness.fail("surveillance", log, e)
        liveness.watch_watchdog()                # mutual watch: never raises
        time.sleep(CHECK_INTERVAL)

def _start_emberplus():
    """Démarre Ember+ si activé en settings."""
    try:
        from services import emberplus
        enabled = db_get_setting("emberplus_enabled", False)
        port = int(db_get_setting("emberplus_port", 9000) or 9000)
        if enabled:
            emberplus.start(port)
            log.info(f"Ember+ activé sur le port {port}")
        else:
            log.info("Ember+ désactivé (settings)")
    except Exception as e:
        log.error(f"Erreur démarrage Ember+ : {e}")

def _start_atem():
    """Démarre l'émulateur switcher ATEM si activé en settings."""
    try:
        from services import panel_atem as atem
        enabled = db_get_setting("atem_enabled", False)
        port = int(db_get_setting("atem_port", 9910) or 9910)
        if enabled:
            atem.start(port)
            log.info(f"ATEM émulateur activé sur UDP {port}")
        else:
            log.info("ATEM émulateur désactivé (settings)")
    except Exception as e:
        log.error(f"Erreur démarrage ATEM : {e}")

def _start_skaarhoj():
    """Connecte les panels Skaarhoj activés au boot. Migration depuis l'ancien schéma."""
    try:
        from services import panel_skaarhoj as skaarhoj
        from app.database import db_get_setting, db_set_setting
        import uuid as _uuid

        # Migration : ancien schéma scalaire → presets + panels
        old_mapping = db_get_setting("skaarhoj_mapping")
        old_ip      = db_get_setting("skaarhoj_ip", "") or ""
        presets     = db_get_setting("skaarhoj_presets", []) or []
        panels      = db_get_setting("skaarhoj_panels",  []) or []
        if old_mapping and not presets:
            preset_id = str(_uuid.uuid4())
            if isinstance(old_mapping, str):
                import json as _j
                try: old_mapping = _j.loads(old_mapping)
                except Exception: old_mapping = {}
            presets = [{
                "id": preset_id, "name": "Mapping par défaut",
                "mode": old_mapping.get("mode", "mixer"),
                "container_vmid": old_mapping.get("container_vmid"),
                "buttons": old_mapping.get("buttons", [None]*6),
            }]
            db_set_setting("skaarhoj_presets", presets)
            if old_ip and not panels:
                panel_id = str(_uuid.uuid4())
                panels = [{"id": panel_id, "label": "Panel (migré)", "ip": old_ip,
                           "port": int(db_get_setting("skaarhoj_port", 9923) or 9923),
                           "enabled": True, "preset_id": preset_id}]
                db_set_setting("skaarhoj_panels", panels)
            log.info("Skaarhoj: migration ancien schéma → presets/panels effectuée")

        enabled = db_get_setting("skaarhoj_enabled", False)
        if not enabled:
            log.info("Skaarhoj: désactivé (settings)")
            return

        for panel in panels:
            if panel.get("enabled") and panel.get("ip"):
                skaarhoj.connect_panel(panel["id"], panel["ip"],
                                       panel.get("port", 9923), panel.get("preset_id"))
                log.info(f"Skaarhoj: panel {panel.get('label')} → {panel['ip']}:{panel.get('port',9923)}")
    except Exception as e:
        log.error(f"Erreur démarrage Skaarhoj : {e}")

def _start_control_surface():
    """Surfaces de contrôle de la console audio (services/panel_audio) — contrôleur ACTIF seul :
    deux contrôleurs pilotant la même surface se disputeraient ses moteurs. `start()` re-vérifie
    `ha.is_active()` et le réglage `control_surface_enabled`."""
    try:
        from services import panel_audio as control_surface
        control_surface.start()
    except ImportError:
        log.info("ControlSurface: service not installed")
    except Exception as e:
        log.error(f"ControlSurface: start failed: {e}")

def _start_panel_dyvi():
    """EVS Dyvi panel (services/panel_dyvi): PM emulator on TCP 3456 — active controller only, two
    controllers would fight over the same panel. `start()` re-checks `ha.is_active()` and
    `panel_dyvi_enabled`."""
    try:
        from services import panel_dyvi
        panel_dyvi.start()
    except ImportError:
        log.info("PanelDyvi: service not installed")
    except Exception as e:
        log.error(f"PanelDyvi: start failed: {e}")

def _start_nmos():
    """Démarre NMOS si activé en settings."""
    try:
        from services import nmos
        enabled = db_get_setting("nmos_enabled", False)
        registry = db_get_setting("nmos_registry_url", "")
        if enabled:
            nmos.start(registry)
            log.info(f"NMOS activé (registry={registry or 'aucun, mode API-only'})")
            # DÉCOUVERTE du registre de l'installation d'accueil (IS-04, DNS-SD). Sans elle, il
            # faut saisir l'URL à la main : un Node qui ne sait pas trouver le registre de la
            # salle où on le branche ne peut pas « apparaître ». Le réglage explicite ci-dessus
            # gagne toujours — la boucle ne cherche que s'il est vide.
            try:
                from services.nmos import decouverte as _dec
                _dec.demarrer()
            except Exception as e:
                log.error(f"NMOS : découverte de registre non démarrée : {e}")
            # Supervision des appareils TIERS : une session IS-12 par pair du registre, dont les
            # changements de statut BCP-008 deviennent des alertes chez nous. Fermé par défaut, et
            # DIFFÉRÉ : les pairs s'enregistrent après notre démarrage, donc ouvrir les sessions
            # tout de suite ne trouverait personne.
            def _tiers():
                import time as _t
                _t.sleep(20)
                try:
                    from services.nmos import supervision_tiers as _sup
                    n = _sup.demarrer()
                    if n:
                        log.info("Supervision BCP-008 des tiers : %d session(s)", n)
                except Exception as _e:
                    log.warning("Supervision BCP-008 des tiers : %s", _e)
            threading.Thread(target=_tiers, daemon=True, name="nmos-tiers-start").start()
            # Transport WebSocket d'IS-07 (tally poussé). Fermé par défaut ; même motif de port
            # dédié qu'IS-12 — Waitress ne sait pas faire l'upgrade WebSocket.
            try:
                from services.nmos import is07 as _i7
                if _i7.demarrer():
                    log.info("IS-07 : transport WebSocket démarré (%s)", _i7.href())
            except Exception as _e:
                log.warning("IS-07 : transport WebSocket non démarré (%s)", _e)
        else:
            log.info("NMOS désactivé (settings)")
    except Exception as e:
        log.error(f"Erreur démarrage NMOS : {e}")

def _start_tsl():
    """Démarre le service TSL 5.0 centralisé (multi-connexions depuis DB)."""
    try:
        from services import tsl
        tsl.start_all()
        log.info("TSL: service démarré (connexions depuis DB)")
    except Exception as e:
        log.error(f"Erreur démarrage TSL : {e}")

def _start_sap():
    """Démarre l'annonce/découverte SAP-SDP (RFC 2974) si activée en réglages.

    Après NMOS : l'annonce diffuse le transportfile IS-05 de nos senders, donc le registre
    doit être bâti. Un démarrage anticipé ne casserait rien (le premier cycle réessaie
    30 s plus tard) mais laisserait une alerte « SDP indisponible » au boot, à chaque boot."""
    try:
        from services import sap
        sap.start_all()
    except Exception as e:
        log.error(f"Erreur démarrage SAP : {e}")

def _start_snmp():
    """Démarre l'agent SNMPv3 si activé en réglages.

    ★ Appelé UNIQUEMENT depuis la branche `ha.is_active()` — comme NMOS et SAP, et pour une
    raison plus dure encore : les deux contrôleurs d'une paire partagent le même engine ID (il
    suit la VIP, il est en base, donc répliqué). Deux agents à l'écoute sur la même adresse se
    présenteraient à l'NMS comme un agent qui redémarre en boucle, invalidant les clés USM
    localisées à chaque bascule. `snmp.start()` re-vérifie `is_active()` de son côté : la garde
    est doublée à dessein, c'est le piège principal du chantier (docs/chantiers/SNMP.md §1.2)."""
    try:
        from services import snmp
        snmp.start()
    except Exception as e:
        log.error(f"Erreur démarrage SNMP : {e}")

def _start_triggers():
    """Démarre le poller des déclencheurs permanents (project_triggers, docs/reference/PROJETS.md §7)."""
    try:
        from app import macros as _macros
        _macros.start_triggers()
        log.info("Déclencheurs : poller démarré (project_triggers)")
    except Exception as e:
        log.error(f"Erreur démarrage déclencheurs : {e}")

# Plafond de corps de requête de Waitress (défaut 1 Gio). Doit rester AU-DESSUS de toute limite de route :
# la plus haute aujourd'hui est le dépôt d'archive de pilote hôte (2 Gio, app/routes/host_drivers.py) ; les
# envois de médias passent par morceaux (media_upload_api) et ne sont pas concernés.
#
# ★ CE PLAFOND NE PARLE QUE DES AUTRES PLAFONDS (2026-11-13). Il a été monté de 1 à 4 Gio le
#   2026-10-27 parce qu'il refusait l'archive Desktop Video — refus exact, conclusion fausse : la
#   comparaison s'est faite entre limites déclarées, jamais avec l'ENDROIT où les octets atterrissent.
#   Waitress ne diffuse pas : au-delà de 512 Kio il écrit le corps ENTIER dans TMPDIR avant d'appeler
#   l'application. Sur une Debian standard, TMPDIR est /tmp, un tmpfs — de la RAM. Mesuré le
#   2026-11-13 sur une installation d'essai : 3,8 Gio de RAM, /tmp en tmpfs de 2 Gio, ce plafond à
#   4 Gio. La même archive (2,09 Go) a donc été acceptée par toutes les limites, a rempli le tmpfs
#   à 38 Mo de la fin, et a laissé son tampon ouvert : /tmp est resté plein et TOUTE requête avec un
#   corps a échoué ensuite — y compris l'import d'un plugin, qui n'a aucun rapport. L'opérateur a vu
#   « HTTP 500 » sur un écran sans lien avec son téléversement.
#   D'où `app/spool.py` : l'espace de transit est CHOISI (durable, mesuré), et ce plafond y est borné.
_WAITRESS_BODY_MAX = 4 << 30
# Fils de service de Waitress. Chaque flux long (SSE du relais d'état, journal de déploiement,
# lecture de média) en occupe UN pendant toute sa durée — cf. Monitoring → Connexions.
_WAITRESS_THREADS = 16


def _durcir_waitress_accept():
    """Durcit Waitress contre Errno 24 (EMFILE) / Errno 23 (ENFILE) sur accept() (incident
    2026-07-11) : par défaut, `BaseWSGIServer.handle_accept` logue un traceback complet à
    CHAQUE échec d'accept() SANS AUCUN backoff. Tant que la limite de fds reste franchie, le
    socket d'écoute reste « readable » (select()/poll() retourne immédiatement) → boucle serrée
    qui loggue en tempête (~1,7 Mo/s mesurés, 2,3 Go en 10 min) et rend le service inutilisable —
    c'est la boucle de log qui a tué le service, pas la limite de fds elle-même (déjà relevée à
    65536 par le drop-in systemd LimitNOFILE, mitigation conservée).
    On monkeypatche uniquement `BaseWSGIServer.accept` (n'affecte pas les autres dispatchers
    wasyncore, ex. les channels de connexion) : sur EMFILE/ENFILE on absorbe l'erreur (retour
    None, déjà le contrat de `accept()` pour EWOULDBLOCK/ECONNABORTED/EAGAIN), on dort 200 ms
    pour laisser le temps aux fds de se libérer, et on logue au plus 1 warning / 5 s (pas de
    traceback complet). Les autres OSError (adresse bogus, pair déjà fermé — cf. commentaire
    waitress) gardent le comportement d'origine (log + continue, cas rares/bénins)."""
    import errno as _errno
    from waitress.server import BaseWSGIServer

    _orig_accept = BaseWSGIServer.accept
    _etat = {"dernier_log": 0.0}

    def _accept_avec_backoff(self):
        try:
            return _orig_accept(self)
        except OSError as e:
            if e.errno in (_errno.EMFILE, _errno.ENFILE):
                maintenant = time.monotonic()
                if maintenant - _etat["dernier_log"] > 5.0:
                    log.error(f"accept() saturé (fds épuisés, {e}) — backoff 200 ms appliqué "
                              "(prochain log dans 5 s max, pas de tempête de tracebacks)")
                    _etat["dernier_log"] = maintenant
                time.sleep(0.2)
                return None
            raise

    BaseWSGIServer.accept = _accept_avec_backoff
    log.info("Waitress durci : backoff+throttle de log sur accept() EMFILE/ENFILE (Errno 24/23).")

if __name__ == "__main__":
    init_db()
    # Fuseau horaire du système AVANT tout le reste : le logging Python rend l'heure locale via
    # time.localtime, donc TZ doit être posé avant la première ligne de journal, sinon les premières
    # entrées du démarrage seraient dans un autre fuseau que les suivantes.
    from app import settings as _settings_tz
    _tz_applied = _settings_tz.apply_timezone()
    if _tz_applied:
        log.info("Fuseau horaire du système : %s (réglage `timezone`).", _tz_applied)
    # One SMTP server for the whole product (app/mail.py): the alerting service's former server
    # is copied into the core settings once, when those are empty.
    try:
        from app import mail as _mail
        _mail.migrate_from_alerting()
    except Exception as e:
        log.error("mail: server migration from the alerting service failed: %s", e)
    # B3-2a : rôle de contrôle (paire HA). Seul un contrôleur `active` PILOTE (surveillance des
    # nœuds, services NMOS/Ember+/ATEM/TSL/Skaarhoj, sampler PTP, backup quotidien). Un `standby`
    # boote passif — uniquement l'app Flask (UI lecture seule) — pour éviter le split-brain (deux
    # NMOS qui annoncent les mêmes ressources, deux loops qui redémarrent les conteneurs, etc.).
    from app import ha as _ha
    # Marqueur de contrôleur (`bobi://controller/`, cf. app/ca.py) posé AVANT tout appel sortant,
    # dans les deux rôles : les agents-nœuds ≥ 0.23.0 vérifient le RÔLE du certificat client, et
    # un certificat d'avant le 2026-10-10 n'en porte pas. Même clé : rien ne change pour les autres.
    # L'IP virtuelle HA y est inscrite au même moment (cf. app/vip.py:synchroniser_certificat).
    try:
        from app import vip as _vip_c
        if _vip_c.synchroniser_certificat():
            log.warning("mTLS : certificat du contrôleur ré-émis (marqueur de rôle / IP virtuelle)")
    except Exception as e:
        log.error("mTLS : mise à jour du certificat du contrôleur impossible : %s", e)
    # Liveness of the background loops (app/liveness.py): the role decides which loops are
    # EXPECTED, and the watchdog runs in both roles. Started before the loops it watches.
    liveness.set_role("active" if _ha.is_active() else "standby")
    liveness.start_watchdog()
    # Split orchestrator (app/monitor_process.py): with BOBI_PROCESS_ROLE=web, the monitoring
    # loops run in the monitor process and must not start here as well.
    from app import live_state as _live_state
    _monitor_here = _live_state.role() != "web"
    if not _monitor_here:
        # Pokes raised by the monitor process (configuration writes, tally signals) reach the
        # live topics, which run here.
        from app import live_topics as _live_topics
        _live_state.start_poke_listener(_live_topics.poke)
    if _ha.is_active():
        # mTLS : la CA interne est auto-initialisée au 1er boot du contrôleur ACTIF (install neuve).
        # Idempotent (no-op si déjà présente). Le standby ne génère PAS de CA (il reçoit celle de
        # l'actif à l'appairage, cf. app/ha_appairage.py) — deux CA divergentes casseraient la confiance.
        # Une fois la CA présente, ca_available()=True active le mTLS : conteneurs recréés en HTTPS,
        # nœuds migrés à chaud via /api/nodes/<id>/tls/rotate.
        try:
            from app import ca as _ca
            if _ca.ensure_ca():
                log.warning("mTLS: CA interne auto-initialisée (%s) — plan de contrôle en HTTPS",
                            _ca.paths()["ca_cert"])
        except Exception as e:
            log.error(f"mTLS: auto-init CA échouée : {e}")
        if _monitor_here:
            threading.Thread(target=surveillance, daemon=True).start()
        # Échéance des certificats du plan de contrôle : alertes à J-30, J-10, puis en continu
        # à partir de J-5 (cf. app/cert_expiry.py). Sans elle, la flotte s'arrêtait sans prévenir.
        try:
            from app import cert_expiry as _cert_expiry
            _cert_expiry.demarrer()
        except Exception as e:
            log.error("échéance des certificats : surveillance non démarrée (%s)", e)
        # Veille des mises à jour publiées (GitHub) : prévient les administrateurs, n'installe
        # jamais (cf. app/update_watch.py). Réglable et désactivable dans Réglages → Mises à jour.
        try:
            from app import update_watch as _update_watch
            _update_watch.start()
        except Exception as e:
            log.error("update watch not started (%s)", e)
        # Backfill au boot (durcissement A) : provisionne les moteurs 2110_io manquants sur les nœuds
        # qui ont déjà un port média 2110 configuré. Best-effort, différé (laisse le 1er tick de
        # surveillance + les agents-nœuds remonter avant de tenter creer/deploy). Sous is_active() → un
        # standby ne provisionne rien.
        def _boot_backfill_engines():
            time.sleep(45)
            try:
                from app import docker_driver as _dd
                _dd.backfill_node_engines()
            except Exception as e:
                log.error(f"Backfill moteurs 2110_io au boot : {e}")
        threading.Thread(target=_boot_backfill_engines, daemon=True).start()
        # Single-node install whose WebRTC gateway is still missing (service on, image present):
        # deploy it, there is no node to choose (services/webrtc_gateway `auto_deploy`). Deferred
        # like the engines backfill, for the node agent to answer first.
        def _boot_webrtc_gateway():
            time.sleep(60)
            try:
                from app import core_plugins as _cp
                _wg = (_cp._entry("webrtc_gateway") or {}).get("module")
                if _wg is not None and hasattr(_wg, "auto_deploy"):
                    _wg.auto_deploy("boot")
            except Exception as e:
                log.error("webrtc gateway auto-deploy at boot: %s", e)
        threading.Thread(target=_boot_webrtc_gateway, daemon=True, name="webrtc-auto-boot").start()
        # Plugins a node capability requires and that are still missing (io2110 → 2110_io, from the
        # catalogue): a catch-up for an enrolment made while the catalogue was out of reach.
        def _boot_plugin_autoinstall():
            time.sleep(90)
            try:
                from app import plugin_autoinstall as _pa
                _pa.ensure("boot")
            except Exception as e:
                log.error("plugin auto-install at boot: %s", e)
        threading.Thread(target=_boot_plugin_autoinstall, daemon=True, name="plugin-autoinstall-boot").start()
        # Internal image registry (app/registry.py): reconciled at boot — this is also how a promoted
        # standby takes over (promotion restarts the orchestrator). Then its storage is watched like
        # a node's disks. The standby reconciles too, in its branch below.
        def _boot_registry():
            try:
                from app import registry as _reg
                ok, msg = _reg.reconcile(force=True)
                (log.info if ok else log.error)("image registry at boot: %s", msg)
                _reg.watch_storage()
            except Exception as e:
                log.error("image registry at boot: %s", e)
        threading.Thread(target=_boot_registry, daemon=True, name="registry-boot").start()
        from app import monitor as _monitor
        _monitor.start_reaper()
        # On-air state of the running projects that asked for a periodic capture (off by default).
        from app import project_onair as _onair
        _onair.start_sampler()
        # Ferme de transcodage : le répartiteur confie les jobs de la file centrale aux
        # transcoders inscrits. Contrôleur ACTIF seul : deux répartiteurs confieraient deux fois.
        from app import transcode_farm as _farm
        _farm.start()
        # États d'autres conteneurs affichés sur les murs (%state:<emplacement>.<état>%) : lus ici,
        # poussés au multiview. Contrôleur ACTIF seul, comme les autres boucles de ce bloc.
        from app import wall_states as _wall_states
        _wall_states.start()
        # Audio suit la vidéo : suit le PGM des mélangeurs et ouvre / ferme les tranches de console qui
        # y sont associées (services/audio/afv.py, démarré par le service audio). Contrôleur ACTIF seul :
        # deux observateurs se disputeraient les consoles. Service absent : aucune console à suivre.
        try:
            from services import audio as _audio
            _audio.start()
        except ImportError:
            log.info("Audio: service not installed")
        except Exception as e:
            log.error(f"Audio: start failed: {e}")
        # Groupes de lecture A/B/C… : des players ordinaires réunis sur une playlist (app/playout_groups.py).
        # Abonné aux vues des mélangeurs de l'AFV. Contrôleur ACTIF seul : deux boucles se disputeraient les players.
        from app import playout_groups as _playout
        _playout.start()
        # Lecture synchrone : des players ordinaires qui lisent ENSEMBLE, à l'image près (app/sync_groups.py).
        # Contrôleur ACTIF seul : deux boucles enverraient chacune leurs ancres datées aux mêmes players.
        from app import sync_groups as _syncplay
        _syncplay.start()
        # Journal d'exploitation : collecte des événements internes publiés par les plugins (`GET /events`,
        # app/ops_journal_events.py). À vide tant qu'aucun plugin ne déclare `control.journal.events`.
        from app import ops_journal_events as _opsj_ev
        _opsj_ev.start()
        # Base des médias : analyse périodique des volumes (clips du recorder, copies disparues).
        from app import media_registry as _mreg
        _mreg.start_periodic_scan()
        # Fenêtre de maintenance TX (docs/reference/TX_LAYOUTS.md étage 2) : applique les lots planifiés « à HH:MM ».
        from app import tx_maintenance as _txm
        _txm.start_scheduler()
        # Format des sources câblées aux sorties TX (docs/reference/TX_LAYOUTS.md étage 3) : une source qui bascule
        # en exploitation casse l'invariant « source = format annoncé par le slot » → alerte, puis
        # insertion automatique d'un UDC (swap de source : zéro commit, zéro stop de port).
        from app import tx_format_watch as _txfw
        if _monitor_here:
            _txfw.start()
        # Relais du relevé 2110 du moteur vers les scopes qui mesurent une source 2110. Le
        # scope ne peut PAS aller le chercher : macvlan ne joint pas son propre hôte, seul
        # l'orchestrateur voit les deux côtés (cf. app/scope_2110.py).
        from app import scope_2110 as _sc2110
        if _monitor_here:
            _sc2110.start()
        # Câbles posés en PRÉ-CÂBLAGE (source pas encore en service : l'écart de format n'était
        # qu'une prédiction sur un format DÉCLARÉ) : tranche sur le format RÉEL dès que le flux
        # apparaît. Sans cette repasse, tolérer le pré-câblage serait un échec silencieux.
        from app import wire_format_watch as _wfw
        if _monitor_here:
            _wfw.start()
        # Partages réseau (SMB/NFS) : montés sur l'orchestrateur et sur les nœuds `media`, accès
        # par dossier. Contrôleur ACTIF seul : deux réconciliateurs se disputeraient les montages.
        try:
            from services import storage as _storage
            _storage.start()
        except Exception as e:
            log.error(f"Erreur démarrage stockage : {e}")
        _start_emberplus()
        _start_atem()
        _start_skaarhoj()
        _start_control_surface()
        _start_panel_dyvi()
        _start_nmos()
        _start_tsl()
        _start_sap()
        _start_snmp()
        _start_triggers()
        if _monitor_here:
            from app import ptp as _ptp
            _ptp.start_sampler()
            from app import node_health as _node_health
            _node_health.load_persisted()   # recharge les agrégats 24 h (sparklines survivent au restart)
            from app import cpu_pressure as _psi
            _psi.load_persisted()           # idem pour la pression CPU (PSI)
        # Contrôle de syntaxe du JS embarqué dans les gabarits. Un seul bloc <script> invalide met
        # HORS SERVICE toutes les fonctions de sa page côté navigateur — vécu : deux backticks dans
        # un commentaire HTML, à l'intérieur d'un littéral de gabarit, et la page Réglages entière
        # affichait tous ses sous-onglets sans plus aucune navigation. Le serveur, lui, rendait la
        # page sans broncher : seule la console du navigateur le disait. En thread (node --check sur
        # ~28 blocs) pour ne pas retarder le boot d'une vérification de confort.
        from app import template_check as _tc
        threading.Thread(target=_tc.verifier_au_demarrage, daemon=True).start()
        # B3-2b : réplication d'état vers le standby (no-op tant que ha_standby_url vide).
        _ha.start_replication()
    else:
        log.warning("Contrôleur en STANDBY : pilotage désactivé (pas de surveillance, services "
                    "NMOS/Ember+/ATEM/TSL ni sampler PTP) — UI en lecture seule, en attente de bascule.")
        # Chien de garde : le standby ne bascule pas tout seul, mais il ne se tait plus quand
        # l'actif tombe (alarme + bandeau).
        _ha.start_watchdog()
        # Image registry: a standby syncs from the active one (local storage) or stays stopped
        # (shared storage). Without this, a demoted controller kept serving with its active
        # config and, on NFS, held the lock the promoted one needed (2026-11-28, VMs).
        def _boot_registry_standby():
            try:
                from app import registry as _reg
                ok, msg = _reg.reconcile(force=True)
                (log.info if ok else log.error)("image registry at boot (standby): %s", msg)
            except Exception as e:
                log.error("image registry at boot (standby): %s", e)
        threading.Thread(target=_boot_registry_standby, daemon=True, name="registry-boot").start()
    # VIP de management (keepalived) : la priorité VRRP est dérivée du rôle, or le rôle peut avoir
    # été changé À LA MAIN puis suivi d'un simple redémarrage (chemin documenté dans HA.md) — sans
    # ce re-rendu au boot, l'adresse resterait sur l'ancien actif. No-op si la VIP est désactivée.
    try:
        from app import vip as _vip, settings as _st
        if _st.get("vip_enabled"):
            threading.Thread(target=_vip.refresh_for_role, daemon=True).start()
    except Exception as e:
        log.error(f"VIP : re-rendu au boot impossible : {e}")
    # Si une mise à jour était en attente de validation, l'app remonte → on la valide.
    try:
        from app import updater as _updater
        _updater.confirm_boot_ok()
    except Exception as e:
        log.error(f"Erreur confirmation update au boot : {e}")
    # Purge des ISO d'enrôlement orphelines (token consommé) — cf. app/node_iso (service iLO).
    try:
        from app import node_iso as _niso
        from app.database import db_get_nodes as _dgn
        _niso.purge_orphans([n.get("enroll_token") for n in _dgn() if n.get("enroll_token")])
    except Exception as e:
        log.error(f"Erreur purge ISO orphelines au boot : {e}")
    log.info("Orchestrateur démarré sur http://x.x.x.x:5000")
    # Serveur PXE dédié (HTTP/1.1 keep-alive) : le firmware UEFI HTTP Boot exige de réutiliser la
    # connexion entre HEAD et GET ; le Werkzeug de l'orchestrateur force « Connection: close » (donc
    # inutile d'y toucher) → on sert le boot réseau sur un port à part. Non bloquant si échec.
    try:
        from app import pxe_server
        pxe_server.start()
    except Exception as e:
        log.error(f"Serveur PXE keep-alive non démarré : {e}")
    # Serveur WSGI de production : Waitress (multi-thread, robuste) au lieu du serveur de dev
    # Werkzeug (app.run). Mono-processus → les threads de fond démarrés ci-dessus (surveillance,
    # samplers, services NMOS/TSL/Ember/ATEM, reaper, réplication HA) restent uniques et intacts.
    # Fallback sur app.run si Waitress absent (env sans dépendance) pour ne pas casser le boot.
    # Mode tls : l'écoute HTTPS démarre D'ABORD, et c'est son succès qui décide du rôle du :5000.
    # Si elle échoue (443 occupé…), `demarrer_https` pose le repli et le :5000 redevient COMPLET —
    # sinon sa liste blanche renverrait tout le monde vers un HTTPS mort. cf. app/web_mode.py.
    web_mode.demarrer_https(app)
    # Réplication HA en mTLS, sur sa propre écoute (cf. app/ha_tls.py) — dans LES DEUX rôles :
    # l'actif y est sondé par le standby, le standby y reçoit les instantanés. Ne démarre que
    # si ce contrôleur est appairé (certificat marqué) ; sinon la HA le dit dans Réglages.
    from app import ha_tls
    ha_tls.demarrer(app)
    try:
        from waitress import create_server
        _durcir_waitress_accept()
        # threads : équivalent du threaded=True (iLO tient la connexion CD virtuel — lecture Range
        # de l'ISO — pendant tout l'install ~10 min ; il faut assez de threads pour ne pas bloquer).
        # `EcouteMachines` est transparent hors mode tls ; en tls, il réduit ce port aux appelants
        # machines et renvoie tout le reste — /login compris — vers HTTPS.
        # recv_bytes : Waitress lit le corps par blocs de 8 Ko par défaut — l'envoi d'un média depuis
        # le poste plafonnait à 20-38 Mo/s ; à 256 Ko, 62 Mo/s mesuré au banc (2026-10-12).
        # max_request_body_size : Waitress plafonne PAR DÉFAUT tout corps à 1 Gio et répond 413 (ou coupe
        # la connexion → « Failed to fetch ») AVANT que la route ne voie la requête. L'archive Desktop
        # Video 16.4 pour Linux fait 2 079 621 523 o : refusée sur la Z8 le 2026-10-27, alors que la route
        # et l'agent annoncent 2 Gio (host_drivers._UPLOAD_MAX, agent HD_UPLOAD_MAX). Les routes gardent
        # LEUR limite ; celle-ci ne doit jamais être la plus basse.
        # `create_server` + `run` plutôt que `serve` (qui fait exactement ces deux appels) : on garde
        # le serveur pour lire SON compteur de fils occupés et SA file d'attente — Monitoring →
        # Connexions, et l'alerte de saturation (app/http_connections.py).
        # L'espace de transit AVANT le serveur : c'est `tempfile.tempdir` que Waitress consulte
        # au moment de déborder, et il doit donc être posé avant la première requête.
        from app import spool
        spool.configure(required=_WAITRESS_BODY_MAX)
        # Le plafond annoncé est borné par la place RÉELLE. Au-dessus, c'est une promesse que la
        # machine ne peut pas tenir, et dont l'opérateur n'apprend la fausseté qu'à la fin d'un
        # long téléversement — avec la machine inutilisable par-dessus le marché.
        _corps_max = min(_WAITRESS_BODY_MAX, spool.capacity())
        if _corps_max < _WAITRESS_BODY_MAX:
            log.warning("request body cap lowered from %d to %d byte(s): %s holds no more "
                        "(%s). A larger upload is refused up front instead of dying part-way.",
                        _WAITRESS_BODY_MAX, _corps_max, spool.directory(), spool.state()["reason"])
        srv = create_server(web_mode.EcouteMachines(app), host="0.0.0.0", port=5000,
                            threads=_WAITRESS_THREADS, recv_bytes=262144,
                            max_request_body_size=max(_corps_max, 1 << 20))
        stream_hub.install_waitress(srv)          # flux longs remis au distributeur (aucun fil gardé)
        http_connections.attach_waitress(srv, "http")
        http_connections.start_sampler()
        srv.print_listen("Serving on http://{}:{}")
        srv.run()
    except ImportError:
        log.warning("Waitress absent — repli sur le serveur de dev Werkzeug (app.run). "
                    "Installer waitress pour la production (pip install waitress).")
        app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
