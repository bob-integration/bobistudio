# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Liveness witness of the orchestrator's background loops.

Every long-lived loop thread publishes a BEAT after each tick that completed its work. A
separate watchdog thread compares the age of the last beat to the period the loop DECLARED and
raises one alert per stall (error), then one when the loop resumes (info). Before this module
(2026-11-12) no loop said it was alive: `surveillance()` could stop for good on a failed DB
write and nothing told the operator that containers were no longer supervised.

Three rules:

- A beat is a dict write under a lock, monotonic time. No DB access per beat, none per watchdog
  pass either: the DB is touched only on a TRANSITION (stall, resume).
- The beat comes AFTER the work, never before. A loop that spins on exceptions emits no beat and
  shows as stale, which is what it is.
- Intent matters. A loop is judged only while it is EXPECTED to run: declared for the current
  controller role (`set_role`), or armed by its own `start()` and not disarmed by its `stop()`.
  A service switched off in Settings never arms its loop, so it never alarms.

Who watches the watchdog: it beats like any loop (`WATCHDOG`), and the loops it watches look
back at it — `watch_watchdog()` is called by `main.surveillance()` on the active controller and
by `ha._watchdog_loop()` on the standby. A dead watchdog thread is restarted and reported. If
both sides are dead, `/api/liveness` still tells: `snapshot()` computes staleness on the fly,
it does not depend on the watchdog having run.

Usage in a loop:

    while True:
        liveness.tick("my-loop", do_one_pass, log=log)   # beat on success, logged on failure
        time.sleep(PERIOD_S)

or, to keep an existing try/except:

        try:
            do_one_pass()
            liveness.beat("my-loop")
        except Exception:
            liveness.fail("my-loop", log)

