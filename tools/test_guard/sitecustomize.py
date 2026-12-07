# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Process-wide guard installed by tools/run_tests.py in EVERY Python process of a test run.

Why a `sitecustomize`: `database.connect_guarded` only engages when the process was started
from a file of `tests/`. A child spawned with `python -c "..."` or `python -m ...` has
`sys.argv[0] == "-c"`, is not "under tests" for that guard, and gets the production database
read-write. This module is found through PYTHONPATH, so it is imported by the interpreter
itself, before any user code, in the test AND in every Python child that inherits the
environment - whatever its argv.

What it does: an audit hook refuses any `sqlite3.connect` that would open a production
database for WRITING (anything but a `file:...?mode=ro` / `immutable=1` URI), records the
attempt in the file named by BOBI_TEST_LEAK_LOG, and raises. The runner fails the test that
left a line there, even if the code under test swallowed the exception.

Limits, stated: a child started with `-I`, `-S`, `-E`, or with an `env=` that drops
PYTHONPATH, does not load this module; a non-Python child (the sqlite3 CLI) is not covered.
"""
import os
import sys

_PROD = os.environ.get("BOBI_TEST_PROD_DB") or ""
_LEAK_LOG = os.environ.get("BOBI_TEST_LEAK_LOG") or ""
_HERE = os.path.dirname(os.path.realpath(__file__))


def _install():
    prod = os.path.realpath(_PROD)
    prod_dir = os.path.dirname(prod)
    # The media registry lives next to the main database (app/media_registry.py).
    names = {os.path.basename(prod), "db_medias.db"}

    def _target(database):
        """(path, read_only) of a sqlite3.connect() first argument."""
        if isinstance(database, bytes):
            database = os.fsdecode(database)
        elif not isinstance(database, str):
            try:
                database = os.fspath(database)
            except TypeError:
                return None, False
        if database.startswith("file:"):
            rest = database[5:]
            path, _, query = rest.partition("?")
            if path.startswith("//"):                   # file://host/path - host is empty or localhost
                path = "/" + path[2:].partition("/")[2]
            params = query.split("&") if query else []
            return path, ("mode=ro" in params or "immutable=1" in params)
        return database, False

    def _hook(event, args):
        if event != "sqlite3.connect" or not args:
            return
        path, read_only = _target(args[0])
        if not path or path == ":memory:" or read_only:
            return
        real = os.path.realpath(path)
        if os.path.dirname(real) != prod_dir or os.path.basename(real) not in names:
            return
        line = "pid=%d argv=%r opened %s for WRITING" % (os.getpid(), sys.argv[:3], real)
        if _LEAK_LOG:
            try:
                with open(_LEAK_LOG, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
        raise PermissionError("test run: production database refused for writing (%s); point "
                              "config.DB_PATH and database.DB_PATH at a temporary file before "
                              "the first access" % real)

    sys.addaudithook(_hook)


def _chain():
    """Run the sitecustomize this one shadows (distribution hook), if any."""
    try:
        from importlib.machinery import PathFinder
        others = [p for p in sys.path if p and os.path.realpath(p) != _HERE]
        spec = PathFinder.find_spec("sitecustomize", others)
        if spec and spec.loader and os.path.realpath(spec.origin or "") != os.path.realpath(__file__):
            import importlib.util
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
    except Exception:
        pass


if _PROD:
    _install()
_chain()
