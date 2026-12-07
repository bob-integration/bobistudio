"""Values and command lines sent to a shell on a node (`host_ops.ssh_run`, `node_driver.host_exec`).

Two rules, applied together:
- a value that comes from the network, a container or a form is reduced to its canonical form
  WHERE IT ENTERS (`safe_*` → the value, or None when it is not what it claims to be);
- a command line is built from a list of words WHERE IT IS BUILT (`quote_argv`), so no word can
  be read as shell syntax.

A validated value is still quoted, and a quoted value is still validated: a script written to a
file on the node and run later is not protected by the quoting of the command that wrote it.

No dependency on the rest of the application.
"""
import ipaddress
import re
import shlex
import uuid

_IFACE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}")          # IFNAMSIZ - 1
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME = re.compile(r"%s(?:\.%s)*" % (_LABEL, _LABEL))
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,63}")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,254}")
_ABS_PATH = re.compile(r"(?:/[A-Za-z0-9_][A-Za-z0-9._+-]*)+/?")


def _match(pattern, value):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def safe_ipv4(value):
    """Canonical dotted-quad of `value`, or None if it is not an IPv4 literal."""
    try:
        return str(ipaddress.IPv4Address(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def safe_ip(value):
    """Canonical form of an IPv4 or IPv6 literal (no zone, no prefix), or None."""
    try:
        return str(ipaddress.ip_address(value)) if isinstance(value, str) and "%" not in value else None
    except ValueError:
        return None


def safe_port(value):
    """`value` as an int in 1..65535, or None."""
    if isinstance(value, bool):
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def safe_uuid(value):
    """Canonical lowercase form of `value`, or None if it is not written as a plain UUID."""
    if not isinstance(value, str):
        return None
    try:
        canon = str(uuid.UUID(value))
    except ValueError:
        return None
    return canon if canon == value.lower() else None


def safe_iface(value):
    """`value` if it is a Linux interface name (`ens1f0np0`, `bond0.100`), else None."""
    return _match(_IFACE, value)


def safe_vlan(value):
    """`value` as an int in 1..4094, or None."""
    if isinstance(value, bool):
        return None
    try:
        vid = int(value)
    except (TypeError, ValueError):
        return None
    return vid if 0 < vid < 4095 and str(value).strip().isdigit() else None


def safe_hostname(value):
    """`value` if it is a DNS host name (letters, digits, hyphens, dots; 253 characters), else None."""
    return _match(_HOSTNAME, value) if isinstance(value, str) and len(value) <= 253 else None


def safe_host(value):
    """An IP literal in canonical form, or a DNS host name, or None."""
    return safe_ip(value) or safe_hostname(value)


def safe_version(value):
    """`value` if it can name a version directory (`0.41.25`, `1.0.0-rc1`), else None."""
    return None if _match(_VERSION, value) is None or ".." in value else value


def safe_image(value):
    """`value` if it is written as a Docker image reference (`registry:5000/name:tag`), else None."""
    return _match(_IMAGE, value)


def safe_component(value):
    """`value` if it is ONE path component that stays where it is joined, else None."""
    return None if _match(_COMPONENT, value) is None or ".." in value else value


def safe_abs_path(value):
    """`value` if it is an absolute path made of plain components (no `..`, no blank), else None."""
    return None if _match(_ABS_PATH, value) is None or ".." in value else value


def quote_argv(argv):
    """Command line of `argv`, every word quoted on its own."""
    return " ".join(shlex.quote(str(a)) for a in argv)
