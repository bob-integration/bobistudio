# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# Plan de recette / suivi de tests — page dédiée à l'équipe de test.
# Liste d'items à tester ; chaque testeur coche (OK / défaut / en cours) et laisse
# une remarque. État PARTAGÉ (persisté dans un JSON à côté de la DB) → tous les
# testeurs voient la même liste en temps quasi-réel (la page poll /api/tests).
#
# Volontairement AUTONOME (Blueprint séparé + persistance fichier) : n'écrit dans
# aucun module existant (évite la course avec un agent concurrent sur routes.py).

import base64
import fcntl
import json
import os
import re
import threading
import time
import uuid

from flask import Blueprint, jsonify, request, render_template, abort, send_file
import io
from datetime import datetime

from .auth import require_login, current_user, require_perm

testplan_bp = Blueprint("testplan", __name__)

# Persistance : un seul fichier JSON, écriture atomique sous DOUBLE lock :
#  - _lock (threading) : exclut les threads du serveur Flask entre eux ;
#  - flock (fcntl, fichier .lock) : exclut le serveur ET un process externe (l'assistant Claude
#    qui poste une question depuis le CLI via mutate()/append_message()) → pas de write perdu.
STORE_PATH = "/opt/bobistudio/db_testplan.json"
LOCK_PATH = STORE_PATH + ".lock"
_lock = threading.Lock()
_seed_persisted = False   # builtin merge written once per process (cf. api_tests)

STATUSES = ("untested", "ok", "defect", "progress")

# Images jointes aux messages : un fichier par image, À CÔTÉ du store, jamais dedans. La page
# relit le store toutes les quelques secondes ; une capture en base64 dans le JSON le ferait
# passer de quelques Ko à plusieurs Mo par lecture et par testeur.
IMAGES_DIR = os.path.join(os.path.dirname(STORE_PATH), "testplan_images")
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGES_PER_MESSAGE = 6
_IMAGE_NAME = re.compile(r"^[0-9a-f]{20}\.(png|jpg|gif|webp)$")
_IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def _image_kind(data):
    """Image type from its MAGIC BYTES, None if it is not one we accept.

    ⚠ The browser-supplied Content-Type and file name are not trusted: an SVG (scripts) or an
    HTML page renamed `.png` and served back inline would run in the page origin. Only these
    four raster formats are kept, and the extension is re-derived from the content."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save_image(data):
    """Stores one image, returns its name (`<20 hex>.<ext>`) or raises ValueError."""
    if not data:
        raise ValueError("image vide")
    if len(data) > IMAGE_MAX_BYTES:
        raise ValueError("image trop lourde (%d Mo max)" % (IMAGE_MAX_BYTES // (1024 * 1024)))
    kind = _image_kind(data)
    if not kind:
        raise ValueError("format non accepté (PNG, JPEG, GIF ou WebP)")
    os.makedirs(IMAGES_DIR, exist_ok=True)
    name = "%s.%s" % (uuid.uuid4().hex[:20], kind)
    tmp = os.path.join(IMAGES_DIR, "." + name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, os.path.join(IMAGES_DIR, name))
    return name


# Pièces jointes TEXTE (patchs, journaux), demandées par le testeur le 2026-11-27 : il prépare
# des correctifs et n'avait que des blocs de code de 8000 caractères pour les faire passer.
#
# ★ LE CONTENU DÉCIDE, JAMAIS LE NOM NI LE CONTENT-TYPE. Même règle que `_image_kind`, pour la
# même raison : un fichier servi DANS l'origine de la page y exécuterait ce qu'il contient. Deux
# gardes séparées, et il faut les deux :
#   · à l'entrée — seul du texte entre (UTF-8 valide, aucun octet nul, aucune commande de
#     terminal) ; l'extension déposée n'est qu'une ÉTIQUETTE, ramenée à notre liste et à `.txt`
#     sinon, et le nom de l'envoyeur ne sert jamais à écrire sur le disque ;
#   · à la sortie — toujours `text/plain`, toujours en pièce jointe, toujours `nosniff`. Un
#     patch est du texte pour nous, mais c'est du HTML pour un navigateur qui le devine.
TEXTS_DIR = os.path.join(os.path.dirname(STORE_PATH), "testplan_fichiers")
TEXT_MAX_BYTES = 1024 * 1024
TEXTS_PER_MESSAGE = 4
TEXT_EXTS = ("patch", "diff", "log", "txt")
_TEXT_NAME = re.compile(r"^[0-9a-f]{20}\.(patch|diff|log|txt)$")
# Caractères de commande interdits : tout C0 sauf tabulation, retour chariot et fin de ligne.
_TEXT_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def text_label(filename):
    """Nom D'AFFICHAGE d'une pièce jointe, dérivé de celui déposé : base seule (jamais de chemin),
    caractères sûrs, 60 signes au plus. Ne sert QU'À montrer et à proposer l'enregistrement — le
    fichier sur disque, lui, porte un nom que nous tirons au sort."""
    base = os.path.basename(str(filename or "").replace("\\", "/")).strip() or "fichier.txt"
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".-")[:60]
    return base or "fichier.txt"


def _text_ext(filename):
    """Extension retenue : la sienne si elle est dans la liste, `txt` sinon. Jamais de confiance,
    juste une étiquette — le fichier est servi en text/plain quelle qu'elle soit."""
    ext = os.path.basename(str(filename or "")).rsplit(".", 1)
    return ext[1].lower() if len(ext) == 2 and ext[1].lower() in TEXT_EXTS else "txt"


