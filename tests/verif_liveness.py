#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Liveness witness of the background loops (app/liveness.py) and its watchdog.

Contract checked:
 (1) a loop that stops completing ticks → EXACTLY ONE error alert, whatever the number of
     watchdog passes, written in the base with kind=liveness and its i18n key (fr + en) ;
 (2) the loop resumes → one info alert, then silence ;
 (3) intent — a loop not expected to run never alarms: never armed, disarmed by its stop(),
     declared for the other controller role, or not instrumented ;
 (4) an exception in a tick: the loop survives, the traceback is logged (rate-limited), the beat
     is WITHHELD — a loop spinning on exceptions ends up stale ;
 (5) per-item pass: one failing item does not skip the others ; a pass where every item fails
     is not a completed pass ;
 (6) a STEP of a loop: the parent stalls → one alert (the parent's), not one per step ; the
     parent turns without the step → the step is reported ;
 (7) an alert that cannot be written (base locked) is retried, not lost ;
 (8) who watches the watchdog: `watch_watchdog()` reports once, restarts a dead thread, reports
     the recovery ; the real thread beats ;
 (9) registry ↔ code: every loop declared instrumented is beaten in the file it names, every
     name beaten in the code is declared, service loops stay not instrumented ;
(10) `main.surveillance()`: no statement of the loop body can raise outside a try (the thread
     used to end for good on a failed alert write), and its beat comes after the work ;
(11) `gpu.sample_all()`: one node that raises does not skip the nodes after it ;
(12) `/api/liveness`: login required, returns the snapshot.

Throwaway base, no network, fake clock (no sleep but 2 × ≤1 s waits on the real thread).
Mutations: `LIVENESS_SRC`, `GPU_SRC` load the module from a mutated copy ; `MAIN_SRC`,
`REPO_SRC` point the source checks at a mutated copy — the files of the repository are never
touched.

    ./venv/bin/python tests/verif_liveness.py
"""
import ast
import copy
import importlib.util
import json
import logging
import os
import re
import sys
import tempfile
import time

_R = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _R)
os.chdir(_R)

from app import config, database, media_registry                # noqa: E402
_chemin = os.path.join(tempfile.mkdtemp(prefix="verif_liveness_"), "db.sqlite")
config.DB_PATH = _chemin
database.DB_PATH = _chemin
media_registry.MEDIA_DB_PATH = os.path.join(os.path.dirname(_chemin), "db_medias.db")
database._tls.__dict__.pop("conn", None)
database.init_db()

import app                                                      # noqa: E402


def _charger(nom, env):
    if os.environ.get(env):
        spec = importlib.util.spec_from_file_location("app." + nom, os.environ[env])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["app." + nom] = mod
        spec.loader.exec_module(mod)
        setattr(app, nom, mod)
        return mod
    return importlib.import_module("app." + nom)


lv = _charger("liveness", "LIVENESS_SRC")
REGISTRY = copy.deepcopy(lv._loops)          # as declared at import, before the tests reset it
SRC = os.environ.get("REPO_SRC") or _R       # root the source checks read
MAIN = os.environ.get("MAIN_SRC") or os.path.join(_R, "main.py")

ko = []


def ok(cond, titre, detail=""):
    print("%s %s" % ("  ok  " if cond else " ÉCHEC", titre))
    if not cond:
        print("         %s" % (detail,))
        ko.append(titre)


T = [1000.0]
lv._clock = lambda: T[0]

# Every alert the module ASKS for is counted here, before the base: the anti-bounce of
# `db_add_alert` could mute a repeat and make "exactly one row" true for the wrong reason.
demandes = []
_vrai_alert = lv._alert


def _alert_compte(key, level, params):
    demandes.append((key, level))
    return _vrai_alert(key, level, params)


lv._alert = _alert_compte


def reset(role="active"):
    lv._loops.clear()
    lv._role = None
    lv._wd_reported = None
    lv._wd_started_at = None
    lv.declare(lv.WATCHDOG, lv.WATCHDOG_PERIOD_S, role="any")
    if role:
        lv.set_role(role)
    del demandes[:]
    db = database.get_db()
    for (nom,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'alert%'").fetchall():
        db.execute("DELETE FROM %s" % nom)
    db.commit()


def alertes():
    return [dict(r) for r in database.get_db().execute(
        "SELECT niveau, kind, msg_key, msg_params, message FROM alerts ORDER BY id")]


def passes(n, step):
    """n watchdog passes, the clock advancing `step` seconds before each."""
    out = []
    for _ in range(n):
        T[0] += step
        out += lv.check()
    return out


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


cap = Capture()
journal = logging.getLogger("verif_liveness")
journal.addHandler(cap)
journal.propagate = False

# ── (1) stale → exactly one alert ─────────────────────────────────────────────────────────────
print("(1) stalled loop")
reset()
lv.declare("t-loop", 5, autostart=True)
lv.set_role("active")
lv.beat("t-loop")
ok(lv.threshold_s(lv._loops["t-loop"]) == 60.0, "threshold = max(3 × period, 60 s)",
   lv.threshold_s(lv._loops["t-loop"]))
ok(passes(5, 10) == [] and alertes() == [], "50 s without a beat: nothing yet", alertes())
tr = passes(1, 15)
ok(tr == [("t-loop", "stale")], "65 s without a beat: reported", tr)
passes(30, 10)
a = alertes()
ok(len(a) == 1 and len(demandes) == 1,
   "EXACTLY one alert after 31 more passes (one line per stall)", (len(a), len(demandes)))
ok(a and a[0]["niveau"] == "error" and a[0]["kind"] == "liveness"
   and a[0]["msg_key"] == "alert.liveness.boucle_figee", "error, kind=liveness, i18n key", a[:1])
p = json.loads(a[0]["msg_params"]) if a else {}
ok(p.get("name") == "t-loop" and p.get("age") == 65 and p.get("period") == 5,
   "the alert names the loop, the age and the period", p)
ok(a and "t-loop" in a[0]["message"] and "alert." not in a[0]["message"],
   "canonical French sentence rendered", a[0]["message"] if a else None)
ok("t-loop" in lv.snapshot()["stale"], "snapshot lists it stale", lv.snapshot()["stale"])

# ── (2) resume → one info ─────────────────────────────────────────────────────────────────────
print("(2) resume")
T[0] += 5
lv.beat("t-loop")
tr = lv.check()
ok(tr == [("t-loop", "resumed")], "first pass after a beat: resumed", tr)
for _ in range(20):
    T[0] += 5
    lv.beat("t-loop")
    lv.check()
a = alertes()
ok(len(a) == 2 and a[1]["niveau"] == "info" and a[1]["msg_key"] == "alert.liveness.boucle_reprise"
   and a[1]["kind"] == "liveness" and len(demandes) == 2,
   "one info alert, then silence", ([(x["niveau"], x["msg_key"]) for x in a], len(demandes)))
ok(json.loads(a[1]["msg_params"]).get("dur") == 305 if len(a) > 1 else False,
   "the info carries how long it was reported stalled", a[1]["msg_params"] if len(a) > 1 else None)
T[0] += 200
lv.check()
# Asked, not necessarily written: the anti-bounce of `db_add_alert` folds a second stall of the
# SAME loop inside its window into the episode of the first (figures are masked in its signature).
ok(len(demandes) == 3 and demandes[-1] == ("alert.liveness.boucle_figee", "error"),
   "a SECOND stall is reported again (the existing anti-bounce then decides)", demandes)

# never beaten since it was armed
reset()
lv.declare("t-never", 5, autostart=True)
lv.set_role("active")
passes(8, 10)
a = alertes()
ok(len(a) == 1 and a[0]["msg_key"] == "alert.liveness.boucle_jamais_passee",
   "a loop that never completed a tick since boot is reported too, once", [x["msg_key"] for x in a])
ok(len(demandes) == 1, "…asked once", demandes)

# ── (3) intent ────────────────────────────────────────────────────────────────────────────────
print("(3) loops not expected to run")
reset()
lv.declare("t-setting-off", 5, autostart=False)                 # service disabled: start() never ran
lv.declare("t-standby-only", 5, role="standby", autostart=True)
lv.declare("t-not-instr", 5, autostart=True, instrumented=False)
lv.declare("t-stopped", 5, autostart=False)
lv.set_role("active")
lv.arm("t-stopped")
lv.beat("t-stopped")
lv.disarm("t-stopped")                                          # stop() called on purpose
lv.beat("t-stopped")                                            # the last tick ends after stop()
lv.beat("t-standby-only")                                       # even if something beat once
ok(passes(40, 10) == [] and alertes() == [], "400 s: no alert for any of the four", alertes())
etats = {r["name"]: r["state"] for r in lv.snapshot()["loops"]}
ok(etats["t-setting-off"] == "idle" and etats["t-standby-only"] == "idle"
   and etats["t-stopped"] == "idle" and etats["t-not-instr"] == "not_instrumented",
   "snapshot says idle / not_instrumented", etats)
lv.arm("t-setting-off")                                         # the setting is turned on, start() runs
tr = passes(8, 10)
ok(tr == [("t-setting-off", "stale")], "armed by its start(), then silent: reported", tr)
reset("standby")
lv.declare("t-active-only", 5, role="active", autostart=True)
lv.declare("t-probe", 15, role="standby", autostart=False)
lv.set_role("standby")
ok(passes(20, 10) == [], "standby controller: active-only loops are not judged", alertes())
lv.beat("t-probe", 15)                                          # first beat arms an on-demand loop
tr = passes(8, 10)
ok(tr == [("t-probe", "stale")], "standby: its own probe loop IS judged once it has run", tr)

# ── (4) exception in a tick ───────────────────────────────────────────────────────────────────
print("(4) exception in a tick")
reset()
lv.declare("t-boom", 5, autostart=True)
lv.set_role("active")
appels = []


def casse():
    appels.append(1)
    raise RuntimeError("boom")


res, leve = [], None
try:
    for _ in range(5):
        T[0] += 2
        res.append(lv.tick("t-boom", casse, log=journal))
except Exception as e:                                           # noqa: BLE001
    leve = e
ok(leve is None and res == [False] * 5 and len(appels) == 5,
   "5 failing ticks: tick() never raises, the loop keeps turning", (leve, res))
ok(lv._loops["t-boom"]["last_beat"] is None and lv._loops["t-boom"]["beats"] == 0,
   "beat WITHHELD on a failed tick", lv._loops["t-boom"]["beats"])
ok(len(cap.records) == 1 and cap.records[0].levelno >= logging.WARNING
   and cap.records[0].exc_info and "boom" in cap.records[0].getMessage(),
   "logged once at ERROR with its traceback (5 failures in 10 s)",
   [(r.levelname, r.getMessage()) for r in cap.records])
T[0] += 61
lv.tick("t-boom", casse, log=journal)
ok(len(cap.records) == 2 and "4 more" in cap.records[1].getMessage(),
   "next report a minute later, with the count of muted failures",
   [r.getMessage() for r in cap.records])
tr = lv.check()
a = alertes()
ok(tr == [("t-boom", "stale")] and len(a) == 1, "a loop spinning on exceptions ends up STALE", tr)
p = json.loads(a[0]["msg_params"]) if a else {}
ok(p.get("fails") == 6 and "boom" in str(p.get("err")), "the alert carries the failures and the last error", p)
ok(lv.tick("t-boom", lambda x, k=0: None, 1, k=2, log=journal) is True
   and lv._loops["t-boom"]["beats"] == 1 and lv._loops["t-boom"]["fails_since_beat"] == 0,
   "a tick that goes through beats (arguments passed on)", lv._loops["t-boom"])

# ── (5) per-item pass ─────────────────────────────────────────────────────────────────────────
print("(5) per-item pass")
reset()
vus = []


def un(x):
    vus.append(x)
    if x == "b":
        raise ValueError("bad item")


done, failed = lv.each("t-items", ["a", "b", "c", "d"], un, log=journal)
ok(vus == ["a", "b", "c", "d"] and (done, failed) == (3, 1),
   "item b raises: c and d are still processed", (vus, done, failed))
ok(lv.completed(3, 1) and lv.completed(0, 0) and not lv.completed(0, 4),
   "completed(): one broken item is a completed pass, all items failing is not", "")

# ── (6) step of a loop ────────────────────────────────────────────────────────────────────────
print("(6) steps run inline by a loop")
reset()
lv.declare("t-parent", 5, autostart=True, slack_s=60)
for s in ("a", "b", "c"):
    lv.declare("t-parent." + s, 5, autostart=True, slack_s=60, parent="t-parent")
lv.set_role("active")
for _ in range(3):                       # the tick lasts 20 s: steps beat well before the parent
    for s in ("a", "b", "c"):
        lv.beat("t-parent." + s)
    T[0] += 20
    lv.beat("t-parent")
    T[0] += 5
tr = passes(40, 10)
ok(tr == [("t-parent", "stale")] and len(alertes()) == 1 and len(demandes) == 1,
   "the parent stops: ONE alert, not one per step", tr)
reset()
lv.declare("t-parent", 5, autostart=True, slack_s=60)
for s in ("a", "b"):
    lv.declare("t-parent." + s, 5, autostart=True, slack_s=60, parent="t-parent")
lv.set_role("active")
tr = []
for _ in range(40):                      # the parent turns, step b raises at every tick
    T[0] += 5
    lv.beat("t-parent.a")
    lv.beat("t-parent")
    tr += lv.check()
ok(tr == [("t-parent.b", "stale")] and len(alertes()) == 1 and len(demandes) == 1,
   "the parent turns without step b: step b is reported, once", tr)

# ── (7) alert that cannot be written ──────────────────────────────────────────────────────────
print("(7) alert write fails")
reset()
lv.declare("t-db", 5, autostart=True)
lv.set_role("active")
lv.beat("t-db")
T[0] += 100
essais = []


def verrou(key, level, params):
    essais.append(key)
    raise RuntimeError("database is locked")


r1 = lv.check(alert=verrou)
r2 = lv.check(alert=verrou)
ok(r1 == [] and r2 == [] and len(essais) == 2 and not lv._loops["t-db"]["stale"],
   "write refused twice: tried twice, flag not set", (r1, r2, essais))
r3 = lv.check()
ok(r3 == [("t-db", "stale")] and len(alertes()) == 1, "base back: the alert is written, once", r3)

# ── (8) who watches the watchdog ──────────────────────────────────────────────────────────────
print("(8) the watchdog is watched")
reset()
ok(lv.watch_watchdog() is None and alertes() == [], "watchdog never started (tools, tests): silent", "")
lv._wd_started_at = T[0]
lv.beat(lv.WATCHDOG)
T[0] += 30
ok(lv.watch_watchdog() is None, "30 s: fine", "")
T[0] += 40
lance = []
_vrai_start = lv.start_watchdog
lv.start_watchdog = lambda: lance.append(1)
lv._wd_thread = None                                           # the thread is gone
r = [lv.watch_watchdog() for _ in range(5)]
a = alertes()
ok(r[0] == "stale" and r[1:] == [None] * 4 and len(a) == 1
   and a[0]["msg_key"] == "alert.liveness.chien_de_garde_fige" and a[0]["niveau"] == "error"
   and len(demandes) == 1,
   "70 s without a pass: ONE error alert over 5 calls", (r, [x["msg_key"] for x in a]))
ok(len(lance) == 5, "dead thread: restart attempted at every call until it is back", len(lance))
T[0] += 10
lv.beat(lv.WATCHDOG)
r = [lv.watch_watchdog() for _ in range(3)]
a = alertes()
ok(r == ["resumed", None, None] and len(a) == 2 and a[1]["niveau"] == "info",
   "it passes again: one info", (r, len(a)))
ok(lv.watch_watchdog(alert=verrou) is None, "watch_watchdog() never raises", "")
T[0] += 500
leve = None
try:
    lv.watch_watchdog(alert=verrou)
except Exception as e:                                           # noqa: BLE001
    leve = e
ok(leve is None, "…even when the alert write fails", leve)
lv.start_watchdog = _vrai_start
# the real thread, real clock
reset()
lv._clock = time.monotonic
lv.WATCHDOG_PERIOD_S, _p = 0.05, lv.WATCHDOG_PERIOD_S
lv._wd_thread = None
th = lv.start_watchdog()
t0 = time.monotonic()
while lv._loops[lv.WATCHDOG]["beats"] < 3 and time.monotonic() - t0 < 1.0:
    time.sleep(0.02)
ok(lv._loops[lv.WATCHDOG]["beats"] >= 3 and th.is_alive() and lv.start_watchdog() is th,
   "the real watchdog thread beats ; start is idempotent", lv._loops[lv.WATCHDOG]["beats"])
s = lv.snapshot()
ok(s["watchdog"]["thread_alive"] and s["watchdog"]["age_s"] is not None and s["role"] == "active",
   "snapshot exposes the watchdog's own beat", s["watchdog"])
lv._wd_stop.set()
th.join(1.0)
lv.WATCHDOG_PERIOD_S = _p
lv._clock = lambda: T[0]

# ── (9) registry ↔ code ───────────────────────────────────────────────────────────────────────
print("(9) registry and code agree")
battus = {}
for base in ("main.py", "app"):
    chemin = os.path.join(SRC, base)
    fichiers = [chemin] if os.path.isfile(chemin) else [
        os.path.join(d, f) for d, _, fs in os.walk(chemin) for f in fs if f.endswith(".py")]
    for f in fichiers:
        if os.path.basename(f) == "liveness.py":
            continue
        txt = open(f, encoding="utf-8").read()
        for m in re.finditer(r"""liveness\.(beat|tick)\(\s*["']([a-z0-9.\-]+)["']""", txt):
            battus.setdefault(m.group(2), set()).add(os.path.relpath(f, SRC))
        # each() + completed() + beat(): the beat is the one counted above
instr = {n: e for n, e in REGISTRY.items() if e["instrumented"] and n != lv.WATCHDOG}
manquants = sorted(n for n, e in instr.items()
                   if e["where"].split(":")[0] not in battus.get(n, ()))
ok(len(instr) >= 30, "at least 30 loops and steps declared instrumented", len(instr))
ok(not manquants, "every loop declared instrumented is beaten in the file it names", manquants)
ok(not sorted(set(battus) - set(REGISTRY)), "every name beaten in the code is declared",
   sorted(set(battus) - set(REGISTRY)))
fantomes = []
for n, e in REGISTRY.items():
    f, _, fn = e["where"].partition(":")
    p_ = os.path.join(_R, f)
    if f.startswith("services/") and not os.path.isfile(p_):
        continue                         # service not installed on this instance
    if not os.path.isfile(p_) or ("def %s(" % fn) not in open(p_, encoding="utf-8").read():
        fantomes.append((n, e["where"]))
ok(not fantomes, "every `where` names a function that exists", fantomes)
non = {n for n, e in REGISTRY.items() if not e["instrumented"]}
ok("ptp-sampler" not in non and REGISTRY["ptp-sampler"]["autostart"],
   "ptp-sampler: instrumented and armed at boot", "")
ok(all(not e["instrumented"] for e in REGISTRY.values() if e["where"].startswith("services/")),
   "service loops: listed, none judged", "")
reset(role=None)
for n, e in REGISTRY.items():
    lv._loops[n] = copy.deepcopy(e)
lv.set_role("active")
tr = passes(200, 10)
figees = sorted(n for n, w in tr if w == "stale")
attendues = sorted(n for n, e in REGISTRY.items() if e["instrumented"] and e["autostart"]
                   and e["role"] in ("active", "any") and n != lv.WATCHDOG and not e["parent"])
ok(figees == attendues and "ptp-sampler" in figees and len(alertes()) == len(attendues),
   "real registry, active role, nothing beats for 2000 s: one alert per autostart loop (%d), "
   "none for steps, on-demand, standby or non-instrumented loops" % len(attendues),
   sorted(set(figees) ^ set(attendues)))
ok("surveillance" in attendues and "ha-peer-probe" not in attendues, "surveillance in, standby probe out", "")

# ── (10) main.surveillance() ──────────────────────────────────────────────────────────────────
print("(10) main.surveillance()")
arbre = ast.parse(open(MAIN, encoding="utf-8").read())
fn = [n for n in ast.walk(arbre) if isinstance(n, ast.FunctionDef) and n.name == "surveillance"][0]
boucle = [n for n in fn.body if isinstance(n, ast.While)][0]


def _sur(stmt):
    """Statement that cannot end the thread: a try that catches Exception, an import, a plain
    assignment of a constant / time.monotonic(), a for whose body is such statements, a call to
    liveness.* (never raises) or time.sleep."""
    if isinstance(stmt, ast.Try):
        return any(h.type is None or (isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException"))
                   for h in stmt.handlers)
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return True
    if isinstance(stmt, ast.Assign):
        v = ast.unparse(stmt.value)
        return isinstance(stmt.value, ast.Constant) or v in ("time.monotonic()", 'c["vmid"]', "c['vmid']")
    if isinstance(stmt, ast.For):
        return all(_sur(s) for s in stmt.body)
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        return ast.unparse(stmt.value.func) in ("time.sleep", "liveness.watch_watchdog")
    return False


nus = [(s.lineno, ast.unparse(s)[:60]) for s in boucle.body if not _sur(s)]
ok(not nus, "no statement of the loop body can raise outside a try", nus)
src_boucle = ast.unparse(boucle)
i_wt, i_beat = src_boucle.find("_watchdog_tick("), src_boucle.find("liveness.beat('surveillance')")
ok(0 < i_wt < i_beat and src_boucle.count("liveness.beat('surveillance')") == 1,
   "ONE beat, after the tick's last piece of work", (i_wt, i_beat))
ok("if _tick_ok:\n" in src_boucle and src_boucle.count("_tick_ok = False") == 2,
   "beat withheld when containers or the fleet inventory could not be read", "")
ok("liveness.watch_watchdog()" in src_boucle, "surveillance looks back at the watchdog", "")
txt_main = open(MAIN, encoding="utf-8").read()
i_role, i_wd, i_thr = (txt_main.find("liveness.set_role("), txt_main.find("liveness.start_watchdog()"),
                       txt_main.find("threading.Thread(target=surveillance"))
ok(0 < i_role < i_wd < i_thr, "boot: role set, watchdog started, THEN the loops (both roles)", (i_role, i_wd, i_thr))

# ── (11) gpu.sample_all ───────────────────────────────────────────────────────────────────────
print("(11) gpu.sample_all(): per-node isolation")
gpu = _charger("gpu", "GPU_SRC")
mesures = []


def _mesure(host):
    mesures.append(host)
    if host == "h2":
        raise OSError("node 2 answers garbage")
    return [{"index": 0}]


gpu.db_get_nodes = lambda: [{"id": 1, "host": "h1"}, {"id": 2, "host": "h2"}, {"id": 3, "host": "h3"}]
gpu.measure_host = _mesure
gpu._cfg = lambda k, d=None: d
leve = None
try:
    gpu.sample_all(force=True)
except Exception as e:                                           # noqa: BLE001
    leve = e
ok(leve is None and mesures == ["h1", "h2", "h3"] and sorted(gpu.latest()) == [1, 3],
   "node 2 raises: node 3 is still sampled", (leve, mesures, sorted(gpu.latest())))

# ── (12) route ────────────────────────────────────────────────────────────────────────────────
print("(12) /api/liveness")
from app import i18n                                             # noqa: E402
cles = ("alert.liveness.boucle_figee", "alert.liveness.boucle_jamais_passee",
        "alert.liveness.boucle_reprise", "alert.liveness.chien_de_garde_fige")
ok(all(i18n.existe(k, "fr") and i18n.existe(k, "en") for k in cles), "the four alert keys exist in fr and en", "")
fr = json.load(open(os.path.join(_R, "i18n", "fr.json"), encoding="utf-8"))
en = json.load(open(os.path.join(_R, "i18n", "en.json"), encoding="utf-8"))
ok(all(sorted(re.findall(r"\{(\w+)\}", fr[k])) == sorted(re.findall(r"\{(\w+)\}", en[k])) for k in cles),
   "same placeholders in both languages", "")
ok(all(not re.search(r"[^ \s][:;!?]|[ ][:;!?]", fr[k].replace("{", "").replace("}", "")) for k in cles),
   "French: U+00A0 before : ; ! ?", [fr[k] for k in cles])
ok("liveness" in database.ALERT_KINDS, "kind `liveness` is in the closed vocabulary", "")
src_route = open(os.path.join(_R, "app", "routes", "monitoring_api.py"), encoding="utf-8").read()
m = re.search(r'@bp\.route\("/api/liveness", methods=\["GET"\]\)\n@require_login\ndef api_liveness', src_route)
ok(bool(m), "route declared GET-only behind @require_login", "")
try:
    from flask import Flask
    from app.routes import bp
    appli = Flask("verif_liveness")
    appli.secret_key = "x"
    appli.register_blueprint(bp)
    cl = appli.test_client()
    r = cl.get("/api/liveness", headers={"Accept": "application/json"})
    ok(r.status_code in (401, 302, 303), "anonymous: refused (%s)" % r.status_code, r.status_code)
    ok(cl.post("/api/liveness").status_code == 405, "read-only: POST refused", "")
    from app.routes import monitoring_api
    with appli.test_request_context("/api/liveness"):
        d = monitoring_api.api_liveness.__wrapped__().get_json()
    ok(set(d) == {"role", "watchdog", "stale", "loops", "monitor"} and isinstance(d["loops"], list),
       "payload = the snapshot", sorted(d))
except Exception as e:                                           # noqa: BLE001
    ok(False, "route exercised through Flask", repr(e))

print()
if ko:
    print("ÉCHEC : %d point(s) — %s" % (len(ko), "; ".join(ko)))
    sys.exit(1)
print("OK — liveness witness of the background loops")
