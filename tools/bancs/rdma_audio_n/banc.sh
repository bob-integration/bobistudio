#!/bin/bash
# BENCH (2026-11-28): how does the CURRENT RDMA model (two mxl-fabrics-demo processes per flow, one
# connection and one port per link) hold N audio flows? Answers step 1 of the "one daemon per node"
# work: median and p99.9 of the delay, from 1 to NMAX links, before anything is rewritten.
#
# One producer on SRC writes NMAX flows from the start (constant producer load), then links are
# ADDED step by step (STEPS) and NEVER torn down between steps: on the R620s an exiting
# mxl-fabrics-demo can stay in state D for good (memory rdma-cm-teardown-hangs-d-state-r620), so
# the bench tears down ONCE, at the end, initiators first.
#
#   rd.py runs on both sides at each step: SOURCE = producer jitter baseline, REPLICA = delay after
#   transfer. Absolute replica delay includes the clock offset between nodes (OFFSET_NS, default 0);
#   compare steps with each other, the offset is constant over a run.
#
#        [PERF=tools/bancs/rdmad/perf.sh → daemon perf diagnostics per step (2026-11-29)]
# usage: SRC=root@<agent ip> DST=root@<agent ip> SRC_FAB=<fabric ip> DST_FAB=<fabric ip> IMG=<image>
#        [FABOPT='{"cqDepth": 64}' → --fabrics-options on both sides, image with mxl-fabrics-demo-options]
#        [ENVP="-e MXL_SYNC_BATCH=960" → source batch hint = initiator transfer size]
#        [FLOWOPT='{"maxSyncBatchSizeHint": 48}' → flow_options of the daemon targets (replicas), as services/rdma does]
#        [CPUSET_SRC=..] [CPUSET_DST=..] [OFFSET_NS=0] [PORT0=13000] [DUR=30] [KEEP=1 → no teardown]
#        [RT=1 with TRANSPORT=daemon → each replica on DST is sent BACK to SRC as a new flow
#         (prefix ab<TAG>r_), read on SRC: one clock, so one hop ≈ (return − source) / 2]
#        banc.sh TAG CHANNELS GRAIN "STEPS"        e.g. banc.sh a8 8 48 "1 2 4 8 16 32 64"
set -u
export LC_ALL=C
TAG=$1; CH=$2; GRAIN=$3; STEPS=$4
: "${SRC:?}" "${DST:?}" "${SRC_FAB:?}" "${DST_FAB:?}" "${IMG:?}"
OFF=${OFFSET_NS:-0}; PORT0=${PORT0:-13000}; DUR=${DUR:-30}
NMAX=$(echo $STEPS | tr ' ' '\n' | sort -n | tail -1)
ICI=$(cd "$(dirname "$0")" && pwd); RACINE=$(cd "$ICI/../../.." && pwd)
PFX="ab${TAG}_"
# PREFLIGHT: /dev/infiniband/rdma_cm is a MISC device. A process stuck in `misc_open` (seen on dell-1
# on 2026-11-28: the dead DeckLink driver holds the misc lock) means every mxl-fabrics-demo will
# block FOREVER in state D on its first open, and so would any probe of /proc/misc. Refuse.
for h in "$SRC" "$DST"; do
    if ssh "$h" 'grep -ls misc_open /proc/[0-9]*/stack 2>/dev/null | head -1' | grep -q .; then
        echo "# ABORT: $h has a process blocked in misc_open (misc lock held): no RDMA possible before a reboot" >&2
        exit 2
    fi
done
devs() { ssh "$1" 'echo --device /dev/infiniband/rdma_cm; for d in /dev/infiniband/uverbs*; do echo --device $d; done' | tr '\n' ' '; }
CAPS="--cap-add IPC_LOCK --ulimit memlock=-1:-1 --log-opt max-size=5m --log-opt max-file=1"
DEVS="$(devs "$SRC") $CAPS"; DEVT="$(devs "$DST") $CAPS"
PINS=${CPUSET_SRC:+--cpuset-cpus $CPUSET_SRC}; PIND=${CPUSET_DST:+--cpuset-cpus $CPUSET_DST}
VOL="-v /dev/shm:/dev/shm -v /root/audiobench:/bench --net=host"
for h in "$SRC" "$DST"; do
    ssh "$h" 'mkdir -p /root/audiobench'
    cat "$RACINE/script_templates/bobimxl.py" | ssh "$h" 'cat > /root/audiobench/bobimxl.py'
    scp -q "$ICI"/prod.py "$ICI"/rd.py "$h":/root/audiobench/
