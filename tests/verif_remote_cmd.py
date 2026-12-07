#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# Values typed in a form (interface name, VLAN, NTP servers, image, mount) or reported by a
# machine end up in command lines, scripts and units run as root on a node. `app/remote_cmd.py`
# is the one place that says what such a value may look like and how a command line is built.
#
# Two layers are checked separately, because either one alone hides the absence of the other:
#   1. the value is refused where it enters, so nothing is run or stored;
#   2. with the validator DISABLED, the command line still reads the value as one word.
# Where the value is written into a script (a file the node runs later), only layer 1 exists:
# the script itself is then evaluated to show that a refused value never made it there.
#
# The verdict is not a pattern search: every captured command is EVALUATED by /bin/sh in a
# throwaway directory, external programs replaced by recording functions, as an unprivileged
# user when the suite runs as root. A value read as shell syntax creates a marker file.
#
#   $ ./venv/bin/python tests/verif_remote_cmd.py
import os
import pwd
import shlex
import subprocess
import sys
import warnings

warnings.filterwarnings("ignore")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ── HERMETIC: throwaway database, never the production one ──────────────────────────────────
import tempfile                                                      # noqa: E402
TMP = tempfile.mkdtemp(prefix="verif_remote_cmd_")
from app import config, database, media_registry                     # noqa: E402
config.DB_PATH = database.DB_PATH = os.path.join(TMP, "principale.db")
media_registry.MEDIA_DB_PATH = os.path.join(TMP, "db_medias.db")
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import remote_cmd as rc                                     # noqa: E402
from app import node_driver, host_ops                                # noqa: E402

failures, passes = [], []


def check(title, condition, why=""):
    (passes if condition else failures).append(title)
    print("  %-5s %s" % ("OK" if condition else "FAIL", title))
    if not condition and why:
        print("        -> %s" % why)


# ── The sandbox shell ───────────────────────────────────────────────────────────────────────
SANDBOX = os.path.join(TMP, "sandbox")
os.mkdir(SANDBOX)
os.chmod(TMP, 0o755)
os.chmod(SANDBOX, 0o777)
MARK = os.path.join(SANDBOX, "INJECTED")
CALLS = os.path.join(SANDBOX, "calls")
REAL_RUN = subprocess.run
# Programs a captured command may name: each becomes a function that records its name and its
# argument count, and does nothing. `touch` stays real: it is all a payload ever carries.
SHADOWED = ("cat rm mkdir python3 od stat docker ethtool devlink chronyc systemctl sleep ip "
            "modprobe chmod sh base64 basename readlink tail wc grep cp bridge").split()
UNPRIVILEGED = {}
if os.geteuid() == 0:                        # never let a command under test act as root
    _pw = pwd.getpwnam("nobody")
    UNPRIVILEGED = {"user": _pw.pw_uid, "group": _pw.pw_gid, "extra_groups": []}
PREAMBLE = "".join('%s() { echo "%s $#" >> %s; }\n' % (p, p, shlex.quote(CALLS)) for p in SHADOWED)

T = "touch %s" % MARK
PAYLOADS = {
    "quote":        "x'; %s; '" % T,
    "dquote":       'x"; %s; "' % T,
    "semicolon":    "x; %s; " % T,
    "substitution": "$(%s)" % T,
    "quote+subst":  "x'$(%s)'" % T,
    "backtick":     "`%s`" % T,
    "newline":      "x\n%s\n" % T,
    "no blank":     "x';touch${IFS}%s;'" % MARK,
    "and":          "x&&%s&&true" % T,
    "pipe":         "x|%s" % T,
}


def evaluate(text, stdin=None):
    """Let a real shell read `text`. → (escaped, recorded calls, stdout)."""
    for f in os.listdir(SANDBOX):
        os.remove(os.path.join(SANDBOX, f))
    kw = UNPRIVILEGED
    r = REAL_RUN(["/bin/sh", "-c", PREAMBLE + text + "\n"], cwd=SANDBOX, timeout=20,
                 env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, input=stdin, **kw)
    escaped = any(f.startswith("INJECTED") for f in os.listdir(SANDBOX))
    calls = open(CALLS).read().split("\n")[:-1] if os.path.exists(CALLS) else []
    return escaped, calls, r.stdout


