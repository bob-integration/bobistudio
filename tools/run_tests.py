#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Run the offline suite of tests/ - sequentially, with a timeout, and with every abstention counted.

    ./venv/bin/python tools/run_tests.py                    # whole suite, profile "local"
    ./venv/bin/python tools/run_tests.py tests/a.py b.js    # only these files
    ./venv/bin/python tools/run_tests.py --profile ci       # what the CI enforces
    ./venv/bin/python tools/run_tests.py --update-baseline --profile ci   # record what was observed

What this runner guarantees, and the shell loop of ci.yml did not:

1. ONE TEST AT A TIME, ONE RUN AT A TIME. Files run in sorted order, never in parallel, and a
   lock file refuses a second runner on the same machine: concurrent suites have produced
   different verdicts for the same tree.
2. A TIMEOUT PER FILE (default 120 s). A hung test is killed with its whole process group and
   reported as TIMED OUT with its name; it is a failure. A file that needs longer says so in a
   comment line of its own source:        # RUNNER: timeout=300
3. ABSTENTIONS ARE COUNTED. A test that cannot measure something says it on ONE line of its
   output, in ONE form:
        SKIP(<cause>): <reason>
   with <cause> in: root (needs root), tool (an executable or library is missing), component
   (a plugin/service/submodule is not in this copy), env (anything else about the machine).
   The file must still exit 0. Each profile says which causes are legitimate (in CI every tool
   is installed and every component checked out, so `tool` and `component` are failures there)
   and records, per file, how many abstentions are expected: one more than the baseline fails.
4. NO SILENT ABSTENTION. An output line that uses the abstention vocabulary (« NON MESURÉ »,
   « SAUTÉ », "skipped", "not checked", ...) without the SKIP(...) form is an UNDECLARED
   abstention and fails, unless the file is listed in the baseline as transition debt.
5. THE PRODUCTION DATABASE IS NOT WRITTEN. Every Python process of the run, children
   included, loads tools/test_guard/sitecustomize.py, which refuses and records any write
   opening of the production database; a recorded attempt fails the test that made it.

Exit code: 0 when nothing failed, 1 otherwise, 2 for a usage/lock error.
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD_DIR = os.path.join(ROOT, "tools", "test_guard")
BASELINE_PATH = os.path.join(ROOT, "tools", "tests_baseline.json")

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 1800

CAUSES = ("root", "tool", "component", "env")

# The ONE declared form. Leading whitespace is allowed (a skip inside an indented report).
SKIP_RE = re.compile(r"^\s*SKIP\((\w+)\): *(\S.*)$")
# Anything that starts like a skip but is not the declared form.
SKIP_LIKE_RE = re.compile(r"^\s*SKIP\b")

# Transition: the phrasings found in tests/ on 2026-11-12, before the declared form existed.
# A line matching them, and not the declared form, is an UNDECLARED abstention.
# Two families. The first is unambiguous on its own:
_ALWAYS_RE = re.compile(
    r"non mesur[ée]"            # « NON MESURÉ : ce banc exige root », « (cheroot absent : non mesuré) »
    r"|not checked"             # "(node absent: rendering not checked)", "NOT CHECKED <title>"
    r"|not measured"
    r"|⊘"                       # tests/_composants.py
    r"|sans objet"              # « garde sans objet »
    r"|non testable"            # « TLS 1.1 non testable ici »
    r"|non mesurable"           # « (chemin réel non mesurable) »
    r"|^\W*(?:saut[ée]e?s?|skipp?ed|ignor[ée]e?s?)\b",     # « SAUTÉ : plugin absent », "SKIPPED 1f-1j"
    re.IGNORECASE)
# The second ("sauté", "ignoré", "skipped") is everyday vocabulary of check labels and product
# logs (« champ inconnu ignoré », « entrée sautée à l'enchaînement » - 5 false positives on the
# 305 files of CI run 40236890587 when taken alone). It only counts next to a word saying
# that something is MISSING: « node absent : garde sautée », « numpy absent : partie 3 sautée ».
_SKIP_WORD_RE = re.compile(r"saut[ée]e?s?\b|skipp?ed\b|ignor[ée]e?s?\b", re.IGNORECASE)
_MISSING_WORD_RE = re.compile(
    r"\babsente?s?\b|introuvable|indisponible|\bmissing\b|not found|not installed|unavailable"
    r"|\bexige\b|\brequires?\b", re.IGNORECASE)
