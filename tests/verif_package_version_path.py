#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
#
# The `version` of a plugin or service package becomes a directory name (`versions/<version>/`)
# that the registry creates, replaces, reads and promotes. It comes from a manifest inside an
# imported archive, from a request, or from a stored configuration: it must never name
# anything but ONE folder under `versions/`.
#
# Checked on both registries (app/plugins.py, app/core_plugins.py), at each of the two points:
#   1. the manifest is refused at validation, with a message that names the version;
#   2. every function that builds the path refuses on its own, whatever reaches it — an
#      already-installed manifest never went through today's validation.
#
# Everything happens in a throwaway tree: PLUGINS_DIR and SERVICES_DIR are redirected BEFORE
# any call, and the test stops if they are not. The "victim" folders it watches live there too.
#
#   $ ./venv/bin/python tests/verif_package_version_path.py
import glob
import json
import logging
import os
import sys
import warnings

warnings.filterwarnings("ignore")
logging.disable(logging.CRITICAL)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ── HERMETIC: throwaway database and throwaway component trees ──────────────────────────────
import tempfile                                                      # noqa: E402
TMP = os.path.realpath(tempfile.mkdtemp(prefix="verif_package_version_"))
from app import config, database, media_registry                     # noqa: E402
config.DB_PATH = database.DB_PATH = os.path.join(TMP, "principale.db")
media_registry.MEDIA_DB_PATH = os.path.join(TMP, "db_medias.db")
database._tls.__dict__.pop("conn", None)
database.init_db()

from app import plugins, core_plugins, remote_cmd as rc              # noqa: E402

REAL_PLUGINS, REAL_SERVICES = plugins.PLUGINS_DIR, core_plugins.SERVICES_DIR
plugins.PLUGINS_DIR = os.path.join(TMP, "plugins")
core_plugins.SERVICES_DIR = os.path.join(TMP, "services")
for d in (plugins.PLUGINS_DIR, core_plugins.SERVICES_DIR):
    os.makedirs(d)
    if not os.path.realpath(d).startswith(TMP + os.sep):
        sys.exit("component tree not redirected: refusing to run")
plugins.reload()
core_plugins.reload = lambda: None          # a temp service is not importable: nothing to rescan

failures, passes = [], []


def check(title, condition, why=""):
    (passes if condition else failures).append(title)
    print("  %-5s %s" % ("OK" if condition else "FAIL", title))
    if not condition and why:
        print("        -> %s" % why)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def tree(top):
    """{relative path: content} of every file under `top` — what a folder IS, to compare."""
    out = {}
    for dp, _, files in os.walk(top):
        for fn in files:
            p = os.path.join(dp, fn)
            with open(p, encoding="utf-8", errors="replace") as f:
                out[os.path.relpath(p, top)] = f.read()
    return out


def snapshot():
    """The whole throwaway tree except the package sources and the database."""
    return {k: v for k, v in tree(TMP).items()
            if not k.startswith(("src" + os.sep, "principale.db", "db_medias"))}


n_pkg = [0]


def plugin_pkg(version, type_="banc"):
    n_pkg[0] += 1
    d = os.path.join(TMP, "src", "p%d" % n_pkg[0])
    write(os.path.join(d, "plugin.json"), json.dumps(
        {"type": type_, "label": "Banc", "version": version, "script_template": "script.py"}))
    write(os.path.join(d, "script.py"), "# {config} {hostname} {plugin_version} PACKAGE\n")
    return d


def service_pkg(version, id_="banc"):
    n_pkg[0] += 1
    d = os.path.join(TMP, "src", "s%d" % n_pkg[0])
    write(os.path.join(d, "manifest.json"), json.dumps(
        {"id": id_, "label": "Banc", "version": version, "nav_tab": "protocoles",
         "tab_template": "banc/settings_tab.html", "settings_keys": {}}))
    write(os.path.join(d, "__init__.py"), "# PACKAGE\n")
    return d


def refused(fn, *args, **kwargs):
    """Calls `fn`; True if it refused by ValueError. Anything else is reported by the caller's
    snapshot comparison."""
    try:
        fn(*args, **kwargs)
    except ValueError:
        return True
    except Exception:                                                # noqa: BLE001
        return False
    return False