def first_escape(texts):
    """First of `texts` that a shell reads as more than what was meant, or None."""
    for t in texts:
        if evaluate(t)[0]:
            return t
    return None


class Stop(BaseException):
    """Raised by the fake node to end a route once the command under test has been captured."""


commands = []
stop_on = []


def fake_host_exec(node, cmd, input_data=None, timeout=300):
    commands.append(cmd)
    if any(s in cmd for s in stop_on):
        raise Stop()
    return (0, "", "")


def fake_ssh_run(host, cmd, input_data=None, timeout=300):
    return fake_host_exec(None, cmd)


node_driver.host_exec = fake_host_exec
node_driver._call = lambda *a, **k: (False, "offline test")
host_ops.ssh_run = host_ops._ssh = fake_ssh_run


def run(fn, *args, **kwargs):
    """Calls `fn`. → (result or None, commands that reached a node). A refusal by exception is fine."""
    del commands[:]
    try:
        res = fn(*args, **kwargs)
    except (Exception, Stop):
        res = None
    return res, list(commands)


class disabled:
    """Layer 1 switched off: the named validators accept anything."""
    def __init__(self, *names):
        self.names = names

    def __enter__(self):
        self.saved = {n: getattr(rc, n) for n in self.names}
        for n in self.names:
            setattr(rc, n, lambda v: v)

    def __exit__(self, *exc):
        for n, f in self.saved.items():
            setattr(rc, n, f)


print("Values on a node's command line: validators, builder, and the sites that use them\n")

# ── 0. The harness itself: a broken-out payload must be SEEN ────────────────────────────────
escaped, _, _ = evaluate("cat '/x/%s'" % PAYLOADS["quote"])
check("harness: an unquoted payload is detected", escaped,
      "the shell evaluation does not see an escape: no verdict below means anything")
escaped, calls, _ = evaluate("cat %s" % shlex.quote("/x/" + PAYLOADS["quote"]))
check("harness: a quoted payload is not flagged, and the call is recorded",
      not escaped and calls == ["cat 1"], "calls %r" % calls)

# ── 1. Validators: what is in use passes, in canonical form ─────────────────────────────────
print("\n1. validators")
ACCEPT = [
    (rc.safe_ipv4, "192.0.2.10", "192.0.2.10"),
    (rc.safe_ip, "2001:DB8::1", "2001:db8::1"),
    (rc.safe_ip, "192.0.2.10", "192.0.2.10"),
    (rc.safe_port, "5004", 5004), (rc.safe_port, 65535, 65535),
    (rc.safe_uuid, "0F1E2D3C-4B5A-4978-8695-A4B3C2D1E0F9", "0f1e2d3c-4b5a-4978-8695-a4b3c2d1e0f9"),
    (rc.safe_iface, "ens1f0np0", "ens1f0np0"), (rc.safe_iface, "bond0.100", "bond0.100"),
    (rc.safe_iface, "enp136s0d1", "enp136s0d1"), (rc.safe_iface, "bobi-shim", "bobi-shim"),
    (rc.safe_iface, "enp65s0f0np0.11", "enp65s0f0np0.11"),
    (rc.safe_vlan, "11", 11), (rc.safe_vlan, 4094, 4094),
    (rc.safe_hostname, "ntp1.example.org", "ntp1.example.org"),
    (rc.safe_host, "192.0.2.123", "192.0.2.123"), (rc.safe_host, "pool.ntp.org", "pool.ntp.org"),
    (rc.safe_version, "0.41.25", "0.41.25"), (rc.safe_version, "1.0.0-rc1+b2", "1.0.0-rc1+b2"),
    (rc.safe_image, "bobi-compute:0.81", "bobi-compute:0.81"),
    (rc.safe_image, "registry.example:5000/bobi/mtl:0.108.5", "registry.example:5000/bobi/mtl:0.108.5"),
    (rc.safe_image, "bobi-media@sha256:" + "a" * 64, "bobi-media@sha256:" + "a" * 64),
    (rc.safe_component, "script.py", "script.py"),
    (rc.safe_abs_path, "/dev/shm", "/dev/shm"), (rc.safe_abs_path, "/srv/mxl-media/", "/srv/mxl-media/"),
]
bad = [(f.__name__, v, f(v)) for f, v, want in ACCEPT if f(v) != want]
check("%d values in use are accepted, in canonical form" % len(ACCEPT), not bad, "%r" % bad[:3])