def text_refus(data, filename=""):
    """Raison de refus d'une pièce jointe texte, ou None si elle est acceptable."""
    if not data:
        return "fichier vide"
    if len(data) > TEXT_MAX_BYTES:
        return "trop lourd (%d Ko max)" % (TEXT_MAX_BYTES // 1024)
    try:
        txt = data.decode("utf-8")
    except UnicodeDecodeError:
        return "ce n'est pas du texte UTF-8"
    if _TEXT_CTRL.search(txt):
        return "ce n'est pas du texte (caractère de commande)"
    return None


def save_text(data, filename=""):
    """Stocke une pièce jointe texte, rend `{name, label, bytes}` ou lève ValueError."""
    refus = text_refus(data, filename)
    if refus:
        raise ValueError(refus)
    os.makedirs(TEXTS_DIR, exist_ok=True)
    name = "%s.%s" % (uuid.uuid4().hex[:20], _text_ext(filename))
    tmp = os.path.join(TEXTS_DIR, "." + name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, os.path.join(TEXTS_DIR, name))
    return {"name": name, "label": text_label(filename), "bytes": len(data)}


def _drop_attachments(msgs):
    """Retire du disque les images ET les fichiers cités par ces messages."""
    for m in msgs or []:
        for name in m.get("images") or []:
            if _IMAGE_NAME.match(name or ""):
                try:
                    os.remove(os.path.join(IMAGES_DIR, name))
                except OSError:
                    pass
        for f in m.get("files") or []:
            name = (f or {}).get("name") if isinstance(f, dict) else None
            if _TEXT_NAME.match(name or ""):
                try:
                    os.remove(os.path.join(TEXTS_DIR, name))
                except OSError:
                    pass

# ★ LA GRAVITÉ EST UN CHAMP À PART, PAS TROIS STATUTS DE PLUS. Trois statuts
# `defect_mineur/majeur/bloquant` auraient obligé à migrer les 48 états déjà
# saisis, et à toucher tous les filtres et compteurs. Un champ orthogonal se
# greffe sans rien casser : un défaut d'avant garde son statut et n'a pas de
# gravité — « non qualifié », ce qui est la vérité.
#
# Vocabulaire FERMÉ : une valeur hors liste est ramenée à "" plutôt qu'écrite
# telle quelle. Une gravité inventée ne se compte nulle part et ne se voit pas.
SEVERITES = ("mineur", "majeur", "bloquant")
ROLES = ("dev", "tester")

# ★ DEVELOPMENT STATE: A SECOND AXIS, OWNED BY THE DEVELOPER. The status above is the tester's
# verdict and only the tester moves it — so a defect fixed weeks ago stayed "defect" until
# somebody came back, and the page could not answer "what is left to do?" (measured 2026-11-29:
# 147 items, 92 "untested", of which dozens were fixed, declined or never started, all alike).
# This field says where the DEVELOPMENT stands; it never changes the tester's status, and a
# tester's click never erases it. Closed vocabulary, same rule as the severity: an unknown
# value is stored as "" rather than written as is.
#   triage   — reported, to be investigated or answered
#   fixed    — fixed in the code, waiting for the tester to check again
#   declined — will not be done (decision), the note says why
#   deferred — accepted, planned for later
DEV_STATES = ("triage", "fixed", "declined", "deferred")


def set_dev_state(item_id, dev_state, note="", author=""):
    """Sets (or clears, with "") the development state of an item. Usable from the CLI, like
    `append_message`; cross-process safe through mutate(). Returns the stored entry, {} when
    cleared, None when the item does not exist."""
    dev_state = dev_state if dev_state in DEV_STATES else ""

    def _do(store):
        if not any(it["id"] == item_id for it in store["items"]):
            return None
        st = store["state"].setdefault(item_id, {"status": "untested", "remark": "",
                                                 "severite": "", "tester": "", "updated": 0})
        if not dev_state:
            st.pop("dev", None)
            return {}
        st["dev"] = {"state": dev_state, "note": str(note or "")[:600],
                     "author": str(author or "")[:80], "updated": time.time()}
        return st["dev"]
    return mutate(_do)


class _Flock:
    def __enter__(self):
        self._f = open(LOCK_PATH, "w")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        try:
            fcntl.flock(self._f, fcntl.LOCK_UN)
        finally:
            self._f.close()


def mutate(fn):
    """Read-modify-write atomique du store (in-process + inter-process). `fn(store)` peut
    renvoyer une valeur, retournée à l'appelant. Tous les writes passent par ici."""
    with _lock, _Flock():
        store = _load()
        ret = fn(store)
        _save(store)
        return ret


def append_message(item_id, author, role, text, images=None, files=None):
    """Ajoute un message au fil de discussion d'un item (utilisable depuis le CLI : l'assistant
    poste ses questions en role='dev'). Cross-process safe via mutate().
    `images` = noms rendus par save_image() (depuis le CLI : save_image(open(p,"rb").read())).
    `files` = fiches rendues par save_text() — `{name, label, bytes}` par pièce jointe texte."""
    role = role if role in ROLES else "tester"
    msg = {"id": uuid.uuid4().hex[:10], "author": (author or "?")[:80],
           "role": role, "text": str(text)[:8000], "ts": time.time()}
    images = [n for n in (images or []) if _IMAGE_NAME.match(n or "")]
    if images:
        msg["images"] = images[:IMAGES_PER_MESSAGE]
    files = [f for f in (files or [])
             if isinstance(f, dict) and _TEXT_NAME.match(f.get("name") or "")]
    if files:
        msg["files"] = [{"name": f["name"], "label": text_label(f.get("label")),
                         "bytes": int(f.get("bytes") or 0)} for f in files[:TEXTS_PER_MESSAGE]]

    def _do(store):
        if not any(it["id"] == item_id for it in store["items"]):
            return None
        store.setdefault("threads", {}).setdefault(item_id, []).append(msg)
        return msg
    return mutate(_do)

# ─── Checklist par défaut (semée au 1er accès) ────────────────────────────────
# Centrée sur le chantier en cours « entrelacé natif 1 grain = 1 champ » + régressions.
# id = slug STABLE (ne pas renommer : c'est la clé de l'état). area = regroupement.
#
# Tuple = (id, area, title, detail, context). Le champ CONTEXT = notes TECHNIQUES (pour
# l'assistant Claude qui triera les retours) : plugin+version+commit, ce qui a changé,
# fichiers/fonctions touchés, pièges connus, comment reproduire. Affiché sur la page sous
# « ℹ Contexte technique » → un défaut remonté est mappable direct sur le code concerné.
# ★ LA CAMPAGNE VIT DANS UN FICHIER À PART, ET SON ABSENCE EST NORMALE. Les
# éléments de recette de ce site nomment des vmid, des nœuds et des retours de
# testeurs : ils sont retirés à la publication. La page, elle, reste — un
# produit qui livre un suivi de recette est un produit qui assume d'être
# vérifié. Sans le fichier, la campagne démarre vide, ce qui est exactement ce
# qu'il faut pour qui installe le produit.
try:
    from .testplan_seed import SEED_ITEMS
except ImportError:
    SEED_ITEMS = []

def _default_store():
    items = [{"id": i, "area": a, "title": t, "detail": d, "context": c, "builtin": True}
             for (i, a, t, d, c) in SEED_ITEMS]
    return {"version": 1, "items": items, "state": {}}


def _load():
    """Charge le store (sème les items par défaut si absent ; fusionne les nouveaux
    items builtin pour qu'une mise à jour du code ajoute les nouvelles lignes sans
    écraser l'état déjà saisi par l'équipe)."""
    store = None
    if os.path.exists(STORE_PATH):
        try:
            with open(STORE_PATH, encoding="utf-8") as f:
                store = json.load(f)
        except Exception:
            store = None
    if not store:
        store = _default_store()
    # fusion idempotente des items builtin (ajout des nouveaux, MAJ libellé/détail/contexte)
    have = {it["id"]: it for it in store.get("items", [])}
    for (i, a, t, d, c) in SEED_ITEMS:
        if i in have:
            have[i].update({"area": a, "title": t, "detail": d, "context": c, "builtin": True})
        else:
            store.setdefault("items", []).append(
                {"id": i, "area": a, "title": t, "detail": d, "context": c, "builtin": True})
    store.setdefault("state", {})
    store.setdefault("threads", {})
    return store


def _save(store):
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE_PATH)


