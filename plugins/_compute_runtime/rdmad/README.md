# bobi-rdmad

One long-lived process per RDMA interface that replicates MXL flows between nodes with
libmxl-fabrics (public C API only). Links are added and removed at run time through a local
control socket; every connection-state operation goes through one paced queue. Contract and
deviations: [PROTOCOL.md](PROTOCOL.md).

## Build

Needs a C++20 compiler, CMake ≥ 3.16 and the MXL SDK (headers + `libmxl`, `libmxl-fabrics`).

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=/opt/mxl-install   # or /usr/local
cmake --build build && cmake --install build --prefix /usr/local
```

The installed MXL CMake package (`mxl::mxl`, `mxl::mxl-fabrics`) is used when found together with
`libfabric` through pkg-config; otherwise the build falls back to `-lmxl -lmxl-fabrics`
(`-DMXL_ROOT=...` or `-DMXL_INCLUDE_DIR/-DMXL_LIB/-DMXL_FABRICS_LIB`).

## Run

```sh
bobi-rdmad --iface-addr 192.168.1.2 --provider verbs --domain /dev/shm/mxl \
           --socket /run/bobi-rdmad/ens1f0.sock --pace-ms 200 [--connect-timeout-ms 5000] \
           [--progress hybrid|blocking|busy] [--target-progress M] [--post-gap-us 90] [--spin-us 0] \
           [--rt-priority N] [--cpu-dma-latency-us N] \
           [--bundle-margin-us 100] [--bundle-max-slack-us 0] [--pack-driver initiator|thread] [--log-level info]
