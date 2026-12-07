#!/bin/bash
# bobi-rdmad bench, tests (b) (c) (f) (g): N audio links hot-added then hot-removed on ONE daemon,
# loopback on dell-1. Run ON THE NODE from /root/rdmad-dev:  ./test_multi.sh [N=20] [PACE=200]
set -u
cd /root/rdmad-dev && . ./lib.sh
N=${1:-20}; PACE=${2:-200}
preflight
docker rm -f rdmad-dev-pm >/dev/null 2>&1
SRC=(); REP=(); DEFS=""
for ((i = 1; i <= N; i++)); do
    s=$(uuid); r=$(uuid); SRC+=($s); REP+=($r)
    audio_def rdmadev_m$i $s 8 > defs/m$i.json; audio_def rdmadev_m${i}_rep $r 8 > defs/m${i}r.json
    DEFS="$DEFS /w/defs/m$i.json"
done
docker run -d --name rdmad-dev-pm -v /dev/shm:/dev/shm -v $W:/w --cpuset-cpus 1-87 --entrypoint /w/bin/rdtool $IMG prod-audio 48 900 $DEFS >/dev/null
sleep 1
daemon_start --pace-ms $PACE || exit 1
FO='{"maxSyncBatchSizeHint":48}'

echo "## (b) hot add of $N links (target.add + initiator.add each)"
t0=$(date +%s%N)
for ((i = 1; i <= N; i++)); do
    R=$(FLOWOPT=$FO tadd $i ${REP[$((i-1))]} defs/m${i}r.json $((14100 + i)))
    iadd $((100 + i)) ${SRC[$((i-1))]} "$(echo "$R" | tinfo)" >/dev/null
done
t1=$(date +%s%N)
echo "# ctl calls returned after $(( (t1 - t0) / 1000000 )) ms"
for _ in $(seq 120); do
    c=$(ctl '{"op":"status"}' | python3 -c 'import json,sys; print(sum(1 for l in json.load(sys.stdin)["links"] if l["state"]=="connected"))')
    [ "$c" -ge $((2 * N)) ] && break; sleep 0.5
done
t2=$(date +%s%N)
echo "# all $c links connected after $(( (t2 - t0) / 1000000 )) ms; queue: $(ctl '{"op":"ping"}')"

echo "## content of 3 replicas (5 s)"
for i in 1 $((N / 2)) $N; do
    docker run --rm --name rdmad-dev-chk$i -v /dev/shm:/dev/shm -v $W:/w --entrypoint /w/bin/rdtool $IMG check ${REP[$((i-1))]} 5 &
done; wait

echo "## (g) CPU with $((2 * N)) links ($N initiators + $N targets in one daemon)"
for _ in 1 2 3; do docker stats --no-stream --format '{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}' rdmad-dev-d rdmad-dev-pm; done
echo "# threads: $(ls /proc/$(docker inspect -f {{.State.Pid}} rdmad-dev-d)/task | wc -l)"

echo "## (c) remove link pair 5 while replica 6 is checked"
docker run --rm --name rdmad-dev-chkc -v /dev/shm:/dev/shm -v $W:/w --entrypoint /w/bin/rdtool $IMG check ${REP[5]} 4 &
sleep 1
ctl '{"op":"initiator.remove","link_id":105}'; sleep 1; ctl '{"op":"target.remove","link_id":5}'
wait
ctl '{"op":"status"}' | python3 -c '
import json,sys; ls=json.load(sys.stdin)["links"]
print("# links left:", len(ls), "states:", sorted(set(l["state"] for l in ls)), "ids 5/105 present:", any(l["link_id"] in (5,105) for l in ls))'

echo "## (f) idempotence"
R1=$(FLOWOPT=$FO tadd 1 ${REP[0]} defs/m1r.json 14101); echo "target.add same      -> $(echo "$R1" | cut -c1-60)... existing=$(echo "$R1" | grep -c '"existing":true')"
echo "target.add other svc -> $(FLOWOPT=$FO tadd 1 ${REP[0]} defs/m1r.json 14999)"
TI1=$(echo "$R1" | tinfo)
echo "initiator.add same   -> $(iadd 101 ${SRC[0]} "$TI1")"
echo "initiator.add other  -> $(iadd 101 ${SRC[1]} "$TI1")"
echo "initiator.remove 999 -> $(ctl '{"op":"initiator.remove","link_id":999}')"
echo "target.remove 105    -> $(ctl '{"op":"target.remove","link_id":105}')"
echo "initiator.remove 105 -> $(ctl '{"op":"initiator.remove","link_id":105}')"
echo "status 999           -> $(ctl '{"op":"status","link_id":999}')"
echo "bad json             -> $(ctl '{"op":')"

echo "## (b) hot remove of all remaining links"
t0=$(date +%s%N)
for ((i = 1; i <= N; i++)); do ctl "{\"op\":\"initiator.remove\",\"link_id\":$((100 + i))}" >/dev/null; done
for ((i = 1; i <= N; i++)); do ctl "{\"op\":\"target.remove\",\"link_id\":$i}" >/dev/null; done
for _ in $(seq 300); do
    p=$(ctl '{"op":"ping"}'); echo "$p" | grep -q '"links":0,"queue_depth":0' && break; sleep 0.2
done
t1=$(date +%s%N)
echo "# empty after $(( (t1 - t0) / 1000000 )) ms: $p"
docker logs rdmad-dev-d 2>&1 | grep 'conn-op' | sed 's/.*conn-op \([a-z._]*\) .*mono_ms=\([0-9]*\)/\2 \1/' > logs/connops_multi.txt
python3 - "$PACE" <<'EOF'
import sys, collections
pace = int(sys.argv[1])
rows = [l.split() for l in open("logs/connops_multi.txt")]
t = [int(r[0]) for r in rows]
gaps = [b - a for a, b in zip(t, t[1:])]
print("# connection ops: %d, kinds %s" % (len(rows), dict(collections.Counter(r[1] for r in rows))))
print("# start-to-start gap ms: min %d, median %d, max %d; gaps < pace (%d ms): %d" % (min(gaps), sorted(gaps)[len(gaps)//2], max(gaps), pace, sum(g < pace for g in gaps)))
EOF
echo "# daemon log lines: $(docker logs rdmad-dev-d 2>&1 | wc -l), library [error] lines: $(docker logs rdmad-dev-d 2>&1 | grep -c '\[error\]'), D-state: $(ps -eo stat | grep -c ^D)"
