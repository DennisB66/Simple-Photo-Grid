"""Legacy and migration code: brings the data of an earlier version up to date.

Nothing here is needed by a fresh install, and every step does nothing once its data
is converted. app.py runs the start-up steps in this order:

    upgrade_database        old tables, columns and settings (inside init_db)
    adopt_old_unsorted_album  the v0.7 "Unsorted" album becomes <unsorted>
    one_album_per_photo     photos were once in any number of albums
    organize_album_folders  albums got their own folder in originals/

Settings > Storage offers the two that need a click: moving photos left in the old
location (before PHOTO_GRID_PHOTOS), and renaming files stored under a generated name.

This module doesn't import app (which runs as __main__, so importing it would start a
second copy): whatever it needs of app is passed in.
"""

import json
import logging
import os
import re
import shutil
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)


def _plural(n, one="", many="s"):
    return one if n == 1 else many


# ---------------------------------------------------------------------- database

def upgrade_database(db):
    """Convert the tables and settings of earlier versions. Runs right after init_db
    created the current tables (CREATE TABLE IF NOT EXISTS), on the same connection."""
    _drop_old_views_tables(db)
    _add_missing_columns(db)
    migrate_album_sync(db)
    migrate_meural_modes(db)
    db.execute("DELETE FROM settings WHERE key = 'github_token'")  # tokens are no longer used


def _columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def _drop_old_views_tables(db):
    """Leftovers of a much older views feature, which used these names."""
    if "view_id" in _columns(db, "meural_gallery_items"):
        db.execute("DROP TABLE meural_gallery_items")
    for table in ("meural_views", "view_albums", "views"):
        db.execute(f"DROP TABLE IF EXISTS {table}")


def _add_missing_columns(db):
    """Columns added to tables that an earlier version already created."""
    if "folder" not in _columns(db, "albums"):  # album folders, v0.7
        db.execute("ALTER TABLE albums ADD COLUMN folder TEXT")
    if "keywords" not in _columns(db, "photos"):  # photo keywords, v0.8.2
        db.execute("ALTER TABLE photos ADD COLUMN keywords TEXT NOT NULL DEFAULT ''")
    if "keywords" in _columns(db, "albums"):  # a test build had album keywords instead
        _album_keywords_to_photos(db)
    if "on_meural" not in _columns(db, "publish_views"):
        db.execute("ALTER TABLE publish_views ADD COLUMN on_meural INTEGER NOT NULL DEFAULT 1")


def _album_keywords_to_photos(db):
    """Album keywords (a test build before v0.8.2) become keywords of each of the album's photos."""
    for album_id, album_kw in db.execute("SELECT id, keywords FROM albums WHERE keywords != ''").fetchall():
        for photo_id, photo_kw in db.execute(
                "SELECT p.id, p.keywords FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
                "WHERE pa.album_id = ?", (album_id,)).fetchall():
            merged = {}
            for k in f"{photo_kw},{album_kw}".split(","):
                k = " ".join(k.split())
                if k:
                    merged.setdefault(k.lower(), k)
            db.execute("UPDATE photos SET keywords = ? WHERE id = ?", (", ".join(merged.values()), photo_id))
    try:
        db.execute("ALTER TABLE albums DROP COLUMN keywords")
    except sqlite3.OperationalError:  # SQLite before 3.35: keep the column, emptied
        db.execute("UPDATE albums SET keywords = ''")


def migrate_meural_modes(db):
    """Up to v0.6.2 an integration switch plus a Cloud / Local choice; now two independent
    switches (meural_cloud, meural_local), with the integration on when either is."""
    have = dict(db.execute("SELECT key, value FROM settings WHERE key IN "
                           "('meural_cloud', 'meural_local', 'meural_enabled', 'meural_auth')"))
    if "meural_cloud" in have:
        return
    enabled = have.get("meural_enabled", "1" if "meural_auth" in have else "0") == "1"
    local = have.get("meural_local") == "1"
    for key, on in (("meural_cloud", enabled and not local), ("meural_local", enabled and local)):
        db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                   "SET value = excluded.value", (key, "1" if on else "0"))
    db.execute("DELETE FROM settings WHERE key = 'meural_enabled'")