REJECT = {
    rc.safe_ipv4: ["192.0.2.10/24", "192.0.2", "2001:db8::1", " 192.0.2.10", None, 3232235777],
    rc.safe_ip: ["fe80::1%eth0", "192.0.2.10 ", "host", None],
    rc.safe_port: [0, 65536, -1, "80a", True, None, ""],
    rc.safe_uuid: ["0f1e2d3c4b5a49788695a4b3c2d1e0f9", "{0f1e2d3c-4b5a-4978-8695-a4b3c2d1e0f9}",
                   "0f1e2d3c-4b5a-4978-8695-a4b3c2d1e0f9\n", None],
    rc.safe_iface: ["", "-eth0", ".", "..", "eth0/1", "eth 0", "a" * 16, "eth0\n", None, 5],
    rc.safe_vlan: [0, 4095, "-1", "1.5", "0x10", True, None, ""],
    rc.safe_hostname: ["", "-a.example", "a..b", "a_b", "a.example.", "a" * 254, "a b", None],
    rc.safe_host: ["", "ntp.example.org;x", "-x", None],
    rc.safe_version: ["", "..", "../x", "1/2", "1..2", ".1", "-1", "1 2", "a" * 65, None, 1.0],
    rc.safe_image: ["", "-v", "a b", "a;b", "a$b", "a\n", None],
    rc.safe_component: ["", ".", "..", "a/b", ".hidden", "a\\b", "a..b", None],
    rc.safe_abs_path: ["", "/", "relative", "/a/../b", "/a//b", "/a b", "/a/.b", "/a;b", None],
}
for f in (rc.safe_ipv4, rc.safe_ip, rc.safe_uuid, rc.safe_iface, rc.safe_hostname, rc.safe_host,
          rc.safe_version, rc.safe_image, rc.safe_component, rc.safe_abs_path):
    REJECT[f] = REJECT[f] + list(PAYLOADS.values())
bad = [(f.__name__, v) for f, vals in REJECT.items() for v in vals if f(v) is not None]
check("%d malformed or hostile values are refused" % sum(len(v) for v in REJECT.values()),
      not bad, "%r" % bad[:3])

# ── 2. The builder ──────────────────────────────────────────────────────────────────────────
print("\n2. quote_argv")
for name, p in PAYLOADS.items():
    escaped, calls, _ = evaluate(rc.quote_argv(["cat", "--", p, "/x/" + p]))
    check("payload as a word (%s): one call, three arguments" % name,
          not escaped and calls == ["cat 3"], "escaped=%s calls=%r" % (escaped, calls))
_, _, out = evaluate(rc.quote_argv(["printf", "%s\n", "a b", "c'd", 7]))
check("words arrive unchanged, non-strings included", out == "a b\nc'd\n7\n", "%r" % out)

# ── 3. NTP servers (app/clocks.py) ──────────────────────────────────────────────────────────
print("\n3. NTP server list")
from app import clocks                                               # noqa: E402
NID = database.db_add_node("node-a", "192.0.2.21")
database.db_update_node(NID, agent_url="http://192.0.2.21:9100")
local = []