Service submodules must run on older cores: they import this module lazily and tolerate its
absence (`try: from app import liveness / except ImportError: liveness = None`).
"""

import logging
import os
import threading
import time

log = logging.getLogger(__name__)

WATCHDOG = "liveness-watchdog"
WATCHDOG_PERIOD_S = 10.0      # watchdog pass: a walk over ~40 dict entries
STALE_PERIODS = 3             # a loop is stale after this many missed periods...
STALE_FLOOR_S = 60.0          # ...but never before this delay (a 0.25 s loop may pause 1 s)
FAIL_LOG_EVERY_S = 60.0       # one traceback per loop per minute at most
ALERT_KIND = "liveness"       # database.ALERT_KINDS

_clock = time.monotonic       # replaced by a fake clock in tests/verif_liveness.py
_lock = threading.RLock()
_loops = {}
_role = None
_wd_thread = None
_wd_stop = threading.Event()
_wd_started_at = None         # watchdog start (clock time): reference before its first beat
_wd_reported = None           # watch_watchdog(): clock time of the stall alert, None = none out


def declare(name, period_s, where="", role="active", autostart=True, instrumented=True,
            slack_s=0.0, note="", parent=None):
    """Registers a loop.

    `role`: controller role it runs in — "active", "standby" or "any".
    `autostart`: started unconditionally at boot in that role; `set_role()` then arms it, so a
    loop whose thread never starts is reported too. False = runs only on demand (a setting, a
    service start): it is judged between `arm()` — or its first beat — and `disarm()`.
    `instrumented=False`: listed in the snapshot, never judged (no beat is emitted yet).
    `slack_s`: added to the stale threshold for a loop whose single pass may be long.
    `parent`: this entry is a STEP run inline by the loop `parent`. It is late when the parent
    keeps completing ticks without it; a parent that stops is one stall, reported once, on the
    parent."""
    with _lock:
        e = _loops.get(name)
        if e is None:
            e = _loops[name] = {"armed": None, "armed_at": None, "last_beat": None, "beats": 0,
                                "fails": 0, "fails_since_beat": 0, "last_error": "",
                                "last_log": None, "muted": 0, "stale": False, "stale_since": None}
        e.update({"period_s": float(period_s), "where": where, "role": role,
                  "autostart": bool(autostart), "instrumented": bool(instrumented),
                  "slack_s": float(slack_s), "note": note, "parent": parent})
        return e


def _entry(name, period_s=None):
    e = _loops.get(name)
    if e is None:
        # Unknown name (a service loop on a core that does not list it): self-declared.
        e = declare(name, period_s or 60.0, role="any", autostart=False)
    elif period_s is not None and float(period_s) != e["period_s"]:
        e["period_s"] = float(period_s)      # a period that follows a setting
    return e


def beat(name, period_s=None):
    """One tick of `name` completed its work. Cheap: no I/O."""
    now = _clock()
    with _lock:
        e = _entry(name, period_s)
        e["last_beat"] = now
        e["beats"] += 1
        e["fails_since_beat"] = 0
        if e["armed"] is None:               # a loop that beats is running; never overrides disarm()
            e["armed"], e["armed_at"] = True, now


def arm(name, period_s=None):
    """`name` is expected to run from now on (called by its `start()`)."""
    now = _clock()
    with _lock:
        e = _entry(name, period_s)
        e["armed"], e["armed_at"] = True, now


def disarm(name):
    """`name` was stopped on purpose (called by its `stop()`): no longer judged."""
    with _lock:
        e = _loops.get(name)
        if e is not None:
            e["armed"] = False
            e["stale"], e["stale_since"] = False, None


def fail(name, logger=None, exc=None):
    """A tick of `name` raised. Counts it and logs the traceback, at most one per loop per
    `FAIL_LOG_EVERY_S`. Call from an `except` block (the active exception is logged)."""
    now = _clock()
    with _lock:
        e = _entry(name)
        e["fails"] += 1
        e["fails_since_beat"] += 1
        if exc is None:
            import sys
            exc = sys.exc_info()[1]
        e["last_error"] = ("%s: %s" % (type(exc).__name__, exc))[:300] if exc is not None else ""
        due = e["last_log"] is None or now - e["last_log"] >= FAIL_LOG_EVERY_S
        if due:
            muted, e["muted"], e["last_log"] = e["muted"], 0, now
        else:
            e["muted"] += 1
    if due:
        (logger or log).error("loop %s: tick failed (%s)%s", name, e["last_error"],
                              " — %d more since last report" % muted if muted else "",
                              exc_info=exc if exc is not None else False)


def tick(name, fn, *args, log=None, period_s=None, **kwargs):
    """Runs one loop iteration. Beat on success → True ; exception logged, no beat → False.
    Never raises: one failed tick must not end the loop."""
    try:
        fn(*args, **kwargs)
    except Exception as e:                                               # noqa: BLE001
        fail(name, log, e)
        return False
    beat(name, period_s)
    return True


def each(name, items, fn, log=None):
    """Per-item pass: `fn(item)` for every item, one item's exception never skips the others.
    → (done, failed). Does not beat: the caller decides what a completed pass is —
    `completed(done, failed)` is the usual answer."""
    done = failed = 0
    for it in items:
        try:
            fn(it)
            done += 1
        except Exception as e:                                           # noqa: BLE001
            failed += 1
            fail(name, log, e)
    return done, failed


def completed(done, failed):
    """A per-item pass completed unless EVERY item failed: one broken item is that item's
    problem, a pass where nothing works is the loop's."""
    return failed == 0 or done > 0


# Loops that run in the MONITOR process once the orchestrator is split (app/live_state.py,
# BOBI_PROCESS_ROLE=web|monitor). Each process arms only its own: the web watchdog must not
# report a surveillance tick that beats in the other process, and the reverse.
MONITOR_LOOPS = ("surveillance", "ptp-sampler", "tx-format-watch", "wire-format-watch",
                 "scope-2110")


def _in_this_process(name):
    from .live_state import role as _process_role
    r = _process_role()
    if r == "all":
        return True
    mine = name in MONITOR_LOOPS or name.split(".", 1)[0] in MONITOR_LOOPS
    return mine if r == "monitor" else (not mine or name == WATCHDOG)


def set_role(role):
    """Called once at boot by main.py: arms the loops this role starts unconditionally."""
    global _role
    now = _clock()
    with _lock:
        _role = role
        for name, e in _loops.items():
            if e["autostart"] and e["role"] in (role, "any") and e["armed"] is None \
                    and _in_this_process(name):
                e["armed"], e["armed_at"] = True, now


def threshold_s(e):
    return max(STALE_PERIODS * e["period_s"], STALE_FLOOR_S) + e["slack_s"]


def _expected(e):
    return bool(e["instrumented"] and e["armed"]
                and (e["role"] == "any" or _role is None or e["role"] == _role))


