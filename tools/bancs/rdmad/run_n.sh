#!/bin/bash
# Wrapper (2026-11-29) around tools/bancs/rdma_audio_n/banc.sh for the progress-mode runs:
# r620-2 -> dell-1, C producer, batch 6, daemon transport, perf diagnostics per step.
#   SRC=root@<source> DST=root@<dest> run_n.sh TAG CHANNELS "STEPS" PORT0 RT(0|1) "DARGS" [DUR=30]   → $S/banc_<TAG>.log
S=/tmp/claude-0/-opt-bobistudio/1ba866c8-ac0d-418b-939e-09d20ebb4c76/scratchpad
TAG=$1 CH=$2 STEPS=$3 P0=$4 RTM=$5 DA=$6 D=${7:-30}
cd /opt/bobistudio/tools/bancs/rdma_audio_n || exit 2
: "${SRC:?SRC=root@<r620-2>}" "${DST:?DST=root@<dell-1>}"
SRC=$SRC DST=$DST SRC_FAB=${SRC_FAB:-192.168.1.4} DST_FAB=${DST_FAB:-192.168.1.2} IMG=bobi-compute:0.84.1 \
CPUSET_SRC=1-23 CPUSET_DST=1-87 PROD=c TRANSPORT=daemon RT=$RTM ENVP="-e MXL_SYNC_BATCH=6" \
FLOWOPT='{"maxSyncBatchSizeHint": 6}' RDMAD=${RDMAD:-$S/bobi-rdmad} DARGS="$DA" \
PERF=/opt/bobistudio/tools/bancs/rdmad/perf.sh DUR=$D PORT0=$P0 timeout 1500 ./banc.sh "$TAG" "$CH" 6 "$STEPS" > "$S/banc_$TAG.log" 2>&1
python3 /opt/bobistudio/tools/bancs/rdmad/summ.py "$S/banc_$TAG.log"
for h in "$SRC" "$DST"; do
  echo "# post-run $h: D=$(ssh $h 'ps -eo stat | grep -c ^D') ab-left=$(ssh $h 'docker ps -a --format {{.Names}} | grep -c ^ab-') kern=$(ssh $h 'journalctl -k -b --since "30 min ago" | grep -ciE "oops|BUG:|call trace"')"
done