def fake_local_run(argv, *a, **k):
    """The controller's own shell: recorded, never run (it would rewrite this machine's NTP)."""
    local.append(argv[-1] if isinstance(argv, list) else argv)
    return subprocess.CompletedProcess(argv, 0, "oui\n", "")


def apply_ntp(servers):
    del local[:]
    subprocess.run = fake_local_run
    try:
        res, cmds = run(clocks.appliquer_ntp, servers)
    finally:
        subprocess.run = REAL_RUN
    return res, cmds + [c for c in local if "command -v" not in c]


res, cmds = apply_ntp("192.0.2.123, ntp1.example.org")
lines = ["server 192.0.2.123 iburst", "server ntp1.example.org iburst"]
expected = ("mkdir -p /etc/chrony/sources.d && printf '%s\n' "
            + " ".join(shlex.quote(x) for x in lines) + " > /etc/chrony/sources.d/bobi.sources ")
check("a valid list is applied on the node and on the controller",
      len(cmds) == 2 and all(c.startswith(expected) for c in cmds), "got %r" % cmds)
check("... stored as typed", database.db_get_setting("ntp_servers") == "192.0.2.123, ntp1.example.org")
_, _, out = evaluate(rc.quote_argv(["printf", "%s\n", *lines]))
check("... and the file written holds one `server` line per entry", out == "\n".join(lines) + "\n",
      "%r" % out)
for name, p in PAYLOADS.items():
    res, cmds = apply_ntp("192.0.2.123 " + p)
    check("NTP list with a hostile entry (%s): nothing is run, nothing is stored" % name,
          cmds == [] and database.db_get_setting("ntp_servers") == "192.0.2.123, ntp1.example.org"
          and bool(res) and res[0].get("ok") is False,
          "ran %r, stored %r" % (cmds[:1], database.db_get_setting("ntp_servers")))
with disabled("safe_host", "safe_ip", "safe_hostname"):
    reached = []
    for p in PAYLOADS.values():
        reached += apply_ntp(p)[1]
    check("validator off: commands still reach the node (the layer under test is exercised)",
          len(reached) >= len(PAYLOADS), "%d commands" % len(reached))
    check("validator off: no entry is read as shell syntax", first_escape(reached) is None,
          "%r" % first_escape(reached))
database.db_set_setting("ntp_servers", "")

# ── 4. Scripts written on the node (app/container_net.py) ───────────────────────────────────
print("\n4. shim and Internet-exit scripts")
from app import container_net as cn                                  # noqa: E402
script, cmd = cn.script_shim("eno1", "192.0.2.254", "192.0.2.0/24", "192.0.2.100", "192.0.2.199")
check("a valid parent and address still give the script",
      "link eno1 type macvlan" in script and "192.0.2.254/32" in script)
script, cmd = cn.script_sortie("eno2")
check("a valid interface still gives the exit script", "IFACE=eno2\n" in script)


def script_of(fn, *args):
    try:
        return fn(*args)[0]
    except ValueError:
        return None


for name, p in PAYLOADS.items():
    produced = [s for s in (
        script_of(cn.script_shim, p, "192.0.2.254", "192.0.2.0/24", "192.0.2.100", "192.0.2.199"),
        script_of(cn.script_shim, "eno1", p, "192.0.2.0/24", "192.0.2.100", "192.0.2.199"),
        script_of(cn.script_sortie, p)) if s]
    check("hostile parent / address / interface (%s): no script is produced, or it is inert" % name,
          first_escape(produced) is None, "a produced script runs the payload")
ok, msg = cn.appliquer_shim({"id": NID}, PAYLOADS["quote"], "192.0.2.254", "192.0.2.0/24",
                            "192.0.2.100", "192.0.2.199")
check("applying a shim on a hostile parent is refused with a message, not an exception",
      ok is False and bool(msg))