# From `<component>/versions/`, these leave the folder; the first two land on the victims below.
# The absolute one stays inside the throwaway tree too: nothing here may name a real path.
ESCAPES = ["../../victim", "../../../outside", "..", "../x", "1.0/../../victim",
           os.path.join(TMP, "outside"), "1.0.0/", "./1.0.0", "a\\b"]
MALFORMED = ["", " 1.0", "1.0\n", "1 0", "-1.0", ".1", None, 5, ["1.0"]]

print("Package version used as a directory name: plugins and services\n")

# ── 0. Versions in use keep working ─────────────────────────────────────────────────────────
in_use = set()
for p in (glob.glob(os.path.join(REAL_PLUGINS, "*", "plugin.json"))
          + glob.glob(os.path.join(REAL_PLUGINS, "*", "versions", "*", "plugin.json"))
          + glob.glob(os.path.join(REAL_SERVICES, "*", "manifest.json"))
          + glob.glob(os.path.join(REAL_SERVICES, "*", "versions", "*", "manifest.json"))):
    try:
        with open(p, encoding="utf-8") as f:
            in_use.add(json.load(f).get("version"))
    except (ValueError, OSError):
        pass
in_use |= {os.path.basename(os.path.dirname(p)) for p in
           glob.glob(os.path.join(REAL_PLUGINS, "*", "versions", "*", "")) +
           glob.glob(os.path.join(REAL_SERVICES, "*", "versions", "*", ""))}
bad = sorted(str(v) for v in in_use if rc.safe_version(v) is None)
check("every version present in this tree (%d) is accepted" % len(in_use), in_use and not bad,
      "refused: %r" % bad[:5])

# ── 1. Plugins ──────────────────────────────────────────────────────────────────────────────
print("\n1. plugins")
PDIR = os.path.join(plugins.PLUGINS_DIR, "banc")
plugins.install_package(plugin_pkg("1.0.0"), activate=True)
plugins.install_package(plugin_pkg("0.9.0"), activate=False)
check("a plain package installs, a second version is archived, both are listed",
      plugins.versions("banc") == ["1.0.0", "0.9.0"]
      and os.path.isfile(os.path.join(PDIR, "versions", "0.9.0", "script.py")),
      "versions %r" % plugins.versions("banc"))
plugins.activate_version("banc", "0.9.0")
check("an archived version is promoted, the previous one archived",
      plugins.get("banc")["version"] == "0.9.0" and plugins.versions("banc") == ["0.9.0", "1.0.0"],
      "versions %r" % plugins.versions("banc"))

write(os.path.join(plugins.PLUGINS_DIR, "victim", "script.py"), "VICTIM\n")
write(os.path.join(plugins.PLUGINS_DIR, "victim", "plugin.json"), "VICTIM\n")
write(os.path.join(TMP, "outside", "keep.txt"), "OUTSIDE\n")

for v in ESCAPES + MALFORMED:
    man, err = plugins.validate_package(plugin_pkg(v))
    check("manifest version %r: refused at validation, by name" % (v,),
          man is None and "version" in (err or ""), "got (%r, %r)" % (bool(man), err))

before = snapshot()
for v in ESCAPES + MALFORMED:
    for activate in (False, True):
        ok = refused(plugins.install_package, plugin_pkg(v), activate=activate)
        check("install (activate=%s) with version %r: refused, tree untouched" % (activate, v),
              ok and snapshot() == before, "refused=%s, changed: %r" % (
                  ok, sorted(set(snapshot().items()) ^ set(before.items()))[:2]))
        before = snapshot()

for v in ESCAPES + [m for m in MALFORMED if m]:
    ok = refused(plugins.activate_version, "banc", v)
    check("activate version %r: refused, tree untouched" % (v,), ok and snapshot() == before,
          "refused=%s, changed: %r" % (ok, sorted(set(snapshot().items()) ^ set(before.items()))[:2]))
    before = snapshot()
    reads = (plugins._script_path("banc", v), plugins.version_core_min("banc", v),
             plugins.ui_asset_path("banc", "panel", v), plugins.ensure_version("banc", v))
    check("... and nothing is read or rebuilt under that name",
          reads[0] is None and not reads[3] and snapshot() == before, "got %r" % (reads,))

# A manifest ALREADY installed never went through today's validation: the archive step taken
# when another version replaces it must refuse on its own.
write(os.path.join(plugins.PLUGINS_DIR, "ancien", "plugin.json"), json.dumps(
    {"type": "ancien", "label": "Ancien", "version": "../../victim", "script_template": "script.py"}))