# Lines that are NOT abstentions although they use the vocabulary: a passed/failed check whose
# label contains the word, a numbered section heading, and a product log line, which starts
# with its logger name glued to a colon (« plugins: ... — skipped » is a manifest REJECTED on
# purpose by a test; « settings: clé(s) INCONNUE(S) ignorée(s) — absente(s) de DEFAULTS »).
NOT_AN_ABSTENTION_RE = re.compile(
    r"^\s*(?:[a-z_][\w.]*:\s|[✓✗✔✘]|\[?(?:ok|OK|KO|PASS|FAIL)\b|ÉCHEC\b|(?:──\s*)?\d+[a-z]?[.)]\s)")


def looks_like_abstention(line):
    if NOT_AN_ABSTENTION_RE.match(line):
        return False
    if _ALWAYS_RE.search(line):
        return True
    return bool(_SKIP_WORD_RE.search(line) and _MISSING_WORD_RE.search(line))


TIMEOUT_MARKER_RE = re.compile(r"^\s*(?:#|//)\s*RUNNER:\s*timeout=(\d+)\s*$", re.MULTILINE)

PROD_READ_RE = re.compile(r"test opened the production database (\S+) READ-ONLY")
# Colour codes are not part of a line: « \x1b[32m✓ ... non mesuré » is a passed check, and the
# ✓ is only seen once the code in front of it is gone.
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def discover():
    """tests/*.py then tests/*.js, sorted; helpers (`_x.py`, `__init__.py`) are not tests."""
    d = os.path.join(ROOT, "tests")
    names = sorted(os.listdir(d))
    py = [n for n in names if n.endswith(".py") and not n.startswith("_")]
    js = [n for n in names if n.endswith(".js") and not n.startswith("_")]
    return ["tests/" + n for n in py + js]


def normalise(f):
    """Path relative to the repository when the file is inside it, absolute otherwise."""
    p = os.path.abspath(f)
    return os.path.relpath(p, ROOT) if p.startswith(ROOT + os.sep) else p


def declared_timeout(path, default):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            m = TIMEOUT_MARKER_RE.search(f.read())
    except OSError:
        return default
    return min(int(m.group(1)), MAX_TIMEOUT) if m else default


def scan_output(text):
    """→ (declared [(cause, reason)], malformed [line], undeclared [line], prod_reads [path])."""
    declared, malformed, undeclared, prod_reads = [], [], [], []
    for raw in text.splitlines():
        line = ANSI_RE.sub("", raw).rstrip()
        m = SKIP_RE.match(line)
        if m:
            if m.group(1) in CAUSES:
                declared.append((m.group(1), m.group(2).strip()))
            else:
                malformed.append(line.strip())
            continue
        if SKIP_LIKE_RE.match(line):
            malformed.append(line.strip())
            continue
        r = PROD_READ_RE.search(line)
        if r:
            prod_reads.append(r.group(1))
            continue
        if looks_like_abstention(line):
            undeclared.append(line.strip())
    return declared, malformed, undeclared, prod_reads


