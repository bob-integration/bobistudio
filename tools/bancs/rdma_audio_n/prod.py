# Bench PRODUCER (tools/bancs/rdma_audio_n): COUNT continuous audio flows (PREFIX<FIRST>…), CH
# channels, 48 kHz, one block of GRAIN samples per flow on the TAI grid. Several of these run side by
# side (banc.sh: FPP flows per process): one Python process cannot write 64 flows every millisecond
# (measured 2026-11-28: it fell behind by 20-30 s). A producer that falls behind by more than one
# block JUMPS back to the present grid slot and counts the skipped blocks, like a real producer
# would: an accumulated lag would be read as transfer delay.
# Value of every sample = its channel index (the reader checks the layout survived the transfer).
# usage: prod.py PREFIX FIRST COUNT CH GRAIN DURATION_S
import sys, time
import numpy as np
sys.path.insert(0, "/bench")
import bobimxl as b

prefix, first, count, ch, grain, dur = (sys.argv[1], int(sys.argv[2]), int(sys.argv[3]),
                                         int(sys.argv[4]), int(sys.argv[5]), float(sys.argv[6]))
inst = b.Instance()
ws = [b.AudioWriter(inst, "%s%d" % (prefix, i), channels=ch, sample_rate=48000, grain=grain)
      for i in range(first, first + count)]
block = np.tile(np.arange(ch, dtype=np.float32), (grain, 1))
rate = ws[0].rate


def now_slot():
    return (int(b._lib.mxlGetCurrentIndex(b.ctypes.byref(rate))) // grain) * grain


t_end = time.monotonic() + dur
idx = now_slot()
written = skipped = 0
while time.monotonic() < t_end:
    d = (ws[0].index_time_ns(idx + grain) - b.now_tai()) / 1e9
    if d > 0:
        time.sleep(d)
    elif d < -grain / 48000.0:
        cur = now_slot() - grain
        skipped += max(0, (cur - idx) // grain)
        idx = cur
    for w in ws:
        w.write(block, index=idx)
    idx += grain
    written += 1
print("blocks", written, "skipped", skipped, flush=True)