def migrate_album_sync(db):
    """Up to v0.5 each album synced on its own. Each synced album becomes a view holding
    just that album, keeping its Meural playlist, frames and last result."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "meural_albums" not in tables:
        return
    db.row_factory = sqlite3.Row
    mapping = {}
    for r in db.execute("SELECT m.*, a.title, a.created_at FROM meural_albums m "
                        "JOIN albums a ON a.id = m.album_id ORDER BY a.title").fetchall():
        cur = db.execute(
            "INSERT INTO publish_views (title, created_at, gallery_id, gallery_name, devices, "
            "include_drafts, last_sync, last_result, last_ok) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (r["title"], r["created_at"], r["gallery_id"], r["gallery_name"], r["devices"],
             r["include_drafts"], r["last_sync"], r["last_result"], r["last_ok"]))
        mapping[r["album_id"]] = cur.lastrowid
        db.execute("INSERT INTO publish_view_albums (view_id, album_id) VALUES (?, ?)",
                   (cur.lastrowid, r["album_id"]))
    if "meural_gallery_items" in tables:
        for r in db.execute("SELECT album_id, item_id FROM meural_gallery_items").fetchall():
            if r["album_id"] in mapping:
                db.execute("INSERT OR IGNORE INTO meural_view_items (view_id, item_id) "
                           "VALUES (?, ?)", (mapping[r["album_id"]], r["item_id"]))
    row = db.execute("SELECT value FROM settings WHERE key = 'meural_cleared'").fetchone()
    if row:  # Undo of "Remove all photos from Canvas" puts the frames back on the views
        saved = json.loads(row["value"])
        old = saved.pop("album_devices", {})
        saved["view_devices"] = {str(mapping[int(a)]): d for a, d in old.items()
                                 if int(a) in mapping}
        db.execute("UPDATE settings SET value = ? WHERE key = 'meural_cleared'",
                   (json.dumps(saved),))
    db.execute("DROP TABLE IF EXISTS meural_gallery_items")
    db.execute("DROP TABLE meural_albums")
    db.commit()
    db.row_factory = None


# ----------------------------------------------------------------------- albums

def adopt_old_unsorted_album(db, originals_dir, root_folder, title):
    """In v0.7 "Unsorted" was an ordinary album with a folder of its own. While there's
    no <unsorted> album yet, an album called "<unsorted>" or "Unsorted" becomes it: its
    photos are moved back from its folder to originals/. Returns its id, or None."""
    if db.execute("SELECT 1 FROM albums WHERE folder = ?", (root_folder,)).fetchone():
        return None
    row = db.execute("SELECT id, folder FROM albums WHERE lower(title) IN (?, 'unsorted') "
                     "ORDER BY lower(title) = ? DESC, id LIMIT 1", (title, title)).fetchone()
    if row is None:
        return None
    album_id, old = row[0], row[1]
    db.execute("UPDATE albums SET folder = ?, title = ? WHERE id = ?",
               (root_folder, title, album_id))
    if old and (originals_dir / old).is_dir():
        for f in (originals_dir / old).iterdir():
            if f.is_file() and not (originals_dir / f.name).exists():
                try:
                    shutil.move(str(f), str(originals_dir / f.name))
                except OSError as e:
                    log.warning("Could not move %s back: %s", f, e)
        try:
            (originals_dir / old).rmdir()
        except OSError:
            pass
    db.commit()
    return album_id


def one_album_per_photo(db, unsorted_id):
    """Photos were once in any number of albums; now each is in exactly one. Keep the
    first album of photos that were in several, and put photos without an album into
    <unsorted> (`unsorted_id`). The unique index enforcing it can only be made after."""
    db.execute("DELETE FROM photo_albums WHERE rowid NOT IN "
               "(SELECT MIN(rowid) FROM photo_albums GROUP BY photo_id)")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_photo_albums_photo "
               "ON photo_albums(photo_id)")
    loose = [r[0] for r in db.execute(
        "SELECT id FROM photos WHERE id NOT IN (SELECT photo_id FROM photo_albums)")]
    if loose:
        db.executemany("INSERT INTO photo_albums (photo_id, album_id) VALUES (?, ?)",
                       [(pid, unsorted_id) for pid in loose])
    db.commit()


def organize_album_folders(db, originals_dir, free_folder_name):
    """Before v0.7 all photos were straight in originals/. Give every album a folder and
    move each photo still straight in originals/ into its album's folder (not those of
    <unsorted>, whose place that is). A photo that can't be moved stays where it is.
    `free_folder_name(db, title, album_id)` is app's folder naming."""
    for a in db.execute("SELECT id, title FROM albums WHERE folder IS NULL ORDER BY id").fetchall():
        db.execute("UPDATE albums SET folder = ? WHERE id = ?",
                   (free_folder_name(db, a["title"], a["id"]), a["id"]))
        db.commit()
    for a in db.execute("SELECT folder FROM albums").fetchall():
        try:
            (originals_dir / a["folder"]).mkdir(exist_ok=True)
        except OSError as e:
            log.warning("Could not create %s: %s", a["folder"], e)
    rows = db.execute("SELECT p.filename, a.folder FROM photos p "
                      "JOIN photo_albums pa ON pa.photo_id = p.id "
                      "JOIN albums a ON a.id = pa.album_id").fetchall()
    moved = 0
    for r in rows:
        src, dest = originals_dir / r["filename"], originals_dir / r["folder"] / r["filename"]
        if src.is_file() and not dest.exists():
            try:
                shutil.move(str(src), str(dest))
                moved += 1
            except OSError as e:
                log.warning("Could not move %s into %s: %s", r["filename"], r["folder"], e)
    if moved:
        print(f"Moved {moved} photo{_plural(moved)} into album folders.")


