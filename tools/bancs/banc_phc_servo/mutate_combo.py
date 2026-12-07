# Mutation check of the combined bench: each mutant of patch_ptp_bmca_active (and of the exchange
# age of patch_ptp_offset_getter) must turn it red.
# usage: python3 -I mutate_combo.py <patched libmtl tree> <scratch dir>
# Survivors (2026-11-11), both accepted: "writer without agreement" (defensive gate: a port drops a
# beaten master on the very message that beats it, and an expired master sends nothing) and "no
# servo re-acquire" (seeded drift makes both behaviours valid; re-acquire kept, as ptp4l does).
import subprocess, shutil, sys, os
S=sys.argv[1]; WORK=sys.argv[2]; HERE=os.path.dirname(os.path.abspath(__file__))
src=open(S+"/lib/src/mt_ptp.c").read()
M=[("every port writes", "    return 0;\n  if (bobi_writer_port != (int)ptp->port)", "    { }\n  if (bobi_writer_port != (int)ptp->port)"),
   ("writer without agreement", "  if ((int)ptp->port != bobi_bmca_port || !ptp->master_initialized ||\n      !ptp_port_id_equal(&bobi_bmca_best.src, &ptp->master_port_id))",
                                 "  if ((int)ptp->port != bobi_bmca_port)"),
   ("no drift handover", "    if (prev->servo.count >= 4) ptp->servo.drift = prev->servo.drift;\n", ""),
   ("no servo re-acquire", "    memset(&ptp->servo, 0, sizeof(ptp->servo)); /* re-acquire: 2 samples, drift, JUMP, LOCK */\n", ""),
   ("phc2sys stays on P", "    ptp->phc2sys = h->phc2sys; /* one system clock, one phc2sys: its state follows the writer */\n    ptp->phc2sys_active = true;\n    h->phc2sys_active = false;\n", ""),
   ("phc2sys flag without state", "    ptp->phc2sys = h->phc2sys; /* one system clock, one phc2sys: its state follows the writer */\n", ""),
   ("master never released", "    ptp->master_initialized = false;\n    rte_eal_alarm_cancel(ptp_sync_timeout_handler, ptp);", "    rte_eal_alarm_cancel(ptp_sync_timeout_handler, ptp);"),
   ("first Announce adopted", "    drop = !erb ||", "    drop = 0 &&"),
   ("handover not counted", "  if (bobi_writer_port >= 0) bobi_writer_changes++;\n", ""),
   ("select hook removed", "  if (bobi_bmca_select(ptp, hdr)) return 0;\n", ""),
   ("active by default", '    bobi_bmca_mode = (e && !strcmp(e, "active")) ? 1 : 0;', '    bobi_bmca_mode = 1;'),
   # patch_ptp_offset_getter: the exchange age read by the frozen-reference alarm (N11)
   ("exchange never stamped", "  ptp->bobi_last_exchange_ns = mt_get_tsc(ptp->impl); /* bobi.studio: exchange age */\n", ""),
   ("age frozen at the stamp", "  if (out_ns) *out_ns = mt_get_tsc(impl) - ptp->bobi_last_exchange_ns;", "  if (out_ns) *out_ns = 0;"),
]
caught=0
for name,old,new in M:
    if src.count(old)!=1: print("ANCHOR?", name, src.count(old)); continue
    d=WORK+"/tmutc"; shutil.rmtree(d,ignore_errors=True); os.makedirs(d+"/lib/src"); os.makedirs(d+"/include")
    for f in ("lib/src/mt_ptp.h","lib/src/mt_main.h","include/mtl_api.h"): shutil.copy(S+"/"+f, d+"/"+f)
    open(d+"/lib/src/mt_ptp.c","w").write(src.replace(old,new))
    subprocess.run(["python3","-I",HERE+"/gen_combo.py",d,d+"/h.c"],check=True)
    r=subprocess.run(["gcc","-O2","-w","-o",d+"/h",d+"/h.c","-lm","-lpthread"],capture_output=True,text=True)
    if r.returncode: print("COMPILE FAIL", name, r.stderr[:300]); continue
    r=subprocess.run([d+"/h"],capture_output=True,text=True,timeout=600)
    ko=[l for l in r.stdout.splitlines() if l.startswith("KO")]
    caught+= r.returncode!=0
    print("%-28s %s %s" % (name, "CAUGHT" if r.returncode else "MISSED", ko[0][5:80] if ko else ""))
print("caught %d/%d" % (caught,len(M)))
