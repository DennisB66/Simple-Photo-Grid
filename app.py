"""Simple Photo Grid - a small self-hosted server to upload photos and publish them."""

import json
import re
import os
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash

import requests

import meural
import updater

APP_VERSION = "0.5"  # bump together with the vX.Y tag on GitHub

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PHOTO_GRID_DATA", BASE_DIR / "data"))
# The photo files can live elsewhere (e.g. a NAS shared folder mounted into the
# container); the database and keys stay in DATA_DIR.
PHOTOS_DIR = Path(os.environ.get("PHOTO_GRID_PHOTOS") or DATA_DIR)
ORIGINALS_DIR = PHOTOS_DIR / "originals"
THUMBS_DIR = PHOTOS_DIR / "thumbs"
OLD_ORIGINALS_DIR = DATA_DIR / "originals"  # where photos were before PHOTO_GRID_PHOTOS
OLD_THUMBS_DIR = DATA_DIR / "thumbs"
DB_PATH = DATA_DIR / "photos.db"
SECRET_FILE = DATA_DIR / "secret.key"

ALLOWED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp"}
THUMB_SIZE = (800, 800)

for d in (DATA_DIR, ORIGINALS_DIR, THUMBS_DIR):
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        raise SystemExit(f"Can't write to {d}: {e}\nCheck the folder exists and is writable "
                         "(in Docker: that it's mounted in docker-compose.yml).")

if not SECRET_FILE.exists():
    SECRET_FILE.write_text(secrets.token_hex(32))

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_FILE.read_text().strip(),
    MAX_CONTENT_LENGTH=int(os.environ.get("PHOTO_GRID_MAX_MB", 100)) * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SITE_TITLE=os.environ.get("PHOTO_GRID_TITLE", "Simple Photo Grid"),
)

if os.environ.get("PHOTO_GRID_BEHIND_PROXY") == "1":
    # Behind a reverse proxy (e.g. Synology DSM) that serves the site on HTTPS:
    # take the scheme and host name from its X-Forwarded-* headers so absolute
    # links are right. The client address is deliberately not taken from the
    # proxy, so a forged header can't pass the localhost-only setup check.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=1)


# --------------------------------------------------------------------------- db