def _age(e, now):
    """Seconds without a completed tick. For a step: counted on its PARENT's beats — how long
    the parent has been completing ticks without this step."""
    ref = e["last_beat"] if e["last_beat"] is not None else e["armed_at"]
    if ref is None:
        return None
    p = _loops.get(e["parent"]) if e.get("parent") else None
    if p is not None:
        return 0.0 if p["last_beat"] is None else max(0.0, p["last_beat"] - ref)
    return max(0.0, now - ref)


def snapshot():
    """State of every declared loop. Memory only; staleness is computed here, on the fly."""
    now = _clock()
    out = []
    with _lock:
        for name in sorted(_loops):
            e = _loops[name]
            age = _age(e, now)
            thr = threshold_s(e)
            if not e["instrumented"]:
                state = "not_instrumented"
            elif not _expected(e):
                state = "idle"
            elif age is not None and age > thr:
                state = "stale"
            elif e["last_beat"] is None:
                state = "starting"
            else:
                state = "ok"
            out.append({"name": name, "state": state, "where": e["where"], "role": e["role"],
                        "period_s": e["period_s"], "threshold_s": thr,
                        "age_s": None if e["last_beat"] is None else round(now - e["last_beat"], 1),
                        "beats": e["beats"], "fails": e["fails"],
                        "fails_since_beat": e["fails_since_beat"],
                        "last_error": e["last_error"], "alerted": e["stale"],
                        "parent": e["parent"], "note": e["note"]})
        wd = _loops.get(WATCHDOG) or {}
        wd_age = None if wd.get("last_beat") is None else round(now - wd["last_beat"], 1)
    mon = monitor_status()
    if mon is not None:
        out = _with_monitor_loops(out, mon)
    stale = [r["name"] for r in out if r["state"] == "stale"]
    if mon is not None and mon["state"] == "stale":
        stale.append(MONITOR_PROCESS)
    return {"role": _role,
            "watchdog": {"thread_alive": bool(_wd_thread is not None and _wd_thread.is_alive()),
                         "age_s": wd_age, "period_s": WATCHDOG_PERIOD_S},
            "stale": stale,
            "loops": out,
            "monitor": mon}


def _alert(key, level, params, antirebond=True):
    """Writes the alert → True once it is in the base. The stale flag flips only then, so a
    write that fails (DB locked) is retried at the next pass instead of being lost.
    `antirebond=False`: written even inside the anti-bounce window (database.db_add_alert)."""
    from .database import db_add_alert
    canonical = db_add_alert(key, level, kind=ALERT_KIND, params=params, antirebond=antirebond)
    if canonical:
        log.log(logging.ERROR if level == "error" else logging.INFO, "ALERTE [%s] %s", level, canonical)
    return True


def check(alert=None):
    """One watchdog pass → list of (name, "stale"|"resumed") transitions reported.
    ONE alert per stall: `stale` is set on the transition and cleared by the first beat seen."""
    alert = alert or _alert
    now = _clock()
    todo = []
    with _lock:
        for name, e in _loops.items():
            if name == WATCHDOG:
                continue                     # the watchdog does not judge itself: watch_watchdog()
            if not _expected(e):
                continue
            age = _age(e, now)
            late = age is not None and age > threshold_s(e)
            if late and not e["stale"]:
                todo.append((name, "stale", {
                    "name": name, "age": int(age), "period": round(e["period_s"], 2),
                    "fails": e["fails_since_beat"], "err": e["last_error"] or "—",
                    "never": e["last_beat"] is None}, now))
            elif not late and e["stale"]:
                todo.append((name, "resumed", {
                    "name": name, "dur": int(now - (e["stale_since"] or now))}, now))
    done = []
    for name, what, params, t in todo:       # DB writes OUTSIDE the lock: beat() never waits on SQLite
        try:
            if what == "stale":
                never = params.pop("never")
                alert("alert.liveness.boucle_jamais_passee" if never
                      else "alert.liveness.boucle_figee", "error", params)
            else:
                alert("alert.liveness.boucle_reprise", "info", params)
        except Exception as ex:                                          # noqa: BLE001
            fail(WATCHDOG, log, ex)
            continue                         # flag untouched → retried at the next pass
        with _lock:
            e = _loops.get(name)
            if e is not None:
                e["stale"] = what == "stale"
                e["stale_since"] = t if what == "stale" else None
        done.append((name, what))
    done.extend(_check_monitor(alert))
    return done


