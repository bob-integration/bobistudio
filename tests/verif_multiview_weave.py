# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Multiview: the woven frame of an interlaced input is byte-identical to the old path, and a SNAPSHOT.

0.116.41 removed the `bytes(...)` copy in `_weave_fields`: each plane of each field is now copied
once, straight from the grain view into the woven frame. Measured on a 1080i fabric shard
(dl-360-1, 2026-12-01), the double copy was about half of the read time.

Checks, on the real function extracted from the rendered script:
  1. byte-identical to the old expression, 8 and 16-bit samples, 4:2:2 and 4:2:0, 1080i and 576i;
  2. works on what the reader really hands over (a numpy uint8 view of the grain, with slack past
     the frame) and on a memoryview;
  3. the result is a SNAPSHOT: overwriting the grains afterwards (producer wrapping the ring) does
     not change the woven planes.

No network, no MXL. Usage:
    ./venv/bin/python tests/verif_multiview_weave.py
    MULTIVIEW_SCRIPT=/path/to/script.py ./venv/bin/python tests/verif_multiview_weave.py
"""
import ast
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.environ.get("MULTIVIEW_SCRIPT") or os.path.join(ROOT, "plugins", "multiview", "script.py")
FAILURES = []


def check(cond, label):
    print(("[ OK ] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


def load():
    if not os.path.exists(SCRIPT):
        print(f"[SKIP] multiview script not found: {SCRIPT} (set MULTIVIEW_SCRIPT)")
        sys.exit(0)
    with open(SCRIPT, encoding="utf-8") as fh:
        src = fh.read().format(config=repr({}), hostname="mv-test", plugin_version="test")
    fn = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "_weave_fields"]
    if len(fn) != 1:
        print("[FAIL] _weave_fields not found in the script")
        sys.exit(1)
    return fn


def old_weave(vt, vb, in_w, in_h, cw_div, ch_div, dt):
    bps = np.dtype(dt).itemsize
    yb = in_w * in_h * bps
    uvb = (in_w // cw_div) * (in_h // ch_div) * bps
    ch, cw = in_h // ch_div, in_w // cw_div
    y = np.empty((in_h * 2, in_w), dtype=dt)
    y[0::2] = np.frombuffer(bytes(vt[:yb]), dtype=dt).reshape(in_h, in_w)
    y[1::2] = np.frombuffer(bytes(vb[:yb]), dtype=dt).reshape(in_h, in_w)
    u = np.empty((ch * 2, cw), dtype=dt)
    v = np.empty((ch * 2, cw), dtype=dt)
    u[0::2] = np.frombuffer(bytes(vt[yb:yb + uvb]), dtype=dt).reshape(ch, cw)
    u[1::2] = np.frombuffer(bytes(vb[yb:yb + uvb]), dtype=dt).reshape(ch, cw)
    v[0::2] = np.frombuffer(bytes(vt[yb + uvb:yb + 2 * uvb]), dtype=dt).reshape(ch, cw)
    v[1::2] = np.frombuffer(bytes(vb[yb + uvb:yb + 2 * uvb]), dtype=dt).reshape(ch, cw)
    return y, u, v


def main():
    fn = load()
    for in_w, field_h in ((1920, 540), (720, 288)):
        for cw_div, ch_div in ((2, 1), (2, 2)):
            for dt in (np.uint8, np.uint16):
                bps = np.dtype(dt).itemsize
                ns = {"np": np, "_NP_DT": dt, "_BPS": bps, "_CW": cw_div, "_CH": ch_div}
                exec(compile(ast.Module(body=fn, type_ignores=[]), SCRIPT, "exec"), ns)
                weave = ns["_weave_fields"]
                fsize = (in_w * field_h + 2 * (in_w // cw_div) * (field_h // ch_div)) * bps
                rng = np.random.default_rng(in_w + field_h + cw_div * 7 + ch_div + bps)
                # Grain views as the reader hands them: uint8, with slack past the frame.
                gt = rng.integers(0, 256, fsize + 128, dtype=np.uint8)
                gb = rng.integers(0, 256, fsize + 128, dtype=np.uint8)
                tag = f"{in_w}x{field_h * 2}i chroma /{cw_div},/{ch_div} {np.dtype(dt).name}"
                want = old_weave(gt, gb, in_w, field_h, cw_div, ch_div, dt)
                got = weave(gt, gb, in_w, field_h)
                check(all(np.array_equal(a, b) and a.dtype == b.dtype and a.shape == b.shape
                          for a, b in zip(got, want)), f"{tag}: byte-identical to the old path (numpy view)")
                got_mv = weave(memoryview(gt), memoryview(gb), in_w, field_h)
                check(all(np.array_equal(a, b) for a, b in zip(got_mv, want)), f"{tag}: same from a memoryview")
                gt[:] = 0
                gb[:] = 0xFF
                check(all(np.array_equal(a, b) for a, b in zip(got, want)),
                      f"{tag}: SNAPSHOT — the grains overwritten afterwards do not change the woven frame")

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s)")
        sys.exit(1)
    print("\nall checks passed")


if __name__ == "__main__":
    main()