done
fid() { ssh "$SRC" "docker run --rm $VOL --entrypoint python3 $IMG -c 'import sys;sys.path.insert(0,\"/bench\");import bobimxl as b;print(b.flow_id(\"$1\"))'"; }

if [ "${PROD:-py}" = c ]; then
    # C producer (prodc, built on SRC from prodc.c): ONE process for all flows. flowDefs come from
    # bobimxl so the flow ids are the ones rd.py derives from the names.
    scp -q "$ICI"/prodc.c "$SRC":/root/audiobench/
    ssh "$SRC" "cd /root/audiobench && mkdir -p inc defs && docker run --rm -v /root/audiobench:/out --entrypoint sh $IMG -c 'cp -r /usr/local/include/mxl /out/inc/ && cp -P /usr/local/lib/libmxl.so* /out/inc/' && gcc -O2 -march=x86-64-v2 -I inc -o prodc prodc.c -L inc -lmxl -Wl,-rpath,/usr/local/lib && rm -f defs/${PFX}*.json"
    ssh "$SRC" "docker run --rm $VOL --entrypoint python3 $IMG -c 'import sys;sys.path.insert(0,\"/bench\");import bobimxl as b
for i in range($NMAX): open(\"/bench/defs/$PFX%d.json\"%i,\"w\").write(b.build_audio_flow_def(\"$PFX%d\"%i,$CH,48000,grain=$GRAIN))'"
    DEFS=$(for ((i = 0; i < NMAX; i++)); do printf '/bench/defs/%s%d.json ' "$PFX" $i; done)
    ssh "$SRC" "docker rm -f ab-prod-$TAG-0 >/dev/null 2>&1; docker run -d --name ab-prod-$TAG-0 $VOL $PINS ${ENVP:-} --entrypoint /bench/prodc $IMG $GRAIN 7200 $DEFS >/dev/null"
else
FPP=${FPP:-4}   # flows per producer process
    for ((p = 0; p * FPP < NMAX; p++)); do
        c=$(( NMAX - p * FPP < FPP ? NMAX - p * FPP : FPP ))
        ssh "$SRC" "docker rm -f ab-prod-$TAG-$p >/dev/null 2>&1; docker run -d --name ab-prod-$TAG-$p $VOL $PINS ${ENVP:-} --entrypoint python3 $IMG /bench/prod.py $PFX $((p * FPP)) $c $CH $GRAIN 7200 >/dev/null"
    done
fi
sleep 3
FIDS=($(ssh "$SRC" "docker run --rm $VOL --entrypoint python3 $IMG -c 'import sys;sys.path.insert(0,\"/bench\");import bobimxl as b;print(\" \".join(b.flow_id(\"$PFX%d\"%i) for i in range($NMAX)))'"))
RT=${RT:-0}; RPFX="ab${TAG}r_"
if [ "$RT" = 1 ]; then
    [ "${TRANSPORT:-containers}" = daemon ] || { echo "# ABORT: RT=1 needs TRANSPORT=daemon" >&2; exit 2; }
    RFIDS=($(ssh "$SRC" "docker run --rm $VOL --entrypoint python3 $IMG -c 'import sys;sys.path.insert(0,\"/bench\");import bobimxl as b;print(\" \".join(b.flow_id(\"$RPFX%d\"%i) for i in range($NMAX)))'"))
fi
echo "# $TAG: $NMAX flows x $CH ch, grain $GRAIN, $(date -Is)"

up=0
if [ "${TRANSPORT:-containers}" = daemon ]; then
    # TRANSPORT=daemon (2026-11-28): one bobi-rdmad per node instead of two mxl-fabrics-demo
    # containers per link. RDMAD = path of a bobi-rdmad binary on the controller (copied to
    # /root/audiobench on both nodes); PACE_MS = its connection-op pace.
    : "${RDMAD:?RDMAD=<bobi-rdmad binary>}"
    for h in "$SRC" "$DST"; do scp -q "$RDMAD" "$ICI"/ctl.py "$h":/root/audiobench/; [ "$(basename "$RDMAD")" = bobi-rdmad ] || ssh "$h" "mv /root/audiobench/$(basename "$RDMAD") /root/audiobench/bobi-rdmad"; done
    dstart() {   # host fabric-addr pins devs
        ssh "$1" "docker rm -f ab-rdmad >/dev/null 2>&1; rm -f /root/audiobench/rdmad.sock; docker run -d --name ab-rdmad $VOL $3 $4 ${RDMAD_ENV:-} --entrypoint /bench/bobi-rdmad $IMG --iface-addr $2 --provider verbs --socket /bench/rdmad.sock --pace-ms ${PACE_MS:-200} ${DARGS:-} >/dev/null"
        for _ in $(seq 50); do ssh "$1" "docker exec ab-rdmad /bench/bobi-rdmad --ctl /bench/rdmad.sock '{\"op\":\"ping\"}'" >/dev/null 2>&1 && return 0; sleep 0.2; done
        echo "# ABORT: daemon did not come up on $1" >&2; exit 2
    }
    # DMOUNT_SRC / DMOUNT_DST: extra docker args for the daemon on that side (e.g. bind-mount a
    # vendor libibverbs provider over the image's one, to test a driver/library pairing).
    dstart "$SRC" "$SRC_FAB" "$PINS ${DMOUNT_SRC:-}" "$DEVS"; dstart "$DST" "$DST_FAB" "$PIND ${DMOUNT_DST:-}" "$DEVT"
    # Request on stdin (ctl.py), not as an argument: a target_info at a small audio sync batch is
    # bigger than Linux's 128 KB per-argument limit (230 KB at 6 samples).
    dctl() { printf '%s\n' "$2" | ssh "$1" "docker exec -i ab-rdmad python3 /bench/ctl.py"; }
fi
add_link() {   # $1 = flow number
    if [ "${TRANSPORT:-containers}" = daemon ]; then add_link_daemon "$1"; return; fi
    local i=$1 port=$((PORT0 + $1)) f=${FIDS[$1]}
    ssh "$SRC" "cat /dev/shm/mxl/$f.mxl-flow/flow_def.json" | ssh "$DST" "cat > /dev/shm/ab-$port.flow.json"
    ssh "$DST" "rm -f /dev/shm/ab-$port.tinfo; docker run -d --name ab-tgt-$port $VOL $PIND $DEVT --entrypoint mxl-fabrics-demo $IMG -d /dev/shm/mxl -f /dev/shm/ab-$port.flow.json --node $DST_FAB --service $port --provider verbs --target-info /dev/shm/ab-$port.tinfo ${FABOPT:+--fabrics-options '$FABOPT'} >/dev/null"
    local t0=$(date +%s.%N)
    for _ in $(seq 60); do ssh "$DST" "test -s /dev/shm/ab-$port.tinfo" && break; sleep 0.5; done
    if ! ssh "$DST" "test -s /dev/shm/ab-$port.tinfo"; then
        echo "# ABORT: no target-info for link $i after 30 s" >&2; ABORTED=1; return 1
    fi
    ssh "$DST" "cat /dev/shm/ab-$port.tinfo" | ssh "$SRC" "cat > /dev/shm/ab-$port.tinfo"
    ssh "$SRC" "docker run -d --name ab-ini-$port $VOL $PINS $DEVS --entrypoint mxl-fabrics-demo $IMG -i -d /dev/shm/mxl -f $f --node $SRC_FAB --service $port --provider verbs --target-info @/dev/shm/ab-$port.tinfo ${FABOPT:+--fabrics-options '$FABOPT'} >/dev/null"
    echo "# link $i up, target-info after $(awk -v a="$t0" -v b="$(date +%s.%N)" "BEGIN {printf \"%.1f\", b - a}") s"
}
add_link_daemon() {   # same flow on both sides (same id), link_id = flow number
    local i=$1 port=$((PORT0 + $1)) f=${FIDS[$1]} t0=$(date +%s.%N)
    local def; def=$(ssh "$SRC" "cat /dev/shm/mxl/$f.mxl-flow/flow_def.json" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)))')
    local r; r=$(dctl "$DST" "{\"op\":\"target.add\",\"link_id\":$i,\"flow_id\":\"$f\",\"flow_def\":$def,\"flow_options\":${FLOWOPT:-null},\"fabrics_options\":${FABOPT:-null},\"service\":$port}")
    local ti; ti=$(echo "$r" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["target_info"]))' 2>/dev/null)
    if [ -z "$ti" ]; then echo "# ABORT: target.add $i: $r" >&2; ABORTED=1; return 1; fi
    dctl "$SRC" "{\"op\":\"initiator.add\",\"link_id\":$i,\"flow_id\":\"$f\",\"target_info\":$ti,\"fabrics_options\":${FABOPT:-null}}" >/dev/null
    if [ "$RT" = 1 ]; then   # return link 10000+i: DST replica f → new flow RFIDS[i] on SRC
        local rf=${RFIDS[$i]} rdef; rdef=$(echo "$def" | python3 -c "import json,sys; d=json.load(sys.stdin); d['id']='$rf'; d['label']='${RPFX}$i'; print(json.dumps(d))")
        r=$(dctl "$SRC" "{\"op\":\"target.add\",\"link_id\":$((10000 + i)),\"flow_id\":\"$rf\",\"flow_def\":$rdef,\"flow_options\":${FLOWOPT:-null},\"fabrics_options\":${FABOPT:-null},\"service\":$((port + 500))}")
        ti=$(echo "$r" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["target_info"]))' 2>/dev/null)
        if [ -z "$ti" ]; then echo "# ABORT: return target.add $i: $r" >&2; ABORTED=1; return 1; fi
        dctl "$DST" "{\"op\":\"initiator.add\",\"link_id\":$((10000 + i)),\"flow_id\":\"$f\",\"target_info\":$ti,\"fabrics_options\":${FABOPT:-null}}" >/dev/null
    fi
    echo "# link $i queued, ctl after $(awk -v a="$t0" -v b="$(date +%s.%N)" "BEGIN {printf \"%.1f\", b - a}") s"
}
nconn() { dctl "$1" '{"op":"status"}' | python3 -c 'import json,sys; print(sum(1 for l in json.load(sys.stdin)["links"] if l["role"]=="initiator" and l["state"]=="connected"))'; }
dwait_connected() {   # wait until the source daemon (and DST with RT=1) reports $1 connected initiator links
    local c=0 c2=0
    for _ in $(seq 240); do
        c=$(nconn "$SRC"); [ "$RT" = 1 ] && c2=$(nconn "$DST") || c2=$1
        [ "$c" -ge "$1" ] && [ "$c2" -ge "$1" ] && { local x=""; [ "$RT" = 1 ] && x=" (+ $c2 return)"; echo "# $c initiator links connected$x"; return 0; }; sleep 1
    done; echo "# WARNING: only $c (+ $c2 return) of $1 initiator links connected after 240 s"
}
# RNR counters (2026-11-29): a receive-not-ready NAK = a batch arrived before the target re-posted
# its single immediate-data receive buffer; the sender's NIC retries after the target's RNR timer.
rnr() { ssh "$1" 'cat /sys/class/infiniband/*/ports/*/hw_counters/{rnr_nak_retry_err,rq_num_rnr,sq_num_rnr} 2>/dev/null' | awk '{s+=$1} END {print s+0}'; }
for k in $STEPS; do
    while [ $up -lt $k ]; do add_link $up || break 2; up=$((up + 1)); done
    [ "${TRANSPORT:-containers}" = daemon ] && dwait_connected $k
    sleep 5
    RNR0S=$(rnr "$SRC"); RNR0D=$(rnr "$DST")
    [ -n "${PERF:-}" ] && "$PERF" -r "$SRC" "$DST" >/dev/null 2>&1
    R="--entrypoint python3 $IMG /bench/rd.py $PFX $k $DUR"
    TMP=$(mktemp); ssh "$SRC" "docker run --rm $VOL $PINS $R" > "$TMP" & P1=$!
    TMPR=$(mktemp); P2=
    if [ "$RT" = 1 ]; then ssh "$SRC" "docker run --rm $VOL $PINS --entrypoint python3 $IMG /bench/rd.py $RPFX $k $DUR" > "$TMPR" & P2=$!; fi
    REP=$(ssh "$DST" "docker run --rm $VOL $PIND $R $OFF")
    sleep $((DUR / 2))
    # CPU cost of the replication, in cores (docker stats %/100), summed per role, sampled mid-read.
    CS=$(ssh "$SRC" "docker stats --no-stream --format '{{.Name}} {{.CPUPerc}}'" | awk '{gsub("%","",$2); if ($1 ~ /^ab-ini-/ || $1 == "ab-rdmad") i+=$2; else if ($1 ~ /^ab-prod-/) p+=$2} END {printf "{\"ini\":%.3f,\"prod\":%.3f}", i/100, p/100}')
    CT=$(ssh "$DST" "docker stats --no-stream --format '{{.Name}} {{.CPUPerc}}'" | awk '{gsub("%","",$2); if ($1 ~ /^ab-tgt-/ || $1 == "ab-rdmad") t+=$2} END {printf "{\"tgt\":%.3f}", t/100}')
    wait $P1; SRCR=$(cat "$TMP"); rm -f "$TMP"
    [ -n "$P2" ] && wait $P2; RET=$(cat "$TMPR"); rm -f "$TMPR"
    echo "# RNR during the step: $SRC +$(( $(rnr "$SRC") - RNR0S )), $DST +$(( $(rnr "$DST") - RNR0D ))"
    [ -n "${PERF:-}" ] && "$PERF" "$SRC" "$DST"
    echo "{\"tag\":\"$TAG\",\"ch\":$CH,\"links\":$k,\"source\":${SRCR:-null},\"replica\":${REP:-null},\"return\":${RET:-null},\"cpu_src\":${CS:-null},\"cpu_dst\":${CT:-null}}"