def _watchdog_loop():
    while not _wd_stop.is_set():
        try:
            check()
            _publish_monitor_view()
            beat(WATCHDOG)                   # after a pass that went through, like any loop
        except Exception as ex:                                          # noqa: BLE001
            fail(WATCHDOG, log, ex)
        _wd_stop.wait(WATCHDOG_PERIOD_S)


def start_watchdog():
    """Starts the watchdog thread (idempotent). Called by main.py in BOTH roles."""
    global _wd_thread, _wd_started_at
    with _lock:
        if _wd_thread is not None and _wd_thread.is_alive():
            return _wd_thread
        _wd_stop.clear()
        _wd_started_at = _clock()
        _wd_thread = threading.Thread(target=_watchdog_loop, daemon=True, name=WATCHDOG)
        _wd_thread.start()
        return _wd_thread


def watch_watchdog(alert=None):
    """The watched look back at the watchdog. Called from loops it supervises (surveillance on
    the active controller, the HA probe on the standby): reports ONCE a watchdog that no longer
    passes, restarts its thread if it died, reports when it passes again. Never raises.
    → "stale" | "resumed" | None."""
    global _wd_reported
    try:
        alert = alert or _alert
        if _wd_started_at is None:
            return None                      # never started in this process (tests, tools)
        now = _clock()
        with _lock:
            e = _loops.get(WATCHDOG) or {}
            ref = e.get("last_beat") if e.get("last_beat") is not None else _wd_started_at
            age = now - ref
            late = age > threshold_s(e) if e else age > STALE_FLOOR_S
            dead = _wd_thread is None or not _wd_thread.is_alive()
        if late and _wd_reported is None:
            alert("alert.liveness.chien_de_garde_fige", "error", {"age": int(age)})
            _wd_reported = now
            if dead:
                log.error("liveness: watchdog thread is dead — restarted")
                start_watchdog()
            return "stale"
        if not late and _wd_reported is not None:
            alert("alert.liveness.boucle_reprise", "info",
                  {"name": WATCHDOG, "dur": int(now - _wd_reported)})
            _wd_reported = None
            return "resumed"
        if late and dead:
            start_watchdog()                 # alert already out, thread still down: keep trying
    except Exception as ex:                                              # noqa: BLE001
        fail(WATCHDOG, log, ex)
    return None