def _summary(store):
    """Compteurs par statut, et par GRAVITÉ pour les défauts.

    ★ « 12 défauts » ne dit pas s'il faut livrer. « 1 bloquant, 3 majeurs, 8
    mineurs » le dit. C'est toute la raison d'être de la gravité : un chiffre
    unique force à ouvrir la liste pour décider."""
    st = store["state"]
    out = {"total": len(store["items"]), "ok": 0, "defect": 0, "progress": 0, "untested": 0,
           "severites": {k: 0 for k in SEVERITES}, "non_qualifies": 0,
           "dev": {k: 0 for k in DEV_STATES}}
    for it in store["items"]:
        e = st.get(it["id"]) or {}
        dv = (e.get("dev") or {}).get("state")
        if dv in DEV_STATES:
            out["dev"][dv] += 1
        s = e.get("status", "untested")
        out[s if s in out else "untested"] += 1
        if s == "defect":
            sv = e.get("severite")
            if sv in SEVERITES:
                out["severites"][sv] += 1
            else:
                out["non_qualifies"] += 1
    return out


def _actif():
    """La page de recette est-elle activée ? (réglage `testplan_enabled`)

    ⚠ CONTRÔLÉ DANS LA ROUTE, PAS AU MONTAGE DU BLUEPRINT. Enregistrer ou non le
    blueprint au démarrage marcherait aussi — mais il faudrait redémarrer le
    contrôleur pour changer d'avis, ce qui transforme un interrupteur en
    opération d'exploitation. Ici, la bascule prend effet au prochain clic."""
    from . import settings as _st
    return str(_st.get("testplan_enabled", "0")).strip().lower() not in ("0", "false", "off", "")


