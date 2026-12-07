#!/bin/bash
# BENCH (2026-11-29): audio bundles of bobi-rdmad between two nodes, sample-exact.
#
# SRC produces 11 small flows (btool prod): F0..F5 2 ch grain 6, F6..F8 2 ch grain 48, F9 8 ch grain 6,
# and R (2 ch grain 6) replicated as a plain per-flow link: R's delay is the reference, so the
# bundle's own cost is (slot delay - R delay), clock offset between the nodes cancelled.
# F0..F9 are packed into bundle B1 (32 ch); DST unpacks them into flows with the ORIGINAL ids and
# btool check verifies EVERY sample index of every out flow (value, silence, bad, lost).
#
# Timeline (seconds after the checker starts), all while the checker runs:
#   T_CLR   bundle.slot.clear F2 (its out flow must show ONE silence run), T_CLR+5 slot.set back
#   T_ADD   bundle B2 (32 ch) opened at run time (bundle.add, target.add, unbundle.add, initiator.add)
#   T_MV1   live move F4 (grain 6)  B1/8  -> B2/0 : slot.set B2, unbundle.out.move, slot.clear B1
#   T_MV2   live move F6 (grain 48) B1/12 -> B2/2
#   T_B3    bundle B3 opened then closed again (other bundles must not notice)
# Expected: every flow ok, 0 bad, 0 lost; zero = 0 except F2 (one run of ~5 s); F4 and F6 zero = 0
# across their move.
#
# usage: SRC=root@.. DST=root@.. SRC_FAB=ip DST_FAB=ip IMG=image RDMAD=binary [DARGS=..] [RDMAD_ENV="-e LD_LIBRARY_PATH=/bench/lib"] [PORT0=43000] [GRAIN_SLOW=48]
#        [CPUSET_SRC=..] [CPUSET_DST=..] [CHK=70] [NO_STATS=1: skip docker stats] [PRODRT=50: SCHED_FIFO producer] bundle_bench.sh TAG
set -u
export LC_ALL=C
TAG=$1
: "${SRC:?}" "${DST:?}" "${SRC_FAB:?}" "${DST_FAB:?}" "${IMG:?}" "${RDMAD:?}"
PORT0=${PORT0:-43000}; CHK=${CHK:-70}
T_CLR=${T_CLR:-8}; T_ADD=${T_ADD:-18}; T_MV1=${T_MV1:-30}; T_MV2=${T_MV2:-38}; T_B3=${T_B3:-46}
ICI=$(cd "$(dirname "$0")" && pwd)
W=/root/audiobench
for h in "$SRC" "$DST"; do
    if ssh "$h" 'grep -ls misc_open /proc/[0-9]*/stack 2>/dev/null | head -1' | grep -q .; then echo "# ABORT: $h misc_open" >&2; exit 2; fi
done
devs() { ssh "$1" 'echo --device /dev/infiniband/rdma_cm; for d in /dev/infiniband/uverbs*; do echo --device $d; done' | tr '\n' ' '; }
CAPS="--cap-add IPC_LOCK --cap-add SYS_NICE --ulimit memlock=-1:-1 --log-opt max-size=20m --log-opt max-file=1"
VOL="-v /dev/shm:/dev/shm -v $W:/bench --net=host"
PINS=${CPUSET_SRC:+--cpuset-cpus $CPUSET_SRC}; PIND=${CPUSET_DST:+--cpuset-cpus $CPUSET_DST}
for h in "$SRC" "$DST"; do
    ssh "$h" "mkdir -p $W/bdefs && rm -f $W/bdefs/*.json"
    scp -q "$ICI/btool.c" "$RDMAD" "$h:$W/"
    [ "$(basename "$RDMAD")" = bobi-rdmad ] || ssh "$h" "mv $W/$(basename "$RDMAD") $W/bobi-rdmad"
    ssh "$h" "cd $W && mkdir -p inc && docker run --rm -v $W:/out --entrypoint sh $IMG -c 'cp -r /usr/local/include/mxl /out/inc/ && cp -P /usr/local/lib/libmxl.so* /out/inc/' && gcc -O2 -march=x86-64-v2 -I inc -o btool btool.c -L inc -lmxl -lm -Wl,-rpath,/usr/local/lib" || exit 2