# ─── Registry ────────────────────────────────────────────────────────────────────────────────
# One line per long-lived loop thread of the orchestrator. Periods are the NOMINAL ones; a loop
# whose period follows a setting passes the current value to `beat(name, period_s=…)`.
# `instrumented=False` rows are the inventory of what does not beat yet, with the reason.
def _declare_all():
    D = declare
    D(WATCHDOG, WATCHDOG_PERIOD_S, "app/liveness.py:_watchdog_loop", role="any")
    # main.py — the 5 s supervision tick, then the steps it runs inline (each has its own
    # witness: the tick survives a step that raises, so the tick's beat alone would hide it).
    D("surveillance", 5, "main.py:surveillance", slack_s=60,
      note="tick + container states; slack: ticks of 63 s were measured on 2026-08")
    for step in ("fleet-reconcile", "membw", "gpu", "node-health", "clocks", "cpu-pressure",
                 "probe-monitor", "backup-check"):
        D("surveillance." + step, 5, "main.py:surveillance", slack_s=60, parent="surveillance",
          note="step of the surveillance tick (throttled inside its module)")
    # app/ — started by main.py on the ACTIVE controller
    D("cert-expiry", 600, "app/cert_expiry.py:_boucle")
    D("update-watch", 300, "app/update_watch.py:_loop", slack_s=120, note="first pass 120 s after boot")
    D("monitor-reaper", 60, "app/monitor.py:_reaper_loop")
    D("monitor-follow", 5, "app/monitor.py:_follow_loop")
    D("onair-sampler", 5, "app/project_onair.py:start_sampler")
    D("transcode-farm", 3, "app/transcode_farm.py:_loop")
    D("wall-states", 3, "app/wall_states.py:_loop", note="0.5 s when a wall references a state")
    D("playout-groups", 0.25, "app/playout_groups.py:_loop")
    D("sync-groups", 0.25, "app/sync_groups.py:_loop")
    D("ops-journal-events", 5, "app/ops_journal_events.py:start")
    D("media-scan", 120, "app/media_registry.py:start_periodic_scan", slack_s=600,
      note="a pass probes up to 50 files")
    D("tx-maintenance", 20, "app/tx_maintenance.py:start_scheduler", slack_s=300,
      note="a pass applies the due batches inline")
    D("tx-format-watch", 60, "app/tx_format_watch.py:start")
    D("wire-format-watch", 60, "app/wire_format_watch.py:start")
    D("scope-2110", 1, "app/scope_2110.py:start")
    D("triggers-poller", 1, "app/macros.py:start_triggers")
    D("ha-replication", 300, "app/ha.py:_replication_loop", slack_s=120,
      note="period = ha_replicate_interval_min; idles without a standby URL")
    D("ha-peer-probe", 15, "app/ha.py:_watchdog_loop", role="standby", autostart=False,
      note="started only when a peer URL is configured")
    D("http-conn-sampler", 0.5, "app/http_connections.py:start_sampler", role="any")
    D("ptp-sampler", 5, "app/ptp.py:_sampler_loop")
    # Started by the TSL service (services/tsl → tally.demarrer), stopped by tally.arreter.
    D("tally-distributor", 1, "app/tally.py:_distributor", autostart=False)
    D("tally-mixer-publisher", 0.3, "app/tally.py:_mixer_publisher", autostart=False)
    # ── Not instrumented yet ────────────────────────────────────────────────────────────────
    N = lambda name, period, where, note, role="active": D(                      # noqa: E731
        name, period, where, role=role, autostart=False, instrumented=False, note=note)
    N("stream-hub", 0, "app/stream_hub.py:_loop",
      "event loop, blocks in select() with no client: no period to compare to; publishes loop_max_ms",
      role="any")
    N("state-relay", 0, "app/state_relay.py:_run",
      "one thread per subscribed container, born and ended on demand; freshness in /api/state_relay")
    N("transfer-pool-reaper", 10, "app/node_driver.py:_tpool_reap", "transient: exits when no pool is left")
    for name, period, where in (
            ("alerting-decision", 0, "services/alerting/decision.py:_boucle"),
            ("nmos-register", 5, "services/nmos/__init__.py:_register_loop"),
            ("nmos-discovery", 0, "services/nmos/decouverte.py:_boucle"),
            ("nmos-is07", 0, "services/nmos/is07.py:_veille"),
            ("nmos-is07-client", 0, "services/nmos/is07_client.py:_boucle"),
            ("nmos-model-sampler", 0, "services/nmos/modele.py:_sampler_loop"),
            ("nmos-registry-reaper", 0, "services/nmos/registre.py:_boucle_reaper"),
            ("nmos-third-party-monitor", 0, "services/nmos/supervision_tiers.py:_boucle_pair"),
            ("sap-rx", 0, "services/sap/__init__.py:_boucle_rx"),
            ("sap-announce", 0, "services/sap/__init__.py:_boucle_annonce"),
            ("rdma-gen-watch", 0, "services/rdma/__init__.py:_gen_watch_loop"),
            ("storage", 0, "services/storage/__init__.py:_loop"),
            ("tsl-server", 0, "services/tsl/__init__.py:_serve"),
            ("tsl-client", 0, "services/tsl/__init__.py:_run"),
            ("audio-afv", 0, "services/audio/afv.py:_loop"),
            ("audio-fader-triggers", 0, "services/audio/fader_triggers.py:_loop"),
            ("panel-atem", 0, "services/panel_atem/__init__.py:_poll_loop"),
            ("panel-dyvi", 0, "services/panel_dyvi/__init__.py:_poll_loop"),
            ("panel-skaarhoj", 0, "services/panel_skaarhoj/__init__.py:_reader_thread"),
            ("panel-audio", 0, "services/panel_audio/session.py:run")):
        N(name, period, where, "service submodule (separate repository): to instrument through "
                               "a tolerant lazy import")


_declare_all()


# ─── Split orchestrator: the monitor process, seen from the web (2026-12-06) ────────────────
# With BOBI_PROCESS_ROLE=web|monitor, the monitoring loops beat in the monitor process: the web
# watchdog does not judge them (`_in_this_process`), and if that whole process died, its own
# watchdog died with it — nothing reported that container, node and PTP states shown by the web
# were frozen. So:
#   * the monitor process publishes the state of ITS loops (`monitor_view`, a live_state snapshot,
#     refreshed at each of its watchdog passes);
#   * the web merges them into /api/liveness, and its watchdog raises ONE alert when that snapshot
#     is no longer published for MONITOR_SILENT_S (process dead, hung, never started), one when it
#     comes back. Monitoring → Connexions shows it.
MONITOR_PROCESS = "monitor-process"
MONITOR_PUBLISH_S = 2.0       # snapshot cadence of `monitor_view`
MONITOR_SILENT_S = 30.0       # no publication for that long → the monitor process is reported