@testplan_bp.route("/tests", methods=["GET"])
@require_login
def tests_page():
    # 404, pas 403 : désactivée, cette page n'existe pas. Un refus d'accès
    # laisserait croire à un manque de droits et enverrait chercher une
    # permission qui n'existe pas.
    if not _actif():
        abort(404)
    return render_template("tests.html")


@testplan_bp.route("/api/tests", methods=["GET"])
@require_login
def api_tests():
    global _seed_persisted
    # The builtin merge is persisted ONCE per process: `_load` redoes it in memory on every read
    # anyway. It used to run on every GET — read, rewrite and re-read the whole store (1.8 MB),
    # ~100 ms of GIL every 12 s per open tab, holding up every other request of the orchestrator
    # (measured 2026-12-05).
    if not _seed_persisted:
        mutate(lambda s: None)
        _seed_persisted = True
    store = _load()
    from .auth import has_perm
    return jsonify({"items": store["items"], "state": store["state"],
                    "threads": store.get("threads", {}), "summary": _summary(store),
                    "can_dev": bool(has_perm("settings.edit"))})


@testplan_bp.route("/api/plugins/audit", methods=["GET"])
@require_login
def api_plugins_audit():
    """Audit « déclaré et absent » du parc de plugins (cf. `app/plugin_audit.py`).

    Sur la page Recette parce que c'est un CONSTAT automatique, à côté d'une campagne de tests
    manuelle : les deux répondent à la même question — ce qui est promis tient-il ? — et
    l'exploitant n'a pas à savoir lequel des deux l'a trouvé."""
    from .plugin_audit import auditer
    res = auditer()
    return jsonify({
        "plugins": res,
        "total": len(res),
        "ok": sum(1 for r in res if r["ok"]),
        "manquements": sum(len(r["endpoints_absents"]) + len(r["actions_absentes"])
                           + len(r["reglages_morts"]) for r in res),
    })


@testplan_bp.route("/api/plugins/autotests", methods=["GET"])
@require_login
def api_plugins_autotests():
    """Rejoue les auto-contrôles de tous les conteneurs qui en déclarent.

    GÉNÉRIQUE : tout plugin qui expose `/autotest` dans `control.read_endpoints` est interrogé.
    Ce n'est pas propre au scope — un instrument qui sait prouver son étalonnage est une bonne
    idée partout, et la mécanique ne doit pas être à réécrire au deuxième.

    Un conteneur injoignable est RAPPORTÉ comme tel, jamais omis : une liste où l'absent
    disparaît se lit comme « tout va bien »."""
    from . import plugins as _pl
    from .database import db_get_containers
    from .addressing import get_container_ip
    from .routes.plugin_registry import _load_dc
    import requests as _rq

    types_ok = {m["type"] for m in _pl.all()
                if "/autotest" in ((m.get("control") or {}).get("read_endpoints") or [])}
    out = []
    for c in db_get_containers():
        dc = _load_dc(c)
        t = (dc or {}).get("type")
        if t not in types_ok or c.get("status") != "running":
            continue
        ip = c.get("ip") or get_container_ip(c["vmid"])
        item = {"vmid": c["vmid"], "hostname": c.get("hostname"), "type": t}
        if not ip:
            item.update(etat="injoignable", detail="IP introuvable")
            out.append(item)
            continue
        try:
            r = _rq.get("http://%s:8082/autotest" % ip, timeout=25)
            item.update(r.json() if r.status_code == 200 else
                        {"etat": "injoignable", "detail": "HTTP %s" % r.status_code})
        except Exception as e:                                      # noqa: BLE001
            item.update(etat="injoignable", detail=str(e))
        out.append(item)
    return jsonify({"conteneurs": out,
                    "echecs": sum(x.get("echecs") or 0 for x in out),
                    "injoignables": sum(1 for x in out if x.get("etat") == "injoignable")})