write(os.path.join(plugins.PLUGINS_DIR, "ancien", "script.py"), "# {config} {hostname} {plugin_version} OLD\n")
plugins.reload()
before = snapshot()
ok = refused(plugins.install_package, plugin_pkg("2.0.0", "ancien"), activate=True)
check("replacing an installed plugin whose own version leaves `versions/`: refused, tree untouched",
      ok and snapshot() == before,
      "refused=%s, changed: %r" % (ok, sorted(set(snapshot().items()) ^ set(before.items()))[:2]))

# ── 2. Services ─────────────────────────────────────────────────────────────────────────────
print("\n2. services")
SDIR = os.path.join(core_plugins.SERVICES_DIR, "banc")
core_plugins._entry = lambda sid: ({"dir": os.path.join(core_plugins.SERVICES_DIR, sid),
                                    "manifest": json.load(open(os.path.join(
                                        core_plugins.SERVICES_DIR, sid, "manifest.json")))}
                                   if os.path.isfile(os.path.join(core_plugins.SERVICES_DIR, sid,
                                                                  "manifest.json")) else None)
core_plugins.install_package(service_pkg("1.0.0"), activate=True)
core_plugins.install_package(service_pkg("0.9.0"), activate=False)
check("a plain package installs and a second version is archived",
      os.path.isfile(os.path.join(SDIR, "manifest.json"))
      and os.path.isfile(os.path.join(SDIR, "versions", "0.9.0", "manifest.json")))
core_plugins.activate_version("banc", "0.9.0")
check("an archived version is promoted, the previous one archived",
      json.load(open(os.path.join(SDIR, "manifest.json")))["version"] == "0.9.0"
      and os.path.isfile(os.path.join(SDIR, "versions", "1.0.0", "manifest.json")))
write(os.path.join(core_plugins.SERVICES_DIR, "victim", "manifest.json"), "VICTIM\n")

for v in ESCAPES + MALFORMED:
    man, err = core_plugins.validate_package(service_pkg(v))
    check("manifest version %r: refused at validation, by name" % (v,),
          man is None and "version" in (err or ""), "got (%r, %r)" % (bool(man), err))

before = snapshot()
for v in ESCAPES + MALFORMED:
    for activate in (False, True):
        ok = refused(core_plugins.install_package, service_pkg(v), activate=activate)
        check("install (activate=%s) with version %r: refused, tree untouched" % (activate, v),
              ok and snapshot() == before, "refused=%s, changed: %r" % (
                  ok, sorted(set(snapshot().items()) ^ set(before.items()))[:2]))
        before = snapshot()
for v in ESCAPES + [m for m in MALFORMED if m]:
    ok = refused(core_plugins.activate_version, "banc", v)
    check("activate version %r: refused, tree untouched" % (v,), ok and snapshot() == before,
          "refused=%s, changed: %r" % (ok, sorted(set(snapshot().items()) ^ set(before.items()))[:2]))
    before = snapshot()

write(os.path.join(core_plugins.SERVICES_DIR, "ancien", "manifest.json"), json.dumps(
    {"id": "ancien", "label": "Ancien", "version": "../../victim", "nav_tab": "protocoles",
     "tab_template": "ancien/settings_tab.html", "settings_keys": {}}))
write(os.path.join(core_plugins.SERVICES_DIR, "ancien", "__init__.py"), "# OLD\n")
before = snapshot()
ok = refused(core_plugins.install_package, service_pkg("2.0.0", "ancien"), activate=True)
check("replacing an installed service whose own version leaves `versions/`: refused, tree untouched",
      ok and snapshot() == before,
      "refused=%s, changed: %r" % (ok, sorted(set(snapshot().items()) ^ set(before.items()))[:2]))

check("the victims are as they were written",
      tree(os.path.join(plugins.PLUGINS_DIR, "victim")) == {"script.py": "VICTIM\n", "plugin.json": "VICTIM\n"}
      and tree(os.path.join(core_plugins.SERVICES_DIR, "victim")) == {"manifest.json": "VICTIM\n"}
      and tree(os.path.join(TMP, "outside")) == {"keep.txt": "OUTSIDE\n"})

print("\n%d passed, %d failed" % (len(passes), len(failures)))
if failures:
    print("FAILED:\n  " + "\n  ".join(failures))
    sys.exit(1)
print("OK")