monitor_view = {}             # monitor: {"at", "pid", "loops", "watchdog", "pokes"}; web: read-only view
_mp = {"stale": False, "since": None}
_imported_at = _clock()       # web side: reference while the monitor has never published


def _process_role():
    from .live_state import role
    return role()


def _publish_monitor_view():
    """Monitor side: the state of the loops of this process, for the web to show and judge."""
    global monitor_view
    if _process_role() != "monitor":
        return
    snap = snapshot()
    from .live_state import poke_stats
    monitor_view = {"at": time.time(), "pid": os.getpid(), "watchdog": snap["watchdog"],
                    "pokes": poke_stats(),
                    "loops": [r for r in snap["loops"]
                              if r["name"] != WATCHDOG and _in_this_process(r["name"])]}


def monitor_status():
    """Web side: is the monitor process publishing? None in the other roles."""
    if _process_role() != "web":
        return None
    from . import live_state
    age = live_state.age("liveness")
    if age is None:
        waited = _clock() - _imported_at
        state = "stale" if waited > MONITOR_SILENT_S else "starting"
    else:
        state = "stale" if age > MONITOR_SILENT_S else "ok"
    loops = monitor_view.get("loops") or []
    return {"state": state, "age_s": None if age is None else round(age, 1),
            "pid": monitor_view.get("pid"), "threshold_s": MONITOR_SILENT_S,
            "loops": len(loops), "stale_loops": [r["name"] for r in loops if r.get("state") == "stale"],
            "watchdog": monitor_view.get("watchdog"),
            # sent / dropped are counted by the monitor, received here
            "pokes": dict(monitor_view.get("pokes") or {},
                          received=live_state.poke_stats()["received"])}


def _with_monitor_loops(out, mon):
    """Web side: the monitor's loops in place of their idle placeholders. Their ages are as old
    as the published view; when the process is silent, no row claims to be fine."""
    elapsed = max(0.0, time.time() - (monitor_view.get("at") or time.time()))
    rows = [r for r in out if _in_this_process(r["name"])]
    for r in monitor_view.get("loops") or []:
        r = dict(r, process="monitor")
        if r.get("age_s") is not None:
            r["age_s"] = round(r["age_s"] + elapsed, 1)
        if mon["state"] != "ok" and r["state"] in ("ok", "starting"):
            r["state"] = "unknown"
        rows.append(r)
    return sorted(rows, key=lambda r: r["name"])


def _check_monitor(alert):
    """Web side, one watchdog pass: ONE alert when the monitor process goes silent, one when it
    publishes again. The flag flips only once the alert is written (retried otherwise)."""
    mon = monitor_status()
    if mon is None or mon["state"] == "starting":
        return []
    now = _clock()
    try:
        if mon["state"] == "stale" and not _mp["stale"]:
            age = mon["age_s"] if mon["age_s"] is not None else now - _imported_at
            # Outside the anti-bounce (2026-12-06, VM trial): these two are TRANSITIONS, one each
            # per silence; a second silence within 15 min was swallowed, unreported.
            alert("alert.liveness.processus_surveillance_muet", "error",
                  {"age": int(age), "pid": mon["pid"] or "—"}, antirebond=False)
            # The silence began `age` ago, not at the alert: the resume says its real length.
            _mp["stale"], _mp["since"] = True, now - age
            return [(MONITOR_PROCESS, "stale")]
        if mon["state"] == "ok" and _mp["stale"]:
            alert("alert.liveness.processus_surveillance_repris", "info",
                  {"dur": int(now - (_mp["since"] or now)), "pid": mon["pid"] or "—"},
                  antirebond=False)
            _mp["stale"], _mp["since"] = False, None
            return [(MONITOR_PROCESS, "resumed")]
    except Exception as ex:                                              # noqa: BLE001
        fail(WATCHDOG, log, ex)
    return []


from . import live_state as _live_state                                  # noqa: E402
_live_state.share(globals(), "liveness", ("monitor_view",), period_s=MONITOR_PUBLISH_S)