@testplan_bp.route("/api/tests/state", methods=["POST"])
@require_login
def api_tests_state():
    data = request.get_json(silent=True) or {}
    iid = str(data.get("id") or "").strip()
    if not iid:
        return jsonify({"error": "id manquant"}), 400
    status = str(data.get("status") or "untested")
    if status not in STATUSES:
        status = "untested"
    remark = str(data.get("remark") or "")[:4000]
    tester = str(data.get("tester") or "").strip()[:80]
    # ⚠ LA GRAVITÉ NE SURVIT PAS À UN CHANGEMENT DE STATUT. Un point repassé en
    # « OK » qui garderait « bloquant » sous le capot ressortirait bloquant au
    # prochain filtre, sans que rien ne l'affiche. On la vide hors du défaut.
    severite = str(data.get("severite") or "").strip().lower()
    if status != "defect" or severite not in SEVERITES:
        severite = ""

    def _do(store):
        if not any(it["id"] == iid for it in store["items"]):
            return ("err", 404, "item inconnu")
        # Les cases à cocher (`checks`) vivent dans le même état : le statut de l'élément ne les
        # efface pas — elles s'enregistrent case par case (/api/tests/check).
        prev = store["state"].get(iid) or {}
        store["state"][iid] = {"status": status, "remark": remark, "severite": severite,
                               "tester": tester, "updated": time.time(),
                               "checks": prev.get("checks") or {}}
        # The development state belongs to the developer: a tester's verdict keeps it.
        if prev.get("dev"):
            store["state"][iid]["dev"] = prev["dev"]
        return ("ok", _summary(store))
    res = mutate(_do)
    if res[0] == "err":
        return jsonify({"error": res[2]}), res[1]
    return jsonify({"ok": True, "summary": res[1]})


@testplan_bp.route("/api/tests/dev", methods=["POST"])
@require_perm("settings.edit")
def api_tests_dev():
    """Sets the DEVELOPMENT state of an item (see DEV_STATES). Not a tester's gesture: it takes
    the administration permission. An empty `dev_state` clears it."""
    data = request.get_json(silent=True) or {}
    iid = str(data.get("id") or "").strip()
    if not iid:
        return jsonify({"error": "id manquant"}), 400
    dev_state = str(data.get("dev_state") or "").strip().lower()
    if dev_state and dev_state not in DEV_STATES:
        return jsonify({"error": "état inconnu"}), 400
    user = current_user() or {}
    res = set_dev_state(iid, dev_state, note=data.get("note"),
                        author=str(data.get("author") or user.get("username") or ""))
    if res is None:
        return jsonify({"error": "item inconnu"}), 404
    return jsonify({"ok": True, "dev": res, "summary": _summary(_load())})


@testplan_bp.route("/api/tests/thread", methods=["POST"])
@require_login
def api_tests_thread():
    """Ajoute un message au FIL de discussion d'un item (Q/R horodatées, historique conservé).
    L'équipe poste en role='tester' ; l'assistant Claude poste en 'dev' depuis le CLI.

    JSON pour un message texte ; multipart (champs id/text/author/role + fichiers `image` et
    `fichier`) quand le testeur joint des images ou des pièces jointes texte (patch, journal).
    Un message peut n'être QUE des pièces jointes."""
    if request.files:
        data = request.form
        files = request.files.getlist("image")
        textes = request.files.getlist("fichier")
    else:
        data = request.get_json(silent=True) or {}
        files, textes = [], []
    iid = str(data.get("id") or "").strip()
    text = str(data.get("text") or "").strip()
    if len(files) > IMAGES_PER_MESSAGE:
        return jsonify({"error": "%d images au plus par message" % IMAGES_PER_MESSAGE}), 400
    if len(textes) > TEXTS_PER_MESSAGE:
        return jsonify({"error": "%d fichiers au plus par message" % TEXTS_PER_MESSAGE}), 400
    if not iid or not (text or files or textes):
        return jsonify({"error": "id ou texte manquant"}), 400
    if not any(it["id"] == iid for it in _load()["items"]):
        return jsonify({"error": "item inconnu"}), 404
    # Toutes les pièces jointes sont validées AVANT d'en écrire une : un lot refusé ne laisse
    # aucun fichier orphelin derrière lui.
    blobs = [f.read(IMAGE_MAX_BYTES + 1) for f in files]
    for f, b in zip(files, blobs):
        if len(b) > IMAGE_MAX_BYTES or not _image_kind(b):
            why = "trop lourde" if len(b) > IMAGE_MAX_BYTES else "format non accepté (PNG, JPEG, GIF ou WebP)"
            return jsonify({"error": "%s : %s" % (f.filename or "image", why)}), 400
    tblobs = [f.read(TEXT_MAX_BYTES + 1) for f in textes]
    for f, b in zip(textes, tblobs):
        refus = text_refus(b, f.filename)
        if refus:
            return jsonify({"error": "%s : %s" % (text_label(f.filename), refus)}), 400
    names = [save_image(b) for b in blobs]
    fichiers = [save_text(b, f.filename) for f, b in zip(textes, tblobs)]
    author = str(data.get("author") or "").strip() or "anonyme"
    role = "dev" if str(data.get("role")) == "dev" else "tester"
    msg = append_message(iid, author, role, text, images=names, files=fichiers)
    if msg is None:
        _drop_attachments([{"images": names, "files": fichiers}])
        return jsonify({"error": "item inconnu"}), 404
    return jsonify({"ok": True, "message": msg})


