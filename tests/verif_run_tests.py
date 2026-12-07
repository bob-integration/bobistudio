#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""The suite runner (tools/run_tests.py) keeps its promises - checked on FAKE tests.

A runner that reports green is only worth what it refuses. Each guard below is exercised with
a fake test file written to a temporary directory, never with a real test of this suite:

  1. a hung test is killed at its timeout, named, and fails the run - with its children;
  2. a file may declare a longer timeout (`# RUNNER: timeout=N`), and it is honoured;
  3. `SKIP(<cause>): <reason>` is counted and listed, and the file is not reported as passed;
  4. an abstention said in the old vocabulary, without the declared form, FAILS;
  5. a malformed SKIP line fails; so does a cause the profile does not accept;
  6. one abstention more than the profile's baseline fails; the recorded number passes;
  7. a Python child started with `python -c` cannot open the production database for
     writing: the attempt is refused, recorded, and fails the test that made it, even when
     the test swallowed the exception and exited 0. A read-only opening is not a failure;
  8. two runners cannot run at the same time.

Mutated on 2026-11-12 (each guard removed in turn in tools/run_tests.py or in
tools/test_guard/sitecustomize.py, this file turned red each time, then restored).

    ./venv/bin/python tests/verif_run_tests.py
"""
# RUNNER: timeout=180
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(ROOT, "tools", "run_tests.py")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import run_tests as rt                                   # noqa: E402

ko = []


def ok(cond, title, detail=""):
    print("%s %s" % ("  ok  " if cond else "  KO  ", title))
    if not cond:
        if detail:
            print("         " + str(detail)[-1500:])
        ko.append(title)


TMP = tempfile.mkdtemp(prefix="verif_run_tests_")
FAKES = os.path.join(TMP, "fakes")
os.makedirs(FAKES)
PROD_DIR = os.path.join(TMP, "prod")
os.makedirs(PROD_DIR)
FAKE_PROD = os.path.join(PROD_DIR, "db_bobistudio.db")       # never created: nothing may write it
CHILD_PID = os.path.join(TMP, "grandchild.pid")


def fake(name, body):
    p = os.path.join(FAKES, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(body)
    return p


F_PASS = fake("fake_pass.py", 'print("  ok  one check")\n')
F_FAIL = fake("fake_fail.py", 'import sys\nprint("  KO  one check")\nsys.exit(3)\n')
# Hangs for 40 s (not forever: with the timeout guard removed, the run must END and be judged).
F_HANG = fake("fake_hang.py",
              "import subprocess, sys, time\n"
              "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'])\n"
              "open(%r, 'w').write(str(c.pid))\n"
              "print('started', flush=True)\n"
              "time.sleep(40)\n" % CHILD_PID)
F_SLOW = fake("fake_slow_declared.py",
              "# RUNNER: timeout=30\nimport time\ntime.sleep(4)\nprint('  ok  slow but declared')\n")
F_SILENT = fake("fake_silent_abstention.py",
                'print("NON MESURÉ : ce banc exige root. Aucun contrôle exécuté.")\n')
F_SILENT2 = fake("fake_silent_abstention_tool.py", 'print("node absent : garde sautée")\n')
F_LABEL = fake("fake_label_not_abstention.py",
               'print("  ok   champ inconnu ignoré")\nprint("2. Passe trop rapprochée : ignorée")\n'
               'print("plugins: fabs files invalides — skipped")\n')
F_DECL = fake("fake_declared_root.py", 'print("SKIP(root): this file needs root - no check was run")\n')
F_DECL_TOOL = fake("fake_declared_tool.py", 'print("  SKIP(tool): node absent - part 3 not run")\nprint("  ok  rest")\n')
F_MALFORMED = fake("fake_malformed.py", 'print("SKIP: no cause given")\n')
F_BADCAUSE = fake("fake_bad_cause.py", 'print("SKIP(lazy): did not feel like it")\n')
# A child started with -c is not "under tests" for database.connect_guarded: this is the hole.
_LEAK_CHILD = ('import os, sqlite3\n'
               'try:\n'
               '    sqlite3.connect(os.environ["BOBI_TEST_PROD_DB"]).execute("create table t(x)")\n'
               'except Exception as e:\n'
               '    print("swallowed", type(e).__name__)\n')
F_LEAK = fake("fake_prod_write.py",
              "import subprocess, sys\n"
              "subprocess.run([sys.executable, '-c', %r])\n"
              "print('  ok  nothing to see')\n"
              "sys.exit(0)\n" % _LEAK_CHILD)
F_RO = fake("fake_prod_read_only.py",
            "import os, sqlite3\n"
            "p = os.environ['BOBI_TEST_PROD_DB']\n"
            "try:\n"
            "    sqlite3.connect('file:%s?mode=ro' % p, uri=True)\n"
            "except sqlite3.OperationalError:\n"
            "    pass                      # the file does not exist: what matters is the REFUSAL, absent here\n"
            "print('  ok  read-only opening tolerated')\n")
F_JS = fake("fake_declared.js", 'console.log("SKIP(env): nothing to measure on this machine");\n')


def baseline(name, profiles, undeclared=None):
    p = os.path.join(TMP, name)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"undeclared": undeclared or {}, "profiles": profiles}, f)
    return p


def run(files, profile="local", base=None, extra=(), lock=None):
    out_json = os.path.join(TMP, "out.json")
    if os.path.exists(out_json):
        os.remove(out_json)
    env = dict(os.environ, BOBI_TEST_PROD_DB=FAKE_PROD)
    env.pop("GITHUB_ACTIONS", None)
    argv = [sys.executable, RUNNER, "--timeout", "3", "--profile", profile, "--json", out_json,
            "--lock-file", lock or os.path.join(TMP, "lock"),
            "--baseline", base or BASE_LOCAL] + list(extra) + list(files)
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=150, env=env, cwd=ROOT)
    except subprocess.TimeoutExpired as e:
        return None, "RUNNER DID NOT END: %s" % e, {}
    data = {}
    if os.path.exists(out_json):
        with open(out_json, encoding="utf-8") as f:
            data = {x["file"]: x for x in json.load(f)["results"]}
    return r.returncode, r.stdout + r.stderr, data


ALL_CAUSES = ["root", "tool", "component", "env"]
BASE_LOCAL = baseline("local.json", {"local": {"allowed_causes": ALL_CAUSES, "declared": None}})

# ── A. one mixed run, profile "local" ──────────────────────────────────────────────────────
print("A. one run over the fakes")
files = [F_PASS, F_FAIL, F_HANG, F_SLOW, F_SILENT, F_SILENT2, F_LABEL, F_DECL, F_DECL_TOOL,
         F_MALFORMED, F_BADCAUSE, F_LEAK, F_RO]
if shutil.which("node"):
    files.append(F_JS)
t0 = time.monotonic()
code, out, d = run(files)
took = time.monotonic() - t0


def st(f):
    return (d.get(f) or {}).get("status")


def problems(f):
    return " | ".join((d.get(f) or {}).get("problems") or [])


ok(code == 1, "A1. the run fails as a whole (exit 1)", "exit %s\n%s" % (code, out))
ok(st(F_PASS) == "PASS", "A2. a passing file is PASS", st(F_PASS))
ok(st(F_FAIL) == "FAIL" and "exit code 3" in problems(F_FAIL), "A3. a non-zero exit is FAIL, with its code", problems(F_FAIL))
ok(st(F_HANG) == "TIMEOUT" and "timed out after 3 s" in problems(F_HANG),
   "A4. a hung file is TIMEOUT at the default limit", "%s / %s" % (st(F_HANG), problems(F_HANG)))
ok(took < 35, "A5. the run did not wait for the hung file to finish (%.0f s)" % took)
ok("TIMED OUT (1)" in out and os.path.basename(F_HANG) in out.split("TIMED OUT (1)")[-1].split("──")[0],
   "A6. the summary names the timed-out file", out[-1200:])
alive = None
try:
    pid = int(open(CHILD_PID).read())
    time.sleep(0.3)
    try:
        os.kill(pid, 0)
        # A zombie still answers kill(0): read its state.
        with open("/proc/%d/stat" % pid) as f:
            alive = f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        alive = False
except (OSError, ValueError):
    pass
ok(alive is False, "A7. the hung file's own child process was killed with it", "alive=%s" % alive)
ok(st(F_SLOW) == "PASS", "A8. `# RUNNER: timeout=30` lets a 4 s file pass a 3 s default", "%s / %s" % (st(F_SLOW), problems(F_SLOW)))
ok(st(F_SILENT) == "FAIL" and "undeclared abstention" in problems(F_SILENT),
   "A9. an abstention in the old vocabulary, exit 0, FAILS", "%s / %s" % (st(F_SILENT), problems(F_SILENT)))
ok(st(F_SILENT2) == "FAIL" and "undeclared abstention" in problems(F_SILENT2),
   "A10. same for « <tool> absent : garde sautée »", "%s / %s" % (st(F_SILENT2), problems(F_SILENT2)))
ok(st(F_LABEL) == "PASS", "A11. a check label, a section heading and a product log line using the words are not abstentions",
   "%s / %s" % (st(F_LABEL), problems(F_LABEL)))
ok(st(F_DECL) == "SKIP" and (d.get(F_DECL) or {}).get("declared") == [["root", "this file needs root - no check was run"]],
   "A12. `SKIP(root): reason` is an abstention: status SKIP, cause and reason kept", str(d.get(F_DECL)))
ok(st(F_DECL_TOOL) == "SKIP", "A13. an indented, partial `SKIP(tool):` counts too - the file is not PASS", st(F_DECL_TOOL))
ok(st(F_MALFORMED) == "FAIL" and "malformed" in problems(F_MALFORMED), "A14. `SKIP: reason` without a cause FAILS", problems(F_MALFORMED))
ok(st(F_BADCAUSE) == "FAIL" and "malformed" in problems(F_BADCAUSE), "A15. an unknown cause FAILS", problems(F_BADCAUSE))
ok(st(F_LEAK) == "FAIL" and "PRODUCTION DATABASE opened for writing" in problems(F_LEAK),
   "A16. a `python -c` child writing the production database FAILS its test, exception swallowed or not",
   "%s / %s" % (st(F_LEAK), problems(F_LEAK)))
ok(not os.path.exists(FAKE_PROD), "A17. and the database file was not even created", FAKE_PROD)
ok(st(F_RO) == "PASS", "A18. a read-only opening is not refused", "%s / %s" % (st(F_RO), problems(F_RO)))
if shutil.which("node"):
    ok(st(F_JS) == "SKIP", "A19. a .js file declares an abstention the same way", st(F_JS))
n_decl = 3 if shutil.which("node") else 2
ok(("ABSTENTIONS (%d line(s) in %d file(s)" % (n_decl, n_decl)) in out and "root: this file needs root" in out,
   "A20. the summary counts the abstentions and gives their reasons", out[-1500:])
summary = [ln for ln in out.splitlines() if ln.startswith("══ Summary")]
ok(summary and "4 passed, 6 failed, 1 timed out, %d abstained" % n_decl in summary[0],
   "A21. summary line: passed / failed / timed out / abstained", summary)
order = [m.group(1) for m in re.finditer(r"^\[ *\d+/\d+\] \w+ +(\S+)  \(", out, re.M)]
ok(order == files, "A22. files ran in the order given, one line each", order)

# ── B. profiles and baseline ───────────────────────────────────────────────────────────────
print("B. profile and baseline")
b_ci = baseline("ci0.json", {"ci": {"allowed_causes": ["root", "env"], "declared": {}}})
code, out, d = run([F_DECL], profile="ci", base=b_ci)
ok(code == 1 and st(F_DECL) == "FAIL" and "baseline" in problems(F_DECL),
   "B1. an abstention absent from the profile's baseline FAILS", "%s %s / %s" % (code, st(F_DECL), problems(F_DECL)))
b_ci1 = baseline("ci1.json", {"ci": {"allowed_causes": ["root", "env"], "declared": {F_DECL: 1}}})
code, out, d = run([F_DECL, F_PASS], profile="ci", base=b_ci1)
ok(code == 0 and st(F_DECL) == "SKIP", "B2. the recorded number of abstentions passes", "%s %s / %s" % (code, st(F_DECL), problems(F_DECL)))
ok("baseline of profile 'ci': 1 line(s) in 1 file(s)" in out, "B3. the summary shows the baseline next to the count", out[-600:])
b_ci2 = baseline("ci2.json", {"ci": {"allowed_causes": ["root", "env"], "declared": {F_DECL_TOOL: 1}}})
code, out, d = run([F_DECL_TOOL], profile="ci", base=b_ci2)
ok(code == 1 and "not legitimate under profile 'ci'" in problems(F_DECL_TOOL),
   "B4. cause `tool` is refused under a profile that installs every tool, baseline or not", problems(F_DECL_TOOL))
b_tol = baseline("tol.json", {"local": {"allowed_causes": ALL_CAUSES, "declared": None}}, undeclared={F_SILENT: 1})
code, out, d = run([F_SILENT], base=b_tol)
ok(code == 0 and st(F_SILENT) == "PASS" and "UNDECLARED" in out,
   "B5. undeclared lines recorded as transition debt pass, and stay listed", "%s %s\n%s" % (code, st(F_SILENT), out[-500:]))
code, out, d = run([F_PASS], profile="nope")
ok(code == 2, "B6. an unknown profile is a usage error, not a green run", code)
b_upd = baseline("upd.json", {"ci": {"allowed_causes": ["root", "env"], "declared": {}}})
code, out, d = run([F_DECL, F_SILENT], profile="ci", base=b_upd, extra=["--update-baseline"])
rec = json.load(open(b_upd, encoding="utf-8"))
ok(rec["profiles"]["ci"]["declared"] == {F_DECL: 1} and rec["undeclared"] == {F_SILENT: 1},
   "B7. --update-baseline records what was observed", rec)

# ── C. one run at a time ───────────────────────────────────────────────────────────────────
print("C. lock")
lock_path = os.path.join(TMP, "busy.lock")
with open(lock_path, "a+") as held:
    fcntl.flock(held, fcntl.LOCK_EX)
    code, out, d = run([F_PASS], lock=lock_path)
    ok(code == 2 and not d and "another suite is running" in out,
       "C1. a second runner is refused while a suite runs, and runs nothing", "%s\n%s" % (code, out[-400:]))
code, out, d = run([F_PASS], lock=lock_path)
ok(code == 0 and st(F_PASS) == "PASS", "C2. and accepted once the first one is over", code)

# ── D. discovery and markers, without running anything ─────────────────────────────────────
print("D. discovery")
found = rt.discover()
names = sorted(n for n in os.listdir(os.path.join(ROOT, "tests")) if n.endswith((".py", ".js")))
ok("tests/_composants.py" not in found and "tests/__init__.py" not in found,
   "D1. helpers (`_x.py`, `__init__.py`) are not run as tests")
ok(len(found) == len([n for n in names if not n.startswith("_")]) and len(found) == len(set(found)),
   "D2. every other tests/*.py and tests/*.js is found once (%d)" % len(found))
ok("tests/verif_run_tests.py" in found, "D3. this file is part of the suite")
ok(rt.declared_timeout(F_SLOW, 120) == 30 and rt.declared_timeout(F_PASS, 120) == 120,
   "D4. the timeout marker is read from a comment line; absent → default")
bomb = fake("fake_marker_in_string.py", 's = "RUNNER: timeout=9999"\nprint(s)\n')
ok(rt.declared_timeout(bomb, 120) == 120, "D5. the marker inside a string is not a marker")
ok(rt.declared_timeout(fake("fake_huge.py", "# RUNNER: timeout=999999\n"), 120) == rt.MAX_TIMEOUT,
   "D6. a declared timeout is capped (%d s)" % rt.MAX_TIMEOUT)
_, _, und, _ = rt.scan_output("  \x1b[32m✓\x1b[0m 3d. published as non mesuré\n"
                              "  \x1b[33m  plugin absent: skipped\x1b[0m\n")
ok(len(und) == 1 and "absent" in und[0],
   "D7. colour codes are ignored: a coloured passed check is not an abstention, a coloured "
   "abstention still is", und)

shutil.rmtree(TMP, ignore_errors=True)
print()
print("%d FAILURE(S)" % len(ko) if ko else "ALL GREEN")
sys.exit(1 if ko else 0)