bobi-rdmad --ctl /run/bobi-rdmad/ens1f0.sock '{"op":"status"}'    # exit 0 ok, 1 not ok, 2 unreachable
echo '{"op":"status"}' | bobi-rdmad --ctl /run/bobi-rdmad/ens1f0.sock -   # request on stdin (> 128 KB)
```

Container: `--net=host -v /dev/shm:/dev/shm -v /run/bobi-rdmad:/run/bobi-rdmad --device
/dev/infiniband/rdma_cm --device /dev/infiniband/uverbsN --cap-add IPC_LOCK --ulimit
memlock=-1:-1`, and a stop timeout longer than the drain (PROTOCOL.md, deviation 5).
`--rt-priority` needs `--cap-add SYS_NICE`, `--cpu-dma-latency-us` needs `--device
/dev/cpu_dma_latency`; both are optional and OFF by default (neither was needed in the
measurements below).

## Design

- **Threads.** One thread per source-flow initiator: it reads the flow (slices for discrete
  flows, `maxSyncBatchSizeHint` samples for continuous ones) and is the ONLY thread touching its
  initiator; AddTarget/RemoveTarget are posted to it and the paced queue waits for their result.
  Receive side: in `hybrid` mode (default) ONE shared poller thread polls every continuous
  (audio) target of the daemon; discrete (video) targets, and every target in `blocking` / `busy`
  mode, have their own receive thread (blocking read or busy poll, two-phase CQ drain as in
  docs/Fabrics.md §11, open+commit like `mxl-fabrics-demo`).
- **Pacing.** A FIFO ticket lock serializes all connection-state operations (target/initiator
  setup and destroy, AddTarget, RemoveTarget) with at least `--pace-ms` between the end of one and
  the start of the next. Each one is logged as `conn-op <op> <subject> mono_ms=<steady clock>`.
- **One transfer in flight.** A transfer is always complete before the next one is posted
  (posting earlier broke the replica on mlx4, 2026-11-28: EAGAIN, corrupted samples). `busy`
  waits right after the post; `hybrid` and `blocking` settle it lazily just before the next post
  (it completed ~100 µs earlier). The wait is bounded at 500 ms (a target stuck connecting).
- **Post gap** (`--post-gap-us`, default 90 µs, capped at 3/4 of a batch period): two batches
  are never posted closer than that, counted from the later of the previous post and the
  previous completion seen while waiting for it. See « RNR » below: it is what keeps a flow that
  fell behind from staying behind.
- **CQ depth.** An audio initiator without `cqDepth` in its `fabrics_options` gets one sized for
  its channel count (PROTOCOL.md, deviation 7).
- **Liveness of initiator links**: see PROTOCOL.md, deviation 1. Retries: paced RemoveTarget,
  backoff 1, 2, 4 … 30 s, paced AddTarget; one WARN on entering `error`, one INFO on recovery.
  Continuous flows probe on one transfer in 8.
- **Audio bundles** (PROTOCOL.md « Audio bundles »): `bundle.cpp` (packer, unpacker),
  `bundle_ops.cpp` (control ops). Slot tables are copy-on-write: control ops publish a new table,
  the data thread adopts it at a batch boundary; replaced tables (and the readers/writers only
  they held) are freed by the monitor thread, never by a data thread. The packer runs IN the
  bundle's initiator thread (`--pack-driver initiator`, default): waiting for the bundle's next
  batch = running the packer, so there is no extra thread and no extra wake-up between packing
  and posting; before `initiator.add` (and after its removal) the packer's own thread runs it.
  Source waits are futex waits (`mxlFlowReaderGetSamples` with a timeout = the deadline), so a
  slot waiting for a 1 ms source costs nothing. The unpacker runs in the receive thread of the
  replica bundle (the shared poller in hybrid mode), right after each batch lands.
- **Live compaction** (`unbundle.out.move`): the out flow has ONE owner writer; the new bundle's
  unpacker becomes a candidate and takes the out flow over at its first batch contiguous with
  what the owner wrote, skipping what is already written: every index exactly once.
- **Diagnostics** (not contract): `status` links carry `perf` (µs histograms `{n,p1,p50,p99,p999,
  max}`: `post_lag_us`, `cpl_wait_us`, `post_cost_us`, `post_interval_us` on initiators,
  `rx_delay_us`, `inter_arrival_us` on targets; `slow_events` = last transfers that took > 1 ms;
  `thread` = data thread id, CPU, run and runnable-but-waiting ms from schedstat).
  `{"op":"status","perf_reset":true}` resets the histograms. `tools/bancs/rdmad/perf.sh` prints them.
- **Logs.** stderr, one line per state change, error, connection op, slot change, and one stats
  line per active link per 10 s. libmxl-fabrics logs on its own (its own spdlog logger).
- Never calls `garbage_collect()`.

## Progress modes (measured 2026-11-29, r620-2 bnxt_re -> dell-1 mlx4, batch 6 = 0.125 ms)

**RNR is the whole story.** libmxl-fabrics posts ONE receive buffer per target connection for
the immediate data of a write, and re-posts it only when the target thread READS the completion.
A batch landing before that is refused by the receiving NIC (RNR NAK, counters `rq_num_rnr` on
mlx4, `rnr_nak_retry_err` on bnxt_re) and retried only after the RNR timer: the transfer then
completes 2.5-5 ms late (measured; neither `FI_VERBS_MIN_RNR_TIMER` nor `cpu_dma_latency`
changed that). Behind by 20-40 batches, the initiator posts them back to back, each needs the
target to have polled in between, and one more RNR re-starts the debt: the flow can STAY behind
until the reader hits MXL's « too late » (half the ring, ~200 ms) and jumps — the 0 → 208 ms
sawtooth. That is a two-state system: most runs never leave the good state, some never come back.

- `blocking` (old default): ≥ 300 µs sleeps + interrupt waits: never kept up at batch 6.
- **Sleeping receivers do not work at 0.125 ms**: a target thread that sleeps between batches
  (anchored on the expected arrival, or 15 µs polls, FIFO or not, PM QoS or not) went into the
  bad state in about half the 12-20 s runs (RNR 300-500/s, lag 20-140 ms). A target that SPINS
  never did. So the receive side spins, and in `hybrid` ONE thread spins for all audio targets
  of the daemon (with only slow flows, ≥ 0.5 ms batches, it sleeps 50 µs between idle passes).
- **Initiators can sleep**: futex wait on the source (woken by the producer's commit), lazy
  completion, post gap. With a spinning receiver: RNR 0-6 per run, same latency as busy.
- **Post gap** fixes the « intermittent fall-behind » of `busy` mode too: without it a busy
  initiator posts batch k+1 a few µs after the completion of k; with it the gap is ≥ 90 µs.

## Known limits

- Per-target state is not observable with several links on one source flow (PROTOCOL.md, 1).
- A target stuck *connecting* slows the other targets of the same source flow (each transfer
  waits up to 500 ms for completion) until its connect timeout removes it.
- **AddTarget on a live initiator stalls that flow ~0.5 s** at batch 6 (bnxt_re: it registers one
  memory region per bounce-buffer entry, 3243, in the initiator thread). For a bundle with the
  packer in that thread, the packer stalls too: more than 100 ms behind, it jumps (`skipped`).
  Opening ANOTHER flow (initiator setup + AddTarget, 3243 MRs) made every flow of the daemon
  late by ~3 ms once (bundle slots: one ~2.4 ms silence run, the direct reference link: a delay
  peak), measured 2026-11-29.
- A producer that recreates its flow invalidates the initiator's reader: counted as errors on its
  links; the orchestrator must remove and re-add them (no automatic reopen). Bundle SLOTS do
  reopen their source by flow id (~1 s).
- RT bench (`rdma_audio_n/banc.sh RT=1`): adding the 2nd link pair kills the 1st RETURN link
  (dell-1 -> r620-2), in busy and hybrid modes alike, already visible in the 2026-11-28 logs
  (`"return": n=1`). Not investigated; forward links are unaffected. 2-flow figures below are
  forward-only for that reason.

## How it was tested (2026-11-29, r620-2 bnxt_re `192.168.1.4` -> dell-1 mlx4 `192.168.1.2`, image bobi-compute:0.84.1, RT kernels)

Benches: `tools/bancs/rdma_audio_n/banc.sh` (C producer, `rd.py` reader, RNR counters and daemon
`perf` per step), wrappers `tools/bancs/rdmad/run_n.sh`, `matrix.sh`, `summ.py`; bundles:
`tools/bancs/rdmad/bundle_bench.sh` + `btool.c` (producer and sample-exact checker). Batch 6
(0.125 ms), float32. CPU = `docker stats` of the daemon, in cores. Forward latencies include the
clock offset between the nodes (~1.0-1.5 ms, drifting over the night): compare spreads, or use
the round-trip runs (RT=1: one hop ≈ (return p50 − source p50) / 2).

| Test | Result |
|---|---|
| hybrid (default), 1 × 32 ch forward | initiator 0.44 core, receive poller 1.0 core, RNR 4 / 12 s, replica p50 → p999 +0.11 ms, max +0.19 ms |
| hybrid, 1 × 32 ch round trip | one hop 30 µs, return p99.9 0.30 ms, max 1.09 ms |
| hybrid, 2 / 4 × 32 ch forward | initiators 0.87 / 1.80 core, poller 1.0 core in both, RNR 8 / 10 per 20 s, p999 − p50 = 2.5 / 2.0 ms, max 5.4 / 5.6 ms |
| hybrid, 1 / 2 / 4 × 64 ch forward | initiators 0.46 / 0.94 / 1.84 core, poller 1.0 core, RNR 1 / 3 / 63 per 20 s, p999 − p50 = 0.12 / 0.15 / 2.7 ms, max 2.0 / 2.6 / 6.0 ms (needed the cqDepth default, PROTOCOL.md deviation 7: without it every 64-ch transfer failed) |
| busy, 1 / 2 / 4 × 32 ch forward | 2 / 4 / 8 cores (initiator + target, 1 core each), RNR 4 / 3 / 25, p999 − p50 = 0.11 / 2.8 / 3.0 ms; round trip 1 flow: hop 21 µs, return p99.9 0.86 ms |
| busy without post gap (old behaviour), 4 × 32 ch | flow 0 falls behind: RNR 8178 / 20 s, 27 « too late » jumps, p99.9 181 ms, max 207 ms (the « intermittent » sawtooth); with the 90 µs gap: 25 RNR, p99.9 4 ms |
| hybrid with SLEEPING receivers (rejected), 1 × 32 ch | 2 of 4, 3 of 4 runs in the bad state (RNR 300-500/s, lag 50-140 ms); spinning receiver: 0 of 6 |
| bundles, 10 sources (6 × 2 ch grain 6, 3 × 2 ch grain 48, 1 × 8 ch grain 6) in a 32-ch bundle, 70 s | every sample index of every out flow checked: 0 bad, 0 lost; cleared slot = exactly one silence run (4.5 s); latency of EVERY slot of that bundle p50 1.98 ms vs 1.17 ms for a plain link (+0.81 ms: the bundle waits for its 1 ms sources, slack 1.1 ms; group sources by commit batch); late / silence counters 18-24 batches per slot over the run, all from one common stall (see last row) |
| bundles, all sources grain 6 | slot latency p50 +20-25 µs over a plain link of the same source (1.123-1.132 vs 1.104 ms); p99 1.19 vs 2.66 ms (plain link worse) |
| packer in the initiator thread (default) vs its own thread (`--pack-driver thread`), all grain 6 | same latency within noise (+16-23 µs vs +10-19 µs over the plain link), same CPU (source daemon 1.62 vs 1.56 cores for 2 bundles + 1 plain link): default kept, one thread less |
| hybrid at batch 48 (1 ms), 1 / 8 / 16 × 8 ch | initiators 0.05 / 0.36 / 0.70 core, poller 0.18 / 0.35 / 0.52 core (it sleeps 50 µs between idle passes), RNR 0 / 0 / 3, p999 − p50 ≤ 0.31 ms |
| live move (`unbundle.out.move`), grain-6 and grain-48 source, 4 runs (8 moves) | 0 missing, 0 duplicated, 0 silence samples across the switch on the moved flow; other slots of both bundles untouched; repeat → `existing` with the same index |
| bundle opened and closed while others run | 0 lost; but one ~0.6-2.4 ms silence run on the slots of the OTHER bundles at that moment (MR registration of the new flow, see « Known limits ») |
| system stalls vs slack | with all-grain-6 sources the slack is 225 µs: a stall of the source node above that (another flow opening, `docker stats`, once a `slot.set` opening its reader) gives 1-2 batches of silence on every slot of the bundle (6-30 samples, 1-3 times per 70 s run); with the 1.1 ms slack of a bundle holding 1 ms sources, only the bundle opening did. A larger `--bundle-margin-us` trades latency for that |

Also checked: video unchanged (`tools/bancs/rdmad/video_check.sh`, dell-1 loopback, hybrid:
1080p50 sliced, 50.0 grains/s, 501 grains checked, 0 bad), `--ctl SOCK -` with 230 KB `target_info` requests (every bench request goes through
it), idempotent repeats of every bundle op, paced teardown (no D-state process, no kernel
warning on either node after any run).

## How it was tested (2026-11-28, dell-1, mlx4 `192.168.1.2`, loopback, image bobi-compute:0.85.0)

Bench: `tools/bancs/rdmad/` (`rdtool.c` producers and content checker, `lib.sh`,
`test_multi.sh`, `test_failure.sh`).

| Test | Result |
|---|---|
| (a) 1080p50 planar video, 30 slices, batch 2 | 50.0 grains/s on the replica, 1001/1001 grains checked byte-correct |
| (a) audio 8 ch, batches of 48 | 48 000 samples/s, 7.7 M samples checked, 0 bad, replica delay 0.8 ms mean |
| (b) hot add of 24 link pairs, then hot remove | 144 connection ops, start-to-start gap min 201 ms (pace 200), 0 below pace; all 48 links connected 22 s after the first request, emptied in 17 s |
| (c) remove one pair while another replica is read | 0 stalls > 100 ms, 0 bad samples on the other |
| (d) target destroyed under a running initiator | link `error` within ~4 s, retries at 1/2/4/8/16 s, 53 log lines in 40 s (4 from the library), other links 0 errors, 0 stalls; re-pointed link recovers |
| (e) SIGTERM | initiators, then initiator destroys, then targets, all paced, exit 0 (3 pairs: 2.3 s) |
| (f) idempotence | identical re-add returns the same `target_info` (`existing`), different params `exists`, unknown remove `absent` |
| (g) CPU (docker stats) | audio 1 ms batches: ~16 % of a core per pair (≈11 % initiator, 5 % target; upstream demo pair: 12.4 %); 24 pairs: 3.8 cores, 57 MiB; 1080p50 sliced video pair: 11-12 %; `--progress busy`: ~1 core per thread |

Also checked: `tcp` provider (video + audio), `service: 0`, client exit code 2 with no daemon.