done
# Flow definitions (ids generated here)
adef() { printf '{"id": "%s", "tags": {"urn:x-nmos:tag:grouphint/v1.0": ["%s:Audio"]}, "format": "urn:x-nmos:format:audio", "label": "%s", "media_type": "audio/float32", "sample_rate": {"numerator": 48000, "denominator": 1}, "channel_count": %d, "bit_depth": 32}' "$1" "$2" "$2" "$3"; }
uu() { python3 -c 'import uuid; print(uuid.uuid4())'; }
declare -a FID FCH FGR FCODE FSLOT
NAMES=(F0 F1 F2 F3 F4 F5 F6 F7 F8 F9 R)
GS=${GRAIN_SLOW:-48}   # grain of F6..F8 (GRAIN_SLOW=6: every source at 0.125 ms, pure grain-6 bundles)
CHS=(2 2 2 2 2 2 2 2 2 8 2); GRS=(6 6 6 6 6 6 $GS $GS $GS 6 6); SLOTS=(0 2 4 6 8 10 12 14 16 18 -1)
PSPEC=""; CSPEC=""
for i in "${!NAMES[@]}"; do
    FID[$i]=$(uu); FCH[$i]=${CHS[$i]}; FGR[$i]=${GRS[$i]}; FCODE[$i]=$((i * 10)); FSLOT[$i]=${SLOTS[$i]}
    adef "${FID[$i]}" "ab${TAG}_${NAMES[$i]}" "${FCH[$i]}" | ssh "$SRC" "cat > $W/bdefs/${NAMES[$i]}.json"
    PSPEC="$PSPEC /bench/bdefs/${NAMES[$i]}.json:${FGR[$i]}:${FCODE[$i]}"
    CSPEC="$CSPEC ${FID[$i]}:${FCODE[$i]}"
done
fdef() { ssh "$SRC" "cat $W/bdefs/$1.json"; }
B1=$(uu); B2=$(uu); B3=$(uu)
for b in B1 B2 B3; do adef "${!b}" "ab${TAG}_$b" 32 | ssh "$SRC" "cat > $W/bdefs/$b.json"; done
BOPT='{"maxSyncBatchSizeHint": 6, "maxCommitBatchSizeHint": 6}'

dctl() { printf '%s\n' "$2" | ssh "$1" "docker exec -i ab-rdmad /bench/bobi-rdmad --ctl /bench/rdmad.sock -"; }
ts() { date +%H:%M:%S.%N | cut -c1-12; }
dstart() {
    ssh "$1" "docker rm -f ab-rdmad >/dev/null 2>&1; rm -f $W/rdmad.sock; docker run -d --name ab-rdmad $VOL $3 $(devs "$1") $CAPS ${RDMAD_ENV:-} --entrypoint /bench/bobi-rdmad $IMG --iface-addr $2 --provider verbs --socket /bench/rdmad.sock --pace-ms ${PACE_MS:-200} ${DARGS:-} >/dev/null"
    for _ in $(seq 50); do dctl "$1" '{"op":"ping"}' >/dev/null 2>&1 && return 0; sleep 0.2; done
    echo "# ABORT: daemon did not come up on $1" >&2; exit 2
}
echo "# $TAG: bundle bench $(date -Is), DARGS='${DARGS:-}'"
dstart "$SRC" "$SRC_FAB" "$PINS"; dstart "$DST" "$DST_FAB" "$PIND"
# PRODRT=N runs the producer under SCHED_FIFO N. A non-RT producer wakes up to ~2 ms late under control-plane
# activity (docker exec, ssh) and the packer, which waits a source only for its slack (225 us at batch 6),
# packs silence for it; measured 2026-11-30: 4-7 runs of 6-18 samples over 5 bundle open/close cycles, none
# under SCHED_FIFO 50.
if [ -n "${PRODRT:-}" ]; then PRUN="--cap-add SYS_NICE --ulimit rtprio=99 --entrypoint /usr/bin/chrt $IMG -f $PRODRT /bench/btool"; else PRUN="--entrypoint /bench/btool $IMG"; fi
ssh "$SRC" "docker rm -f ab-bprod >/dev/null 2>&1; docker run -d --name ab-bprod $VOL $PINS $PRUN prod 3600 $PSPEC >/dev/null"
sleep 2

