#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# Guard of `docker_driver._engine_ptp_domain` — the PTP domain handed to the engine as PTP_DOMAIN —
# and of `_engine_ptp_bmca` (PTP_BMCA, "active" only on an explicit setting).
#
# Until 2026-11-11 libmtl had no domain filter and no BMCA: the first Announce heard, any domain,
# became the master. patch_ptp_domain_utc.py makes libmtl drop every other domain, so the value
# handed here decides which clock a DPDK node can follow at all. What must hold:
#   · the media2110 ports' ptp_domain wins over the global setting;
#   · a 2022-7 pair is ONE clock: if its ports disagree, the primary's domain is used;
#   · nothing usable -> "" (libmtl keeps its historical behaviour), never a made-up number.
# No database is opened: interfaces and settings are stubbed.
#
#   $ ./venv/bin/python tests/verif_ptp_domain_moteur.py
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import database, settings, docker_driver  # noqa: E402

IFACES = []
SETTING = {"v": 127}
database.db_get_node_interfaces = lambda nid: list(IFACES)
settings.setting_for = lambda key, nid=None: SETTING["v"] if key == "ptp_domain" else None

NODE = {"id": 34, "mtl_iface": "ens1f0np0"}
ok = True


def case(name, ifaces, setting, expected):
    global ok
    IFACES[:] = ifaces
    SETTING["v"] = setting
    got = docker_driver._engine_ptp_domain(NODE)
    good = got == expected
    ok &= good
    print("%s %s (got %r, expected %r)" % ("OK  " if good else "FAIL", name, got, expected))


def media(ifname, dom, role="media2110"):
    return {"ifname": ifname, "role": role, "ptp_domain": dom}


case("interface domain wins over the setting",
     [media("ens1f0np0", 127), media("ens1f1np1", 127)], 0, "127")
case("pair disagrees: the primary's domain, whatever the row order",
     [media("ens1f1np1", 44), media("ens1f0np0", 127)], 0, "127")
case("no domain on the interfaces: the setting",
     [media("ens1f0np0", None), media("ens1f1np1", "")], 100, "100")
case("non-media interfaces are ignored",
     [media("eno5np0", 3, role="rdma")], 127, "127")
case("nothing usable: empty, libmtl keeps its historical behaviour",
     [], "abc", "")
case("out of range: empty, never a made-up number",
     [media("ens1f0np0", 300)], None, "")

# ── PTP_BMCA: the clock goes to the BMCA only on an explicit "active" ──────────────────────────
for value, expected in (("active", "active"), (" Active ", "active"), ("shadow", "shadow"),
                        (None, "shadow"), ("", "shadow"), ("on", "shadow"), (1, "shadow")):
    settings.setting_for = lambda key, nid=None, v=value: v if key == "ptp_bmca" else None
    got = docker_driver._engine_ptp_bmca(NODE)
    good = got == expected
    ok &= good
    print("%s PTP_BMCA from setting %r (got %r, expected %r)" % ("OK  " if good else "FAIL", value, got, expected))

print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
