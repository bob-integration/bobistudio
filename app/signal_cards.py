# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Names of the signal cards a node agent reports (`machine.cards`, agent ≥ 0.32.10).

The agent reports PCI IDs only; naming them here lets the table grow without an agent update.
A card nobody named keeps its vendor's name and its device ID — never a guessed model. DeckLink
models come from the Desktop Video tool (`machine.decklink`), known only once the driver is
installed: before that a Blackmagic card is a Blackmagic card, with its driver missing.
"""

import re

# Intel E810 (device ID → commercial name). Port count and form factor tell the variants apart.
E810 = {
    "0x1591": "Intel E810-C (backplane)",
    "0x1592": "Intel E810-C QSFP",
    "0x1593": "Intel E810-C SFP",
    "0x1599": "Intel E810-XXV (backplane)",
    "0x159b": "Intel E810-XXV SFP",
}
# NVIDIA / Mellanox ConnectX (RDMA replication between nodes).
CONNECTX = {
    "0x1003": "ConnectX-3", "0x1007": "ConnectX-3 Pro", "0x1015": "ConnectX-4 Lx", "0x1017": "ConnectX-5", "0x1019": "ConnectX-5 Ex",
    "0x101b": "ConnectX-6", "0x101d": "ConnectX-6 Dx", "0x101f": "ConnectX-6 Lx", "0x1021": "ConnectX-7",
}
VENDORS = {"0xbdbd": "Blackmagic", "0xf1d0": "AJA", "0x15b3": "NVIDIA ConnectX", "0x8086": "Intel"}


def _short(model):
    """The model read by the interface inventory, without its boilerplate."""
    m = re.sub(r"\s+revision\s+\S+$", "", (model or "").strip())
    m = re.sub(r"^Ethernet (Network |Controller )?Adapter\s+", "Intel ", m)
    return re.sub(r"\s+Adapter$", "", m).strip()


def describe(machine, ifaces=None):
    """`machine` (agent snapshot) → [{kind, label, ports, driver_missing}], one entry per card;
    None when the agent does not report cards (older than 0.32.10: « not known », not « none »).

    `ifaces` (rows of `node_interfaces`: pci, role, model) says what a card IS USED FOR here, which
    its vendor does not: the 2110 engine runs on a ConnectX on some nodes. A card whose port has
    the `media2110` role is a 2110 card, `rdma` an RDMA card; the model the interface inventory read
    names it more precisely than the ID table."""
    machine = machine or {}
    use = {}
    for r in ifaces or []:
        slot = (r.get("pci") or "").rsplit(".", 1)[0]
        if slot:
            u = use.setdefault(slot, {"roles": set(), "model": None})
            u["roles"].add(r.get("role"))
            u["model"] = u["model"] or (r.get("model") or None)
    cards = machine.get("cards")
    if cards is None:
        return None
    out = []
    decklink = machine.get("decklink")
    blackmagic = [c for c in cards if c.get("vendor") == "0xbdbd"]
    if blackmagic and decklink:
        # Models known: one entry per model the tool lists (the tool does not give the PCI slot).
        out += [{"kind": "sdi", "label": d.get("model") or "DeckLink", "ports": [], "driver_missing": False}
                for d in decklink]
    else:
        out += [{"kind": "sdi", "label": "Blackmagic", "ports": [], "driver_missing": not c.get("driver")}
                for c in blackmagic]
    for c in cards:
        v, d = c.get("vendor"), c.get("device")
        if v == "0xbdbd":
            continue
        u = use.get(c.get("pci")) or {"roles": set(), "model": None}
        kind = "nic2110" if "media2110" in u["roles"] else "rdma" if "rdma" in u["roles"] else c.get("kind")
        if u["model"]:
            label = _short(u["model"])
        elif v == "0x8086" and c.get("kind") == "nic2110":
            label = E810.get(d) or "Intel E810 (%s)" % d
        elif v == "0x15b3":
            label = CONNECTX.get(d) or "ConnectX (%s)" % d
        else:
            label = "%s (%s)" % (VENDORS.get(v, v), d)
        out.append({"kind": kind, "label": label, "ports": c.get("ports") or [],
                    "driver_missing": not c.get("driver")})
    return out
