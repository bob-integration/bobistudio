import re, sys, os
src = sys.argv[1]                      # racine libmtl patchee
c = open(os.path.join(src,"lib/src/mt_ptp.c")).read()
h = open(os.path.join(src,"lib/src/mt_main.h")).read()
api = open(os.path.join(src,"include/mtl_api.h")).read()
def blk(text, start):
    i = text.index(start)
    m = re.compile(r"\n\}[^\n;]*;").search(text, i)
    return text[i:m.end()]
def enum(text, name):
    m = re.search(r"enum %s \{.*?\};" % name, text, re.S); return m.group(0)
a = c.index("static inline void ptp_timesync_lock(")
b = c.index("static int ptp_parse_result(")
e = c.index("\n}\n", b) + 3
region = c[a:e]
region = re.sub(r"#else[^\n]*\n.*?#endif[^\n]*\n", "#endif\n", region, flags=re.S)
region = region.replace("#ifndef WINDOWSENV", "#if 1")
struct = blk(h, "struct mt_ptp_impl {")
out = []
out.append(open(os.path.join(os.path.dirname(__file__),"prelude.h")).read())
# MT_PTP_* constants taken from the source itself (each version its own), not frozen in the prelude
defs=[l for l in (c[:c.index("static inline void ptp_timesync_lock(")]+"\n"+open(os.path.join(src,"lib/src/mt_ptp.h")).read()).splitlines() if re.match(r"#define MT_PTP_\w+", l)]
out.append("\n".join(defs))
for need in ("MT_PTP_DEFAULT_KP 5e-10","MT_PTP_DEFAULT_KI 1e-10","MT_PTP_PRINT_ERR_RESULT 0"):
    n=need.split()[0]
    if not any(re.match(r"#define %s\b"%n, l) for l in defs): out.append("#define "+need)
out.append(enum(api, "mtl_port"))
for n in ("mt_ptp_l_mode", "mt_ptp_addr_mode"):
    out.append(enum(h, n))
out.append(blk(h, "struct mt_ptp_clock_id {") if "struct mt_ptp_clock_id {" in h else "")
out.append(blk(h, "struct mt_ptp_port_id {"))
out.append(blk(h, "struct mt_pi_servo {"))
out.append(blk(h, "struct mt_phc2sys_impl {"))
out.append(struct)
out.append(open(os.path.join(os.path.dirname(__file__),"middle.h")).read())
out.append(region)
out.append(open(os.path.join(os.path.dirname(__file__),"scenarios.c")).read())
open(sys.argv[2],"w").write("\n".join(out))
