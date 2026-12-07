#!/usr/bin/env python3
"""Guard: the vfio-pci bind plan leaves a bifurcated port (ConnectX on mlx5_core) on its kernel driver.

DPDK mlx5 opens the port THROUGH mlx5_core. Binding it to vfio-pci (what the plan does for an E810)
takes the port away from DPDK, and the netdev away from ptp4l and IGMP. Seen on 2026-12-04 while
preparing a ConnectX-7 node: a media port declared pmd=dpdk would have been bound at the first
engine deployment.

The generated script is RUN with bash, every absolute path redirected into a temporary directory
(fake sysfs, fake /etc), `modprobe` stubbed. No database, no node.
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import mtl  # noqa: E402

BDF = "0000:84:00.0"
FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def run_plan(driver):
    """Run the bind plan against a fake sysfs where BDF is bound to `driver`. → (rc, out, tmp)."""
    # No node_interfaces row for this BDF: the guards only add a warning.
    mtl._iface_pour_bdf = lambda node, bdf: (None, [])
    script, _checks = mtl.vfio_bind_plan({"id": 0, "name": "test"}, BDF)
    tmp = tempfile.mkdtemp(prefix="vfio_bif_")
    sysd = os.path.join(tmp, "sys/bus/pci")
    dev = os.path.join(sysd, "devices", BDF)
    drv = os.path.join(sysd, "drivers", driver)
    os.makedirs(dev)
    os.makedirs(drv)
    os.symlink(drv, os.path.join(dev, "driver"))
    os.makedirs(os.path.join(tmp, "etc/systemd/system"))
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir)
    with open(os.path.join(bindir, "modprobe"), "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(os.path.join(bindir, "modprobe"), 0o755)
    for p in ("/sys/bus/pci", "/etc/bobi", "/etc/systemd", "/tmp/.vfio-unit.new"):
        script = script.replace(p, tmp + p)
    check(script.count(tmp) > 3 and "/etc/bobi" not in script.replace(tmp + "/etc/bobi", ""),
          "every absolute path of the script is redirected into the temporary directory")
    env = dict(os.environ, PATH=bindir + ":" + os.environ.get("PATH", ""))
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)
    return r.returncode, r.stdout, tmp, dev


print("mlx5_core port:")
rc, out, tmp, dev = run_plan("mlx5_core")
check(rc == 0, "the plan succeeds (rc=%d)" % rc)
check(mtl.VFIO_BIFURCATED_MARK in out, "it reports the bifurcated port")
check(not os.path.exists(os.path.join(dev, "driver_override")), "no driver_override written")
check(not os.path.exists(os.path.join(tmp, "etc/bobi/vfio-binds")), "nothing persisted for the boot")
ok, msg, _ = mtl._vfio_executer(lambda n, b: ("", []), {}, BDF,
                                 run=lambda s, timeout=0: (rc, out, ""))
check(ok and mtl.VFIO_BIFURCATED_MARK in msg, "the executor passes the mark on to vfio_bind_apply")

print("ice port (unchanged behaviour):")
rc, out, tmp, dev = run_plan("ice")
check(mtl.VFIO_BIFURCATED_MARK not in out, "an E810 port is not reported as bifurcated")
check(os.path.exists(os.path.join(dev, "driver_override")), "the plan goes on to bind it")

# vfio_bind_apply must not park the node's ptp4l for a bifurcated port.
parked = []
mtl._ptp4l_follow = lambda node, bdf, bound: parked.append(bound)
mtl._vfio_executer = lambda plan, node, bdf, run=None: (True, BDF + " " + mtl.VFIO_BIFURCATED_MARK, [])
mtl.vfio_bind_apply({}, BDF)
check(parked == [], "vfio_bind_apply leaves ptp4l alone on a bifurcated port")
mtl._vfio_executer = lambda plan, node, bdf, run=None: (True, BDF + " lie a vfio-pci", [])
mtl.vfio_bind_apply({}, BDF)
check(parked == [True], "and still parks it after a real vfio-pci bind")

if FAILS:
    print("\n✗ %d failure(s)" % len(FAILS))
    sys.exit(1)
print("\n✓ all green")
