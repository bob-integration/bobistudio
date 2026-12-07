# Bench generator: real PHC servo (ptp_timesync_lock .. ptp_parse_result) + real domain filter,
# Announce parse, BMCA shadow/active blocks and mt_ptp_parse, on ONE simulated shared PHC.
import re, sys, os
src=sys.argv[1]; here=os.path.dirname(os.path.abspath(__file__))
c=open(os.path.join(src,"lib/src/mt_ptp.c")).read()
h=open(os.path.join(src,"lib/src/mt_ptp.h")).read()
mh=open(os.path.join(src,"lib/src/mt_main.h")).read()
api=open(os.path.join(src,"include/mtl_api.h")).read()
def blk(text,start):
    i=text.index(start); m=re.compile(r"\n\}[^\n;]*;").search(text,i); return text[i:m.end()]
def fn(text,start):
    i=text.index(start); j=text.index("\n}\n",i)+3; return text[i:j]
def enum(text,name): return re.search(r"enum %s \{.*?\};"%name,text,re.S).group(0)
pre=open(os.path.join(here,"prelude.h")).read()
for line in ("struct mt_ptp_tmstamp { uint16_t sec_msb; uint32_t sec_lsb; uint32_t ns; };",
             "struct rte_ipv4_hdr { uint8_t raw[20]; };", "struct rte_udp_hdr { uint8_t raw[8]; };",
             "struct mt_ipv4_udp { uint8_t raw[64]; };"):
    pre=pre.replace(line,"")
pre+=("\nstruct rte_ipv4_hdr { uint8_t vihl, tos; uint16_t total_length, packet_id, frag; uint8_t ttl, proto; uint16_t hdr_checksum; uint32_t src_addr, dst_addr; } __attribute__((packed));"
      "\nstruct rte_udp_hdr { uint16_t src_port, dst_port, dgram_len, dgram_cksum; } __attribute__((packed));"
      "\nstruct mt_ipv4_udp { struct rte_ipv4_hdr ip; struct rte_udp_hdr udp; } __attribute__((packed));\n"
      "#include <arpa/inet.h>\n#include <pthread.h>\n#include <limits.h>\n")
defs=[l for l in (c[:c.index("static inline void ptp_timesync_lock(")]+"\n"+h).splitlines() if re.match(r"#define MT_PTP_\w+", l)]
for need in ("MT_PTP_DEFAULT_KP 5e-10","MT_PTP_DEFAULT_KI 1e-10","MT_PTP_PRINT_ERR_RESULT 0"):
    if not any(re.match(r"#define %s\b"%need.split()[0], l) for l in defs): defs.append("#define "+need)
mport=re.search(r"#define MTL_PORT_MAX \(.*",api)
region=c[c.index("static inline void ptp_timesync_lock("):]
region=region[:region.index("\n}\n",region.index("static int ptp_parse_result("))+3]
region=re.sub(r"#else[^\n]*\n.*?#endif[^\n]*\n", "#endif\n", region, flags=re.S).replace("#ifndef WINDOWSENV","#if 1")
out=[pre, "\n".join(defs), mport.group(0) if mport else "",
     enum(api,"mtl_port"), enum(mh,"mt_ptp_l_mode"), enum(mh,"mt_ptp_addr_mode"), enum(h,"mt_ptp_msg"),
     blk(mh,"struct mt_ptp_clock_id {"), blk(mh,"struct mt_ptp_port_id {"),
     blk(mh,"struct mt_pi_servo {"), blk(mh,"struct mt_phc2sys_impl {"), blk(mh,"struct mt_ptp_impl {"),
     blk(h,"struct mt_ptp_header {"), blk(h,"struct mt_ptp_tmstamp {"), blk(h,"struct mt_ptp_clock_quality {"),
     blk(h,"struct mt_ptp_announce_msg {"), blk(h,"struct mt_ptp_sync_msg {"),
     open(os.path.join(here,"middle_combo.h")).read(), region,
     c[c.index("/* bobi.studio: PTP domain + UTC offset — cf."):c.index("static int ptp_parse_announce(")],
     fn(c,"static int ptp_parse_announce("),
     c[c.index("/* bobi.studio: BMCA shadow — cf."):c.index("int mt_ptp_parse(")],
     fn(c,"int mt_ptp_parse("),
     fn(c,"static void ptp_stat_clear("),
     # the stats getters mtl_rx publishes (patch_ptp_offset_getter), up to the exchange age one
     c[c.index("/* bobi.studio: export offset PTP"):c.index("\n}\n",c.index("bool mt_bobi_ptp_exchange_age("))+3],
     open(os.path.join(here,"scenarios_combo.c")).read()]
open(sys.argv[2],"w").write("\n".join(out))
