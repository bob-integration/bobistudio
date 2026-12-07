#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""IRQ housekeeping script (`app/mtl.py:IRQ_SCRIPT`), run under /bin/sh on a fake /proc/irq.

dl-360-1, 2026-12-06: the unit ran at boot, 9 s before the igb port opened. Its IRQs were
requested later, inherited `default_smp_affinity` (never narrowed), and sat on isolated cores 7-12.
  1. an IRQ spread over the band loses the band and keeps the rest (agent narrowing kept);
  2. an IRQ already off the band is not rewritten; one pinned to the band only gets housekeeping;
  3. `default_smp_affinity` loses the band (hex words, most significant first);
  4. a second run changes nothing.

    ./venv/bin/python tests/verif_irq_housekeeping_script.py
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app import mtl                                                           # noqa: E402

ko = 0


def check(cond, label, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


def cpulist(cpus):
    return ",".join(str(c) for c in sorted(cpus))


def parse(lst):
    out = set()
    for p in lst.split(","):
        lo, _, hi = p.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out


N = 80
ISO = set(range(1, 13)) | set(range(41, 53))
HK = set(range(N)) - ISO
LENT = set(range(18, 26)) | {34, 35, 36}            # taken out by the node agent
IRQS = {
    "152": "0-17,26-33,37-79",                      # igb queue, inherited default mask
    "140": "0,13-17,26-33,37-40,53-79",             # already off the band
    "5": "7",                                       # band only
}
DEFAULT = "ffff,ffffffe3,fc03ffff"                  # all but LENT, read on dl-360-1

tmp = tempfile.mkdtemp(prefix="verif_irq_hk_")
irq = os.path.join(tmp, "irq")
for k, v in IRQS.items():
    os.makedirs(os.path.join(irq, k))
    with open(os.path.join(irq, k, "smp_affinity_list"), "w") as f:
        f.write(v + "\n")
with open(os.path.join(irq, "default_smp_affinity"), "w") as f:
    f.write(DEFAULT + "\n")
with open(os.path.join(tmp, "isolated"), "w") as f:
    f.write("1-12,41-52\n")
script = os.path.join(tmp, "hk.sh")
with open(script, "w") as f:
    f.write(mtl.IRQ_SCRIPT)
env = dict(os.environ, BOBI_IRQ_ROOT=irq, BOBI_ISO_FILE=os.path.join(tmp, "isolated"), BOBI_NPROC=str(N),
           PATH="/nonexistent:" + os.environ.get("PATH", ""))


def run():
    p = subprocess.run(["/bin/sh", script], env=env, capture_output=True, text=True, timeout=60)
    return p.stdout + p.stderr


def read(k):
    with open(os.path.join(irq, k, "smp_affinity_list")) as f:
        return f.read().strip()


mt140 = os.stat(os.path.join(irq, "140", "smp_affinity_list")).st_mtime_ns
out = run()
print("1. spread IRQ")
check(parse(read("152")) == parse(IRQS["152"]) - ISO, "152 loses the band, keeps the agent's narrowing", read("152"))
print("2. already off / band only")
check(os.stat(os.path.join(irq, "140", "smp_affinity_list")).st_mtime_ns == mt140 and read("140") == IRQS["140"],
      "140 not rewritten", read("140"))
check(parse(read("5")) == HK, "5 (band only) gets the whole housekeeping", read("5"))
print("3. default mask")
with open(os.path.join(irq, "default_smp_affinity")) as f:
    words = f.read().strip().split(",")
v = 0
for w in words:
    v = (v << 32) | int(w, 16)
got = {i for i in range(N) if v >> i & 1}
check(got == set(range(N)) - LENT - ISO, "default mask = all - lent - band", cpulist(got))
check(len(words) == 3 and all(len(w) == 8 for w in words), "same word layout", words)
print("4. second run")
out2 = run()
check("0 IRQ retirees" in out2 and "masque par defaut inchange" in out2, "nothing left to change", out2.strip()[-200:])

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)\n%s" % (ko, out)))
sys.exit(1 if ko else 0)
