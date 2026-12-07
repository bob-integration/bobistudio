#!/bin/bash
# BENCH (2026-11-28): latency a RDMA hop adds to a SLICED video flow, in fraction of a frame,
# against the same flow sent whole. Round trip S (SRC) → R1 (DST) → S' (back on SRC), both ends
# read by rtslice.py in one process on SRC: one clock, no inter-node offset. One hop ≈ RT / 2.
# Same producer as banc.sh (prod.py, 1080p50 planar 8 bits, stamped slices) and same
# mxl-fabrics-demo arguments as services/rdma. Sync batch hint SB on the source (MXL_SYNC_BATCH)
# and on both replicas (--flow-options), as the service does with the `mxl_sync_batch` setting.
#
# usage: SRC=root@<ip> DST=root@<ip> SRC_FAB=<fabric ip> DST_FAB=<fabric ip> IMG=<image> \
#        [CPUSET_SRC=..] [CPUSET_DST=..] [SB=2] [DUR=20] banc_rt.sh NAME SLICES(30|0) PACE(fast|spread) PORT
set -u
export LC_ALL=C
NAME=$1; NSL=$2; PACE=$3; PORT=$4; PORT2=$((PORT + 1))
: "${SRC:?}" "${DST:?}" "${SRC_FAB:?}" "${DST_FAB:?}" "${IMG:?}"
SB=${SB:-2}; DUR=${DUR:-20}
ICI=$(cd "$(dirname "$0")" && pwd); RACINE=$(cd "$ICI/../../.." && pwd)
for h in "$SRC" "$DST"; do
    if ssh "$h" 'grep -ls misc_open /proc/[0-9]*/stack 2>/dev/null | head -1' | grep -q .; then
        echo "# ABORT: $h has a process blocked in misc_open: no RDMA possible before a reboot" >&2; exit 2
    fi
done
devs() { ssh "$1" 'echo --device /dev/infiniband/rdma_cm; for d in /dev/infiniband/uverbs*; do echo --device $d; done' | tr '\n' ' '; }
CAPS="--cap-add IPC_LOCK --ulimit memlock=-1:-1 --log-opt max-size=5m --log-opt max-file=1"
DEVS="$(devs "$SRC") $CAPS"; DEVT="$(devs "$DST") $CAPS"
PINS=${CPUSET_SRC:+--cpuset-cpus $CPUSET_SRC}; PIND=${CPUSET_DST:+--cpuset-cpus $CPUSET_DST}
VOL="-v /dev/shm:/dev/shm -v /root/slicebench:/bench --net=host"
for h in "$SRC" "$DST"; do
    ssh "$h" 'mkdir -p /root/slicebench'
    cat "$RACINE/script_templates/bobimxl.py" | ssh "$h" 'cat > /root/slicebench/bobimxl.py'
    scp -q "$ICI"/prod.py "$ICI"/rtslice.py "$h":/root/slicebench/
    ssh "$h" "echo '{\"maxSyncBatchSizeHint\": $SB}' > /dev/shm/rt-opts.json"
done
py() { ssh "$1" "docker run --rm $VOL --entrypoint python3 $IMG -c '$2'"; }
FID=$(py "$SRC" "import sys;sys.path.insert(0,\"/bench\");import bobimxl as b;print(b.flow_id(\"$NAME\"))")
FID2=$(py "$SRC" "import sys;sys.path.insert(0,\"/bench\");import bobimxl as b;print(b.flow_id(\"${NAME}_rt\"))")
clean() {
    ssh "$SRC" "docker rm -f rt-prod-$PORT rt-ini-$PORT rt-tgt-$PORT2 >/dev/null 2>&1; rm -rf /dev/shm/mxl/$FID.mxl-flow /dev/shm/mxl/$FID2.mxl-flow /dev/shm/rt-$PORT*.json /dev/shm/rt-$PORT*.tinfo /dev/shm/rt-$PORT2*"
    ssh "$DST" "docker rm -f rt-tgt-$PORT rt-ini-$PORT2 >/dev/null 2>&1; rm -rf /dev/shm/mxl/$FID.mxl-flow /dev/shm/rt-$PORT*"
}
clean
ssh "$SRC" "docker run -d --name rt-prod-$PORT $VOL $PINS -e MXL_SYNC_BATCH=$SB --entrypoint python3 $IMG /bench/prod.py $NAME $NSL $PACE $((DUR + 60)) >/dev/null"
sleep 3
DEF=$(ssh "$SRC" "cat /dev/shm/mxl/$FID.mxl-flow/flow_def.json")
echo "$DEF" | ssh "$DST" "cat > /dev/shm/rt-$PORT.flow.json"
# Hop B's target recreates the flow BACK on SRC under another id (S'), same format.
echo "$DEF" | python3 -c "import json,sys;d=json.load(sys.stdin);d['id']='$FID2';d['label']='${NAME}_rt';print(json.dumps(d))" | ssh "$SRC" "cat > /dev/shm/rt-$PORT2.flow.json"
hop() {   # $1 tgt host $2 tgt fab $3 tgt devs $4 tgt pin $5 ini host $6 ini fab $7 ini devs $8 ini pin $9 port $10 flowdef-file $11 flow-uuid-at-ini
    ssh "$1" "rm -f /dev/shm/rt-$9.tinfo; docker run -d --name rt-tgt-$9 $VOL $4 $3 --entrypoint mxl-fabrics-demo $IMG -d /dev/shm/mxl -f /dev/shm/${10} --flow-options /dev/shm/rt-opts.json --node $2 --service $9 --provider verbs --target-info /dev/shm/rt-$9.tinfo >/dev/null"
    for _ in $(seq 60); do ssh "$1" "test -s /dev/shm/rt-$9.tinfo" && break; sleep 0.5; done
    ssh "$1" "test -s /dev/shm/rt-$9.tinfo" || { echo "# ABORT: no target-info on port $9" >&2; return 1; }
    ssh "$1" "cat /dev/shm/rt-$9.tinfo" | ssh "$5" "cat > /dev/shm/rt-$9.tinfo"
    ssh "$5" "docker run -d --name rt-ini-$9 $VOL $8 $7 --entrypoint mxl-fabrics-demo $IMG -i -d /dev/shm/mxl -f ${11} --node $6 --service $9 --provider verbs --target-info @/dev/shm/rt-$9.tinfo >/dev/null"
}
hop "$DST" "$DST_FAB" "$DEVT" "$PIND" "$SRC" "$SRC_FAB" "$DEVS" "$PINS" "$PORT" "rt-$PORT.flow.json" "$FID" || { clean; exit 1; }
sleep 3
hop "$SRC" "$SRC_FAB" "$DEVS" "$PINS" "$DST" "$DST_FAB" "$DEVT" "$PIND" "$PORT2" "rt-$PORT2.flow.json" "$FID" || { clean; exit 1; }
sleep 6
OUT=$(ssh "$SRC" "docker run --rm $VOL $PINS --entrypoint python3 $IMG /bench/rtslice.py $NAME $FID2 $DUR")
echo "{\"name\":\"$NAME\",\"slices\":$NSL,\"pace\":\"$PACE\",\"sync_batch\":$SB,\"image\":\"$IMG\",\"rt\":${OUT:-null}}"
clean
for h in "$SRC" "$DST"; do echo "# $h mxl-fabrics-demo in state D: $(ssh "$h" 'ps -eo stat,comm | awk "\$1 ~ /^D/ && \$2 ~ /^mxl-fabrics/" | wc -l')"; done