def connect_db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def get_db():
    if "db" not in g:
        g.db = connect_db()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(DB_PATH) as db:
        # The views feature was removed (albums remain).
        cols = [r[1] for r in db.execute("PRAGMA table_info(meural_gallery_items)")]
        if "view_id" in cols:
            db.execute("DROP TABLE meural_gallery_items")
        for table in ("meural_views", "view_albums", "views"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS photos (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                filename    TEXT NOT NULL UNIQUE,
                original_name TEXT,
                title       TEXT NOT NULL DEFAULT '',
                caption     TEXT NOT NULL DEFAULT '',
                width       INTEGER,
                height      INTEGER,
                published   INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL,
                published_at TEXT
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS albums (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                title       TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                cover_photo_id INTEGER REFERENCES photos(id) ON DELETE SET NULL,
                created_at  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS photo_albums (
                photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
                PRIMARY KEY (photo_id, album_id)
            );
            CREATE INDEX IF NOT EXISTS idx_photo_albums_album ON photo_albums(album_id);
            -- Meural Canvas sync: each synced album is one Meural playlist. meural_items
            -- has no foreign key on purpose: when a photo is deleted we still need its
            -- Meural id to remove it there.
            CREATE TABLE IF NOT EXISTS meural_albums (
                album_id    INTEGER PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE,
                gallery_id  TEXT,
                gallery_name TEXT,
                devices     TEXT NOT NULL DEFAULT '',
                include_drafts INTEGER NOT NULL DEFAULT 0,
                last_sync   TEXT,
                last_result TEXT,
                last_ok     INTEGER
            );
            CREATE TABLE IF NOT EXISTS meural_items (
                photo_id    INTEGER PRIMARY KEY,
                item_id     TEXT NOT NULL,
                meta        TEXT,
                uploaded_at TEXT
            );
            CREATE TABLE IF NOT EXISTS meural_gallery_items (
                album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
                item_id  TEXT NOT NULL,
                PRIMARY KEY (album_id, item_id)
            );
        """)


# Album queries. An album is visible to the public once it holds at least one
# published photo; its cover is the chosen cover if that one is published,
# otherwise its newest published photo.
ALBUM_SUMMARY_SQL = """
    SELECT a.*,
           COUNT(p.id) AS photo_count,
           SUM(p.published) AS published_count,
           COALESCE(
             (SELECT c.filename FROM photos c WHERE c.id = a.cover_photo_id
                AND (c.published = 1 OR :admin)),
             (SELECT q.filename FROM photos q JOIN photo_albums qa ON qa.photo_id = q.id
               WHERE qa.album_id = a.id AND (q.published = 1 OR :admin)
               ORDER BY q.published_at DESC, q.id DESC LIMIT 1)
           ) AS cover_filename
      FROM albums a
      LEFT JOIN photo_albums pa ON pa.album_id = a.id
      LEFT JOIN photos p ON p.id = pa.photo_id
     GROUP BY a.id
"""


def album_summaries(admin=False):
    """All albums. Public callers only get albums holding a published photo."""
    rows = get_db().execute(ALBUM_SUMMARY_SQL + " ORDER BY a.title COLLATE NOCASE",
                            {"admin": int(admin)}).fetchall()
    return rows if admin else [r for r in rows if r["published_count"]]


def album_from_form(field="album_id"):
    """The album id sent in a form field, if that album exists."""
    album_id = request.form.get(field, type=int)
    if album_id is None:
        return None
    row = get_db().execute("SELECT id FROM albums WHERE id = ?", (album_id,)).fetchone()
    return row["id"] if row else None


def set_photo_album(photo_id, album_id):
    """A photo is in exactly one album."""
    db = get_db()
    old = db.execute("SELECT album_id FROM photo_albums WHERE photo_id = ?", (photo_id,)).fetchone()
    if old and old["album_id"] != album_id:  # it can't stay the old album's cover
        db.execute("UPDATE albums SET cover_photo_id = NULL WHERE id = ? AND cover_photo_id = ?",
                   (old["album_id"], photo_id))
    db.execute("DELETE FROM photo_albums WHERE photo_id = ?", (photo_id,))
    db.execute("INSERT INTO photo_albums (photo_id, album_id) VALUES (?, ?)", (photo_id, album_id))


def safe_next(default):
    nxt = request.form.get("next") or request.args.get("next") or ""
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else default


def get_setting(key):
    row = get_db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key, value):
    db = get_db()
    db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    db.commit()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------------- auth

ENV_PASSWORD_HASH = (generate_password_hash(os.environ["PHOTO_GRID_PASSWORD"])
                     if os.environ.get("PHOTO_GRID_PASSWORD") else None)


def admin_password_hash():
    """Password from PHOTO_GRID_PASSWORD env var, else the one set via /setup."""
    return ENV_PASSWORD_HASH or get_setting("admin_password")


def is_admin():
    return session.get("admin") is True


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_admin():
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


@app.before_request
def check_csrf():
    if request.method == "POST":
        sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Invalid or missing CSRF token. Reload the page and try again.")


def meural_enabled():
    """Meural integration switch (Settings page). Until it's set explicitly it is
    on for installs already connected to Meural, off otherwise."""
    value = get_setting("meural_enabled")
    if value is None:
        return get_setting("meural_auth") is not None
    return value == "1"


@app.before_request
def meural_switch():
    """With the integration off, its pages are closed (login and settings are kept)."""
    endpoint = request.endpoint or ""
    if (endpoint == "admin_meural" or endpoint.startswith("meural_")) and is_admin()             and not meural_enabled():
        if request.method == "GET" and endpoint == "meural_status":
            return jsonify(running=False, log=[], error=None, job=None)
        flash("The Meural integration is switched off. Switch it on here to use it.", "error")
        return redirect(url_for("settings_meural"))


@app.context_processor
def inject_globals():
    return {"csrf_token": csrf_token, "is_admin": is_admin(),
            "site_title": app.config["SITE_TITLE"],
            "meural_on": is_admin() and meural_enabled(), "theme": site_theme(),
            "canvas_on": is_admin() and meural_enabled() and bool(get_setting("canvas_frames")
                                                                 not in (None, "[]"))}


THEMES = ("auto", "light", "dark")


def site_theme():
    value = get_setting("theme")
    return value if value in THEMES else "auto"


def is_local_request():
    return request.remote_addr in ("127.0.0.1", "::1")


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if admin_password_hash():
        return redirect(url_for("login"))
    if not is_local_request():
        abort(403, "First-time setup must be done from the machine running the server "
                   "(http://localhost), or set the PHOTO_GRID_PASSWORD environment variable.")
    if request.method == "POST":
        pw = request.form.get("password", "")
        if len(pw) < 8:
            flash("Password must be at least 8 characters.", "error")
        elif pw != request.form.get("confirm", ""):
            flash("Passwords don't match.", "error")
        else:
            set_setting("admin_password", generate_password_hash(pw))
            session.clear()
            session["admin"] = True
            flash("Admin password set. You're logged in.", "ok")
            return redirect(url_for("admin"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not admin_password_hash():
        return redirect(url_for("setup"))
    if request.method == "POST":
        if check_password_hash(admin_password_hash(), request.form.get("password", "")):
            session.clear()
            session["admin"] = True
            session.permanent = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//")
                            else url_for("admin"))
        flash("Wrong password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("index"))


# ----------------------------------------------------------------------- public

@app.route("/")
def index():
    photos = get_db().execute(
        "SELECT * FROM photos WHERE published = 1 "
        "ORDER BY published_at DESC, id DESC").fetchall()
    return render_template("index.html", photos=photos)


@app.route("/albums")
def albums():
    return render_template("albums.html", albums=album_summaries(admin=is_admin()))


@app.route("/a/<int:album_id>")
def album_page(album_id):
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        abort(404)
    photos = db.execute(
        "SELECT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
        "WHERE pa.album_id = ? AND (p.published = 1 OR ?) "
        "ORDER BY p.published_at DESC, p.id DESC", (album_id, int(is_admin()))).fetchall()
    if not photos and not is_admin():
        abort(404)  # empty or all-draft albums stay private
    return render_template("index.html", photos=photos, album=album)


@app.route("/p/<int:photo_id>")
def photo_page(photo_id):
    photo = get_photo_or_404(photo_id)
    db = get_db()
    in_albums = db.execute(
        "SELECT a.id, a.title FROM albums a JOIN photo_albums pa ON pa.album_id = a.id "
        "WHERE pa.photo_id = ? ORDER BY a.title COLLATE NOCASE", (photo_id,)).fetchall()
    prev_p = db.execute("SELECT id FROM photos WHERE published = 1 AND "
                        "(published_at > ? OR (published_at = ? AND id > ?)) "
                        "ORDER BY published_at ASC, id ASC LIMIT 1",
                        (photo["published_at"], photo["published_at"], photo_id)).fetchone()
    next_p = db.execute("SELECT id FROM photos WHERE published = 1 AND "
                        "(published_at < ? OR (published_at = ? AND id < ?)) "
                        "ORDER BY published_at DESC, id DESC LIMIT 1",
                        (photo["published_at"], photo["published_at"], photo_id)).fetchone()
    return render_template("photo.html", photo=photo, prev_p=prev_p, next_p=next_p,
                           in_albums=in_albums)


def get_photo_or_404(photo_id):
    photo = get_db().execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if photo is None or (not photo["published"] and not is_admin()):
        abort(404)
    return photo


@app.route("/img/<kind>/<name>")
def image(kind, name):
    stem = Path(name).stem
    if kind not in ("full", "thumb") or len(stem) != 32 or not all(
            c in "0123456789abcdef" for c in stem):
        abort(404)
    photo = get_db().execute("SELECT filename, published FROM photos WHERE filename LIKE ?",
                             (stem + ".%",)).fetchone()
    if photo is None or (not photo["published"] and not is_admin()):
        abort(404)
    if kind == "full":
        resp = send_from_directory(ORIGINALS_DIR, photo["filename"])
    else:
        resp = send_from_directory(THUMBS_DIR, stem + ".jpg")
    resp.headers["Cache-Control"] = ("public, max-age=86400" if photo["published"]
                                     else "private, no-store")
    return resp


# ------------------------------------------------------------------------ admin

@app.route("/admin")
@login_required
def admin():
    """Uploads and photos are managed one album at a time."""
    db = get_db()
    all_albums = album_summaries(admin=True)
    album_id = request.args.get("album", type=int)
    if album_id is None:
        if all_albums:
            return redirect(url_for("admin", album=all_albums[0]["id"]))
        return render_template("admin.html", photos=[], albums=[], album=None)
    album = next((a for a in all_albums if a["id"] == album_id), None)
    if album is None:
        abort(404)
    photos = db.execute(
        "SELECT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
        "WHERE pa.album_id = ? ORDER BY p.id DESC", (album_id,)).fetchall()
    return render_template("admin.html", photos=photos, albums=all_albums, album=album)


@app.route("/admin/albums", methods=["POST"])
@login_required
def create_album():
    title = request.form.get("title", "").strip()[:200]
    if not title:
        flash("Give the album a name.", "error")
        return redirect(safe_next(url_for("admin")))
    db = get_db()
    cur = db.execute("INSERT INTO albums (title, description, created_at) VALUES (?, ?, ?)",
                     (title, request.form.get("description", "").strip()[:2000], now()))
    db.commit()
    flash(f"Album “{title}” created. Upload photos into it below.", "ok")
    return redirect(url_for("admin", album=cur.lastrowid))


@app.route("/admin/albums/<int:album_id>", methods=["POST"])
@login_required
def update_album(album_id):
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        abort(404)
    action = request.form.get("action")
    if action == "save":
        title = request.form.get("title", "").strip()[:200]
        if not title:
            flash("Album name can't be empty.", "error")
        else:
            db.execute("UPDATE albums SET title = ?, description = ? WHERE id = ?",
                       (title, request.form.get("description", "").strip()[:2000], album_id))
            flash("Album saved.", "ok")
    elif action == "delete":
        if db.execute("SELECT 1 FROM photo_albums WHERE album_id = ?", (album_id,)).fetchone():
            flash("Only empty albums can be deleted. Move its photos to another album or "
                  "delete them first.", "error")
            return redirect(url_for("admin", album=album_id))
        link = db.execute("SELECT gallery_id FROM meural_albums WHERE album_id = ? "
                          "AND gallery_id IS NOT NULL", (album_id,)).fetchone()
        if link:  # its Meural playlist is deleted on the next sync
            drop = json.loads(get_setting("meural_drop_galleries") or "[]")
            set_setting("meural_drop_galleries", json.dumps(drop + [link["gallery_id"]]))
        db.execute("DELETE FROM albums WHERE id = ?", (album_id,))
        db.commit()
        flash(f"Album “{album['title']}” deleted.", "ok")
        return redirect(url_for("admin"))
    else:
        abort(400)
    db.commit()
    return redirect(url_for("admin", album=album_id))


def save_upload(file_storage, publish, album_id):
    """Validate an uploaded file as an image, store it and its thumbnail."""
    try:
        img = Image.open(file_storage.stream)
        img.verify()  # detects truncated/corrupt files
        file_storage.stream.seek(0)
        img = Image.open(file_storage.stream)
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise ValueError("not a valid image")
    if img.format not in ALLOWED_FORMATS:
        raise ValueError(f"unsupported format {img.format}")

    stem = uuid.uuid4().hex
    filename = stem + ALLOWED_FORMATS[img.format]
    file_storage.stream.seek(0)
    file_storage.save(ORIGINALS_DIR / filename)

    # Thumbnail: respect EXIF rotation, flatten transparency onto white.
    thumb = ImageOps.exif_transpose(img)
    width, height = thumb.size
    thumb.thumbnail(THUMB_SIZE)
    if thumb.mode not in ("RGB", "L"):
        rgba = thumb.convert("RGBA")
        thumb = Image.new("RGB", rgba.size, "white")
        thumb.paste(rgba, mask=rgba.split()[3])
    thumb.save(THUMBS_DIR / (stem + ".jpg"), "JPEG", quality=85, optimize=True)

    title = Path(file_storage.filename or "").stem.replace("_", " ").replace("-", " ")[:200]
    ts = now()
    db = get_db()
    cur = db.execute(
        "INSERT INTO photos (filename, original_name, title, width, height, published, "
        "created_at, published_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (filename, file_storage.filename, title, width, height, int(publish), ts,
         ts if publish else None))
    set_photo_album(cur.lastrowid, album_id)
    db.commit()
    return cur.lastrowid


@app.route("/admin/upload", methods=["POST"])
@login_required
def upload():
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    publish = request.form.get("publish") == "1"
    album_id = album_from_form()
    if album_id is None:  # every upload goes into an album
        msg = "Open an album on the Manage page to upload into it."
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(results=[{"name": f.filename, "ok": False, "error": msg}
                                    for f in files] or [{"ok": False, "error": msg}]), 400
        flash(msg, "error")
        return redirect(safe_next(url_for("admin")))
    results = []
    for f in files:
        try:
            results.append({"name": f.filename, "ok": True,
                            "id": save_upload(f, publish, album_id)})
        except ValueError as e:
            results.append({"name": f.filename, "ok": False, "error": str(e)})
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(results=results)
    ok = sum(r["ok"] for r in results)
    flash(f"Uploaded {ok} of {len(results)} file(s).", "ok" if ok == len(results) else "error")
    for r in results:
        if not r["ok"]:
            flash(f"{r['name']}: {r['error']}", "error")
    return redirect(url_for("admin", album=album_id))


@app.route("/admin/photo/<int:photo_id>", methods=["POST"])
@login_required
def update_photo(photo_id):
    db = get_db()
    photo = db.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if photo is None:
        abort(404)
    action = request.form.get("action")
    if action in ("save", "publish", "unpublish") and "title" in request.form:
        # Keep edits made in the card even when Publish/Unpublish is clicked.
        db.execute("UPDATE photos SET title = ?, caption = ? WHERE id = ?",
                   (request.form.get("title", "")[:200],
                    request.form.get("caption", "")[:2000], photo_id))
    if action == "save":
        flash("Saved.", "ok")
    elif action == "canvas":
        frames = canvas_frames(db) if meural_enabled() else []
        if not frames:
            flash("Add your Canvas's address first, under Settings → Meural (Meural Local IP).", "error")
        else:
            try:
                jpeg = meural.prepare_jpeg(ORIGINALS_DIR / photo["filename"], meural.LOCAL_MAX_EDGE)
                shown, _, errors = meural.show_on_frames(frames, jpeg)
            except OSError as e:
                shown, errors = [], [f"Can't read the photo file: {e}"]
            if shown:
                flash(f"Showing on {', '.join(shown)}.", "ok")
            for e in errors:
                flash(e, "error")
    elif action == "move":
        target = album_from_form("move_to")
        if target is None:
            abort(400)
        set_photo_album(photo_id, target)
        title = db.execute("SELECT title FROM albums WHERE id = ?", (target,)).fetchone()["title"]
        flash(f"Moved to “{title}”.", "ok")
    elif action == "cover":
        album_id = request.form.get("album_id", type=int)
        if not db.execute("SELECT 1 FROM photo_albums WHERE photo_id = ? AND album_id = ?",
                          (photo_id, album_id)).fetchone():
            abort(400)
        db.execute("UPDATE albums SET cover_photo_id = ? WHERE id = ?", (photo_id, album_id))
        flash("Album cover set.", "ok")
    elif action == "publish":
        db.execute("UPDATE photos SET published = 1, published_at = ? WHERE id = ?",
                   (now(), photo_id))
        flash("Published.", "ok")
    elif action == "unpublish":
        db.execute("UPDATE photos SET published = 0 WHERE id = ?", (photo_id,))
        flash("Unpublished - it's now hidden from the public grid.", "ok")
    elif action == "delete":
        db.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
        db.commit()  # photo is gone from the site even if file removal fails below
        stem = Path(photo["filename"]).stem
        for path in (ORIGINALS_DIR / photo["filename"], THUMBS_DIR / (stem + ".jpg")):
            try:
                path.unlink(missing_ok=True)
            except OSError as e:  # e.g. file still open by a download on Windows
                app.logger.warning("Could not remove %s: %s", path, e)
        flash("Deleted.", "ok")
    else:
        abort(400)
    db.commit()
    back = safe_next(url_for("admin"))
    return redirect(back + f"#photo-{photo_id}" if action not in ("delete", "move") else back)


GITHUB_REPO = os.environ.get("PHOTO_GRID_GITHUB_REPO", updater.DEFAULT_REPO)
UPDATE_CHECK = {}  # last "check for updates" result


def github_token():
    return os.environ.get("PHOTO_GRID_GITHUB_TOKEN") or get_setting("github_token")


def current_version():
    return updater.installed_version(BASE_DIR, APP_VERSION)


@app.route("/admin/settings/update", methods=["POST"])
@login_required
def settings_update():
    action = request.form.get("action")
    back = redirect(url_for("settings_update_page"))
    if action == "token":
        token = request.form.get("token", "").strip()
        if request.form.get("clear") == "1":
            set_setting("github_token", "")
            flash("GitHub token removed.", "ok")
        elif token:
            set_setting("github_token", token)
            flash("GitHub token saved.", "ok")
        return back
    if action == "check":
        UPDATE_CHECK.clear()
        try:
            UPDATE_CHECK.update(updater.check(GITHUB_REPO, github_token(), current_version()))
            UPDATE_CHECK["at"] = now()
        except updater.UpdateError as e:
            flash(f"Couldn't check for updates: {e}", "error")
        return back
    if action == "install":
        tag = request.form.get("tag", "")
        if tag not in UPDATE_CHECK.get("versions", []):
            flash("Check for updates first.", "error")
            return back
        if MEURAL_SYNC.state["running"]:
            flash("A Meural sync is running. Update when it has finished.", "error")
            return back
        try:
            how = updater.install(BASE_DIR, GITHUB_REPO, tag, github_token(),
                                  DATA_DIR / "backups", log=app.logger.info)
        except (updater.UpdateError, OSError, subprocess.SubprocessError) as e:
            flash(f"Update to {tag} failed: {e}", "error")
            return back
        UPDATE_CHECK.clear()
        updater.restart_soon()
        return render_template("restarting.html", tag=tag, how=how)
    flash("Unknown update action. Reload the page and try again.", "error")
    return back


@app.route("/admin/settings")
@login_required
def admin_settings():
    return redirect(url_for("settings_appearance"))


@app.route("/admin/settings/appearance", methods=["GET", "POST"])
@login_required
def settings_appearance():
    if request.method == "POST":
        theme = request.form.get("theme")
        if theme not in THEMES:
            abort(400)
        set_setting("theme", theme)
        flash({"auto": "The site now follows each visitor's light or dark setting.",
               "light": "The site now always uses the light theme.",
               "dark": "The site now always uses the dark theme."}[theme], "ok")
        return redirect(url_for("settings_appearance"))
    return render_template("settings_appearance.html")


@app.route("/admin/settings/meural", methods=["GET", "POST"])
@login_required
def settings_meural():
    if request.method == "POST":
        was_on, on = meural_enabled(), request.form.get("meural_enabled") == "1"
        set_setting("meural_enabled", "1" if on else "0")
        if not on and CANVAS_SLIDESHOW.state["running"]:
            CANVAS_SLIDESHOW.stop()
        if on != was_on:
            flash("Meural integration switched on." if on else
                  "Meural integration switched off. Your Meural login and sync settings are kept "
                  "for when you switch it back on.", "ok")
        frames_changed = False
        if on and request.form.get("action") == "find":
            addresses = addresses_from_account()
            frames_changed = addresses is not None and update_canvas_frames(addresses)
        elif on and "addresses" in request.form:
            addresses = [a.strip() for a in re.split(r"[,\s]+", request.form["addresses"]) if a.strip()]
            if addresses != [f["address"] for f in canvas_frames(get_db())]:
                frames_changed = update_canvas_frames(addresses)
        if on == was_on and not frames_changed and not get_flashed_messages_peek():
            flash("Settings saved.", "ok")
        return redirect(url_for("settings_meural"))
    return render_template("settings_meural.html", meural_enabled=meural_enabled(),
                           meural_connected=get_setting("meural_auth") is not None,
                           meural_running=MEURAL_SYNC.state["running"],
                           account=get_setting("meural_account"), pending=meural_pending_message(),
                           frames=canvas_frames(get_db()), sync=MEURAL_SYNC.state,
                           cleared=json.loads(get_setting("meural_cleared") or "null"),
                           device_name=meural.device_name, **cloud_devices())


def cloud_devices():
    """{"devices", "device_error"}: the frames on the connected Meural account."""
    client = meural_client(get_db()) if meural_enabled() else None
    if client is None:
        return {"devices": [], "device_error": None}
    try:
        return {"devices": client.devices(), "device_error": None}
    except meural.MeuralError as e:
        return {"devices": [], "device_error": str(e)}


def meural_pending_message():
    """The question of a Meural login waiting for a verification code, if any."""
    pending = session.get("meural_pending")
    if pending and (pending not in MEURAL_PENDING or MEURAL_PENDING[pending][1] < time.time()):
        MEURAL_PENDING.pop(pending, None)
        session.pop("meural_pending", None)
        pending = None
    return MEURAL_PENDING[pending][0]["message"] if pending else None


def folder_usage(folder):
    """(file count, bytes) of a folder, 0/0 if it doesn't exist."""
    count = size = 0
    if folder.is_dir():
        for f in folder.iterdir():
            if f.is_file() and not f.name.startswith("."):
                count += 1
                size += f.stat().st_size
    return count, size


def photos_left_behind():
    """Photo files still in the old location after PHOTO_GRID_PHOTOS was set."""
    if PHOTOS_DIR.resolve() == DATA_DIR.resolve() or not OLD_ORIGINALS_DIR.is_dir():
        return []
    return [f for f in OLD_ORIGINALS_DIR.iterdir() if f.is_file() and not f.name.startswith(".")]


STORAGE_MOVE = {"running": False, "done": 0, "total": 0, "error": None, "finished": None}


def move_old_photos():
    """Move originals and thumbnails from the old location (DATA_DIR) to PHOTOS_DIR.
    Files that already exist at the destination are left in place (not overwritten)."""
    STORAGE_MOVE.update(running=True, done=0, error=None, finished=None)
    try:
        jobs = [(f, ORIGINALS_DIR / f.name) for f in photos_left_behind()]
        if OLD_THUMBS_DIR.is_dir():
            jobs += [(f, THUMBS_DIR / f.name) for f in OLD_THUMBS_DIR.iterdir()
                     if f.is_file() and not f.name.startswith(".")]
        STORAGE_MOVE["total"] = len(jobs)
        skipped = 0
        for src, dest in jobs:
            if dest.exists():
                skipped += 1  # never overwrite; the old copy stays for you to check
            else:
                shutil.move(str(src), str(dest))
            STORAGE_MOVE["done"] += 1
        moved = len(jobs) - skipped
        STORAGE_MOVE["finished"] = (
            f"Moved {moved} file{'' if moved == 1 else 's'}"
            + (f"; {skipped} {'file' if skipped == 1 else 'files'} already existed in the new "
               f"location, so the old {'copy was' if skipped == 1 else 'copies were'} left in "
               "place" if skipped else "") + ".")
    except OSError as e:
        STORAGE_MOVE["error"] = str(e)
    finally:
        STORAGE_MOVE["running"] = False


@app.route("/admin/settings/storage", methods=["GET", "POST"])
@login_required
def settings_storage():
    if request.method == "POST":
        if request.form.get("action") != "move":
            abort(400)
        if not STORAGE_MOVE["running"] and photos_left_behind():
            threading.Thread(target=move_old_photos, daemon=True, name="move-photos").start()
        return redirect(url_for("settings_storage"))
    db = get_db()
    photo_count = db.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
    missing = sum(1 for r in db.execute("SELECT filename FROM photos")
                  if not (ORIGINALS_DIR / r["filename"]).is_file())
    try:
        free = shutil.disk_usage(PHOTOS_DIR).free
    except OSError:
        free = None
    return render_template(
        "settings_storage.html", data_dir=DATA_DIR, photos_dir=PHOTOS_DIR,
        separate=PHOTOS_DIR.resolve() != DATA_DIR.resolve(),
        from_env=bool(os.environ.get("PHOTO_GRID_PHOTOS")),
        originals=folder_usage(ORIGINALS_DIR), thumbs=folder_usage(THUMBS_DIR),
        free=free, photo_count=photo_count, missing=missing,
        left_behind=len(photos_left_behind()), move=STORAGE_MOVE)


@app.template_filter("filesize")
def filesize(n):
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024


@app.route("/admin/settings/update")
@login_required
def settings_update_page():
    return render_template("settings_update.html",
                           version=current_version(), repo=GITHUB_REPO,
                           token_saved=bool(get_setting("github_token")),
                           token_from_env=bool(os.environ.get("PHOTO_GRID_GITHUB_TOKEN")),
                           git_checkout=updater.is_git_checkout(BASE_DIR),
                           check=UPDATE_CHECK)


# ----------------------------------------------------------------------- meural
# One-way sync: each synced album becomes a Meural playlist ("gallery") with
# the same photos, optionally sent to one or more Canvas frames.

MEURAL_SYNC = meural.SyncRunner()
MEURAL_PENDING = {}  # login waiting for a verification code: key -> (state, expires)


def canvas_frames(db=None):
    """Frames reached over the local network: [{"address", "name", ...}]."""
    own = db is None
    db = db or connect_db()
    try:
        return json.loads(db_setting(db, "canvas_frames") or "[]")
    except ValueError:
        return []
    finally:
        if own:
            db.close()


def save_slideshow(config):
    db = connect_db()
    try:
        db_set_setting(db, "canvas_slideshow", json.dumps(config) if config else None)
    finally:
        db.close()


CANVAS_SLIDESHOW = meural.LocalSlideshow(connect_db, lambda: ORIGINALS_DIR, canvas_frames,
                                         save_slideshow)
SLIDESHOW_INTERVALS = [(30, "30 seconds"), (60, "1 minute"), (120, "2 minutes"),
                       (300, "5 minutes"), (600, "10 minutes"), (900, "15 minutes"),
                       (1800, "30 minutes"), (3600, "1 hour"), (10800, "3 hours")]


def resume_slideshow():
    """After a restart, carry on with the slideshow that was running."""
    db = connect_db()
    try:
        raw = db_setting(db, "canvas_slideshow")
        on = (db_setting(db, "meural_enabled") or ("1" if db_setting(db, "meural_auth") else "0")) == "1"
    finally:
        db.close()
    if raw and on:
        try:
            CANVAS_SLIDESHOW.start(json.loads(raw))
        except (ValueError, KeyError):
            save_slideshow(None)


def db_setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def db_set_setting(db, key, value):
    if value is None:
        db.execute("DELETE FROM settings WHERE key = ?", (key,))
    else:
        db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    db.commit()


def save_meural_auth(auth):
    """Persist refreshed tokens; called from request and sync threads."""
    with closing(connect_db()) as db:
        db_set_setting(db, "meural_auth", json.dumps(auth))


def meural_client(db=None):
    raw = db_setting(db or get_db(), "meural_auth")
    return meural.Meural(json.loads(raw), save_meural_auth) if raw else None


def meural_trust_id():
    trust = get_setting("meural_trust_id")
    if not trust:
        trust = str(uuid.uuid4())
        set_setting("meural_trust_id", trust)
    return trust


def finish_meural_login(candidates):
    auth, user = meural.best_auth(candidates)
    save_meural_auth(auth)
    name = (user.get("email") or user.get("username")
            or " ".join(filter(None, [user.get("firstName"), user.get("lastName")])) or "")
    set_setting("meural_account", name or "your Meural account")


@app.route("/admin/meural")
@login_required
def admin_meural():
    db = get_db()
    client = meural_client(db)
    devices, device_error = [], None
    if client:
        try:
            devices = client.devices()
        except meural.MeuralError as e:
            device_error = str(e)
    links = {r["album_id"]: r for r in db.execute("SELECT * FROM meural_albums")}
    return render_template(
        "admin_meural.html", connected=client is not None,
        account=get_setting("meural_account"), devices=devices, device_error=device_error,
        device_name=meural.device_name, albums=album_summaries(admin=True), links=links,
        cleared=json.loads(get_setting("meural_cleared") or "null"),
        sync=MEURAL_SYNC.state)


@app.route("/admin/meural/connect", methods=["POST"])
@login_required
def meural_connect():
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    if not email or not password:
        flash("Enter the e-mail and password of your Meural (NETGEAR) account.", "error")
        return redirect(url_for("settings_meural") + "#account")
    try:
        finish_meural_login(meural.login(email, password, meural_trust_id()))
        flash("Connected to Meural.", "ok")
    except meural.ChallengeRequired as c:
        key = secrets.token_urlsafe(16)
        MEURAL_PENDING[key] = ({**c.state, "message": str(c)}, time.time() + 600)
        session["meural_pending"] = key
    except (meural.MeuralError, requests.RequestException) as e:
        flash(f"Couldn't connect to Meural: {e}", "error")
    return redirect(url_for("settings_meural") + "#account")


@app.route("/admin/meural/verify", methods=["POST"])
@login_required
def meural_verify():
    key = session.pop("meural_pending", None)
    pending = MEURAL_PENDING.pop(key, None) if key else None
    if not pending or pending[1] < time.time():
        flash("The login attempt expired. Please log in again.", "error")
        return redirect(url_for("settings_meural") + "#account")
    try:
        finish_meural_login(meural.answer_challenge(pending[0], request.form.get("code", "")))
        flash("Connected to Meural.", "ok")
    except meural.ChallengeRequired as c:
        key = secrets.token_urlsafe(16)
        MEURAL_PENDING[key] = ({**c.state, "message": str(c)}, time.time() + 600)
        session["meural_pending"] = key
    except (meural.MeuralError, requests.RequestException) as e:
        flash(f"Couldn't verify: {e}", "error")
    return redirect(url_for("settings_meural") + "#account")


@app.route("/admin/meural/disconnect", methods=["POST"])
@login_required
def meural_disconnect():
    db = get_db()
    db_set_setting(db, "meural_auth", None)
    db_set_setting(db, "meural_account", None)
    flash("Disconnected from Meural. Playlists already on Meural were left as they are.", "ok")
    return redirect(url_for("settings_meural") + "#account")


def run_meural_sync(album_ids, job_name, drop_galleries=()):
    """Sync the given albums in the background, then delete Meural copies of
    photos no synced album needs any more. `drop_galleries` are playlists to
    delete first (from albums that stopped syncing)."""
    author = app.config["SITE_TITLE"]

    def job(log):
        with closing(connect_db()) as db:
            client = meural_client(db)
            if client is None:
                raise meural.AuthError("Not connected to Meural.")
            client.log = log
            leftover = json.loads(db_setting(db, "meural_drop_galleries") or "[]")
            for gallery_id in [*drop_galleries, *leftover]:
                client.delete_gallery(gallery_id)
                log(f"Deleted old playlist {gallery_id} on Meural.")
            db_set_setting(db, "meural_drop_galleries", None)
            failed = 0
            for album_id in album_ids:
                try:
                    meural.sync_album(client, db, album_id, ORIGINALS_DIR, author, log)
                except meural.AuthError:
                    raise
                except meural.PartialSync:
                    failed += 1  # already recorded on the album
                except Exception as e:
                    failed += 1
                    log(f"Album {album_id}: {e}")
                    db.execute("UPDATE meural_albums SET last_sync = ?, last_result = ?, "
                               "last_ok = 0 WHERE album_id = ?", (now(), str(e)[:500], album_id))
                    db.commit()
            if failed:
                raise meural.MeuralError(f"{failed} album(s) didn't sync completely. "
                                         "Run the sync again to retry.")
            meural.cleanup_items(client, db, log)

    return MEURAL_SYNC.start(job_name, job)


@app.route("/admin/meural/albums/<int:album_id>", methods=["POST"])
@login_required
def meural_album(album_id):
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        abort(404)
    action = request.form.get("action")
    back = url_for("admin_meural") + f"#album-{album_id}"
    if action in ("save", "sync"):
        devices = ",".join(d for d in request.form.getlist("devices") if d.isalnum())
        drafts = int(request.form.get("include_drafts") == "1")
        db.execute("INSERT INTO meural_albums (album_id, devices, include_drafts) VALUES (?, ?, ?) "
                   "ON CONFLICT(album_id) DO UPDATE SET devices = excluded.devices, "
                   "include_drafts = excluded.include_drafts", (album_id, devices, drafts))
        db.commit()
        if action == "sync":
            if not run_meural_sync([album_id], f"“{album['title']}”"):
                flash("A sync is already running. Try again when it's done.", "error")
        else:
            flash(f"Settings for “{album['title']}” saved. Click Sync now to apply them.", "ok")
    elif action == "unlink":
        if MEURAL_SYNC.state["running"]:
            flash("A sync is running. Try again when it's done.", "error")
            return redirect(back)
        link = db.execute("SELECT gallery_id FROM meural_albums WHERE album_id = ?",
                          (album_id,)).fetchone()
        db.execute("DELETE FROM meural_albums WHERE album_id = ?", (album_id,))
        db.execute("DELETE FROM meural_gallery_items WHERE album_id = ?", (album_id,))
        db.commit()
        # Delete its playlist, then photos no other synced album uses.
        ids = [r[0] for r in db.execute("SELECT album_id FROM meural_albums")]
        run_meural_sync(ids, "clean-up",
                        [link["gallery_id"]] if link and link["gallery_id"] else [])
        flash(f"“{album['title']}” no longer syncs to Meural.", "ok")
    else:
        abort(400)
    return redirect(back)


@app.route("/admin/meural/sync", methods=["POST"])
@login_required
def meural_sync_all():
    ids = [r[0] for r in get_db().execute("SELECT album_id FROM meural_albums")]
    if not ids and not get_setting("meural_drop_galleries"):
        flash("No albums sync to Meural yet.", "error")
    elif not run_meural_sync(ids, "all synced albums"):
        flash("A sync is already running.", "error")
    return redirect(url_for("admin_meural"))


@app.route("/admin/meural/clear", methods=["POST"])
@login_required
def meural_clear():
    """Take every playlist and photo off all Canvas frames (nothing is deleted
    from the Meural library) and stop sending synced albums to them."""
    def job(log):
        with closing(connect_db()) as db:
            client = meural_client(db)
            if client is None:
                raise meural.AuthError("Not connected to Meural.")
            album_devices = {str(r["album_id"]): r["devices"] for r in db.execute(
                "SELECT album_id, devices FROM meural_albums WHERE devices != ''")}
            db.execute("UPDATE meural_albums SET devices = ''")
            db.commit()
            removed = {}
            try:
                removed = meural.clear_devices(client, [d["id"] for d in client.devices()], log)
            finally:
                # keep what we removed so Undo can put it back, even after a partial run
                anything = any(v["galleries"] or v["items"] for v in removed.values())
                if anything or album_devices:
                    db_set_setting(db, "meural_cleared", json.dumps(
                        {"removed": removed, "album_devices": album_devices, "at": now()}))
            left = [f"Canvas {d}: {v['leftover']}" for d, v in removed.items() if v.get("leftover")]
            if left:
                raise meural.MeuralError(
                    "Everything Meural knows about was removed, but the frame still shows photos "
                    "it keeps locally (" + "; ".join(left) + "). Those were already deleted from "
                    "Meural, so they can't be removed from here. Restart the frame; if they stay, "
                    "remove them on the frame itself. Undo puts back what was removed.")
            log("Done. Your photos are still in your Meural library; use Undo to put them back.")

    if not MEURAL_SYNC.start("clearing the Canvas", job):
        flash("A sync is running. Try again when it's done.", "error")
    return redirect(safe_next(url_for("admin_meural")))


@app.route("/admin/meural/restore", methods=["POST"])
@login_required
def meural_restore():
    def job(log):
        with closing(connect_db()) as db:
            client = meural_client(db)
            saved = json.loads(db_setting(db, "meural_cleared") or "null")
            if client is None or not saved:
                raise meural.MeuralError("Nothing to put back.")
            meural.restore_devices(client, saved["removed"], log)
            for album_id, devices in saved["album_devices"].items():
                db.execute("UPDATE meural_albums SET devices = ? WHERE album_id = ? AND devices = ''",
                           (devices, int(album_id)))
            db.commit()
            db_set_setting(db, "meural_cleared", None)

    if not MEURAL_SYNC.start("putting photos back on the Canvas", job):
        flash("A sync is running. Try again when it's done.", "error")
    return redirect(safe_next(url_for("admin_meural")))


def get_flashed_messages_peek():
    """Whether a message is already waiting to be shown (without taking it)."""
    return bool(session.get("_flashes"))


def addresses_from_account():
    """The frames' local addresses as known to the Meural account, or None (with a message)."""
    client = meural_client(get_db())
    if not client:
        flash("Connect your Meural account first, or type the address.", "error")
        return None
    try:
        addresses = [a for a in ((client.request("GET", f"devices/{d['id']}") or {}).get("localIp")
                                 for d in client.devices()) if a]
    except meural.MeuralError as e:
        flash(f"Couldn't ask Meural for your frames: {e}", "error")
        return None
    if not addresses:
        flash("Meural doesn't know a network address for your frames. Type it instead "
              "(it's under Settings on the Canvas, or in your router).", "error")
        return None
    return addresses


def update_canvas_frames(addresses):
    """Check and save the Canvas addresses on the local network. Returns True if saved."""
    frames, errors = [], []
    for address in dict.fromkeys(addresses):
        if not meural.valid_address(address):
            errors.append(f"“{address}” isn't a network address (like 192.168.1.20).")
            continue
        try:
            frames.append(meural.identify_frame(address))
        except meural.MeuralError as e:
            errors.append(str(e))
    for e in errors:
        flash(e, "error")
    if errors and not frames and addresses:
        return False  # keep what was there
    set_setting("canvas_frames", json.dumps(frames))
    if frames:
        flash(f"Found {', '.join(f['name'] + ' (' + f['address'] + ')' for f in frames)}.", "ok")
    else:
        if CANVAS_SLIDESHOW.state["running"]:
            CANVAS_SLIDESHOW.stop()
        flash("Canvas addresses removed.", "ok")
    return True


@app.route("/admin/slideshow")
@login_required
def meural_slideshow():
    return render_template("slideshow.html", frames=canvas_frames(get_db()),
                           slideshow=CANVAS_SLIDESHOW.state, intervals=SLIDESHOW_INTERVALS,
                           albums=album_summaries(admin=True))


@app.route("/admin/meural/local/slideshow", methods=["POST"])
@login_required
def meural_local_slideshow():
    back = redirect(url_for("meural_slideshow"))
    action = request.form.get("action")
    if action == "stop":
        CANVAS_SLIDESHOW.stop()
        flash("Slideshow stopped. The Canvas goes back to its own playlists.", "ok")
    elif action == "next":
        CANVAS_SLIDESHOW.next()
        time.sleep(1)  # usually enough for the next photo to be on its way
    elif action == "start":
        album_id = album_from_form()
        interval = request.form.get("interval", type=int)
        if album_id is None or interval not in dict(SLIDESHOW_INTERVALS):
            abort(400)
        if not canvas_frames(get_db()):
            flash("Add your Canvas first.", "error")
            return back
        CANVAS_SLIDESHOW.start({"album_id": album_id, "interval": interval,
                                "shuffle": request.form.get("shuffle") == "1",
                                "include_drafts": request.form.get("include_drafts") == "1"})
        time.sleep(1)
        flash("Slideshow started.", "ok")
    else:
        abort(400)
    return back


@app.route("/admin/meural/status")
@login_required
def meural_status():
    return jsonify(MEURAL_SYNC.state)


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
def http_error(e):
    message = e.description
    if e.code == 404:
        message = "That page or photo doesn't exist."
    elif e.code == 413:
        message = f"Upload too large (limit {app.config['MAX_CONTENT_LENGTH'] // 1048576} MB per file)."
    return render_template("error.html", code=e.code, message=message), e.code


def one_album_per_photo():
    """Every photo is in exactly one album: keep the first album of photos that
    were in several, and put photos without an album into "Unsorted"."""
    with closing(connect_db()) as db:
        db.execute("DELETE FROM photo_albums WHERE rowid NOT IN "
                   "(SELECT MIN(rowid) FROM photo_albums GROUP BY photo_id)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_photo_albums_photo "
                   "ON photo_albums(photo_id)")
        loose = [r[0] for r in db.execute(
            "SELECT id FROM photos WHERE id NOT IN (SELECT photo_id FROM photo_albums)")]
        if loose:
            row = db.execute("SELECT id FROM albums WHERE title = 'Unsorted'").fetchone()
            album_id = row[0] if row else db.execute(
                "INSERT INTO albums (title, description, created_at) VALUES (?, ?, ?)",
                ("Unsorted", "Photos that weren't in an album yet.", now())).lastrowid
            db.executemany("INSERT INTO photo_albums (photo_id, album_id) VALUES (?, ?)",
                           [(pid, album_id) for pid in loose])
        db.commit()


init_db()
one_album_per_photo()

if __name__ == "__main__":
    host = os.environ.get("PHOTO_GRID_HOST", "127.0.0.1")
    port = int(os.environ.get("PHOTO_GRID_PORT", 8000))
    resume_slideshow()
    try:
        from waitress import serve
        print(f"Simple Photo Grid running on http://{host}:{port}  (admin: /admin)")
        serve(app, host=host, port=port)
    except ImportError:
        app.run(host=host, port=port)
