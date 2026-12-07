#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Live state shared between the orchestrator's processes (app/live_state.py, 2026-12-05).

Step A of the process split: the monitoring fills its caches in one process, the web reads them
in another, without touching the readers. Checked here with REAL processes (throwaway run dir):
  1. single process (no role): the shared names stay plain dicts — nothing changes;
  2. a monitor process publishes, a web process reads: tuple keys, get / in / items / len;
  3. web side: the view follows a new publication; a write raises instead of vanishing;
  4. app.metrics in the web role: its caches are views, `from app.metrics import x` included,
     and its read functions (etat_flux, panne_en_cours) answer from the snapshot;
  5. an unknown name in share() is refused at import, not discovered as an empty page.

    ./venv/bin/python tests/verif_live_state.py
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import time

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)

ko = 0
RUN = tempfile.mkdtemp(prefix="verif_live_")


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


def lancer(role, code):
    env = dict(os.environ, BOBI_LIVE_DIR=RUN, PYTHONPATH=RACINE)
    env.pop("BOBI_PROCESS_ROLE", None)
    if role:
        env["BOBI_PROCESS_ROLE"] = role
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=env, cwd=RACINE,
                       capture_output=True, text=True, timeout=60)
    return r.returncode, (r.stdout + r.stderr).strip()


print("1. single process")
rc, out = lancer(None, """
    from app import live_state as L
    ns = {"c": {1: 2}}
    L.share(ns, "t1", ("c",))
    print(type(ns["c"]).__name__)
""")
verifie(rc == 0 and out == "dict", "no role → the dict stays a dict", out)

print("2. monitor publishes, web reads")
rc, out = lancer("monitor", """
    from app import live_state as L
    ns = {"c": {(7, "rx", 0): {"kind": "stalled"}, 8: 1.5}}
    L.share(ns, "t2", ("c",))
    print(L.publish("t2") > 0)
""")
verifie(rc == 0 and out.endswith("True"), "the monitor writes its snapshot", out)
st = os.stat(os.path.join(RUN, "t2.pkl"))
verifie(oct(st.st_mode & 0o777) == "0o600", "snapshot readable by its owner only", oct(st.st_mode & 0o777))
rc, out = lancer("web", """
    from app import live_state as L
    ns = {"c": {}}
    L.share(ns, "t2", ("c",))
    v = ns["c"]
    print(type(v).__name__, v.get((7, "rx", 0)), (7, "rx", 0) in v, 8 in v, len(v),
          sorted(map(str, v)), v.get(99, "absent"))
""")
verifie(rc == 0 and out == "View {'kind': 'stalled'} True True 2 [\"(7, 'rx', 0)\", '8'] absent",
        "the web view reads the published state", out)

print("3. web view follows publications; writes raise")
from app import live_state as L                                               # noqa: E402
os.environ["BOBI_PROCESS_ROLE"] = "web"
L.RUN_DIR = RUN
ns = {"c": {}}
L.share(ns, "t2", ("c",))
v = ns["c"]
verifie(v.get(8) == 1.5, "first read")
lancer("monitor", """
    from app import live_state as L
    ns = {"c": {8: 2.5}}
    L.share(ns, "t2", ("c",))
    L.publish("t2")
""")
time.sleep(L.RELOAD_MIN_S + 0.05)
verifie(v.get(8) == 2.5 and (7, "rx", 0) not in v, "a new publication is seen", dict(v))
try:
    v[1] = 2
    verifie(False, "★★★ a write in the web process raises", "accepted")
except TypeError:
    verifie(True, "★★★ a write in the web process raises")
age = L.age("t2")
verifie(age is not None and age < 30, "the age of the snapshot is known", age)
os.environ.pop("BOBI_PROCESS_ROLE")

print("4. app.metrics in the web role")
rc, out = lancer("monitor", """
    from app import metrics as M, live_state as L
    M.flux_etat_cache[1528] = {"tx:video:0": {"stalled": True}}
    M.latency_cache[1528] = 12.5
    M._pannes[(1528, "rx", 0)] = {"kind": "stalled", "since": 1.0, "ident": "x", "niveau": "error"}
    L.publish("metrics")
    print("ok")
""")
verifie(rc == 0 and out.endswith("ok"), "monitor role publishes the metrics module", out[-300:])
rc, out = lancer("web", """
    from app.metrics import latency_cache, flux_etat_cache
    from app import metrics as M
    print(type(latency_cache).__name__, latency_cache.get(1528), latency_cache is M.latency_cache,
          bool(M.etat_flux(1528, "tx", "video", 0)), bool(M.panne_en_cours(1528, "rx", 0)))
""")
verifie(rc == 0 and out.startswith("View 12.5 True True"),
        "★★★ readers get the monitor's values, imported names included", out[-400:])
