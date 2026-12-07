#!/bin/bash
# Prints the daemon's per-link perf diagnostics (2026-11-29) on each host given: link, role, state,
# units, errors, then the perf object (histograms in µs, data thread CPU / run / wait).
# usage: perf.sh [-r (reset after printing)] HOST...    (container ab-rdmad, socket /bench/rdmad.sock)
R=0; [ "$1" = -r ] && { R=1; shift; }
for h in "$@"; do
  echo "== $h"
  echo '{"op":"status"}' | ssh "$h" "docker exec -i ab-rdmad /bench/bobi-rdmad --ctl /bench/rdmad.sock -" | python3 -c '
import json,sys
d=json.load(sys.stdin)
for l in d["links"]: print(l["link_id"],l["role"],l["state"],l["grains_or_batches"],"err",l["errors"],json.dumps(l.get("perf")))
for b in d.get("bundles",[]): print("bundle",json.dumps(b))'
  [ $R = 1 ] && echo '{"op":"status","perf_reset":true}' | ssh "$h" "docker exec -i ab-rdmad /bench/bobi-rdmad --ctl /bench/rdmad.sock -" >/dev/null
done
