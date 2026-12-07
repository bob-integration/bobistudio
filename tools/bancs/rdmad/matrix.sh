#!/bin/bash
# Progress-mode matrix (2026-11-29): forward r620-2 -> dell-1, CH (32) channels, STEPS (1) flows, RTM (0), DUR (12 s), batch 6.
# usage: matrix.sh BINARY PORTBASE "name|daemon args|extra docker args dst" ...
S=/tmp/claude-0/-opt-bobistudio/1ba866c8-ac0d-418b-939e-09d20ebb4c76/scratchpad
B=$1; P=$2; shift 2
for spec in "$@"; do
  IFS='|' read -r name args dmd <<< "$spec"
  P=$((P + 20))
  echo "### $name ($args) [$dmd]"
  DMOUNT_SRC="" DMOUNT_DST="$dmd" RDMAD=$B timeout 1500 /opt/bobistudio/tools/bancs/rdmad/run_n.sh "mx_$name" ${CH:-32} "${STEPS:-1}" $P "${RTM:-0}" "$args" ${DUR:-12} 2>&1 | cut -c1-900
done