verifie(rc == 0 and out.endswith("True"), "panne_en_cours answers from the snapshot", out[-200:])

print("4b. samplers in the web role: node health, PTP")
rc, out = lancer("monitor", """
    from app import node_health as N, ptp as P, live_state as L
    N._last["3"] = {"cpu": 41}
    P._last_status[3] = {"locked": True}
    L.publish_all(force=True)
    print("ok")
""")
verifie(rc == 0 and out.endswith("ok"), "monitor publishes node_health and ptp", out[-300:])
rc, out = lancer("web", """
    from app import node_health as N, ptp as P
    print(N.latest()["nodes"].get("3"), P.cached_status(3))
""")
verifie(rc == 0 and out.startswith("{'cpu': 41}") and "locked" in out,
        "latest() and cached_status() answer from the snapshot", out[-300:])

print("4c. heavy history on its own cadence")
nsl, nsh = {"vite": {1: 1}}, {"lent": {1: 1}}
os.environ["BOBI_PROCESS_ROLE"] = "all"  # declare without starting the publisher
L.share(nsl, "t4_live", ("vite",))
L.share(nsh, "t4_stats", ("lent",), period_s=30.0)
L._published_at.clear()
L.publish_all()
m1 = {m: os.stat(os.path.join(RUN, m + ".pkl")).st_mtime_ns for m in ("t4_live", "t4_stats")}
L._published_at["t4_live"] -= 1.0
time.sleep(0.01)
L.publish_all()
m2 = {m: os.stat(os.path.join(RUN, m + ".pkl")).st_mtime_ns for m in ("t4_live", "t4_stats")}
verifie(m2["t4_live"] != m1["t4_live"] and m2["t4_stats"] == m1["t4_stats"],
        "the live snapshot is republished, the 30 s one is not", (m1, m2))
os.environ.pop("BOBI_PROCESS_ROLE")

print("4d. web → monitor requests")
MOD = os.path.join(RUN, "mod")
os.makedirs(MOD, exist_ok=True)
with open(os.path.join(MOD, "faux_moniteur.py"), "w") as f:
    f.write(textwrap.dedent("""
        from app.live_state import runs_in_monitor, share
        etat = {"resets": []}

        @runs_in_monitor("faux.reset")
        def reset(vmid):
            etat["resets"].append(vmid)

        @runs_in_monitor("faux.calcul", wait_s=5)
        def calcul(a, b=1):
            if a < 0:
                raise ValueError("negative")
            return {"somme": a + b, "resets": list(etat["resets"])}

        share(globals(), "faux", ("etat",))
    """))
moniteur = subprocess.Popen(
    [sys.executable, "-c", "import faux_moniteur, time; time.sleep(30)"],
    env=dict(os.environ, BOBI_LIVE_DIR=RUN, BOBI_PROCESS_ROLE="monitor",
             PYTHONPATH=RACINE + os.pathsep + MOD), cwd=RACINE)
try:
    rc, out = lancer("web", """
        import sys, time
        sys.path.insert(0, %r)
        import faux_moniteur as F
        t0 = time.monotonic()
        r0 = F.reset(1528)                       # fire and forget
        dt0 = time.monotonic() - t0
        r = F.calcul(2, b=3)                     # waits for the monitor
        time.sleep(0.3)
        vue = F.etat.get("resets")
        try:
            F.calcul(-1)
            err = "accepted"
        except RuntimeError as e:
            err = "refused" if "negative" in str(e) else str(e)
        print(r0, dt0 < 0.2, r["somme"], r["resets"], vue, err)
    """ % MOD)
    verifie(rc == 0 and out == "None True 5 [1528] [1528] refused",
            "★★★ fire-and-forget, result, snapshot refreshed, error carried back", out[-400:])
finally:
    moniteur.kill()
rc, out = lancer("web", """
    import sys
    sys.path.insert(0, %r)
    from app import live_state as L
    import faux_moniteur as F
    L.runs_in_monitor("faux.lent", wait_s=0.3)(lambda: 1)
    try:
        L._remote("faux.lent", (), {}, 0.3)
        print("answered")
    except TimeoutError:
        print("timeout")
""" % MOD)
verifie(out.endswith("timeout"), "no monitor → TimeoutError, not a hang", out[-200:])

print("5. unknown name refused")
rc, out = lancer(None, """
    from app import live_state as L
    try:
        L.share({"a": {}}, "t5", ("a", "b"))
        print("accepted")
    except KeyError:
        print("refused")
""")
verifie(out == "refused", "share() with an unknown name raises", out)

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)