# The list of container addresses is written to a file through the same command.
cn.sortie_possible = lambda node: (True, None)
cn.iface_internet = lambda node_id: "eno2"
(ok, msg), cmds = run(cn.appliquer_sortie, {"id": NID}, ["192.0.2.50", "192.0.2.51"])
check("Internet exit: the address list is written with the script",
      ok is True and len(cmds) == 1 and "\n192.0.2.50\n192.0.2.51\nBOBIIPS\n" in cmds[0], "%r" % (msg,))
hostile = ["192.0.2.50", "BOBIIPS\n%s\n: <<'BOBIIPS'" % T] + list(PAYLOADS.values())
_, cmds = run(cn.appliquer_sortie, {"id": NID}, hostile)
check("Internet exit: entries that are not addresses never reach the node",
      len(cmds) == 1 and first_escape(cmds) is None
      and cmds[0].split("<<'BOBIIPS'\n", 1)[1].startswith("192.0.2.50\nBOBIIPS\nset -e"),
      "the command carries or runs a payload")

# ── 5. Declared interfaces and images read back from the base ───────────────────────────────
print("\n5. stored values reaching a command")
from app import core_pool, placement                                 # noqa: E402


def exec_for_real(node, cmd, input_data=None, timeout=300):
    """A node that answers: the command is evaluated in the sandbox and its output returned."""
    commands.append(cmd)
    escaped, _, out = evaluate(cmd)
    seen.append(escaped)
    return (0, out, "")


seen = []
database.db_upsert_node_interface(NID, "eno1", pci="0000:02:00.0", role="unused")
node_driver.host_exec = exec_for_real
m, cmds = run(core_pool.read_nic_numa_map, database.db_get_node(NID))
check("NUMA map of declared cards: the legitimate command runs", len(cmds) == 1 and m == {},
      "map %r cmds %r" % (m, cmds))
for name, p in PAYLOADS.items():
    database.db_upsert_node_interface(NID, p, pci="0000:03:00.0", role="unused")
    database.db_upsert_node_interface(NID, "eno9", pci=p, role="unused")
del seen[:]
m, cmds = run(core_pool.read_nic_numa_map, database.db_get_node(NID))
check("NUMA map with hostile names and PCI addresses in the base: nothing escapes",
      len(cmds) == 1 and not any(seen), "the command runs a payload")
node_driver.host_exec = fake_host_exec
for name, p in PAYLOADS.items():
    database.db_delete_node_interface(NID, p)
database.db_delete_node_interface(NID, "eno9")

database.db_update_node(NID, compute_image="bobi-compute:0.81")
_, cmds = run(placement.variante_mxl, NID, True)
docker = [c for c in cmds if "docker" in c]
check("library variant probe: runs in the declared image",
      len(docker) == 1 and shlex.split(docker[0])[:8] == [
          "docker", "run", "--rm", "-v", "/tmp/_mxlvar.py:/tmp/v.py", "--entrypoint", "python3",
          "bobi-compute:0.81"], "got %r" % docker)
for name, p in PAYLOADS.items():
    database.db_update_node(NID, compute_image=p)
    _, cmds = run(placement.variante_mxl, NID, True)
    check("hostile image in the base (%s): no container is started" % name,
          not [c for c in cmds if "docker" in c], "reached the node: %r" % cmds[-1:])
with disabled("safe_image"):
    reached = []
    for p in PAYLOADS.values():
        database.db_update_node(NID, compute_image=p)
        reached += [c for c in run(placement.variante_mxl, NID, True)[1] if "docker" in c]
    check("validator off: the image is still one word of `docker run`",
          len(reached) == len(PAYLOADS) and first_escape(reached) is None,
          "%d commands, escape %r" % (len(reached), first_escape(reached)))
database.db_update_node(NID, compute_image="bobi-compute:0.81")

# ── 6. Routes that write or use those values ────────────────────────────────────────────────
print("\n6. routes")
import flask                                                         # noqa: E402
from app.routes import nodes as r_nodes, node_network as r_net       # noqa: E402
web = flask.Flask(__name__)


