# Bench — libmtl PHC servo, on the REAL code

Compiles ~840 lines of `lib/src/mt_ptp.c` as built into bobi-mtl (pinned MTL_REF + every
`patch_*.py` of the Dockerfile, in order) together with the real `struct mt_ptp_impl`, against a
simulated E810: ONE PHC shared by both PCI functions, no frequency clamp (DPDK 26.03 `ice` has
none), CLOCK_REALTIME with the kernel's adjtimex rules. Two instances (red = phc2sys port,
blue = the other) run interleaved, so one's Delay_Req exchange straddles the other's clock action.

Needs a libmtl tree (not versioned):

    curl -sL https://github.com/OpenVisualCloud/Media-Transport-Library/archive/<MTL_REF>.tar.gz \
      | tar xz --strip-components=1 -C <dir>
    cd <dir> && for p in <Dockerfile patches, IN ORDER>; do python3 -I .../patch_$p.py; done

    python3 -I gen.py <dir> h.c && gcc -O2 -w -o h h.c -lm && ./h

Run it on a tree WITHOUT and WITH `patch_ptp_phc_servo_bound.py` and compare.
Results of 2026-11-11 are in the memory note `ptp-dl360-1-source-en-amont`.

## BMCA shadow (`patch_ptp_bmca_shadow.py`, step 2 of `docs/chantiers/BMCA_LIBMTL.md`)

Run it on a tree patched up to `patch_ptp_bmca_shadow` (WITHOUT `patch_ptp_bmca_active`, whose block
needs the servo region: `gen_combo.py` covers that tree). Compiles the real domain filter,
`ptp_parse_announce`, the shadow BMCA and `mt_ptp_parse`, with
two PTP instances (the two ports of a 2022-7 pair) fed with Announces built byte by byte:

    python3 -I gen_bmca.py <dir> b.c && gcc -O2 -Wall -o b b.c -lm -lpthread && ./b

Covers: qualification, expiry read from `logMessageInterval`, IEEE 1588 comparison order, ties on
the same GM, other domain, holdover, full table, log rate limit, JSON (with the candidates, the
runner-up and the deciding criterion `decided_by`, and a buffer too small for the whole table).
`mutate_bmca.py <dir> <tmp>` checks that each mutant of the patch turns the bench red (21 of 22 on
2026-11-11; the 22nd is equivalent).

## BMCA active (`patch_ptp_bmca_active.py`, steps 3 and 4)

Real servo on one shared PHC + real Announce parse, shadow and active blocks, both ports; hardware
writes counted per port:

    python3 -I gen_combo.py <dir> c.c && gcc -O2 -Wall -o c c.c -lm -lpthread && ./c

Scenarios A-H run first in the default mode (shadow) and must print exactly what `gen.py` printed before
the patch (upstream behaviour kept). N1-N9 (`PTP_BMCA=active`): one writer, red leg down and back (writer and phc2sys
move with their state), holdover, outliers, a better GM on blue only with the old master 5 us off,
the default mode, qualification before adoption. N10-N11: the stats window fallback and the exchange age
(`patch_ptp_offset_getter`). `mutate_combo.py <dir> <tmp>`: 11 of 13 mutants caught on 2026-11-12, the 2
survivors explained in the script.

`gen.py` alone no longer links on a tree carrying `patch_ptp_bmca_active` (its region calls the
role functions): use `gen_combo.py` there.
