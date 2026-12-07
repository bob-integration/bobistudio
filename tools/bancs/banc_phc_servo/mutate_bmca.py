# Mutation check of the BMCA shadow bench: each mutant of patch_ptp_bmca_shadow must turn the bench red.
# usage: python3 -I mutate_bmca.py <patched libmtl tree> <scratch dir>
# "qualify on 1 Announce" is an EQUIVALENT mutant: with t_prev = 0 the window test already fails,
# monotonic time being far above 4 announce intervals.
# "candidates: no truncation guard" only matters once the buffer is short: the B11 small-buffer case.
import subprocess, shutil, sys, os
S=sys.argv[1]  # a libmtl tree with the Dockerfile patches applied (BMCA shadow included)
HERE=os.path.dirname(os.path.abspath(__file__))
WORK=sys.argv[2]  # scratch directory
src=open(S+"/lib/src/mt_ptp.c").read()
M=[("qualify on 1 Announce","  if (!e->used || !e->t_prev) return false;","  if (!e->used) return false;"),
   ("timeout x10","#define BOBI_FM_RECEIPT_TIMEOUT 3 ","#define BOBI_FM_RECEIPT_TIMEOUT 30 "),
   ("window x4","#define BOBI_FM_THRESHOLD_WINDOW 4 ","#define BOBI_FM_THRESHOLD_WINDOW 16 "),
   ("class reversed","if (a->cls != b->cls) return BOBI_WHY(2), a->cls < b->cls ? -1 : 1;","if (a->cls != b->cls) return BOBI_WHY(2), a->cls > b->cls ? -1 : 1;"),
   ("prio1 dropped","    if (a->prio1 != b->prio1) return BOBI_WHY(1), a->prio1 < b->prio1 ? -1 : 1;\n",""),
   ("prio2 dropped","    if (a->prio2 != b->prio2) return BOBI_WHY(5), a->prio2 < b->prio2 ? -1 : 1;\n",""),
   ("steps reversed","if (a->steps != b->steps) return BOBI_WHY(7), a->steps < b->steps ? -1 : 1;","if (a->steps != b->steps) return BOBI_WHY(7), a->steps > b->steps ? -1 : 1;"),
   ("sender tie reversed","if (d) return BOBI_WHY(8), d < 0 ? -1 : 1;","if (d) return BOBI_WHY(8), d > 0 ? -1 : 1;"),
   ("rx port tie reversed","return BOBI_WHY(9), a_port < b_port ? -1 : 1;","return BOBI_WHY(9), a_port > b_port ? -1 : 1;"),
   ("why: wrong criterion named","return BOBI_WHY(8), d < 0","return BOBI_WHY(7), d < 0"),
   ("why: runner-up = elected","      if (e == elected || !bobi_fm_qualified(e, now)) continue;","      if (!bobi_fm_qualified(e, now)) continue;"),
   ("why: unqualified runner-up","      if (e == elected || !bobi_fm_qualified(e, now)) continue;","      if (e == elected || !e->used) continue;"),
   ("candidates: no truncation guard","      if (len - n < 384) {","      if (0) {"),
   ("hook removed","  bobi_bmca_observe(ptp, hdr);\n",""),
   ("eval only on Announce","  bobi_bmca_eval(ptp, now);\n  pthread","  if (hdr->message_type == PTP_ANNOUNCE) bobi_bmca_eval(ptp, now);\n  pthread"),
   ("steps 255 accepted","  if (steps >= 255) return;\n",""),
   ("evict live entries","      if (now - e->t_last <= BOBI_FM_THRESHOLD_WINDOW * bobi_fm_interval_ns(e)) {","      if (0) {"),
   ("interval fixed 250 ms","  int l = e->log_ai;","  int l = -2;"),
   ("no rate limit","  if (!bobi_bmca_pending || now - bobi_bmca_log_ns < BOBI_FM_NS_PER_S) return;","  if (!bobi_bmca_pending) return;"),
   ("pending dropped","  if (!bobi_bmca_pending || now","  if (same || now"),
   ("agrees always true","    n += snprintf(buf + n, len - n,\n                  \", \\\"slave_port\\\"","    agree = true;\n    n += snprintf(buf + n, len - n,\n                  \", \\\"slave_port\\\""),
   ("forget never","      if (e->used && now - e->t_last > BOBI_FM_FORGET * bobi_fm_interval_ns(e)) e->used = false;\n",""),
]
caught=0
for name,old,new in M:
    if src.count(old)!=1: print("ANCHOR?", name, src.count(old)); continue
    d=WORK+"/tmut"; shutil.rmtree(d,ignore_errors=True); os.makedirs(d+"/lib/src"); os.makedirs(d+"/include")
    for f in ("lib/src/mt_ptp.h","lib/src/mt_main.h","include/mtl_api.h"): shutil.copy(S+"/"+f, d+"/"+f)
    open(d+"/lib/src/mt_ptp.c","w").write(src.replace(old,new))
    subprocess.run(["python3","-I",HERE+"/gen_bmca.py",d,d+"/h.c"],check=True)
    r=subprocess.run(["gcc","-O2","-w","-o",d+"/h",d+"/h.c","-lm","-lpthread"],capture_output=True,text=True)
    if r.returncode: print("COMPILE FAIL", name, r.stderr[:300]); continue
    r=subprocess.run([d+"/h"],capture_output=True,text=True)
    ko=[l for l in r.stdout.splitlines() if l.startswith("KO")]
    caught+= r.returncode!=0
    print("%-24s %s %s" % (name, "CAUGHT" if r.returncode else "MISSED", ko[0][5:70] if ko else ""))
print("caught %d/%d" % (caught,len(M)))
