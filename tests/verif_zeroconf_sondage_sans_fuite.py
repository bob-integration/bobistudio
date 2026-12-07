#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""One-shot mDNS probes cancel their ServiceBrowser (services/nmos, 2026-12-05).

Closing the Zeroconf alone leaves the browser thread blocked on its queue forever. With no NMOS
registry on the network, discovery probes every ~14 s: ~250 threads leaked an hour, 1650 in the
orchestrator after 6 h. Checked here with a fake zeroconf module (no network): each probe —
`decouverte._sonder` and `is09.decouvrir` — cancels its browser, and before closing.

    ./venv/bin/python tests/verif_zeroconf_sondage_sans_fuite.py
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ko = 0


def verifie(cond, libelle, detail=None):
    global ko
    print(("  ✓ " if cond else "  ✗ ") + libelle + ("" if cond or detail is None else f"  [{detail}]"))
    if not cond:
        ko += 1


journal = []


class FauxZeroconf:
    def __init__(self, *a, **kw):
        journal.append("open")

    def close(self):
        journal.append("close")


class FauxBrowser:
    def __init__(self, zc, type_, listener):
        journal.append("browse")

    def cancel(self):
        journal.append("cancel")


faux = types.ModuleType("zeroconf")
faux.Zeroconf = FauxZeroconf
faux.ServiceBrowser = FauxBrowser
sys.modules["zeroconf"] = faux

from services.nmos import decouverte, is09                                     # noqa: E402

for nom, appel in (("decouverte._sonder", lambda: decouverte._sonder(0.01)),
                   ("is09.decouvrir", lambda: is09.decouvrir(0.01))):
    print(nom)
    journal.clear()
    real_sleep = None
    try:
        import time as _t
        real_sleep, _t.sleep = _t.sleep, (lambda s: None)
        appel()
    finally:
        if real_sleep:
            _t.sleep = real_sleep
    verifie("cancel" in journal, "★★★ the browser is cancelled", journal)
    verifie("cancel" in journal and "close" in journal
            and journal.index("cancel") < journal.index("close"),
            "cancelled BEFORE the Zeroconf is closed", journal)

print("\n%s" % ("OK" if not ko else "%d FAILURE(S)" % ko))
sys.exit(1 if ko else 0)