@testplan_bp.route("/api/tests/fichier/<name>", methods=["GET"])
@require_login
def api_tests_fichier(name):
    """Sert une pièce jointe texte. JAMAIS dans la page : `text/plain`, en pièce jointe, et
    `nosniff`. Le nom proposé à l'enregistrement est l'étiquette du message (le nom déposé,
    nettoyé) ; le nom de FICHIER, lui, est tiré au sort et c'est le seul que l'URL accepte."""
    if not _TEXT_NAME.match(name or ""):
        abort(404)
    path = os.path.join(TEXTS_DIR, name)
    if not os.path.isfile(path):
        abort(404)
    label = text_label(request.args.get("nom") or name)
    resp = send_file(path, mimetype="text/plain", max_age=86400,
                     as_attachment=True, download_name=label)
    resp.headers["Content-Type"] = "text/plain; charset=utf-8"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@testplan_bp.route("/api/tests/image/<name>", methods=["GET"])
@require_login
def api_tests_image(name):
    if not _IMAGE_NAME.match(name or ""):
        abort(404)
    path = os.path.join(IMAGES_DIR, name)
    if not os.path.isfile(path):
        abort(404)
    resp = send_file(path, mimetype=_IMAGE_MIME[name.rsplit(".", 1)[1]], max_age=86400)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@testplan_bp.route("/api/tests/item", methods=["POST"])
@require_login
def api_tests_add_item():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "titre manquant"}), 400
    area = str(data.get("area") or "Divers").strip()[:80] or "Divers"
    detail = str(data.get("detail") or "").strip()[:2000]
    item = {"id": "custom-" + uuid.uuid4().hex[:10], "area": area,
            "title": title[:200], "detail": detail, "builtin": False}
    steps = _clean_steps(data.get("steps"))
    if steps:
        item["steps"] = steps
    mutate(lambda s: s["items"].append(item))
    return jsonify({"ok": True, "item": item})


# ─── Cases à cocher d'un élément (demandé par Cyril le 2026-10-30) ──────────────
# Un élément peut porter une liste de GESTES à vérifier (`steps`). Chaque geste a sa case et son
# commentaire, posés par le testeur dans `state[id].checks[<n>]` — à côté du statut de l'élément,
# donc exportés avec la campagne. Le statut global reste le verdict du testeur : les cases ne le
# calculent pas (une case non cochée peut être un geste sans objet sur cette installation).
STEPS_MAX = 40


def _clean_steps(raw):
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list):
        return []
    return [str(x).strip()[:300] for x in raw if str(x).strip()][:STEPS_MAX]


@testplan_bp.route("/api/tests/item/steps", methods=["POST"])
@require_login
def api_tests_item_steps():
    """Pose (ou remplace) la liste de gestes d'un élément ajouté. Les cases dont le geste n'existe
    plus sont retirées ; celles qui restent gardent leur état et leur commentaire."""
    data = request.get_json(silent=True) or {}
    iid = str(data.get("id") or "").strip()
    steps = _clean_steps(data.get("steps"))

    def _do(store):
        it = next((x for x in store["items"] if x["id"] == iid), None)
        if not it:
            return ("err", 404, "item inconnu")
        if it.get("builtin"):
            return ("err", 400, "item intégré : ses gestes viennent de la campagne")
        if steps:
            it["steps"] = steps
        else:
            it.pop("steps", None)
        st = store["state"].get(iid)
        if st and st.get("checks"):
            st["checks"] = {k: v for k, v in st["checks"].items() if k.isdigit() and int(k) < len(steps)}
        return ("ok", it)
    res = mutate(_do)
    if res[0] == "err":
        return jsonify({"error": res[2]}), res[1]
    return jsonify({"ok": True, "item": res[1]})


@testplan_bp.route("/api/tests/check", methods=["POST"])
@require_login
def api_tests_check():
    """Coche / décoche UN geste d'un élément, avec son commentaire."""
    data = request.get_json(silent=True) or {}
    iid = str(data.get("id") or "").strip()
    try:
        n = int(data.get("step"))
    except (TypeError, ValueError):
        return jsonify({"error": "geste manquant"}), 400
    done = bool(data.get("done"))
    comment = str(data.get("comment") or "")[:1000]
    tester = str(data.get("tester") or "").strip()[:80]

    def _do(store):
        it = next((x for x in store["items"] if x["id"] == iid), None)
        if not it:
            return ("err", 404, "item inconnu")
        if not (0 <= n < len(it.get("steps") or [])):
            return ("err", 400, "geste inconnu")
        st = store["state"].setdefault(iid, {"status": "untested", "remark": "", "severite": "",
                                             "tester": "", "updated": 0})
        st.setdefault("checks", {})[str(n)] = {"done": done, "comment": comment,
                                               "tester": tester, "updated": time.time()}
        return ("ok", st["checks"])
    res = mutate(_do)
    if res[0] == "err":
        return jsonify({"error": res[2]}), res[1]
    return jsonify({"ok": True, "checks": res[1]})


