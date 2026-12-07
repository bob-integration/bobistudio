# bobi-rdmad — control protocol (contract between the daemon and services/rdma)

## Deviations (daemon side, 2026-11-28 — read before writing the orchestrator side)
1. **Initiator link state is inferred.** The public fabrics API exposes no per-target state. The
   daemon marks an initiator link `connected` once AddTarget's connection phase completes, and
   `error` when, over a 2 s window with traffic, no transfer of its initiator has writes in flight
   (= no target receives anything: destroyed, rejected, unreachable). With ONE link per source flow
   (the usual case) this is exact. With SEVERAL links on one source flow, a dead target is only
   detected when ALL targets of that flow are dead: for fan-out, use the TARGET side
   (`last_activity_ns`) as the liveness truth and `initiator.remove` + `initiator.add` the link.
2. **Retry = paced RemoveTarget, backoff, paced AddTarget with the SAME target_info.** It recovers
   a transient failure; a destroyed target never comes back (new keys), so the orchestrator must
   re-point the link (`initiator.remove`, then `initiator.add` with the new `target_info`). During
   retries the link stays `error` (only `connecting` while an attempt runs) until traffic is seen.
3. **Setups are paced too.** `target.add` and the first `initiator.add` of a flow open CM resources
   (`target.setup`, `initiator.setup`) and take a pacer slot: they can wait for ONE in-flight queued
   op (≤ `connect_timeout_ms` + 1.5 s) plus `--pace-ms`, never for the whole queue. The gap is
   measured from the END of one connection op to the START of the next.
4. **`fabrics_options` of an initiator are those of the FIRST link of its source flow**; later links
   on the same flow reuse the existing initiator and ignore theirs.
5. **Drain time.** SIGTERM drains ~3 paced ops per link pair on a node (remove_target, initiator
   destroy, target destroy): about `3 × links × (pace + ~20 ms)`. Stop the container with a timeout
   above that (`docker stop -t`, or `--stop-timeout` at `docker run`), or Docker's default 10 s
   SIGKILLs the drain beyond ~15 pairs.
6. Replies may carry extra fields: `existing: true` (idempotent re-add), `state` (initiator.add on an
   existing link), `draining: true` (shutdown). `status` links carry a `perf` object
   (diagnostics, NOT contract: histograms and thread CPU, README « Design »); `status`
   accepts `perf_reset: true`. `status` without `link_id` also returns `bundles` (below).
7. **Default `cqDepth` for audio initiators** (2026-11-29). When `fabrics_options` has no
   `cqDepth`, the daemon adds `2 × (2 × channels + 1) + 16` for a continuous flow (the SDK default
   is 8): one audio transfer is ceil(scatter-gather entries / iov_limit) writes, each completed on
   the CQ — 11 writes for 64 channels on bnxt_re (iov_limit 6), 22 at the ring wrap — and with
   completions read once per batch the CQ overran (every transfer then fails, « Work Request
   Flushed »). A `cqDepth` given by the orchestrator is kept as is.

Status: draft 2026-11-28, decided with the user: ONE daemon PER RDMA INTERFACE, C++, public
libmxl-fabrics API only (release/v1.1 + our patches from `../patches`). Old path (two
`mxl-fabrics-demo` containers per link) stays as fallback behind the setting `rdma_transport`.

## Why (measured 2026-11-28, docs/reference/RDMA.md §5)
- bnxt_re (R620) Oopses on BURSTS of RDMA CM traffic: many connects in a row (initiator side) or
  many disconnects at once (128 initiators stopping, or 128 target processes exiting →
  `ucma_close` storm). Established load is fine (128 links hold).
- With `verbs` MXL only does FI_EP_MSG: one RC connection per (source flow, target). A daemon
  cannot reduce the connection COUNT; it removes the BURSTS (paced queue) and the process churn.

## Process
- Binary `bobi-rdmad`, one instance per (node, RDMA interface). Container name
  `bobi-rdmad-<ifname>`, image bobi-compute, `--net=host`, `/dev/shm` mounted, devices
  rdma_cm + uverbs*, cap IPC_LOCK, memlock unlimited, cpuset = node auxiliary pool, restart
  policy `unless-stopped`.
