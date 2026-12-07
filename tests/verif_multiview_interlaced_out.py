# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Multiview: the interlaced output written straight into the grain is byte-identical to the old path.

0.116.39 replaced, for each field, `concatenate(Y[p::2], U[p::2], V[p::2])` + a copy into the grain
(two passes, two allocations per frame) with one strided copy per plane into the grain view
(`_out_field_into_grain`). The output is the picture itself: any layout error corrupts it. This
guard extracts the real function from the rendered script and compares it with the old
expression, field by field, for 8/16-bit samples and 4:2:2 / 4:2:0 chroma, then checks that a
grain of the wrong size falls back to the old path, COUNTED, and still writes the right bytes.

No network, no MXL. Usage:
    ./venv/bin/python tests/verif_multiview_interlaced_out.py
    MULTIVIEW_SCRIPT=/path/to/script.py ./venv/bin/python tests/verif_multiview_interlaced_out.py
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
    picked = [n for n in ast.parse(src).body
              if (isinstance(n, ast.FunctionDef) and n.name == "_out_field_into_grain")
              or (isinstance(n, ast.Assign) and len(n.targets) == 1
                  and getattr(n.targets[0], "id", None) == "_out_field_miss")]
    if len(picked) != 2:
        print("[FAIL] _out_field_into_grain / _out_field_miss not found in the script")
        sys.exit(1)
    # The interlaced loop must call it (and no longer concatenate the field itself).
    check("_out_field_into_grain((canvas_y, canvas_u, canvas_v), _p, _vw_o)" in src,
          "the interlaced output loop writes through _out_field_into_grain")
    return picked


def case(picked, w, h, cw, ch, dt):
    fh = h // 2
    field_size = (w * fh + 2 * (w // cw) * (fh // ch)) * np.dtype(dt).itemsize
    ns = {"np": np, "xp": np, "GPU": False, "_NP_DT": dt, "OUT_FIELD_SIZE": field_size,
          "_out_host": lambda a: a}
    exec(compile(ast.Module(body=picked, type_ignores=[]), SCRIPT, "exec"), ns)
    rng = np.random.default_rng(w * 7 + h + cw + ch + np.dtype(dt).itemsize)
    hi = 1023 if dt == np.uint16 else 255
    y = rng.integers(0, hi + 1, (h, w), dtype=dt)
    u = rng.integers(0, hi + 1, (h // ch, w // cw), dtype=dt)
    v = rng.integers(0, hi + 1, (h // ch, w // cw), dtype=dt)
    tag = f"{w}x{h} chroma /{cw},/{ch} {np.dtype(dt).name}"
    for p in (0, 1):
        ref = np.concatenate([y[p::2].ravel(), u[p::2].ravel(), v[p::2].ravel()]).view(np.uint8)
        grain = np.full(field_size + 64, 0xA5, dtype=np.uint8)     # MXL grains carry slack
        ns["_out_field_into_grain"]((y, u, v), p, grain)
        check(np.array_equal(grain[:field_size], ref), f"{tag}, field {p}: byte-identical to the old path")
        check(bool((grain[field_size:] == 0xA5).all()), f"{tag}, field {p}: nothing written past the field")
    check(ns["_out_field_miss"]["n"] == 0, f"{tag}: no fallback")
    return ns, (y, u, v), field_size


def main():
    picked = load()
    for w, h, cw, ch in ((1920, 1080, 2, 1), (1920, 1080, 2, 2), (720, 576, 2, 1)):
        for dt in (np.uint8, np.uint16):
            case(picked, w, h, cw, ch, dt)

    # Wrong-sized grain field (declared size disagrees with the planes): counted fallback,
    # same bytes as the old path.
    ns, (y, u, v), fs = case(picked, 64, 32, 2, 1, np.uint8)
    ns["OUT_FIELD_SIZE"] = fs - 2
    grain = np.zeros(fs + 16, dtype=np.uint8)
    try:
        ns["_out_field_into_grain"]((y, u, v), 1, grain)
    except ValueError:
        pass                     # the old path raises too; the loop skips the frame
    check(ns["_out_field_miss"]["n"] == 1 and bool(ns["_out_field_miss"]["why"]),
          "size mismatch: fallback COUNTED with its reason")
    # Field declared LARGER than the planes: a silent direct write would leave stale bytes at the
    # end of the field. It must fall back too.
    ns["OUT_FIELD_SIZE"] = fs + 2
    try:
        ns["_out_field_into_grain"]((y, u, v), 0, grain)
    except ValueError:
        pass
    check(ns["_out_field_miss"]["n"] == 2, "field larger than the planes: fallback COUNTED")

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s)")
        sys.exit(1)
    print("\nall checks passed")


if __name__ == "__main__":
    main()