@testplan_bp.route("/api/tests/item/delete", methods=["POST"])
@require_login
def api_tests_del_item():
    data = request.get_json(silent=True) or {}
    iid = str(data.get("id") or "")

    def _do(store):
        it = next((x for x in store["items"] if x["id"] == iid), None)
        if not it:
            return ("err", 404, "item inconnu")
        if it.get("builtin"):
            return ("err", 400, "item intégré non supprimable")
        store["items"] = [x for x in store["items"] if x["id"] != iid]
        store["state"].pop(iid, None)
        _drop_attachments(store.get("threads", {}).pop(iid, None))
        return ("ok",)
    res = mutate(_do)
    if res[0] == "err":
        return jsonify({"error": res[2]}), res[1]
    return jsonify({"ok": True})


# ─── Export / import d'une recette ──────────────────────────────────────────
# ★ UNE RECETTE EST UN LIVRABLE, PAS UNE DONNÉE PRIVÉE. On la remet à un client,
# on la rejoue sur une autre installation, on la reprend d'un site à l'autre.
# Sans export, elle reste prisonnière d'un fichier sur un serveur — et la seule
# façon de la partager est la capture d'écran.
#
# ⚠ DEUX CHOSES BIEN DISTINCTES, ET LE CHOIX EST EXPLICITE :
#   · le MODÈLE      = les éléments seuls. Ce qu'on veut vérifier. Réutilisable.
#   · la CAMPAGNE    = les éléments PLUS les résultats et les fils de questions.
#     C'est un constat daté, avec des noms de testeurs et des remarques de
#     terrain. Ça ne se diffuse pas par mégarde.
# Le nom du fichier le dit aussi, pour qu'on ne se trompe pas de pièce jointe.

def _recette_export(avec_resultats):
    # ⚠ `mutate` rend ce que RETOURNE le callback, pas le magasin. `mutate(lambda
    # s: None)` sert donc à persister la fusion des nouveaux items intégrés, et
    # rend None — c'est `_load()` qui donne le magasin. Confondre les deux coûte
    # un AttributeError, et c'est ce que faisait la première version.
    mutate(lambda s: None)
    store = _load()
    out = {"format": "bobi.recette", "version": 1,
           "exporte_le": datetime.now().isoformat(timespec="seconds"),
           "items": store.get("items") or []}
    if avec_resultats:
        out["state"] = store.get("state") or {}
        out["threads"] = store.get("threads") or {}
        # Les images voyagent AVEC la campagne : un fil exporté qui dirait « voir la capture »
        # sans la capture serait un aller-retour cassé.
        imgs = {}
        for msgs in out["threads"].values():
            for m in msgs or []:
                for name in m.get("images") or []:
                    path = os.path.join(IMAGES_DIR, name)
                    if _IMAGE_NAME.match(name or "") and os.path.isfile(path):
                        with open(path, "rb") as f:
                            imgs[name] = base64.b64encode(f.read()).decode("ascii")
        if imgs:
            out["images"] = imgs
        # Les pièces jointes texte voyagent de la même façon, et pour la même raison : un fil
        # exporté qui citerait un patch sans le patch serait un aller-retour cassé.
        fics = {}
        for msgs in out["threads"].values():
            for m in msgs or []:
                for f in m.get("files") or []:
                    name = (f or {}).get("name") if isinstance(f, dict) else None
                    path = os.path.join(TEXTS_DIR, name or "")
                    if _TEXT_NAME.match(name or "") and os.path.isfile(path):
                        with open(path, "rb") as fo:
                            fics[name] = base64.b64encode(fo.read()).decode("ascii")
        if fics:
            out["fichiers"] = fics
    return out


