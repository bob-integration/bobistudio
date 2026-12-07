# Helpers for the bobi-rdmad bench (tools/bancs/rdmad). Sourced ON THE NODE (dell-1), work dir
# /root/rdmad-dev = /w in the containers. Everything created here is named rdmad-dev-* (containers)
# or carries the label prefix rdmadev_ (MXL flows), and clean_all removes exactly that.
IMG=${IMG:-bobi-compute:0.85.0}
W=/root/rdmad-dev
ADDR=${ADDR:-192.168.1.2}
SOCK=/w/sock/r.sock
devs() { echo --device /dev/infiniband/rdma_cm; for d in /dev/infiniband/uverbs*; do echo --device $d; done; }
RDMA="--net=host -v /dev/shm:/dev/shm -v $W:/w $(devs | tr '\n' ' ') --cap-add IPC_LOCK --ulimit memlock=-1:-1 --cpuset-cpus 1-87 --log-opt max-size=5m --log-opt max-file=1"

preflight() {
    if grep -ls misc_open /proc/[0-9]*/stack 2>/dev/null | head -1 | grep -q .; then
        echo "ABORT: a process is blocked in misc_open (misc lock held): no RDMA test" >&2; exit 2
    fi
    echo "# preflight ok, D-state processes: $(ps -eo stat | grep -c ^D)"
}

uuid() { cat /proc/sys/kernel/random/uuid; }

# video_def NAME ID -> planar 1080p50 8-bit 4:2:2, 30 slices of 36 lines
video_def() {
    cat <<EOF
{"slice_height": 36, "id": "$2", "tags": {"urn:x-nmos:tag:grouphint/v1.0": ["$1:Video"]}, "format": "urn:x-nmos:format:video", "label": "$1", "media_type": "video/x-mxl-planar", "grain_rate": {"numerator": 50, "denominator": 1}, "frame_width": 1920, "frame_height": 1080, "interlace_mode": "progressive", "colorspace": "BT709", "components": [{"name": "Y", "width": 1920, "height": 1080, "bit_depth": 8}, {"name": "Cb", "width": 960, "height": 1080, "bit_depth": 8}, {"name": "Cr", "width": 960, "height": 1080, "bit_depth": 8}]}
EOF
}

# audio_def NAME ID CHANNELS
audio_def() {
    cat <<EOF
{"id": "$2", "tags": {"urn:x-nmos:tag:grouphint/v1.0": ["$1:Audio"]}, "format": "urn:x-nmos:format:audio", "label": "$1", "media_type": "audio/float32", "sample_rate": {"numerator": 48000, "denominator": 1}, "channel_count": $3, "bit_depth": 32}
EOF
}

daemon_start() {   # extra args passed to bobi-rdmad
    docker rm -f rdmad-dev-d >/dev/null 2>&1
    docker run -d --name rdmad-dev-d $RDMA --entrypoint /w/bin/bobi-rdmad $IMG \
        --iface-addr $ADDR --provider ${PROVIDER:-verbs} --socket $SOCK "$@" >/dev/null
    for _ in $(seq 50); do ctl '{"op":"ping"}' >/dev/null 2>&1 && return 0; sleep 0.1; done
    echo "daemon did not come up" >&2; docker logs rdmad-dev-d 2>&1 | tail -20; return 1
}

ctl() { docker exec rdmad-dev-d /w/bin/bobi-rdmad --ctl $SOCK "$1"; }

# JSON-escape a file's content (flow defs are plain ASCII JSON objects: embed as is)
tadd() {   # tadd LINK FLOW_ID DEF_FILE SERVICE [FABOPT]
    ctl "{\"op\":\"target.add\",\"link_id\":$1,\"flow_id\":\"$2\",\"flow_def\":$(cat $3),\"flow_options\":${FLOWOPT:-null},\"fabrics_options\":${5:-null},\"service\":$4}"
}
iadd() {   # iadd LINK FLOW_ID TARGET_INFO_JSON_STRING [FABOPT]
    ctl "{\"op\":\"initiator.add\",\"link_id\":$1,\"flow_id\":\"$2\",\"target_info\":$3,\"fabrics_options\":${4:-null}}"
}
tinfo() { python3 -c 'import json,sys; print(json.dumps(json.loads(sys.stdin.read())["target_info"]))'; }

clean_all() {
    docker ps -a --format '{{.Names}}' | grep '^rdmad-dev-' | xargs -r docker rm -f >/dev/null 2>&1
    for d in /dev/shm/mxl/*.mxl-flow; do
        [ -f "$d/flow_def.json" ] || continue
        grep -q '"label": *"rdmadev_' "$d/flow_def.json" && rm -rf "$d"
    done
    echo "# cleaned; rdmadev flows left: $(grep -l '"label": *"rdmadev_' /dev/shm/mxl/*.mxl-flow/flow_def.json 2>/dev/null | wc -l)"
}