done
if [ "${KEEP:-0}" != 1 ]; then
  if [ "${TRANSPORT:-containers}" = daemon ]; then
    # Paced teardown through the daemons: initiators first, then targets, then a draining stop.
    t0=$(date +%s)
    nini() { dctl "$1" '{"op":"status"}' | python3 -c 'import json,sys; print(sum(1 for l in json.load(sys.stdin)["links"] if l["role"]=="initiator"))'; }
    nall() { dctl "$1" '{"op":"status"}' | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["links"]))'; }
    for ((i = 0; i <= up && i < NMAX; i++)); do dctl "$SRC" "{\"op\":\"initiator.remove\",\"link_id\":$i}" >/dev/null; done
    if [ "$RT" = 1 ]; then for ((i = 0; i <= up && i < NMAX; i++)); do dctl "$DST" "{\"op\":\"initiator.remove\",\"link_id\":$((10000 + i))}" >/dev/null; done; fi
    for _ in $(seq 600); do [ "$(nini "$SRC")" = 0 ] && [ "$(nini "$DST")" = 0 ] && break; sleep 1; done
    for ((i = 0; i <= up && i < NMAX; i++)); do dctl "$DST" "{\"op\":\"target.remove\",\"link_id\":$i}" >/dev/null; done
    if [ "$RT" = 1 ]; then for ((i = 0; i <= up && i < NMAX; i++)); do dctl "$SRC" "{\"op\":\"target.remove\",\"link_id\":$((10000 + i))}" >/dev/null; done; fi
    for _ in $(seq 600); do [ "$(nall "$DST")" = 0 ] && [ "$(nall "$SRC")" = 0 ] && break; sleep 1; done
    echo "# all links removed after $(( $(date +%s) - t0 )) s"
    # Daemon logs kept on each node (2026-11-29): /root/audiobench/rdmad_<TAG>.log
    for h2 in "$SRC" "$DST"; do ssh "$h2" "docker stop -t 300 ab-rdmad >/dev/null; docker inspect -f '{{.State.ExitCode}}' ab-rdmad; docker logs ab-rdmad 2>&1 | grep -v 'stats link' > /root/audiobench/rdmad_${TAG}.log; docker rm ab-rdmad >/dev/null"; done
    ssh "$SRC" "docker ps -a --format '{{.Names}}' | grep '^ab-prod-$TAG-' | xargs -r docker rm -f >/dev/null 2>&1"
    for h2 in "$SRC" "$DST"; do echo "# $h2 D-state: $(ssh "$h2" 'ps -eo stat | grep -c "^D"')"; done
  else
    for ((i = 0; i < up; i++)); do ssh "$SRC" "docker rm -f ab-ini-$((PORT0 + i)) >/dev/null 2>&1"; done
    for ((i = 0; i < up; i++)); do ssh "$DST" "docker rm -f ab-tgt-$((PORT0 + i)) >/dev/null 2>&1"; done
    ssh "$SRC" "docker ps -a --format '{{.Names}}' | grep '^ab-prod-$TAG-' | xargs -r docker rm -f >/dev/null 2>&1"
    for h in "$SRC" "$DST"; do echo "# $h mxl-fabrics-demo in state D: $(ssh "$h" 'ps -eo stat,comm | awk "\$1 ~ /^D/ && \$2 ~ /^mxl-fabrics/" | wc -l')"; done
  fi
fi