open_bundle() {   # NAME BID LINK PORT
    local def; def=$(fdef "$1"); local fid=${!1}
    echo "# $(ts) open $1: $(dctl "$SRC" "{\"op\":\"bundle.add\",\"bundle_id\":$2,\"flow_id\":\"$fid\",\"flow_def\":$def,\"flow_options\":$BOPT}")"
    local r; r=$(dctl "$DST" "{\"op\":\"target.add\",\"link_id\":$3,\"flow_id\":\"$fid\",\"flow_def\":$def,\"flow_options\":$BOPT,\"service\":$4}")
    local ti; ti=$(echo "$r" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["target_info"]))') || { echo "# ABORT target.add $r"; return 1; }
    echo "#   unbundle.add: $(dctl "$DST" "{\"op\":\"unbundle.add\",\"bundle_id\":$2,\"flow_id\":\"$fid\"}")"
    echo "#   initiator.add: $(dctl "$SRC" "{\"op\":\"initiator.add\",\"link_id\":$3,\"flow_id\":\"$fid\",\"target_info\":$ti}")"
}
close_bundle() {  # NAME BID LINK
    echo "# $(ts) close $1: $(dctl "$SRC" "{\"op\":\"initiator.remove\",\"link_id\":$3}") $(dctl "$DST" "{\"op\":\"unbundle.remove\",\"bundle_id\":$2}") $(dctl "$DST" "{\"op\":\"target.remove\",\"link_id\":$3}") $(dctl "$SRC" "{\"op\":\"bundle.remove\",\"bundle_id\":$2}")"
}
slot_on() {   # i BID SLOT
    local i=$1 def; def=$(fdef "${NAMES[$i]}")
    echo "# $(ts) ${NAMES[$i]} -> b$2/$3: $(dctl "$DST" "{\"op\":\"unbundle.out.set\",\"bundle_id\":$2,\"slot\":$3,\"count\":${FCH[$i]},\"out_flow_id\":\"${FID[$i]}\",\"out_flow_def\":$def,\"out_channel\":0}") $(dctl "$SRC" "{\"op\":\"bundle.slot.set\",\"bundle_id\":$2,\"slot\":$3,\"count\":${FCH[$i]},\"src_flow_id\":\"${FID[$i]}\",\"src_channel\":0}")"
}
move() {   # i FROM_BID FROM_SLOT TO_BID TO_SLOT
    local i=$1
    echo "# $(ts) move ${NAMES[$i]} b$2/$3 -> b$4/$5"
    echo "#   slot.set new: $(dctl "$SRC" "{\"op\":\"bundle.slot.set\",\"bundle_id\":$4,\"slot\":$5,\"count\":${FCH[$i]},\"src_flow_id\":\"${FID[$i]}\",\"src_channel\":0}")"
    sleep 0.3
    echo "#   out.move: $(dctl "$DST" "{\"op\":\"unbundle.out.move\",\"bundle_id\":$2,\"slot\":$3,\"count\":${FCH[$i]},\"to_bundle_id\":$4,\"to_slot\":$5}")"
    echo "#   out.move again: $(dctl "$DST" "{\"op\":\"unbundle.out.move\",\"bundle_id\":$2,\"slot\":$3,\"count\":${FCH[$i]},\"to_bundle_id\":$4,\"to_slot\":$5}")"
    echo "#   slot.clear old: $(dctl "$SRC" "{\"op\":\"bundle.slot.clear\",\"bundle_id\":$2,\"slot\":$3,\"count\":${FCH[$i]}}")"
}

open_bundle B1 1 1001 $PORT0 || exit 1
# reference: plain link for R
RDEF=$(fdef R)
r=$(dctl "$DST" "{\"op\":\"target.add\",\"link_id\":900,\"flow_id\":\"${FID[10]}\",\"flow_def\":$RDEF,\"flow_options\":{\"maxSyncBatchSizeHint\": 6},\"service\":$((PORT0 + 9))}")
ti=$(echo "$r" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["target_info"]))')
dctl "$SRC" "{\"op\":\"initiator.add\",\"link_id\":900,\"flow_id\":\"${FID[10]}\",\"target_info\":$ti}" >/dev/null
for i in 0 1 2 3 4 5 6 7 8 9; do slot_on $i 1 "${FSLOT[$i]}"; done
for _ in $(seq 60); do
    n=$(dctl "$SRC" '{"op":"status"}' | python3 -c 'import json,sys; print(sum(1 for l in json.load(sys.stdin)["links"] if l["state"]=="connected"))')
    [ "$n" -ge 2 ] && break; sleep 0.5
