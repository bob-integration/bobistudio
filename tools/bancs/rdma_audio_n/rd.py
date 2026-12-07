# Bench READER (tools/bancs/rdma_audio_n): polls the head of N audio flows, round robin, and for
# every head change records delay = now_tai - offset - end time of the newest sample (MXL audio
# index is one-past-the-end, so index_time_ns(head) IS the end of the last block). Prints one JSON
# line: aggregate and worst-flow percentiles in ms, head stalls > 5 ms, channel layout check.
# usage: rd.py PREFIX N DURATION_S [offset_ns subtracted from the local clock]
import sys, time, json
import numpy as np
sys.path.insert(0, "/bench")
import bobimxl as b

prefix, n, dur = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
off = int(sys.argv[4]) if len(sys.argv) > 4 else 0
inst = b.Instance()
rs, t0 = [], time.monotonic()
for i in range(n):
    r = None
    while r is None and time.monotonic() - t0 < 10:
        try:
            r = b.AudioReader(inst, "%s%d" % (prefix, i))
        except Exception:
            time.sleep(0.05)
    rs.append(r)
missing = sum(1 for r in rs if r is None)
last = [None] * n
delays = [[] for _ in range(n)]
stalls = [0] * n
layout_bad = 0
t_end = time.monotonic() + dur
while time.monotonic() < t_end:
    for i, r in enumerate(rs):
        if r is None:
            continue
        try:
            h = int(r.head_index())
        except Exception:
            continue
        if h == last[i]:
            continue
        now = b.now_tai() - off
        t = r.index_time_ns(h)
        if t is not None and last[i] is not None:
            delays[i].append((now - t) / 1e6)
            if r.index_time_ns(h) - r.index_time_ns(last[i]) > 5_000_000:
                stalls[i] += 1
        last[i] = h
    time.sleep(0.0001)
# channel layout check on the last 48 samples of each flow
for r in rs:
    if r is None:
        continue
    try:
        a = r.read_latest(48)
        if a is not None and not np.allclose(a[-1], np.arange(a.shape[1])):
            layout_bad += 1
    except Exception:
        pass
allv = np.concatenate([np.array(d) for d in delays if d]) if any(delays) else np.array([])

def pct(v):
    if not len(v):
        return None
    return {k: round(float(np.percentile(v, q)), 3) for k, q in (("p50", 50), ("p99", 99), ("p999", 99.9))} | \
        {"max": round(float(v.max()), 3), "n": int(len(v))}
per = [pct(np.array(d)) for d in delays]
worst = max((p for p in per if p), key=lambda p: p["p999"], default=None)
print(json.dumps({"flows": n, "missing": missing, "all": pct(allv), "worst_flow": worst,
                  "stalls_gt5ms": int(sum(stalls)), "flows_with_stalls": int(sum(1 for s in stalls if s)),
                  "layout_bad": layout_bad}), flush=True)