@testplan_bp.route("/api/tests/export", methods=["GET"])
@require_perm("settings.edit")
def api_tests_export():
    avec = (request.args.get("resultats") or "") in ("1", "true", "yes")
    data = _recette_export(avec)
    nom = "recette-%s-%s.json" % ("campagne" if avec else "modele",
                                  datetime.now().strftime("%Y%m%d"))
    buf = io.BytesIO(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
    return send_file(buf, mimetype="application/json",
                     as_attachment=True, download_name=nom)


@testplan_bp.route("/api/tests/import", methods=["POST"])
@require_perm("settings.edit")
def api_tests_import():
    """Importe une recette. Par défaut on FUSIONNE ; `remplacer=1` écrase.

    ⚠ LA FUSION EST LE DÉFAUT, ET CE N'EST PAS UN DÉTAIL. Un import qui écrase
    d'office effacerait des résultats saisis par plusieurs personnes, sans
    retour possible — le magasin n'a pas d'historique. On ajoute donc ce qui
    manque et on laisse le reste ; remplacer est un geste explicite."""
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "aucun fichier"}), 400
    # Plafond relevé de 8 à 200 Mo : une campagne exportée embarque ses images.
    brut = f.read(200 * 1024 * 1024)
    try:
        data = json.loads(brut.decode("utf-8"))
    except Exception as e:
        return jsonify({"error": "fichier illisible : %s" % e}), 400
    if data.get("format") != "bobi.recette":
        return jsonify({"error": "ce n'est pas un export de recette"}), 400
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return jsonify({"error": "aucun élément dans le fichier"}), 400
    remplacer = (request.form.get("remplacer") or "") in ("1", "true", "yes")
    compte = {"ajoutes": 0, "ignores": 0, "remplaces": 0, "etats": 0, "messages": 0}

    def _do(store):
        if remplacer:
            compte["remplaces"] = len(store.get("items") or [])
            store["items"] = []
            store["state"] = {}
            store["threads"] = {}
        connus = {x["id"] for x in store["items"]}
        for it in items:
            iid = str(it.get("id") or "").strip()
            if not iid:
                continue
            if iid in connus:
                compte["ignores"] += 1
                continue
            # ⚠ `builtin` NE S'IMPORTE PAS. Il marque les éléments qui viennent du
            # code de CETTE installation et que la fusion au démarrage réinjecte ;
            # l'hériter d'un fichier rendrait l'élément indestructible ici.
            store["items"].append({
                "id": iid, "area": str(it.get("area") or ""),
                "title": str(it.get("title") or ""), "detail": str(it.get("detail") or ""),
                "context": str(it.get("context") or ""), "builtin": False,
            })
            connus.add(iid)
            compte["ajoutes"] += 1
        # ★ FUSION VÉRITABLE DES RÉSULTATS ET DES FILS — c'est ce qui fait de
        # l'export/import un ALLER-RETOUR et pas un aller simple. Une première
        # version faisait `setdefault` : un point déjà connu gardait son état et
        # son fil, donc les réponses revenues du site n'entraient JAMAIS. Le
        # testeur aurait exporté ses questions, nous aurions répondu, et il
        # n'aurait rien vu — sans le moindre message d'erreur.
        #
        # Règles, choisies pour qu'aucun des deux côtés ne perde son travail :
        #   · ÉTAT   — le plus RÉCENT gagne, point par point (champ `updated`).
        #     Un statut n'a qu'une valeur ; le dernier qui a regardé fait foi.
        #   · FIL    — on AJOUTE les messages inconnus et on retrie par date.
        #     Une conversation ne s'écrase pas : les deux moitiés se recousent
        #     par l'identifiant de message, stable depuis sa création.
        for cle, val in (data.get("state") or {}).items():
            local = store["state"].get(cle)
            if local is None:
                store["state"][cle] = val
                compte["etats"] += 1
            else:
                try:
                    plus_recent = float(val.get("updated") or 0) > float(local.get("updated") or 0)
                except (TypeError, ValueError, AttributeError):
                    plus_recent = False
                if plus_recent:
                    store["state"][cle] = val
                    compte["etats"] += 1
        for cle, msgs in (data.get("threads") or {}).items():
            fil = store.setdefault("threads", {}).setdefault(cle, [])
            connus = {m.get("id") for m in fil}
            neufs = [m for m in (msgs or []) if m.get("id") not in connus]
            if neufs:
                fil.extend(neufs)
                fil.sort(key=lambda m: float(m.get("ts") or 0))
                compte["messages"] += len(neufs)
        return ("ok",)

    # Images d'abord, sous leur nom d'origine : les messages fusionnés les citent par ce nom.
    # Une image déjà présente n'est pas réécrite ; une image invalide est ignorée (le message
    # reste, sa vignette sera absente).
    for name, b64 in (data.get("images") or {}).items():
        path = os.path.join(IMAGES_DIR, str(name))
        if not _IMAGE_NAME.match(str(name)) or os.path.exists(path):
            continue
        try:
            blob = base64.b64decode(b64, validate=True)
        except Exception:
            continue
        if len(blob) > IMAGE_MAX_BYTES or _image_kind(blob) != name.rsplit(".", 1)[1]:
            continue
        os.makedirs(IMAGES_DIR, exist_ok=True)
        tmp = os.path.join(IMAGES_DIR, "." + name + ".tmp")
        with open(tmp, "wb") as fo:
            fo.write(blob)
        os.replace(tmp, path)
        compte["images"] = compte.get("images", 0) + 1
    # Mêmes règles pour les pièces jointes texte : nom d'origine, pas de réécriture, et le
    # CONTENU est revalidé — un export est un fichier venu d'ailleurs.
    for name, b64 in (data.get("fichiers") or {}).items():
        path = os.path.join(TEXTS_DIR, str(name))
        if not _TEXT_NAME.match(str(name)) or os.path.exists(path):
            continue
        try:
            blob = base64.b64decode(b64, validate=True)
        except Exception:
            continue
        if text_refus(blob, name):
            continue
        os.makedirs(TEXTS_DIR, exist_ok=True)
        tmp = os.path.join(TEXTS_DIR, "." + name + ".tmp")
        with open(tmp, "wb") as fo:
            fo.write(blob)
        os.replace(tmp, path)
        compte["fichiers"] = compte.get("fichiers", 0) + 1
    mutate(_do)
    return jsonify({"ok": True, **compte, "avec_resultats": bool(data.get("state"))})