def call(view, *args, body=None):
    """Runs a view without its permission decorator. → (HTTP status, commands that reached a node)."""
    del commands[:]
    status = None
    with web.test_request_context(json=body or {}):
        try:
            res = view.__wrapped__(*args)
            res = res if isinstance(res, tuple) else (res, 200)
            status = res[1]
        except Stop:
            status = "reached the node"
        except Exception as e:                                       # noqa: BLE001
            status = "exception %s" % type(e).__name__
    return status, list(commands)


fields_error = getattr(r_nodes, "_node_fields_error", lambda d: None)
check("node fields: values in use are accepted",
      fields_error({"mtl_iface": "ens1f0np0", "image": "bobi-mtl:0.108.5",
                                  "compute_image": "bobi-compute:0.81", "media_image": "",
                                  "mxl_mount": "/dev/shm", "media_mount": None, "name": "x"}) is None)
for field in ("mtl_iface", "image", "compute_image", "compute_gpu_image", "media_image",
              "mxl_mount", "media_mount"):
    refused = [n for n, p in PAYLOADS.items() if fields_error({field: p})]
    status, _ = call(r_nodes.api_update_node, NID, body={field: PAYLOADS["quote"]})
    check("node field %s: hostile values are refused, and the base keeps its value" % field,
          len(refused) == len(PAYLOADS) and status == 400
          and (database.db_get_node(NID).get(field) or "") != PAYLOADS["quote"],
          "refused %d/%d, HTTP %s" % (len(refused), len(PAYLOADS), status))

database.db_update_node(NID, mtl_iface="ens1f0np0")
status, cmds = call(r_nodes.api_node_nic_queues_get, NID)
check("queue count: reads the declared card", cmds == ["ethtool -l ens1f0np0 2>&1"], "got %r" % cmds)
stop_on[:] = ["ethtool -L"]
status, cmds = call(r_nodes.api_node_nic_queues_set, NID, body={"combined": 4})
check("queue setting: applied on the declared card",
      status == "reached the node" and cmds[-1].startswith("IFACE=ens1f0np0; TARGET=4; "),
      "HTTP %s, %r" % (status, cmds[-1:]))
for name, p in PAYLOADS.items():
    database.db_update_node(NID, mtl_iface=p)                        # a row written before the check
    s1, c1 = call(r_nodes.api_node_nic_queues_get, NID)
    s2, c2 = call(r_nodes.api_node_nic_queues_set, NID, body={"combined": 4})
    check("hostile card name already in the base (%s): neither route runs anything" % name,
          (s1, c1, s2, c2) == (400, [], 400, []), "HTTP %s/%s, ran %r" % (s1, s2, (c1 + c2)[:1]))
with disabled("safe_iface"):
    reached = []
    for p in PAYLOADS.values():
        database.db_update_node(NID, mtl_iface=p)
        reached += call(r_nodes.api_node_nic_queues_get, NID)[1]
    check("validator off: the card name is still one word of `ethtool -l`",
          len(reached) == len(PAYLOADS) and first_escape(reached) is None,
          "%d commands, escape %r" % (len(reached), first_escape(reached)))
database.db_update_node(NID, mtl_iface="ens1f0np0")

# Container network: parent and VLAN are written into a script and a unit on the node.
stop_on[:] = ["bobi-vlan-", "bobi-link-"]
BODY = {"mode": database.NET_MODE_SITE, "subnet": "192.0.2.0/24", "gateway": "192.0.2.1",
        "name": "bobimacvlan", "confirme": True}
status, cmds = call(r_net.api_node_container_network_set, NID, body=dict(BODY, parent="eno1", vlan="11"))
vlan_cmds = [c for c in cmds if "bobi-vlan-eno1.11" in c]
check("container network: a valid parent and VLAN reach the node",
      status == "reached the node" and len(vlan_cmds) == 1
      and "ip link add link eno1 name eno1.11 type vlan id 11" in vlan_cmds[0],
      "HTTP %s, %r" % (status, cmds[-1:]))
