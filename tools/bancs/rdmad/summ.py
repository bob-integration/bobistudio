# Summary of a banc.sh log (2026-11-29): per step, one hop ≈ (return p50 - source p50)/2 (RT=1),
# return p99.9 / max, replica (forward, clock offset included), stalls, RNR, CPU, and the daemon's
# per-thread run time from the perf lines (ms over the step, i.e. CPU of each data thread).
import json, sys, re
lines = open(sys.argv[1]).read().splitlines()
rnr = None; perf = []
for ln in lines:
    if ln.startswith("# RNR"): rnr = ln[2:]
    elif re.match(r"^\d+ (initiator|target) ", ln):
        f = ln.split(" ", 6); p = json.loads(f[6]) if f[6] != "null" else {}
        th = (p or {}).get("thread") or {}
        perf.append("%s/%s run=%.0fms wait=%.0fms cpu%s %s" % (f[0], f[1][:3], th.get("run_ms", 0), th.get("wait_ms", 0), th.get("cpu"),
                    " ".join("%s=%s" % (k, ("%s/%s/%s/%s" % (v.get("p1"), v.get("p50"), v.get("p99"), v.get("max"))) if isinstance(v, dict) else v) for k, v in (p or {}).items() if k != "thread")))
    elif ln.startswith("{"):
        d = json.loads(ln)
        s, r, t = d["source"]["all"], (d["replica"] or {}).get("all"), ((d.get("return") or {}).get("all"))
        out = {"links": d["links"], "ch": d["ch"]}
        if t and s: out["hop_us"] = round((t["p50"] - s["p50"]) / 2 * 1000, 1); out["ret_p999"] = t["p999"]; out["ret_max"] = t["max"]; out["ret_n"] = t["n"]
        if r: out["rep_p50"] = r["p50"]; out["rep_p999"] = r["p999"]; out["rep_max"] = r["max"]; out["rep_stalls"] = d["replica"]["stalls_gt5ms"]
        out["cpu_src"] = d["cpu_src"]; out["cpu_dst"] = d["cpu_dst"]
        print(json.dumps(out)); print("  ", rnr)
        for p in perf: print("   ", p)
        perf = []
    elif ln.startswith("# ABORT") or ln.startswith("# WARN"): print(ln)