done
echo "# $(ts) $n source links connected"
sleep 2
CHKOUT=$(mktemp)
ssh "$DST" "docker rm -f ab-bchk >/dev/null 2>&1; docker run --rm --name ab-bchk $VOL $PIND --entrypoint /bench/btool $IMG check $CHK $CSPEC" > "$CHKOUT" &
CP=$!
T0=$(date +%s.%N)
at() { local d; d=$(awk -v a="$T0" -v b="$(date +%s.%N)" -v t="$1" 'BEGIN {x = t - (b - a); print (x > 0 ? x : 0)}'); sleep "$d"; }
at "$T_CLR"; echo "# $(ts) clear F2: $(dctl "$SRC" "{\"op\":\"bundle.slot.clear\",\"bundle_id\":1,\"slot\":4,\"count\":2}")"
at $((T_CLR + 5)); echo "# $(ts) set F2 back: $(dctl "$SRC" "{\"op\":\"bundle.slot.set\",\"bundle_id\":1,\"slot\":4,\"count\":2,\"src_flow_id\":\"${FID[2]}\",\"src_channel\":0}")"
at "$T_ADD"; open_bundle B2 2 1002 $((PORT0 + 1))
[ "${NO_STATS:-0}" = 1 ] || { at $((T_MV1 - 4)); echo "# $(ts) CPU (docker stats, cores): SRC $(ssh "$SRC" "docker stats --no-stream --format '{{.Name}} {{.CPUPerc}}'" | awk '$1 ~ /^ab-/ {gsub("%","",$2); printf "%s=%.2f ", $1, $2/100}') DST $(ssh "$DST" "docker stats --no-stream --format '{{.Name}} {{.CPUPerc}}'" | awk '$1 ~ /^ab-/ {gsub("%","",$2); printf "%s=%.2f ", $1, $2/100}')"; }
at "$T_MV1"; move 4 1 8 2 0
at "$T_MV2"; move 6 1 12 2 2
at "$T_B3"; open_bundle B3 3 1003 $((PORT0 + 2)); sleep 3; close_bundle B3 3 1003
echo "# $(ts) waiting for the checker"
wait $CP
echo "## checker (DST), flows: ${NAMES[*]}"
cat "$CHKOUT"; rm -f "$CHKOUT"
echo "## status SRC"; dctl "$SRC" '{"op":"status"}'
echo "## status DST"; dctl "$DST" '{"op":"status"}'
# teardown, paced: initiators first
dctl "$SRC" '{"op":"initiator.remove","link_id":900}' >/dev/null
close_bundle B2 2 1002; close_bundle B1 1 1001
dctl "$DST" '{"op":"target.remove","link_id":900}' >/dev/null
for _ in $(seq 120); do
    a=$(dctl "$SRC" '{"op":"status"}' | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["links"]))')
    b=$(dctl "$DST" '{"op":"status"}' | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["links"]))')
    [ "$a" = 0 ] && [ "$b" = 0 ] && break; sleep 1
done
for h in "$SRC" "$DST"; do ssh "$h" "docker logs ab-rdmad 2>&1 | grep -vE 'stats link|conn-op' | tail -n 60 > $W/rdmad_$TAG.log; docker stop -t 120 ab-rdmad >/dev/null; docker rm ab-rdmad >/dev/null"; done
echo "## producer jumps (SRC)"; ssh "$SRC" "docker logs ab-bprod 2>&1 | tail -n 20; docker rm -f ab-bprod >/dev/null"
for h in "$SRC" "$DST"; do echo "# $h D-state: $(ssh "$h" 'ps -eo stat | grep -c "^D"') ab-left: $(ssh "$h" 'docker ps -a --format {{.Names}} | grep -c ^ab-')"; done
