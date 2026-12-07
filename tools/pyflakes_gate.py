#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""pyflakes, BLOCKING wherever the code is clean today, advisory where it carries recorded debt.

    ./venv/bin/python tools/pyflakes_gate.py            # verdict
    ./venv/bin/python tools/pyflakes_gate.py --update   # record the current debt, then review the diff

Why per FILE and not per directory: on 2026-11-12 no directory was clean as a whole (app 200
warnings, tests 28, tools 9, and one each in main.py, node_agent/, install/), so a directory
rule would have left everything advisory - which is what the CI did, with `|| true`, and why an
orphan left by a removal went unseen. Most FILES are clean, though: those are blocking from now
on, and the debt of the others is recorded in tools/pyflakes_baseline.json.

Rules:
  - a file with no recorded debt must stay clean: ONE warning there fails the gate;
  - a file with recorded debt is advisory: its warnings are counted and compared to the record
    (growth is reported loudly, it does not fail); when the count drops, lower the record;
  - pyflakes missing is a failure, never a silent pass.

`plugins/` is out of scope: a plugin's script.py is a `str.format` template with doubled
braces, which pyflakes cannot read as Python (1063 messages, nearly all of that kind).
"""
import argparse
import collections
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE = os.path.join(ROOT, "tools", "pyflakes_baseline.json")
SCOPE = ["main.py", "app", "tools", "tests", "node_agent", "install", "script_templates", "services"]
LINE_RE = re.compile(r"^([^:\s][^:]*\.py):(\d+):(?:\d+:?)? (.+)$")


def run_pyflakes(scope):
    r = subprocess.run([sys.executable, "-m", "pyflakes"] + scope, cwd=ROOT,
                       capture_output=True, text=True)
    if "No module named pyflakes" in (r.stderr or ""):
        raise SystemExit("pyflakes_gate: pyflakes is not installed in %s - the gate cannot run "
                         "(pip install pyflakes)" % sys.executable)
    by_file = collections.defaultdict(list)
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        m = LINE_RE.match(line)
        if m:
            by_file[m.group(1)].append(line)
    return by_file


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--update", action="store_true", help="record the current debt in the baseline")
    ap.add_argument("--baseline", default=BASELINE)
    a = ap.parse_args()

    scope = [s for s in SCOPE if os.path.exists(os.path.join(ROOT, s))]
    found = run_pyflakes(scope)
    counts = {f: len(v) for f, v in found.items()}

    if a.update:
        data = {"_readme": "Recorded pyflakes debt, per file (tools/pyflakes_gate.py). A file absent "
                           "from `debt` must be clean. This list must shrink, never grow by hand.",
                "scope": SCOPE, "total": sum(counts.values()), "debt": dict(sorted(counts.items()))}
        tmp = a.baseline + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, a.baseline)
        print("pyflakes_gate: recorded %d warning(s) in %d file(s) → %s"
              % (data["total"], len(counts), a.baseline))
        return 0

    try:
        with open(a.baseline, encoding="utf-8") as f:
            debt = json.load(f).get("debt") or {}
    except FileNotFoundError:
        print("pyflakes_gate: no baseline (%s) - every warning is blocking" % a.baseline)
        debt = {}

    blocking = {f: v for f, v in found.items() if f not in debt}
    grown = {f: (len(v), debt[f]) for f, v in found.items() if f in debt and len(v) > debt[f]}
    # A recorded file that no longer exists here (derived tree, removed module) is simply not counted.
    shrunk = {f: (counts.get(f, 0), n) for f, n in debt.items()
              if counts.get(f, 0) < n and os.path.exists(os.path.join(ROOT, f))}
    advisory_now = sum(len(v) for f, v in found.items() if f in debt)
    recorded = sum(n for f, n in debt.items() if os.path.exists(os.path.join(ROOT, f)))
    gha = os.environ.get("GITHUB_ACTIONS") == "true"

    print("pyflakes_gate: scope = %s" % " ".join(scope))
    print("  advisory (recorded debt): %d warning(s) in %d file(s) — record: %d"
          % (advisory_now, sum(1 for f in found if f in debt), recorded))
    for f, (now, was) in sorted(grown.items()):
        print("  ⚠ debt GREW in %s: %d → %d" % (f, was, now))
        for line in found[f]:
            print("      " + line)
        if gha:
            print("::warning file=%s::pyflakes debt grew: %d → %d" % (f, was, now))
    if shrunk:
        print("  ↓ %d file(s) carry less debt than recorded (run --update to lower the record): %s"
              % (len(shrunk), ", ".join(sorted(shrunk)[:12]) + (" …" if len(shrunk) > 12 else "")))
    if blocking:
        print("  ✗ BLOCKING: %d warning(s) in %d file(s) that were clean:"
              % (sum(len(v) for v in blocking.values()), len(blocking)))
        for f in sorted(blocking):
            for line in blocking[f]:
                print("      " + line)
        return 1
    print("  ✓ blocking part clean (every file outside the recorded debt)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
