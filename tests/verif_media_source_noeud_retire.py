#!/usr/bin/env python3
"""Media copy: a removed node's copies are never the source (2026-12-06).

dl360-1 was removed from the cluster with 81 copies still 'present' in the media registry. Loading
one of those media in a player picked the copy on the lowest node id — the removed one — and failed
with « nœud source ou cible sans adresse », while r620-2 held a good copy; a farm job failed the same
way ('NoneType' object has no attribute 'get'). Guard: copy_asset, the farm and storyboards take
their source on a node that exists and has an address, a farm job says so plainly and « Relancer »
re-picks it; the periodic scan marks a removed node's copies
missing (never with an empty node list)."""
import os
import sys
import tempfile

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)

TMP = tempfile.mkdtemp(prefix="verif_media_src_")
import app.database as _database                                       # noqa: E402
from app import config                                                  # noqa: E402
config.DB_PATH = _database.DB_PATH = os.path.join(TMP, "principale.db")  # jamais la base de prod
_database._tls.__dict__.pop("conn", None)
_database.init_db()
from app import media_registry as mr                                    # noqa: E402
from app import media_naming                                            # noqa: E402

mr.MEDIA_DB_PATH = os.path.join(TMP, "db_medias.db")
mr.THUMB_DIR = os.path.join(TMP, "thumbs")
mr.BACKUP_DIR = os.path.join(TMP, "backups")

ok = fail = 0


def check(cond, msg):
    global ok, fail
    ok, fail = (ok + 1, fail) if cond else (ok, fail + 1)
    print(("  ✓ " if cond else "  ✗ ") + msg)


src_node = _database.db_add_node("r620-2", "10.0.0.4")
dst_node = _database.db_add_node("dl-360-1", "10.0.0.1")
c = mr.db()                                  # node 0: never a node id, so a removed node that sorts first
c.execute("INSERT INTO media_assets(id, name, meta_json, created_at, updated_at) VALUES ('a1', 'Essai code.mp4', '{}', 'x', 'x')")
for node, path in ((0, "gone/a.mp4"), (src_node, "good/a.mp4")):
    c.execute("INSERT INTO media_files(node_id, share_id, path, asset_id, seen_at, state, kind, version) VALUES (?, 0, ?, 'a1', 'x', 'present', 'main', 'original')",
              (node, path))
c.commit()


class Picked(Exception):
    pass


def _spy(rel, aid, src_path, version=None):
    raise Picked(src_path)


real = media_naming.name_on_node
media_naming.name_on_node = _spy
print("copy_asset")
try:
    mr.copy_asset("a1", dst_node)
    picked = None
except Picked as e:
    picked = str(e)
except Exception as e:                                                   # noqa: BLE001
    picked = "error: %s" % e
check(picked == "good/a.mp4", "source = the copy on a node that exists (picked: %s)" % picked)
c.execute("UPDATE media_files SET state='missing' WHERE path='good/a.mp4'"); c.commit()
try:
    mr.copy_asset("a1", dst_node)
    err = ""
except Picked as e:
    err = "picked " + str(e)
except Exception as e:                                                   # noqa: BLE001
    err = str(e)
check("aucune copie complète" in err, "only a removed node's copy: « aucune copie complète » (%s)" % err)
media_naming.name_on_node = real

print("farm and storyboards")
c.execute("UPDATE media_files SET state='present'"); c.commit()
from app import transcode_farm, media_storyboard                        # noqa: E402
r = transcode_farm.asset_source("a1")
check(r == (src_node, "good/a.mp4"), "farm job source on a node that exists (%s)" % (r,))
for node, path in ((0, "gone/.proxies/a.mp4"), (src_node, "good/.proxies/a.mp4")):
    c.execute("INSERT INTO media_files(node_id, share_id, path, asset_id, seen_at, state, kind, version) VALUES (?, 0, ?, 'a1', 'x', 'present', 'proxy', 'original')",
              (node, path))
c.commit()
r = media_storyboard._present_proxy("a1")
check(r == (src_node, "good/.proxies/a.mp4"), "storyboard proxy on a node that exists (%s)" % (r,))
c.execute("DELETE FROM media_files WHERE kind='proxy'"); c.commit()

print("farm job whose source node left")
transcode_farm.ensure_tables()
with _database.get_db() as d:
    jid = d.execute("INSERT INTO farm_jobs(src_kind, src_node_id, src_path, job_type, params, status, src_asset, error, created_at) "
                    "VALUES ('local', 0, 'gone/a.mp4', 'video', '{}', 'failed', 'a1', 'x', 'x')").lastrowid
    d.commit()
try:
    transcode_farm._src_node(transcode_farm.get_job(jid))
    msg = ""
except RuntimeError as e:
    msg = str(e)
check("ne fait plus partie du cluster" in msg and "Relancer" in msg, "explicit error: « %s »" % msg)
transcode_farm.retry(jid)
j = transcode_farm.get_job(jid)
check((j["src_node_id"], j["src_path"], j["status"]) == (src_node, "good/a.mp4", "pending"),
      "Relancer takes the source on a node that holds the media (%s, %s, %s)" % (j["src_node_id"], j["src_path"], j["status"]))

print("library row for a player: versions here and where")
c.execute("INSERT INTO media_files(node_id, share_id, path, asset_id, seen_at, state, kind, version) VALUES (?, 0, 'h/a_h264.mp4', 'a1', 'x', 'present', 'main', 'h264')",
          (dst_node,))
c.commit()
from app.routes import media_registry_api as api                         # noqa: E402
out = [x for x in mr.list_assets() if x["id"] == "a1"]
api._annotate(out, None, node=dst_node, scope=None)
check(out and out[0].get("local_versions") == ["h264"] and out[0].get("version_nodes", {}).get("original") == ["r620-2"],
      "local_versions / version_nodes (%s, %s)" % (out and out[0].get("local_versions"), out and out[0].get("version_nodes")))
c.execute("DELETE FROM media_files WHERE path='h/a_h264.mp4'"); c.commit()

print("forget_removed_nodes / scan_all")
c.execute("UPDATE media_files SET state='present'"); c.commit()
check(mr.forget_removed_nodes([]) == 0 and c.execute("SELECT count(*) FROM media_files WHERE state='present'").fetchone()[0] == 2,
      "empty node list: nothing touched")
scanned = []
mr.scan_node = lambda nid, probe_max=0: scanned.append(nid) or {}
mr.scan_all()
states = dict(c.execute("SELECT path, state FROM media_files").fetchall())
check(states == {"gone/a.mp4": "missing", "good/a.mp4": "present"}, "scan_all: removed node's copy missing, the others kept (%s)" % states)
check(mr.forget_removed_nodes([src_node, dst_node]) == 0, "idempotent")

print("\n%d ok, %d échec(s)" % (ok, fail))
sys.exit(1 if fail else 0)