for name, p in PAYLOADS.items():
    s1, c1 = call(r_net.api_node_container_network_set, NID, body=dict(BODY, parent=p, vlan="11"))
    s2, c2 = call(r_net.api_node_container_network_set, NID, body=dict(BODY, parent=p))
    s3, c3 = call(r_net.api_node_container_network_set, NID, body=dict(BODY, parent="eno1", vlan=p))
    ran = [c for c in c1 + c2 + c3 if "bobi-vlan-" in c or "bobi-link-" in c]
    check("container network, hostile parent or VLAN (%s): refused, nothing written on the node" % name,
          (s1, s2, s3) == (400, 400, 400) and first_escape(ran) is None and not ran,
          "HTTP %s/%s/%s, reached %r" % (s1, s2, s3, ran[:1]))
stop_on[:] = []

check("legacy network creation: a VLAN parent is still prepared and persisted",
      run(r_net._ensure_vlan_parent, "192.0.2.21", "eno1.100")[0] == (True, "eno1.100 prête + persistée")
      and len(commands) == 2 and "iface eno1.100 " in commands[1], "%r" % commands)
reached = []
for p in PAYLOADS.values():
    reached += run(r_net._ensure_vlan_parent, "192.0.2.21", p + ".100")[1]
    reached += run(r_net._ensure_vlan_parent, "192.0.2.21", "eno1" + p + ".100")[1]
check("legacy network creation, hostile parent: nothing is run on the node", reached == [],
      "reached: %r" % reached[:1])
stop_on[:] = ["systemctl disable --now ptp4l"]        # first thing the 2110 route asks of a node
status, _ = call(r_net.api_node_interface_set, NID, "eno4", body={"role": "unused"})
check("declaring an interface still works",
      status == 200 and any(r["ifname"] == "eno4" for r in database.db_get_node_interfaces(NID)),
      "HTTP %s" % status)
for name, p in PAYLOADS.items():
    status, _ = call(r_net.api_node_interface_set, NID, p, body={"role": "unused"})
    check("declaring an interface with a hostile name (%s): refused, not stored" % name,
          status == 400 and not any(r["ifname"] == p for r in database.db_get_node_interfaces(NID)),
          "HTTP %s" % status)
    s2, _ = call(r_net.api_node_io2110, NID, body={"mtl_iface": p})
    check("2110 card with a hostile name (%s): refused, not stored" % name,
          s2 == 400 and database.db_get_node(NID).get("mtl_iface") == "ens1f0np0", "HTTP %s" % s2)

# ── 7. Plugin folders on the node (services/audio) ──────────────────────────────────────────
print("\n7. media mount in the plugin-folder sync")
try:
    from services.audio import lv2_plugins as lv2
except ImportError:
    lv2 = None
    print("  SKIP(component): services/audio absent from this tree - section 7 not checked")
if lv2 is not None:
    node_driver.upload_file = lambda *a, **k: (False, "offline test")
    lv2.bundles = lambda: []
    _, cmds = run(lv2.sync_node, {"id": NID, "media_mount": "/srv/mxl-media"})
    check("a plain mount: state read, folders prepared",
          len(cmds) == 3 and all(shlex.split(c)[0] in ("cat", "mkdir") for c in cmds), "%r" % cmds)
    reached = []
    for p in PAYLOADS.values():
        reached += run(lv2.sync_node, {"id": NID, "media_mount": "/srv/" + p})[1]
    check("a hostile mount: every path is one word",
          len(reached) == 3 * len(PAYLOADS) and first_escape(reached) is None,
          "%d commands, escape %r" % (len(reached), first_escape(reached)))

print("\n%d passed, %d failed" % (len(passes), len(failures)))
if failures:
    print("FAILED:\n  " + "\n  ".join(failures))
    sys.exit(1)
print("OK")