# ------------------------------------------------------------ old photo location
# Before PHOTO_GRID_PHOTOS the photo files were always in the data folder.

def old_dirs(data_dir):
    """(originals, thumbs) of the old location."""
    return data_dir / "originals", data_dir / "thumbs"


def photos_left_behind(data_dir, photos_dir):
    """Photo files still in the old location after PHOTO_GRID_PHOTOS was set."""
    old_originals, _ = old_dirs(data_dir)
    if photos_dir.resolve() == data_dir.resolve() or not old_originals.is_dir():
        return []
    return [f for f in old_originals.rglob("*") if f.is_file() and not f.name.startswith(".")]


STORAGE_MOVE = {"running": False, "done": 0, "total": 0, "error": None, "finished": None}


def move_old_photos(data_dir, photos_dir, organize):
    """Move originals and thumbnails from the old location (data_dir) to photos_dir, then
    call `organize()` to put them in their album folders. Runs in a thread; its progress
    is in STORAGE_MOVE. Files that already exist at the destination are left in place
    (not overwritten)."""
    STORAGE_MOVE.update(running=True, done=0, error=None, finished=None)
    old_originals, old_thumbs = old_dirs(data_dir)
    try:
        jobs = [(f, photos_dir / "originals" / f.relative_to(old_originals))
                for f in photos_left_behind(data_dir, photos_dir)]
        if old_thumbs.is_dir():
            jobs += [(f, photos_dir / "thumbs" / f.name) for f in old_thumbs.iterdir()
                     if f.is_file() and not f.name.startswith(".")]
        STORAGE_MOVE["total"] = len(jobs)
        skipped = 0
        for src, dest in jobs:
            if dest.exists():
                skipped += 1  # never overwrite; the old copy stays for you to check
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
            STORAGE_MOVE["done"] += 1
        organize()
        moved = len(jobs) - skipped
        STORAGE_MOVE["finished"] = (
            f"Moved {moved} file{_plural(moved)}"
            + (f"; {skipped} {_plural(skipped, 'file', 'files')} already existed in the new "
               f"location, so the old {_plural(skipped, 'copy was', 'copies were')} left in "
               "place" if skipped else "") + ".")
    except OSError as e:
        STORAGE_MOVE["error"] = str(e)
    finally:
        STORAGE_MOVE["running"] = False


# --------------------------------------------------------------- generated names

GENERATED_NAME = re.compile(r"^[0-9a-f]{32}$")  # how uploads were named in earlier versions


def photos_with_generated_names(db):
    """Photos still stored under a generated name, that have an original name to use."""
    return [r for r in db.execute("SELECT id, filename, original_name FROM photos ORDER BY id")
            if GENERATED_NAME.match(Path(r["filename"]).stem) and (r["original_name"] or "").strip()]


def rename_to_original_names(db, *, thumbs_dir, formats, photo_file, clean_filename,
                             photo_named, thumb_name, make_thumbnail):
    """Give photos stored under a generated name their original filename (the file and
    its thumbnail). Never overwrites; a photo whose file is missing is left as it is.
    A photo whose original name another photo already has keeps its name too, since
    renaming it would overwrite that one. Returns (renamed, missing, taken).
    `formats` maps image format to extension; the rest are app's helpers of those names."""
    fmt_of = {ext: fmt for fmt, ext in formats.items()}
    renamed = skipped = taken = 0
    for r in photos_with_generated_names(db):
        old = r["filename"]
        fmt = fmt_of.get(Path(old).suffix.lower())
        src = photo_file(r, db)
        if fmt is None or not src.is_file():
            skipped += 1
            continue
        stem, ext = clean_filename(r["original_name"], fmt)
        new = stem + ext
        if photo_named(db, stem, besides=old) is not None or (src.parent / new).exists() \
                or (thumbs_dir / thumb_name(new)).exists():
            taken += 1  # another photo has that name: renaming would overwrite it
            continue
        try:
            os.rename(src, src.parent / new)
        except OSError as e:
            log.warning("Could not rename %s: %s", old, e)
            skipped += 1
            continue
        thumb_old, thumb_new = thumbs_dir / thumb_name(old), thumbs_dir / thumb_name(new)
        if thumb_old.is_file() and not thumb_new.exists():
            try:
                os.rename(thumb_old, thumb_new)
            except OSError as e:  # the photo still works; its thumbnail is made again below
                log.warning("Could not rename %s: %s", thumb_old, e)
        db.execute("UPDATE photos SET filename = ? WHERE id = ?", (new, r["id"]))
        db.commit()
        if not thumb_new.is_file():
            make_thumbnail(src.parent / new, thumb_new)
        renamed += 1
    return renamed, skipped, taken
