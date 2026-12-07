#!/bin/bash
# bobi-rdmad bench, tests (d) and (e): a target disappears under a running initiator, then SIGTERM
# drains everything. Run ON THE NODE from /root/rdmad-dev after test_multi.sh (reuses its flow
# definitions and needs its producer rdmad-dev-pm running):  ./test_failure.sh [WATCH_S=45]
set -u
cd /root/rdmad-dev && . ./lib.sh
WATCH=${1:-45}
preflight
docker ps --format '{{.Names}}' | grep -q '^rdmad-dev-pm$' || { echo "producer rdmad-dev-pm not running" >&2; exit 1; }
id() { grep -o '"id": "[^"]*' defs/$1.json | cut -d'"' -f4; }
daemon_start || exit 1
FO='{"maxSyncBatchSizeHint":48}'
for i in 1 2 3; do
    R=$(FLOWOPT=$FO tadd $i $(id m${i}r) defs/m${i}r.json $((14100 + i)))
    iadd $((100 + i)) $(id m$i) "$(echo "$R" | tinfo)" >/dev/null
done
sleep 3
echo "## (d) target 2 removed, initiator 102 left running; replicas 1 and 3 checked for $WATCH s"
L0=$(docker logs rdmad-dev-d 2>&1 | wc -l)
for i in 1 3; do
    docker run --rm --name rdmad-dev-chk$i -v /dev/shm:/dev/shm -v $W:/w --entrypoint /w/bin/rdtool $IMG check $(id m${i}r) $WATCH &
done
sleep 1
ctl '{"op":"target.remove","link_id":2}'
for t in 3 10 20 $((WATCH - 2)); do
    sleep $((t - ${prev:-0})); prev=$t
    echo "t+${t}s 102: $(ctl '{"op":"status","link_id":102}' | python3 -c 'import json,sys; l=json.load(sys.stdin)["links"][0]; print(l["state"], "errors", l["errors"], "|", l["last_error"])')"
done
wait
echo "# daemon log lines during the $WATCH s: $(( $(docker logs rdmad-dev-d 2>&1 | wc -l) - L0 )) (library [error] lines: $(docker logs rdmad-dev-d 2>&1 | tail -n +$L0 | grep -c '\[error\]'))"
docker logs rdmad-dev-d 2>&1 | tail -n +$L0 | grep -E 'link 102|link=102' | grep -v stats | sed 's/^/    /'
echo "# retry attempts (paced add_target for 102) and gaps:"
docker logs rdmad-dev-d 2>&1 | tail -n +$L0 | grep 'add_target link=102' | sed 's/.*mono_ms=//' | awk 'NR>1 {printf "%.1f s  ", ($1-p)/1000} {p=$1} END {print ""}'
echo "# other links: $(ctl '{"op":"status"}' | python3 -c 'import json,sys; print([(l["link_id"], l["state"], l["errors"]) for l in json.load(sys.stdin)["links"] if l["link_id"] != 102])')"

echo "## (d) recovery: new target 2, initiator 102 re-pointed (remove + add with the new target_info)"
R=$(FLOWOPT=$FO tadd 2 $(id m2r) defs/m2r.json 14102)
ctl '{"op":"initiator.remove","link_id":102}' >/dev/null
for _ in $(seq 50); do ctl '{"op":"status","link_id":102}' | grep -q unknown_link && break; sleep 0.2; done
iadd 102 $(id m2) "$(echo "$R" | tinfo)"
sleep 3
docker run --rm --name rdmad-dev-chk2 -v /dev/shm:/dev/shm -v $W:/w --entrypoint /w/bin/rdtool $IMG check $(id m2r) 3

echo "## (e) SIGTERM drain (docker stop -t 60)"
L0=$(docker logs rdmad-dev-d 2>&1 | wc -l)
t0=$(date +%s%N); docker stop -t 60 rdmad-dev-d >/dev/null; t1=$(date +%s%N)
echo "# stopped in $(( (t1 - t0) / 1000000 )) ms, exit code $(docker inspect -f '{{.State.ExitCode}}' rdmad-dev-d)"
docker logs rdmad-dev-d 2>&1 | tail -n +$L0 | grep -E 'conn-op|drain|exit' | sed 's/^/    /'
echo "# D-state: $(ps -eo stat | grep -c ^D)"
