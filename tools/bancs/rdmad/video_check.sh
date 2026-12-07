#!/bin/bash
# Video regression check of the 2026-11-29 daemon (dell-1 loopback, hybrid default): 1080p50 sliced.
cd /root/rdmad-dev && . ./lib.sh
IMG=bobi-compute:0.84.1
preflight
cp bin/bobi-rdmad-final bin/bobi-rdmad-vchk
s=$(uuid); r=$(uuid)
video_def rdmadev_v1 $s > defs/v1.json; video_def rdmadev_v1r $r > defs/v1r.json
docker rm -f rdmad-dev-pv >/dev/null 2>&1
docker run -d --name rdmad-dev-pv -v /dev/shm:/dev/shm -v $W:/w --cpuset-cpus 1-87 --entrypoint /w/bin/rdtool $IMG prod-video /w/defs/v1.json 120 >/dev/null
sleep 1
docker rm -f rdmad-dev-d >/dev/null 2>&1
docker run -d --name rdmad-dev-d $RDMA --entrypoint /w/bin/bobi-rdmad-vchk $IMG --iface-addr $ADDR --provider verbs --socket $SOCK >/dev/null
for _ in $(seq 50); do ctl '{"op":"ping"}' >/dev/null 2>&1 && break; sleep 0.1; done
ctl '{"op":"ping"}'
R=$(FLOWOPT='{"maxSyncBatchSizeHint":2}' tadd 1 $r defs/v1r.json 14900)
iadd 101 $s "$(echo "$R" | tinfo)" >/dev/null
sleep 4
docker run --rm --name rdmad-dev-chk -v /dev/shm:/dev/shm -v $W:/w --entrypoint /w/bin/rdtool $IMG check $r 10
ctl '{"op":"status"}' | python3 -c 'import json,sys; [print(l["link_id"],l["role"],l["state"],l["grains_or_batches"],l["errors"]) for l in json.load(sys.stdin)["links"]]'
ctl '{"op":"initiator.remove","link_id":101}' >/dev/null; sleep 2; ctl '{"op":"target.remove","link_id":1}' >/dev/null; sleep 2
docker stop -t 60 rdmad-dev-d >/dev/null; docker logs rdmad-dev-d 2>&1 | grep -E "WARN|ERROR" | head -5
clean_all
echo "D-state: $(ps -eo stat | grep -c ^D)"