- Args: `--iface-addr <ip>` (bind address, the interface's RDMA IP), `--provider verbs|tcp`,
  `--domain /dev/shm/mxl`, `--socket /run/bobi-rdmad/<ifname>.sock` (host dir
  `/run/bobi-rdmad` bind-mounted), `--pace-ms 200` (min gap between two connection-state
  operations), `--progress hybrid|blocking|busy` (default **hybrid** since 2026-11-29: initiators
  sleep on the source's futex, ONE thread per daemon spins for all audio targets — about one core
  per node on the receive side, whatever the number of audio flows; `blocking` does not hold a
  0.125 ms audio batch, `busy` costs one core per data thread; README « Progress modes »),
  `--post-gap-us` (default 90), `--log-level`. Optional, off by default: `--rt-priority N`
  (SCHED_FIFO data threads, needs CAP_SYS_NICE), `--cpu-dma-latency-us N` (PM QoS, needs
  `--device /dev/cpu_dma_latency`), `--bundle-margin-us` (100), `--bundle-max-slack-us` (0),
  `--pack-driver initiator|thread`, `--target-progress M` (bench).
- Client mode, same binary: `bobi-rdmad --ctl <socket> '<json request>'` → prints the JSON
  reply on stdout, exit 0 if `ok`, 1 otherwise, 2 if the daemon is unreachable.
  `bobi-rdmad --ctl <socket> -` reads the request (ONE line of JSON, ≤ 4 MB) from stdin. The
  orchestrator calls it through `node_driver.host_exec(node, "docker exec [-i] bobi-rdmad-<if>
  bobi-rdmad --ctl /run/bobi-rdmad/<if>.sock '<json>' | -")`. No curl/python on the host needed.

## Wire format
One JSON object per line, request then reply, connection closed after the reply.
Request: `{"op": "<name>", ...fields}`. Reply: `{"ok": true, ...}` or
`{"ok": false, "error": "<code>", "detail": "<text>"}`. Error codes are a closed vocabulary:
`bad_request`, `unknown_link`, `exists`, `flow_open_failed`, `setup_failed`, `busy`,
`shutting_down`, `internal`.

## Operations
All link-scoped ops are keyed by `link_id` (int, the `rdma_links.id` of the orchestrator).
Ops are IDEMPOTENT: re-adding an identical link returns the existing one (`ok`, same
`target_info`), removing an unknown link returns `ok` with `"absent": true`.

- `ping` → `{ok, version, iface_addr, provider, uptime_s, links, queue_depth}`.
- `target.add` `{link_id, flow_id, flow_def (JSON object, used ONLY if the flow does not exist),
  flow_options (JSON object or null, e.g. {"maxSyncBatchSizeHint": 2}), fabrics_options (JSON
  object or null, e.g. {"cqDepth": 64}), service (port, 0 = any)}` → `{ok, target_info}`.
  Synchronous: creates/opens the flow writer, sets up the target, returns the serialized
  TargetInfo (`mxlFabricsTargetInfoToString`). The target's receive thread starts at once.
- `target.remove` `{link_id}` → `{ok, queued: true}`. Asynchronous, goes through the paced queue.
  Destroys the target. Does NOT delete the replica flow (the orchestrator decides that).
- `initiator.add` `{link_id, flow_id, target_info, fabrics_options}` → `{ok, queued: true}`.
  One initiator PER SOURCE FLOW: the first link of a flow creates the initiator (reader +
  `mxlFabricsInitiatorSetup`), later links on the same flow only `AddTarget` to it. The
  AddTarget goes through the paced queue; the queue waits for the connection to complete
  (MakeProgress returns OK) or `connect_timeout_ms` (default 5000) before the next op.
- `initiator.remove` `{link_id}` → `{ok, queued: true}`. Paced `RemoveTarget` + progress until
  shutdown completes; the last link of a flow also destroys that initiator.
- `status` `{link_id?}` → `{ok, links: [{link_id, role: "target"|"initiator", flow_id,
  state, since_ns, grains_or_batches, bytes, errors, last_error, last_activity_ns}]}`.
  `state` ∈ `queued | connecting | connected | error | removing`.
  For a target, `last_activity_ns` = TAI ns of the last received grain/batch: the orchestrator
  uses it for liveness (AUDIO included: presence alone is not liveness).
- `shutdown` `{}` → drains EVERYTHING through the paced queue (initiators first, then targets),
  then exits 0. SIGTERM does the same. Only SIGKILL skips the drain.

## Behaviour rules
- PACING is the point: never two connection-state operations (AddTarget, RemoveTarget,
  target destroy, initiator destroy) closer than `--pace-ms`, on the whole daemon.
- Per-link isolation: an error on one link marks THAT link `error`, never stops others.
  Retries use exponential backoff (1 s → 30 s), logged once per state change, not per attempt
  (upstream demo floods the log, dmf-mxl/mxl#847).
- Transfers: discrete flows as `mxl-fabrics-demo` does (slices when the source has
  `slice_height`, whole grain otherwise); continuous flows by batches of the source flow's
  `maxSyncBatchSizeHint`.
- Logs in English, bounded (state changes, errors, one stats line per link per 10 s at most).
- Never `garbage_collect()` on the MXL domain.

## Audio bundles (2026-11-29, implemented — read « Deviations (bundles) » first)

### Deviations (bundles) — what the daemon does where the draft was silent or different
1. **Unknown bundle** → error code `unknown_link` (closed vocabulary: "unknown link or bundle"),
   detail `no bundle N (pack|unpack) on this daemon`. Removing / clearing something absent stays
   `ok` with `"absent": true`, like the link ops.
2. **`slot.set` never fails because the source is absent.** It replies `{ok, state, slack_us}`
   with `state` ∈ `ok | absent | mismatch` (+ the reason in `status`); an absent or recreated
   source is (re)opened by the daemon every ~1 s. A source that exists but cannot feed the slot
   (not audio, other sample rate, fewer channels than `src_channel + count`) is `mismatch`:
   silence, retried every ~1 s as well.
3. **Overlaps.** `slot.set` on EXACTLY the same `[slot, slot+count)` with another source REPLACES
   it at the next batch (no clear needed); identical parameters → `existing: true`; any other
   overlap → `exists`. `slot.clear` / `out.clear` remove every range lying INSIDE `[slot,
   slot+count)`; a range only partly inside → `bad_request`. Same rules for `unbundle.out.set`.
4. **One source may feed several slots / several bundles** (each slot has its own reader): this
   is what live compaction relies on.
5. **One out flow is written by ONE unpacker.** `unbundle.out.set` with an `out_flow_id` already
   written by another bundle → `exists` (detail: use `unbundle.out.move`). Several ranges of the
   same bundle may feed one out flow (disjoint `out_channel` ranges); channels of the out flow fed
   by no range are written as silence.
6. **Out flow options.** The out flow is created with `{"maxCommitBatchSizeHint": B,
   "maxSyncBatchSizeHint": B}` (B = the bundle batch) unless the request carries
   `out_flow_options` (object). An out flow that already exists keeps its own definition.
7. **Counters.** `late` = batches where the source existed but had not reached the index at the
   deadline; `silence` = batches written as silence for ANY reason (late, absent, recreated,
   mismatch, cleared is NOT counted: a cleared slot has no counters). On the unpack side `late`
   is always 0 and `silence` counts batches MISSING in the replica (the MXL writer zero-fills
   the gap). Counters are per slot range and restart at 0 when the range is set again.
8. **Slack.** `slack = largest maxCommitBatchSizeHint among the slot sources (as a duration) +
   --bundle-margin-us`, optionally capped by `--bundle-max-slack-us` (default 0 = no cap). It
   is the commit batch the source DECLARES: a source created without the hint gets the SDK
   default, 10 ms of samples, and makes the whole bundle wait up to 10 ms. Reported as
   `slack_us` by `slot.set` and `status`. ⚠ The slack applies to the WHOLE bundle: one 1 ms
   (48-sample) source in a bundle delays every slot of that bundle by up to 1 ms (measured,
   README). Group sources by commit batch. With 0.125 ms sources the slack is 225 µs: any stall of
   the source node longer than that (measured: another flow opening, i.e. thousands of MR
   registrations) is 1-2 batches of silence on every slot (README, tests).
9. **Packer thread.** By default (`--pack-driver initiator`) the bundle's initiator thread runs
   the packer (no extra thread, no extra hop); before `initiator.add` and after the initiator is
   gone, the packer's own thread does it. `status` says which (`driver`).
10. **Gaps.** A packer more than 100 ms behind real time jumps to the present (`skipped`).

### Model (unchanged from the draft)
- A bundle is an ordinary continuous MXL flow created BY THE DAEMON on the source node
  (`bundle.add`, flow_def given by the orchestrator: N channels, 48 kHz float32, flow_options
  `{"maxSyncBatchSizeHint": B, "maxCommitBatchSizeHint": B}`). It is replicated with the existing
  ops (`target.add` on the destination, `initiator.add` on the source, flow_id = bundle flow).
- SOURCE side, packer: for each batch [i−B, i), copies the slot sources' channels into the bundle
  and commits, waiting for every active slot to reach i, at most until `time(i) + slack`, then
  writes SILENCE for late slots. Slot changes take effect at a batch boundary, never inside a
  batch, and never disturb other slots.
- DESTINATION side, unpacker: runs in the target thread of the replica bundle, right after each
  batch lands, and writes each slot's channels into a per-signal flow with the ORIGINAL source flow
  id and flow_def.
- The daemon never decides placement (orchestrator: slots, spares, reuse, closing).

### Ops (all idempotent; `bundle_id` is an int chosen by the orchestrator)
- `bundle.add {bundle_id, flow_id, flow_def, flow_options}` (source) → `{ok, channels, batch,
  created}` (`existing: true` on an identical re-add; other parameters → `exists`; the same
  flow already packed by another bundle → `exists`). Silence on every channel until slots are set.
- `bundle.slot.set {bundle_id, slot, count, src_flow_id, src_channel (default 0)}` → `{ok, state,
  slack_us}`: bundle channels [slot, slot+count) ← source channels [src_channel, src_channel+count).
- `bundle.slot.clear {bundle_id, slot, count}` → `{ok}` (silence from the next batch).
- `bundle.remove {bundle_id}` → `{ok}`: stops the packer; the flow stays.
- `unbundle.add {bundle_id, flow_id}` (destination) → `{ok, channels, batch}`; flow_id = the replica
  bundle created by `target.add` (must exist: else `flow_open_failed`).
- `unbundle.out.set {bundle_id, slot, count, out_flow_id, out_flow_def, out_channel (default 0),
  out_flow_options (optional)}` → `{ok, created}`: out flow channels [out_channel,
  out_channel+count) ← bundle [slot, slot+count). Creates the out flow if absent.
- `unbundle.out.clear {bundle_id, slot, count}` → `{ok}`; the out flow's writer is released when no
  range feeds it any more (the flow itself stays).
- `unbundle.out.move {bundle_id, slot, count, to_bundle_id, to_slot, timeout_ms (default 2000,
  1..10000)}` (destination) → `{ok, out_flow_id, switched_at_index}` — LIVE COMPACTION,
  make-before-break, see below.
- `unbundle.remove {bundle_id}` → `{ok}`.
- `status` (without `link_id`) also returns `bundles: [...]`:
  - pack: `{bundle_id, role: "pack", flow_id, channels, batch, slack_us, driver, slots: [{slot,
    count, flow_id (source), src_channel, state, detail, commit_batch, late, silence, last_index}],
    units, skipped, write_errors, commit_lag_us, thread, last_activity_ns}`;
  - unpack: `{bundle_id, role: "unpack", flow_id, channels, batch, slots: [{slot, count, flow_id
    (OUT flow), out_channel, writing: "yes"|"no"|"moving_in", late, silence, last_index}], units,
    write_errors, last_activity_ns}`.
  `state` ∈ `ok | absent | late | invalid | mismatch`; `last_index` = last batch end index taken
  from (pack) / written to (unpack) the flow, null before the first.

### Live compaction (make-before-break), as the orchestrator calls it
1. Source daemon: `bundle.slot.set {bundle_id: NEW, slot: S2, ...same source...}` while OLD/S1
   still carries it (allowed, deviation 4).
2. Destination daemon: `unbundle.out.move {bundle_id: OLD, slot: S1, count, to_bundle_id: NEW,
   to_slot: S2}`. Preconditions: NEW is unpacked here (`unbundle.add`), OLD/S1 has an out flow,
   that out flow is fed by this ONE range of OLD (else `bad_request`), and NEW/S2 is free (else
   `exists`). The NEW unpacker becomes a candidate writer of the out flow; at its first batch
   that is CONTIGUOUS with what OLD already wrote (or already covered by it) it takes the out flow
   over, skipping the samples OLD already wrote: every index of the out flow is written EXACTLY
   ONCE. `switched_at_index` = the out flow's head when NEW took over: samples at indices ≥ it
   come from NEW. Synchronous, bounded by `timeout_ms`; if NEW brings no contiguous data in
   time → `{ok: false, error: "busy"}` and NOTHING changed (OLD keeps writing). A repeat after
   success → `{ok, existing: true, out_flow_id, switched_at_index}` (same index). After the move
   OLD/S1 has no out flow, NEW/S2 has it.
3. Source daemon: `bundle.slot.clear {bundle_id: OLD, slot: S1, count}`.
Both bundles carry the same samples on the same TAI index grid; the move is sample-exact as long
as NEW's packer had the source data (a slot late in NEW but not in OLD would write NEW's silence
from the switch on — the same silence it would show after any move).

### Transport changes that go with it (done)
- `bobi-rdmad --ctl SOCK -` reads ONE line of JSON request from stdin (a target_info at batch 6
  is 230 KB, over Linux's 128 KB per-argument limit).
- Progress modes: see « Process » (`--progress`) and README « Progress modes ».