def production_db_path():
    """Where the product would open its database on this machine (config_local.py included)."""
    forced = os.environ.get("BOBI_TEST_PROD_DB")
    if forced:
        return forced
    r = subprocess.run([sys.executable, "-c",
                        "from app import config; print(config.PRODUCTION_DB_PATH)"],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        raise SystemExit("run_tests: cannot determine the production database path:\n" + r.stderr)
    return r.stdout.strip().splitlines()[-1]


def load_baseline(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"undeclared": {}, "profiles": {}}


def run_one(rel, timeout, env, leak_log, out_path):
    """Run one file. → dict(code, timed_out, seconds, output, leaks)."""
    if rel.endswith(".js"):
        node = shutil.which("node")
        if not node:
            return {"code": 127, "timed_out": False, "seconds": 0.0, "leaks": [],
                    "output": "run_tests: `node` is not installed - cannot run %s\n" % rel}
        argv = [node, rel]
    else:
        argv = [sys.executable, rel]
    open(leak_log, "w").close()
    t0 = time.monotonic()
    timed_out = False
    with open(out_path, "wb") as out:
        # Output goes to a FILE, never a pipe: a grandchild that keeps the pipe open would hang us.
        proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            code = None
        # Kill the whole group in both cases: after a timeout, and after a normal end too - a
        # server left behind by one test must not answer the next one.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        if timed_out:
            proc.wait()
    seconds = time.monotonic() - t0
    with open(out_path, "r", encoding="utf-8", errors="replace") as f:
        output = f.read()
    with open(leak_log, "r", encoding="utf-8", errors="replace") as f:
        leaks = [ln.strip() for ln in f if ln.strip()]
    return {"code": code, "timed_out": timed_out, "seconds": seconds, "output": output, "leaks": leaks}


def main():
    ap = argparse.ArgumentParser(description="Sequential runner of the offline suite (tests/).")
    ap.add_argument("files", nargs="*", help="files to run (default: every tests/*.py and tests/*.js)")
    ap.add_argument("--profile", default="local", help="baseline profile to enforce (local, ci, ci-public)")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="default per-file timeout, seconds")
    ap.add_argument("--baseline", default=BASELINE_PATH)
    ap.add_argument("--update-baseline", action="store_true",
                    help="record the abstentions observed in this run for --profile, then exit 0/1 on the tests alone")
    ap.add_argument("--strict-prod-read", action="store_true",
                    help="fail a test that opened the production database, even read-only")
    ap.add_argument("--log", help="write every test's full output to this file")
    ap.add_argument("--json", dest="json_out", help="write the machine-readable summary to this file")
    ap.add_argument("--list", action="store_true", help="print the files that would run, and stop")
    ap.add_argument("--lock-file", help="lock file (default: one per machine, in the temp directory)")
    ap.add_argument("--wait-lock", action="store_true", help="wait for a running suite instead of refusing")
    ap.add_argument("--tail", type=int, default=80, help="lines of output shown for a failed file")
    a = ap.parse_args()

    files = a.files or discover()
    files = [normalise(f) for f in files]
    if a.list:
        print("\n".join(files))
        return 0

    baseline = load_baseline(a.baseline)
    profile = (baseline.get("profiles") or {}).get(a.profile)
    if profile is None:
        if a.update_baseline:
            profile = {"allowed_causes": list(CAUSES), "declared": {}}
            baseline.setdefault("profiles", {})[a.profile] = profile
        else:
            print("run_tests: unknown profile %r in %s (known: %s)"
                  % (a.profile, a.baseline, ", ".join(sorted(baseline.get("profiles") or {})) or "none"))
            return 2
    allowed_causes = set(profile.get("allowed_causes") or CAUSES)
    declared_max = profile.get("declared")            # None = counts not enforced for this profile
    undeclared_max = baseline.get("undeclared") or {}

    # ── One run at a time ────────────────────────────────────────────────────────────────────
    lock_path = a.lock_file or os.path.join(tempfile.gettempdir(), "bobistudio-run-tests.lock")
    lock = open(lock_path, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if a.wait_lock else fcntl.LOCK_NB))
    except BlockingIOError:
        lock.seek(0)
        print("run_tests: another suite is running (%s: %s). Concurrent suites give false verdicts; "
              "wait for it, or pass --wait-lock." % (lock_path, lock.read().strip() or "?"))
        return 2
    lock.seek(0)
    lock.truncate()
    lock.write("pid %d, started %s" % (os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S")))
    lock.flush()

    prod = production_db_path()
    prod_existed = os.path.exists(prod)
    repo_db = os.path.join(ROOT, "db_bobistudio.db")
    repo_db_existed = os.path.exists(repo_db)

    work = tempfile.mkdtemp(prefix="run_tests_")
    leak_log = os.path.join(work, "prod_db_writes.log")
    out_path = os.path.join(work, "one.log")
    env = dict(os.environ)
    env["PYTHONPATH"] = GUARD_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["BOBI_TEST_PROD_DB"] = prod
    env["BOBI_TEST_LEAK_LOG"] = leak_log
    env["BOBI_UNDER_TESTS"] = "1"          # for the product-side guard, see tools/tests_baseline.json notes
    env["PYTHONUNBUFFERED"] = "1"

    log = open(a.log, "w", encoding="utf-8") if a.log else None
    gha = os.environ.get("GITHUB_ACTIONS") == "true"

    print("run_tests: %d file(s), profile %r, default timeout %d s, sequential" % (len(files), a.profile, a.timeout))
    print("run_tests: production database guarded against writes: %s (%s)"
          % (prod, "exists" if prod_existed else "absent"))

    results = []
    t_start = time.monotonic()
    for i, rel in enumerate(files, 1):
        src = rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
        timeout = declared_timeout(src, a.timeout)
        r = run_one(rel, timeout, env, leak_log, out_path)
        declared, malformed, undeclared, prod_reads = scan_output(r["output"])
        problems = []
        if r["timed_out"]:
            problems.append("timed out after %d s (killed)" % timeout)
        elif r["code"] != 0:
            problems.append("exit code %s" % r["code"])
        for ln in malformed:
            problems.append("malformed abstention (expected `SKIP(<%s>): <reason>`): %s" % ("|".join(CAUSES), ln))
        tolerated = int(undeclared_max.get(rel, 0))
        if len(undeclared) > tolerated and not a.update_baseline:
            problems.append("%d undeclared abstention line(s), %d tolerated by the baseline - say "
                            "`SKIP(<cause>): <reason>`, or reword a line that is not an abstention:"
                            % (len(undeclared), tolerated))
            problems.extend("    " + ln for ln in undeclared[:8])
        for cause, reason in declared:
            if cause not in allowed_causes:
                problems.append("abstention of cause `%s` is not legitimate under profile %r: %s"
                                % (cause, a.profile, reason))
        if declared_max is not None and not a.update_baseline:
            expected = int(declared_max.get(rel, 0))
            if len(declared) > expected:
                problems.append("%d abstention(s), baseline of profile %r records %d for this file"
                                % (len(declared), a.profile, expected))
        for ln in r["leaks"]:
            problems.append("PRODUCTION DATABASE opened for writing: " + ln)
        # Only THE production directory counts: tests/verif_garde_base_prod.py opens a fake
        # production under the temp directory on purpose, and prints the same warning.
        prod_reads = sorted({p for p in prod_reads
                             if os.path.realpath(os.path.dirname(p)) == os.path.realpath(os.path.dirname(prod))})
        if a.strict_prod_read:
            for p in prod_reads:
                problems.append("production database opened read-only (isolate the test): " + p)
        if not repo_db_existed and os.path.exists(repo_db):
            problems.append("a database file was CREATED in the repository: " + repo_db)
            repo_db_existed = True
        if not prod_existed and os.path.exists(prod):
            problems.append("the production database was CREATED: " + prod)
            prod_existed = True

        if r["timed_out"]:
            status = "TIMEOUT"
        elif problems:
            status = "FAIL"
        elif declared:
            status = "SKIP"
        else:
            status = "PASS"
        results.append({"file": rel, "status": status, "seconds": round(r["seconds"], 2), "code": r["code"],
                        "timeout": timeout, "problems": problems, "declared": declared,
                        "undeclared": undeclared, "prod_reads": prod_reads})
        print("[%3d/%d] %-7s %s  (%.1f s)" % (i, len(files), status, rel, r["seconds"]), flush=True)
        if log:
            log.write("── %s [%s, %.1f s]\n%s\n" % (rel, status, r["seconds"], r["output"]))
            log.flush()
        if status in ("FAIL", "TIMEOUT"):
            for p in problems:
                print("        ✗ " + p)
            lines = r["output"].splitlines()
            if lines:
                print("        ── last %d line(s) of output:" % min(a.tail, len(lines)))
                for ln in lines[-a.tail:]:
                    print("        | " + ln)
            if gha:
                print("::error file=%s::%s: %s" % (rel, status, problems[0] if problems else ""))
    total_s = time.monotonic() - t_start
    shutil.rmtree(work, ignore_errors=True)

    by = {s: [r for r in results if r["status"] == s] for s in ("PASS", "FAIL", "TIMEOUT", "SKIP")}
    # Abstentions are listed from EVERY file that declared one, failed files included.
    abst = [(r["file"], c, why) for r in results for c, why in r["declared"]]
    undeclared_seen = {r["file"]: len(r["undeclared"]) for r in results if r["undeclared"]}

    print()
    print("══ Summary: %d file(s) in %.0f s — %d passed, %d failed, %d timed out, %d abstained"
          % (len(results), total_s, len(by["PASS"]), len(by["FAIL"]), len(by["TIMEOUT"]), len(by["SKIP"])))
    if by["TIMEOUT"]:
        print("── TIMED OUT (%d):" % len(by["TIMEOUT"]))
        for r in by["TIMEOUT"]:
            print("   %s  (limit %d s)" % (r["file"], r["timeout"]))
    if by["FAIL"]:
        print("── FAILED (%d):" % len(by["FAIL"]))
        for r in by["FAIL"]:
            print("   %s — %s" % (r["file"], r["problems"][0]))
    print("── ABSTENTIONS (%d line(s) in %d file(s); an abstaining file measured LESS than it claims):"
          % (len(abst), len({f for f, _, _ in abst})))
    for f, c, why in abst:
        print("   %s — %s: %s" % (f, c, why))
    if not abst:
        print("   none - everything was measured.")
    if declared_max is not None:
        print("   baseline of profile %r: %d line(s) in %d file(s)"
              % (a.profile, sum(declared_max.values()), len(declared_max)))
        lower = sorted(f for f in declared_max
                       if f in {r["file"] for r in results}
                       and sum(1 for g, _, _ in abst if g == f) < declared_max[f])
        if lower:
            print("   baseline can be LOWERED (fewer abstentions than recorded): " + ", ".join(lower))
    if undeclared_seen:
        print("── UNDECLARED abstention vocabulary (transition debt; %d line(s) in %d file(s)):"
              % (sum(undeclared_seen.values()), len(undeclared_seen)))
        for f, n in sorted(undeclared_seen.items()):
            print("   %s — %d line(s), %d tolerated" % (f, n, int(undeclared_max.get(f, 0))))
    readers = [r["file"] for r in results if r["prod_reads"]]
    if readers:
        print("── Opened the production database READ-ONLY (%d file(s), not isolated):" % len(readers))
        for f in readers:
            print("   " + f)
    slow = sorted(results, key=lambda r: -r["seconds"])[:5]
    print("── Slowest: " + ", ".join("%s %.0f s" % (os.path.basename(r["file"]), r["seconds"]) for r in slow))

    if a.update_baseline:
        ran = {r["file"] for r in results}
        und = {f: n for f, n in (baseline.get("undeclared") or {}).items() if f not in ran}
        und.update(undeclared_seen)
        baseline["undeclared"] = dict(sorted(und.items()))
        dec = {f: n for f, n in (profile.get("declared") or {}).items() if f not in ran}
        for f in {g for g, _, _ in abst}:
            dec[f] = sum(1 for g, _, _ in abst if g == f)
        profile["declared"] = dict(sorted(dec.items()))
        tmp = a.baseline + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(baseline, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, a.baseline)
        print("── baseline updated for the %d file(s) of this run: %s (profile %r)" % (len(ran), a.baseline, a.profile))

    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump({"profile": a.profile, "seconds": round(total_s, 1),
                       "counts": {k.lower(): len(v) for k, v in by.items()},
                       "results": results}, f, ensure_ascii=False, indent=1)
    if log:
        log.close()
    return 1 if (by["FAIL"] or by["TIMEOUT"]) else 0


if __name__ == "__main__":
    sys.exit(main())
