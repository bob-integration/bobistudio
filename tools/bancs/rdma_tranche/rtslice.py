# ROUND-TRIP reader (tools/bancs/rdma_tranche/banc_rt.sh), 2026-11-28: on the SOURCE node, the
# source flow S and its round-trip replica S' (S → other node → back) are read in ONE process, so
# both instants come from the SAME clock: no inter-node offset in the result (the nodes are only
# NTP-synced, far too loose for a fraction of a 20 ms frame).
# For every grain i and every band threshold k (first slice, half, whole grain), one thread per
# flow blocks in get_slice(i, k) and stamps the wake-up. Added latency = t(S', k) - t(S, k), round
# trip; one hop is about half of it. Printed in ms and in fraction of frame.
# usage: rtslice.py NAME RT_UUID DURATION_S
import sys, time, json, threading
import numpy as np
sys.path.insert(0, "/bench")
import bobimxl as b

name, rt_uuid, dur = sys.argv[1], sys.argv[2], float(sys.argv[3])
FRAME_MS = 20.0
inst = b.Instance()


def open_reader(n, by_id):
    t0 = time.monotonic()
    while True:
        try:
            return b.Reader(inst, n, by_id=by_id)
        except Exception:
            if time.monotonic() - t0 > 10:
                raise
            time.sleep(0.1)


rs, rr = open_reader(name, False), open_reader(rt_uuid, True)
g = rs.get_latest()
tot = int(g[1].totalSlices) if g else 1
ks = sorted({1, max(1, tot // 2), tot})
start = rs.head_index() + 3
n_grains = int(dur * 50)
stamps = {"S": {}, "R": {}}


def follow(r, key):
    for i in range(start, start + n_grains):
        for k in ks:
            x = r.get_slice(i, k, timeout_ns=500_000_000) if tot > 1 else r.get(i, timeout_ns=500_000_000)
            if x is None:
                break
            stamps[key][(i, k)] = b.now_tai()


ts = [threading.Thread(target=follow, args=(rs, "S")), threading.Thread(target=follow, args=(rr, "R"))]
for t in ts:
    t.start()
for t in ts:
    t.join()
out = {"name": name, "total_slices": tot, "grains": n_grains}
for k in ks:
    d = np.array([(stamps["R"][(i, k)] - stamps["S"][(i, k)]) / 1e6
                  for i in range(start, start + n_grains) if (i, k) in stamps["R"] and (i, k) in stamps["S"]])
    if not len(d):
        out["k%d" % k] = None
        continue
    p = {q: float(np.percentile(d, v)) for q, v in (("p50", 50), ("p99", 99), ("p999", 99.9))}
    out["k%d" % k] = {"n": int(len(d)), "missing": n_grains - int(len(d)),
                      "rt_ms": {q: round(v, 3) for q, v in p.items()} | {"max": round(float(d.max()), 3)},
                      "rt_frames": {q: round(v / FRAME_MS, 3) for q, v in p.items()}}
print(json.dumps(out), flush=True)
