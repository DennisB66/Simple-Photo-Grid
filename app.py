"""Simple Photo Grid - a small self-hosted server to upload photos and publish them."""

import collections
import filecmp
import io
import json
import re
import os
import secrets
import shutil
import sqlite3
import unicodedata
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
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash

import requests

import google_photos
import meural
import migrate
import updater

APP_VERSION = "0.9.3"  # bump together with the vX.Y tag on GitHub

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PHOTO_GRID_DATA", BASE_DIR / "data"))
# The photo files can live elsewhere (e.g. a NAS shared folder mounted into the
# container); the database and keys stay in DATA_DIR.
PHOTOS_DIR = Path(os.environ.get("PHOTO_GRID_PHOTOS") or DATA_DIR)
ORIGINALS_DIR = PHOTOS_DIR / "originals"
THUMBS_DIR = PHOTOS_DIR / "thumbs"
DB_PATH = DATA_DIR / "photos.db"
SECRET_FILE = DATA_DIR / "secret.key"

ALLOWED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp"}
FORMAT_EXTENSIONS = {"JPEG": {".jpg", ".jpeg", ".jpe", ".jfif"}, "PNG": {".png"}, "GIF": {".gif"},
                     "WEBP": {".webp"}}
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
    """Create the tables of this version, then convert those of an earlier one."""
    with sqlite3.connect(DB_PATH) as db:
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
                published_at TEXT,
                keywords    TEXT NOT NULL DEFAULT ''  -- comma-separated, see parse_keywords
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
                created_at  TEXT NOT NULL,
                folder      TEXT  -- its photos are in originals/<folder>/; '' = originals/ itself
            );
            CREATE TABLE IF NOT EXISTS photo_albums (
                photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
                PRIMARY KEY (photo_id, album_id)
            );
            CREATE INDEX IF NOT EXISTS idx_photo_albums_album ON photo_albums(album_id);
            -- Publishing to Meural: a view is a named set of albums, published as one
            -- Meural playlist. meural_items has no foreign key on purpose: when a photo
            -- is deleted we still need its Meural id to remove it there.
            CREATE TABLE IF NOT EXISTS publish_views (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                title       TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                gallery_id  TEXT,
                gallery_name TEXT,
                devices     TEXT NOT NULL DEFAULT '',
                include_drafts INTEGER NOT NULL DEFAULT 0,
                last_sync   TEXT,
                last_result TEXT,
                last_ok     INTEGER,
                on_meural   INTEGER NOT NULL DEFAULT 1  -- 0: unsynced, kept for the slideshow
            );
            CREATE TABLE IF NOT EXISTS publish_view_albums (
                view_id  INTEGER NOT NULL REFERENCES publish_views(id) ON DELETE CASCADE,
                album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
                PRIMARY KEY (view_id, album_id)
            );
            CREATE TABLE IF NOT EXISTS meural_items (
                photo_id    INTEGER PRIMARY KEY,
                item_id     TEXT NOT NULL,
                meta        TEXT,
                uploaded_at TEXT
            );
            CREATE TABLE IF NOT EXISTS meural_view_items (
                view_id INTEGER NOT NULL REFERENCES publish_views(id) ON DELETE CASCADE,
                item_id TEXT NOT NULL,
                PRIMARY KEY (view_id, item_id)
            );
            -- Publishing to Google Photos: an album syncs to a Google Photos album of
            -- its own (remote_id; kept when syncing stops, to be used again). Each photo
            -- is uploaded once (google_items) and may then move between albums.
            CREATE TABLE IF NOT EXISTS google_albums (
                album_id    INTEGER PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE,
                remote_id   TEXT,
                active      INTEGER NOT NULL DEFAULT 1,
                last_sync   TEXT,
                last_result TEXT,
                last_ok     INTEGER
            );
            CREATE TABLE IF NOT EXISTS google_items (
                photo_id    INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
                item_id     TEXT NOT NULL,
                description TEXT,
                uploaded_at TEXT
            );
            CREATE TABLE IF NOT EXISTS google_album_items (
                album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
                item_id  TEXT NOT NULL,
                PRIMARY KEY (album_id, item_id)
            );
        """)
        migrate.upgrade_database(db)


# Album queries. An album is visible to the public once it holds at least one
# published photo; its cover is the chosen cover if that one is published,
# otherwise its newest published photo.
ALBUM_SUMMARY_SQL = """
    SELECT a.*,
           COUNT(p.id) AS photo_count,
           SUM(p.published) AS published_count,
           MAX(CASE WHEN p.published = 1 OR :admin THEN p.created_at END) AS latest_at,
           GROUP_CONCAT(CASE WHEN p.published = 1 OR :admin THEN p.keywords END) AS photo_keywords,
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
    """All albums, for every list and form. Public callers only get albums holding a
    published photo. The <unsorted> album only shows while it holds photos."""
    rows = get_db().execute(ALBUM_SUMMARY_SQL + " ORDER BY a.title COLLATE NOCASE",
                            {"admin": int(admin)}).fetchall()
    rows = [r for r in rows if r["folder"] != ROOT_FOLDER or r["photo_count"]]
    return rows if admin else [r for r in rows if r["published_count"]]


def parse_keywords(text):
    """Keywords as stored (comma-separated): trimmed, without doubles (case ignored). A photo
    has its own; an album has those of its photos, a view those of its albums' photos."""
    out, seen = [], set()
    for k in (text or "").split(","):
        k = " ".join(k.split())[:50]
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def keywords_from_form():
    """A photo's keywords from its card (the ticked ones, each may hold commas): at most 30."""
    return ", ".join(parse_keywords(",".join(request.form.getlist("keywords")))[:30])


SORTS = {"name": "Name", "date": "Date", "keyword": "Keyword"}
SORT_COOKIE, SORT_DIR_COOKIE = "sort", "sort_dir"
# Each order's own direction until one is chosen: names and keywords A-Z, dates newest first.
SORT_DESC = {"name": False, "date": True, "keyword": False}
NO_KEYWORD = "<no keyword>"  # heading of the items without keywords
Sort = collections.namedtuple("Sort", "key desc")


def remembered_dirs():
    """The direction chosen for each order: {order: desc}, from "name:asc,date:desc"."""
    out = dict(SORT_DESC)
    for part in request.cookies.get(SORT_DIR_COOKIE, "").split(","):
        key, _, d = part.partition(":")
        if key in SORTS and d in ("asc", "desc"):
            out[key] = d == "desc"
    return out


def chosen_sort(default="name"):
    """The sort order and direction for a page with a Sort by choice. A choice in the link
    (?sort=, ?dir=asc|desc) is remembered in cookies (see remember_sort) and used on every
    such page after that; before any choice, each page has its own default order. Each
    order keeps its own direction, so Date stays newest first when Name is set to Z-A."""
    key = request.args.get("sort")
    if key in SORTS:
        g.remember_sort = key
    else:
        key = request.cookies.get(SORT_COOKIE)
        key = key if key in SORTS else default
    dirs = remembered_dirs()
    d = request.args.get("dir")
    if d in ("asc", "desc") and dirs[key] != (d == "desc"):
        dirs[key] = d == "desc"
        g.remember_dirs = dirs
    return Sort(key, dirs[key])


@app.after_request
def remember_sort(response):
    sort, dirs = g.pop("remember_sort", None), g.pop("remember_dirs", None)
    keep = dict(max_age=365 * 24 * 3600, samesite="Lax", httponly=True, secure=request.is_secure)
    if sort and sort != request.cookies.get(SORT_COOKIE):
        response.set_cookie(SORT_COOKIE, sort, **keep)
    if dirs:
        response.set_cookie(SORT_DIR_COOKIE, ",".join(
            f"{k}:{'desc' if v else 'asc'}" for k, v in dirs.items()), **keep)
    return response


def page_url(**args):
    """This page's link with other arguments (keeping the rest; None drops one)."""
    args = {**(request.view_args or {}), **request.args.to_dict(), **args}
    args.pop("sort", None), args.pop("dir", None)  # the sort is remembered
    return url_for(request.endpoint, **{k: v for k, v in args.items() if v is not None})


def sort_url(key, desc=None, **args):
    """This page's link with another sort order or direction (keeping its other arguments).
    Without a direction, the order's remembered one."""
    args = {**(request.view_args or {}), **{k: v for k, v in args.items() if v}, "sort": key}
    if desc is not None:
        args["dir"] = "desc" if desc else "asc"
    return url_for(request.endpoint, **args)


app.jinja_env.globals.update(sorts=SORTS, sort_url=sort_url, page_url=page_url)


def sort_groups(items, sort, name, date, keywords):
    """Items sorted (a Sort) by name, date or keyword: grouped under each of their keywords
    (NO_KEYWORD last), so an item with two keywords shows twice. Ascending is A-Z or
    oldest first; descending the other way round. name, date and keywords are functions
    of an item. Returns [(heading or None, items)], empty without items."""
    items = sorted(items, key=lambda i: name(i).lower(), reverse=sort.desc)
    if not items:
        return []
    if sort.key == "date":
        return [(None, sorted(items, key=lambda i: date(i) or "", reverse=sort.desc))]
    if sort.key != "keyword":
        return [(None, items)]
    groups = {}
    for i in items:  # "" (never a keyword) holds those without, so a keyword can't mix in
        for k in keywords(i) or [None]:
            groups.setdefault(k.lower() if k else "", (k or NO_KEYWORD, []))[1].append(i)
    keys = sorted((k for k in groups if k), reverse=sort.desc)
    keys += [""] if "" in groups else []
    return [groups[k] for k in keys]


def sorted_albums(albums, sort, keyword=None):
    """The Albums page. Date is the album's newest photo (or when it was made, if it has
    none); with a keyword, only the albums that have it."""
    albums = [dict(a, keyword_list=parse_keywords(a["photo_keywords"])) for a in albums]
    if keyword:
        albums = [a for a in albums if keyword.lower() in (k.lower() for k in a["keyword_list"])]
    groups = sort_groups(albums, sort, lambda a: a["title"], lambda a: a["latest_at"] or a["created_at"],
                         lambda a: a["keyword_list"])
    return only_keyword_group(groups, sort, keyword)


# Photos with their album (pa.album_id; each photo is in one album).
PHOTOS_SQL = "SELECT p.* FROM photos p LEFT JOIN photo_albums pa ON pa.photo_id = p.id"


def sorted_photos(photos, sort, keyword=None):
    """Photos by title (or file name), date (published, or uploaded for a draft) or their
    keywords; with a keyword, only the photos that have it."""
    if keyword:
        photos = [p for p in photos if keyword.lower() in (k.lower() for k in parse_keywords(p["keywords"]))]
    groups = sort_groups(photos, sort, lambda p: p["title"] or p["original_name"] or p["filename"],
                         lambda p: p["published_at"] or p["created_at"],
                         lambda p: parse_keywords(p["keywords"]))
    return only_keyword_group(groups, sort, keyword)


def only_keyword_group(groups, sort, keyword):
    """Filtered on a keyword and sorted by keyword: just the group of that keyword (the
    items have others too)."""
    if keyword and sort.key == "keyword":
        groups = [(h, items) for h, items in groups if h.lower() == keyword.lower()]
    return groups


def all_keywords(texts):
    """Every keyword in these stored keyword lists, A-Z."""
    found = {}
    for text in texts:
        for k in parse_keywords(text):
            found.setdefault(k.lower(), k)
    return sorted(found.values(), key=str.lower)


def keyword_arg():
    return " ".join(request.args.get("keyword", "").split()) or None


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
    if request.method == "POST" and not request.path.startswith("/ha/"):  # those: ha_token
        sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Invalid or missing CSRF token. Reload the page and try again.")


def cloud_mode():
    """Meural Cloud mode (Settings page): sync albums and views to Meural playlists
    through the Meural cloud."""
    return get_setting("meural_cloud") == "1"


def local_mode():
    """Meural Local mode (Settings page): the slideshow and Show on Canvas, straight to
    the Canvas over the local network."""
    return get_setting("meural_local") == "1"


def ha_enabled():
    """Home Assistant (Settings page): the slideshow's photo at a private link, for a
    camera in Home Assistant. Also runs the slideshow without a Canvas."""
    return get_setting("ha_enabled") == "1"


# The Views page and its slideshow, open with Meural off when Home Assistant is on.
SLIDESHOW_ENDPOINTS = {"meural_slideshow", "meural_local_slideshow", "meural_view", "meural_status"}


def meural_enabled():
    """The Meural integration is on when Cloud mode, Local mode or both are on."""
    return cloud_mode() or local_mode()


LOCAL_MODE_MSG = ("Meural Cloud mode is off, so albums and views aren't synced to Meural "
                  "playlists. Switch it on in Settings → Meural Integration to sync.")
CLOUD_MODE_MSG = ("Meural Local mode is off. The slideshow and Show on Canvas need it "
                  "(Settings → Meural Integration).")


@app.before_request
def meural_switch():
    """With the integration off, its pages are closed (login and settings are kept)."""
    endpoint = request.endpoint or ""
    if (endpoint == "admin_meural" or endpoint.startswith("meural_")) and is_admin() \
            and not meural_enabled() and not (endpoint in SLIDESHOW_ENDPOINTS and ha_enabled()):
        if request.method == "GET" and endpoint == "meural_status":
            return jsonify(running=False, log=[], error=None, job=None)
        flash("The Meural integration is switched off. Switch it on here to use it.", "error")
        return redirect(url_for("settings_meural"))


@app.context_processor
def inject_globals():
    return {"csrf_token": csrf_token, "is_admin": is_admin(),
            "site_title": app.config["SITE_TITLE"],
            "meural_on": is_admin() and meural_enabled(), "theme": site_theme(),
            "thumb_v": get_setting("thumb_version") or None,
            "views_on": is_admin() and (meural_enabled() or ha_enabled()),
            "meural_local": is_admin() and local_mode(),
            "canvas_on": is_admin() and local_mode() and bool(get_setting("canvas_frames")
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
    photos = get_db().execute(PHOTOS_SQL + " WHERE p.published = 1 "
                              "ORDER BY p.published_at DESC, p.id DESC").fetchall()
    sort, keyword = chosen_sort("date"), keyword_arg()
    return render_template("index.html", photos=photos, sort=sort, keyword=keyword,
                           keywords=all_keywords(p["keywords"] for p in photos),
                           groups=sorted_photos(photos, sort, keyword))


@app.route("/albums")
def albums():
    all_albums = album_summaries(admin=is_admin())
    sort = Sort("name", False)  # no sort choice: by name, A to Z
    keyword = keyword_arg()
    return render_template("albums.html", groups=sorted_albums(all_albums, sort, keyword),
                           sort=sort, keyword=keyword)


@app.route("/a/<int:album_id>")
def album_page(album_id):
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        abort(404)
    photos = db.execute(
        PHOTOS_SQL + " WHERE pa.album_id = ? AND (p.published = 1 OR ?) "
        "ORDER BY p.published_at DESC, p.id DESC", (album_id, int(is_admin()))).fetchall()
    if not photos and not is_admin():
        abort(404)  # empty or all-draft albums stay private
    sort, keyword = chosen_sort("date"), keyword_arg()
    return render_template("index.html", photos=photos, album=album, sort=sort, keyword=keyword,
                           all_albums=album_summaries(admin=is_admin()),
                           keywords=all_keywords(p["keywords"] for p in photos),
                           groups=sorted_photos(photos, sort, keyword))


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
    """A photo's file ("full") or thumbnail, by the photo's stored filename. Only names
    in the database are served."""
    if kind not in ("full", "thumb"):
        abort(404)
    db = get_db()
    photo = db.execute("SELECT id, filename, published FROM photos WHERE filename = ?",
                       (name,)).fetchone()
    if photo is None and kind == "thumb" and name.lower().endswith(".jpg"):
        photo = photo_named(db, name[:-4])  # by the thumbnail's own name (name.jpg)
    if photo is None or (not photo["published"] and not is_admin()):
        abort(404)
    if kind == "full":
        path = photo_file(photo, db)
        resp = send_from_directory(path.parent, path.name)
    else:
        resp = send_from_directory(THUMBS_DIR, thumb_name(photo["filename"]))
    resp.headers["Cache-Control"] = ("public, max-age=86400" if photo["published"]
                                     and not (kind == "thumb" and THUMB_REBUILD["running"])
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
        if db.execute("SELECT 1 FROM albums WHERE id = ?", (album_id,)).fetchone():
            return redirect(url_for("admin"))  # the empty <unsorted> album isn't shown
        abort(404)
    photos = db.execute(
        "SELECT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
        "WHERE pa.album_id = ? ORDER BY p.id DESC", (album_id,)).fetchall()
    meural_view = None
    connected = cloud_mode() and get_setting("meural_auth") is not None
    if connected:
        view_id = album_view_id(db, album_id)
        meural_view = db.execute("SELECT * FROM publish_views WHERE id = ?",
                                 (view_id,)).fetchone() if view_id else None
    return render_template("admin.html", photos=photos, albums=all_albums, album=album,
                           all_keywords=all_keywords(r[0] for r in db.execute(
                               "SELECT keywords FROM photos WHERE keywords != ''")),
                           album_synced=album_synced(db, album_id), cloud_on=cloud_mode(),
                           meural_connected=connected, meural_view=meural_view,
                           sync=MEURAL_SYNC.state,
                           google_connected=google_client(db) is not None,
                           google_link=google_link(db, album_id), google_sync=GOOGLE_SYNC.state)


def album_view_id(db, album_id):
    """The view holding just this album (its playlist on Meural), if there is one."""
    row = db.execute(
        "SELECT va.view_id FROM publish_view_albums va WHERE va.album_id = ? AND "
        "(SELECT COUNT(*) FROM publish_view_albums o WHERE o.view_id = va.view_id) = 1 "
        "ORDER BY va.view_id LIMIT 1", (album_id,)).fetchone()
    return row[0] if row else None


@app.route("/admin/albums", methods=["POST"])
@login_required
def create_album():
    title = request.form.get("title", "").strip()[:200]
    if not title:
        flash("Give the album a name.", "error")
        return redirect(safe_next(url_for("admin")))
    if is_unsorted_title(title):
        flash(f"“{UNSORTED_TITLE}” is the name of the album for the photos straight in the "
              "originals folder. Choose another name.", "error")
        return redirect(safe_next(url_for("admin")))
    db = get_db()
    if db.execute("SELECT 1 FROM albums WHERE title = ? COLLATE NOCASE", (title,)).fetchone():
        flash(f"There's already an album called “{title}”. Type a new name in Album name, "
              "then click Create album.", "error")
        return redirect(safe_next(url_for("admin")))
    folder = free_folder_name(db, title)
    cur = db.execute("INSERT INTO albums (title, description, created_at, folder) "
                     "VALUES (?, ?, ?, ?)", (title, "", now(), folder))
    db.commit()
    try:
        (ORIGINALS_DIR / folder).mkdir(exist_ok=True)
    except OSError as e:  # made again at the first upload
        app.logger.warning("Could not create %s: %s", folder, e)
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
        if album["folder"] == ROOT_FOLDER:
            title = UNSORTED_TITLE  # its name can't be changed; the description can
        if not title:
            flash("Album name can't be empty.", "error")
        elif is_unsorted_title(title) and album["folder"] != ROOT_FOLDER:
            flash(f"“{UNSORTED_TITLE}” is the name of the album for the photos straight in the "
                  "originals folder. Choose another name.", "error")
        else:
            db.execute("UPDATE albums SET title = ?, description = ? WHERE id = ?",
                       (title, request.form.get("description", "").strip()[:2000], album_id))
            rename_album_folder(db, album, title)
            flash("Album saved."
                  + (" Click Resync with Meural to rename its playlist too."
                     if title != album["title"] and cloud_mode() and album_synced(db, album_id)
                     else "")
                  + (" Click Resync with Google Photos to rename its Google Photos album too."
                     if title != album["title"] and google_synced(db, album_id) else ""), "ok")
    elif action == "delete":
        if album["folder"] == ROOT_FOLDER:
            flash(f"“{album['title']}” holds the photos straight in the originals folder, so it can't "
                  "be deleted. Delete or move its photos instead.", "error")
            return redirect(url_for("admin", album=album_id))
        if album_synced(db, album_id):
            flash("This album is synced with Meural. Unsync it from Meural first.", "error")
            return redirect(url_for("admin", album=album_id))
        photos = db.execute("SELECT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
                            "WHERE pa.album_id = ?", (album_id,)).fetchall()
        files = [(p, photo_file(p, db)) for p in photos]
        link = google_link(db, album_id)
        google_on = bool(link and link["remote_id"])
        db.executemany("DELETE FROM photos WHERE id = ?", [(p["id"],) for p in photos])
        # views holding it just lose it; their playlists drop its photos at the next sync
        db.execute("DELETE FROM albums WHERE id = ?", (album_id,))
        db.commit()
        for p, path in files:
            remove_photo_files(p, path)
        if album["folder"]:
            try:
                (ORIGINALS_DIR / album["folder"]).rmdir()  # only when nothing else is in it
            except OSError:
                pass
        n = len(photos)
        flash(f"Album “{album['title']}” deleted"
              + (f", with its {n} photo{'' if n == 1 else 's'}." if n else ".")
              + (" Its album in Google Photos stays; delete it there if you don't want it any "
                 "more." if google_on else ""), "ok")
        return redirect(url_for("admin"))
    else:
        abort(400)
    db.commit()
    return redirect(url_for("admin", album=album_id))


def remove_photo_files(photo, original):
    """Delete a photo's original (its path, from photo_file before the row went) and
    thumbnail, after its row is gone."""
    for path in (original, THUMBS_DIR / thumb_name(photo["filename"])):
        try:
            path.unlink(missing_ok=True)
        except OSError as e:  # e.g. file still open by a download on Windows
            app.logger.warning("Could not remove %s: %s", path, e)


def album_synced(db, album_id):
    """Whether the album has its own playlist on Meural (Sync with Meural)."""
    view_id = album_view_id(db, album_id)
    return bool(view_id and db.execute(
        "SELECT 1 FROM publish_views WHERE id = ? AND on_meural = 1 AND gallery_id IS NOT NULL",
        (view_id,)).fetchone())


# ------------------------------------------------------------------ album folders
# Each album's photos are in a folder of their own, originals/<album folder>/, named
# after the album. Thumbnails stay together in thumbs/. The "<unsorted>" album is
# virtual: it has no folder of its own and holds the photos straight in originals/.
# Its name is fixed, and no other album can take it.

ROOT_FOLDER = ""  # albums.folder of the <unsorted> album
UNSORTED_TITLE = "<unsorted>"


def is_unsorted_title(title):
    return (title or "").strip().lower() == UNSORTED_TITLE


def ensure_unsorted_album():
    """There's always an album for the photos straight in originals/: "<unsorted>", by
    that name (an album of an earlier version may become it, see migrate). Returns its id."""
    with closing(connect_db()) as db:
        migrate.adopt_old_unsorted_album(db, ORIGINALS_DIR, ROOT_FOLDER, UNSORTED_TITLE)
        row = db.execute("SELECT id FROM albums WHERE folder = ?", (ROOT_FOLDER,)).fetchone()
        if row:
            db.execute("UPDATE albums SET title = ? WHERE id = ? AND title != ?",
                       (UNSORTED_TITLE, row[0], UNSORTED_TITLE))
            db.commit()
            return row[0]
        album_id = db.execute(
            "INSERT INTO albums (title, description, created_at, folder) VALUES (?, ?, ?, ?)",
            (UNSORTED_TITLE, "Photos straight in the originals folder, not in an album folder.",
             now(), ROOT_FOLDER)).lastrowid
        db.commit()
        return album_id


def clean_folder_name(title):
    """An album title made safe as a folder name on any file system (see clean_filename)."""
    name = unicodedata.normalize("NFC", title or "")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")[:100].strip(" .")
    if not name:
        return "Album"
    return name + "_" if name.lower() in WINDOWS_RESERVED else name


def free_folder_name(db, title, album_id=None):
    """A folder name for the album titled `title` that no other album (or anything else
    in originals/) has; case is ignored, as Windows and NAS shares do."""
    own = None
    if album_id is not None:
        row = db.execute("SELECT folder FROM albums WHERE id = ?", (album_id,)).fetchone()
        own = (row[0] or "").lower() if row else None
    taken = {r[0].lower() for r in db.execute(
        "SELECT folder FROM albums WHERE folder IS NOT NULL AND id != ?", (album_id or 0,))}
    base = clean_folder_name(title)
    name, n = base, 2
    while name.lower() in taken or (name.lower() != own and (ORIGINALS_DIR / name).exists()):
        name, n = f"{base} ({n})", n + 1
    return name


def album_dir(db, album_id):
    """The album's folder (made if needed)."""
    row = db.execute("SELECT title, folder FROM albums WHERE id = ?", (album_id,)).fetchone()
    folder = row["folder"]
    if folder is None:
        folder = free_folder_name(db, row["title"], album_id)
        db.execute("UPDATE albums SET folder = ? WHERE id = ?", (folder, album_id))
    path = ORIGINALS_DIR / folder
    path.mkdir(exist_ok=True)
    return path


def photo_file(photo, db=None):
    """Where a photo's original is: in its album's folder, or straight in originals/ for
    a photo that hasn't been moved into one yet. `photo` needs "id" and "filename"."""
    own = db is None
    db = db or connect_db()
    try:
        row = db.execute("SELECT a.folder FROM photo_albums pa JOIN albums a ON a.id = pa.album_id "
                         "WHERE pa.photo_id = ?", (photo["id"],)).fetchone()
    finally:
        if own:
            db.close()
    loose = ORIGINALS_DIR / photo["filename"]
    if not (row and row[0]):
        return loose
    path = ORIGINALS_DIR / row[0] / photo["filename"]
    return loose if not path.is_file() and loose.is_file() else path


def rename_album_folder(db, album, title):
    """Give the album's folder its new title. If that fails (e.g. a file in it is open),
    the folder keeps its old name; everything still works."""
    old = album["folder"]
    new = free_folder_name(db, title, album["id"])
    if not old or new == old:
        return
    try:
        if (ORIGINALS_DIR / old).is_dir():
            (ORIGINALS_DIR / old).rename(ORIGINALS_DIR / new)
        db.execute("UPDATE albums SET folder = ? WHERE id = ?", (new, album["id"]))
    except OSError as e:
        app.logger.warning("Could not rename folder %s to %s: %s", old, new, e)
        flash(f"The album's folder is still called “{old}”: it couldn't be renamed "
              f"({e.strerror or e}).", "error")


def move_photo_file(db, photo, album_id):
    """Move a photo's original into the folder of the album it's moving to."""
    src = photo_file(photo, db)
    dest = album_dir(db, album_id) / photo["filename"]
    if src == dest or not src.is_file():
        return
    if dest.exists():
        raise OSError(f"“{dest.name}” is already in that album's folder")
    shutil.move(str(src), str(dest))


def sync_album_folder(db, album, publish, trust_folder=False):
    """Make the album match its folder: photos whose file is no longer in the folder are
    removed, and image files put in the folder (e.g. over the network share) are added.
    Returns (added, removed, [problem messages]). Raises OSError when the folder isn't
    there, or is empty while the album has photos (e.g. a shared folder that isn't
    mounted), rather than removing everything; with `trust_folder` (the caller checked
    that the photo storage as a whole is there) a missing or empty folder means its
    photos are gone."""
    folder = ORIGINALS_DIR / (album["folder"] or "")
    if album["folder"] is None or (not folder.is_dir() and not trust_folder):
        raise OSError(f"the album's folder {folder} isn't there.")
    files = sorted((f for f in folder.iterdir() if f.is_file() and not is_folder_junk(f)
                    and f.suffix.lower() in IMAGE_EXTENSIONS),
                   key=lambda f: f.name.lower()) if folder.is_dir() else []
    photos = db.execute("SELECT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
                        "WHERE pa.album_id = ?", (album["id"],)).fetchall()
    gone = [(ph, path) for ph in photos for path in [photo_file(ph, db)] if not path.is_file()]
    if photos and not files and len(gone) == len(photos) and not trust_folder:
        raise OSError(f"the folder {folder} is empty. Nothing was removed; delete the album "
                      "if you want all its photos gone.")
    for ph, path in gone:
        db.execute("DELETE FROM photos WHERE id = ?", (ph["id"],))
        db.commit()
        remove_photo_files(ph, path)

    known = {ph["filename"] for ph in photos} - {ph["filename"] for ph, _ in gone}
    added, problems = 0, []
    for f in files:
        if f.name in known:
            continue
        try:
            with Image.open(f) as img:
                img.verify()
            img = Image.open(f)
        except (UnidentifiedImageError, OSError, SyntaxError):
            problems.append(f"{f.name}: not a valid image.")
            continue
        if img.format not in ALLOWED_FORMATS:
            img.close()
            problems.append(f"{f.name}: unsupported format {img.format}.")
            continue
        stem, ext = clean_filename(f.name, img.format)
        other = photo_named(db, stem)
        if other is not None:
            img.close()
            row = db.execute("SELECT a.title FROM photo_albums pa JOIN albums a ON a.id = pa.album_id "
                             "WHERE pa.photo_id = ?", (other["id"],)).fetchone()
            problems.append(f"{f.name}: a photo called “{other['filename']}” is already in "
                            f"“{row['title'] if row else 'another album'}”. Rename the file to add it.")
            continue
        try:
            width, height = make_thumbnail(img, THUMBS_DIR / thumb_name(stem + ext))
        except OSError as e:
            problems.append(f"{f.name}: {e}")
            continue
        finally:
            img.close()
        filename = stem + ext
        if filename != f.name:  # a name some file systems can't take, or the wrong extension
            try:
                if (folder / filename).exists():
                    raise OSError(f"“{filename}” is already there")
                f.rename(folder / filename)
            except OSError as e:
                (THUMBS_DIR / thumb_name(filename)).unlink(missing_ok=True)
                problems.append(f"{f.name}: couldn't rename it to “{filename}” ({e.strerror or e}).")
                continue
        ts = now()
        cur = db.execute(
            "INSERT INTO photos (filename, original_name, title, width, height, published, "
            "created_at, published_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (filename, f.name, Path(f.name).stem.replace("_", " ").replace("-", " ")[:200],
             width, height, int(publish), ts, ts if publish else None))
        db.execute("INSERT INTO photo_albums (photo_id, album_id) VALUES (?, ?)",
                   (cur.lastrowid, album["id"]))
        db.commit()
        added += 1
    return added, len(gone), problems


# Things the system or a NAS puts in folders (Synology's @eaDir thumbnails and #recycle,
# Windows' Thumbs.db, macOS' .DS_Store, …): never an album, never a photo, never counted.
FOLDER_JUNK = {"@eadir", "#recycle", "#snapshot", "thumbs.db", "desktop.ini"}


def is_folder_junk(path):
    return path.name.startswith(".") or path.name.lower() in FOLDER_JUNK


def folder_has_images(path):
    return any(f.is_file() and not is_folder_junk(f) and f.suffix.lower() in IMAGE_EXTENSIONS
               for f in path.iterdir())


def new_album_folders(db):
    """Folders in originals/ with photos in them that no album uses yet (case ignored, as
    Windows and NAS shares do), e.g. made over the network share."""
    used = {r[0].lower() for r in db.execute("SELECT folder FROM albums WHERE folder IS NOT NULL")}
    if not ORIGINALS_DIR.is_dir():
        return []
    return sorted((d.name for d in ORIGINALS_DIR.iterdir()
                   if d.is_dir() and not is_folder_junk(d) and d.name.lower() not in used
                   and folder_has_images(d)), key=str.lower)


def remove_folder_if_empty(folder):
    """Delete a folder that holds nothing but system files (see FOLDER_JUNK). Returns None
    when it's gone (or wasn't there), else why it stays."""
    if not folder.is_dir():
        return None
    left = [f for f in folder.iterdir() if not is_folder_junk(f)]
    if left:  # e.g. files that couldn't be added: deleting would lose them
        return f"its folder still holds {len(left)} other file{'' if len(left) == 1 else 's'}"
    try:
        for f in folder.iterdir():
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        folder.rmdir()
    except OSError as e:
        return f"its folder couldn't be removed ({e.strerror or e})"
    return None


def folder_leftovers(folder):
    """Files in a folder other than system files (see FOLDER_JUNK)."""
    return [f for f in folder.iterdir() if not is_folder_junk(f)] if folder.is_dir() else []


def remove_empty_album(db, album, delete_folder):
    """Delete an album without photos, and with `delete_folder` its folder. An album whose
    folder still holds other files (e.g. ones that couldn't be added) is kept: those
    would be lost, or the album made again at the next resync. Its playlists on Meural
    (the views holding only this album) go too, at the next Meural sync. Returns None
    when deleted, else why not."""
    if album["folder"]:
        folder = ORIGINALS_DIR / album["folder"]
        left = folder_leftovers(folder)
        if left:
            return f"its folder still holds {len(left)} other file{'' if len(left) == 1 else 's'}"
        if delete_folder:
            why = remove_folder_if_empty(folder)
            if why:
                return why
    own_views = db.execute(
        "SELECT v.* FROM publish_views v JOIN publish_view_albums va ON va.view_id = v.id "
        "WHERE va.album_id = ? AND (SELECT COUNT(*) FROM publish_view_albums o "
        "WHERE o.view_id = v.id) = 1", (album["id"],)).fetchall()
    drop = [v["gallery_id"] for v in own_views if v["gallery_id"]]
    if drop:
        queued = json.loads(db_setting(db, "meural_drop_galleries") or "[]")
        db_set_setting(db, "meural_drop_galleries", json.dumps(queued + drop))
    for v in own_views:
        if CANVAS_SLIDESHOW.state.get("view_id") == v["id"]:
            CANVAS_SLIDESHOW.stop()
        db.execute("DELETE FROM publish_views WHERE id = ?", (v["id"],))
    db.execute("DELETE FROM albums WHERE id = ?", (album["id"],))  # other views just lose it
    db.commit()
    return None


def storage_has_photos():
    """Whether the photo storage holds any photo at all. When it doesn't (e.g. a shared
    folder that isn't mounted), a resync must not take that as "everything was deleted"."""
    if not ORIGINALS_DIR.is_dir():
        return False
    for f in ORIGINALS_DIR.rglob("*"):
        parts = f.relative_to(ORIGINALS_DIR).parts  # not in @eaDir, #recycle, .hidden, …
        if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS and not any(
                p.startswith(".") or p.lower() in FOLDER_JUNK for p in parts):
            return True
    return False


def place_loose_photos(db):
    """Photos put straight in originals/ (e.g. over the network share) that are already in
    an album's folder under the same name (case and extension ignored, as for uploads):
    the file moves into that folder and replaces the one there, like an upload with the
    same name. The photo of that name keeps its title, caption and publish state, and
    goes to that album if it was elsewhere (e.g. <unsorted>); when its file changed, it
    gets a new thumbnail and its Meural copy is replaced at the next sync. A file that
    isn't a valid image replaces nothing, and neither does a name found in several album
    folders, unless one of them is the album of the photo with that name. Returns
    ([(filename, album title)], [ids of albums whose photos changed], [problems])."""
    if not ORIGINALS_DIR.is_dir():
        return [], [], []
    albums = db.execute("SELECT id, title, folder FROM albums WHERE folder IS NOT NULL AND folder != ?",
                        (ROOT_FOLDER,)).fetchall()

    def images(folder):
        return sorted((f for f in folder.iterdir() if f.is_file() and not is_folder_junk(f)
                       and f.suffix.lower() in IMAGE_EXTENSIONS), key=lambda f: f.name.lower())

    def key(f):
        return clean_filename(f.name, FORMAT_OF_EXTENSION[f.suffix.lower()])[0].lower()

    held = {}  # name (lower case, no extension) -> {album id: [its files with that name]}
    for a in albums:
        if (ORIGINALS_DIR / a["folder"]).is_dir():
            for f in images(ORIGINALS_DIR / a["folder"]):
                held.setdefault(key(f), {}).setdefault(a["id"], []).append(f)
    by_id = {a["id"]: a for a in albums}
    placed, touched, problems = [], [], []
    for f in images(ORIGINALS_DIR):
        if not held.get(key(f)):
            continue
        try:
            with Image.open(f) as img:
                img.verify()
            with Image.open(f) as img:
                fmt = img.format
        except (UnidentifiedImageError, OSError, SyntaxError):
            continue  # replaces nothing; the <unsorted> sync reports it
        if fmt not in ALLOWED_FORMATS:
            continue
        stem, ext = clean_filename(f.name, fmt)
        holders = held.get(stem.lower(), {})
        photo = photo_named(db, stem)
        row = photo and db.execute("SELECT a.id, a.folder FROM photo_albums pa JOIN albums a "
                                   "ON a.id = pa.album_id WHERE pa.photo_id = ?",
                                   (photo["id"],)).fetchone()
        if row and row["id"] in holders:
            target = by_id[row["id"]]
        elif len(holders) == 1:
            target = by_id[next(iter(holders))]
        else:
            continue  # in several album folders: which one would it be?
        filename = stem + ext
        if photo is not None and photo["filename"].lower() == filename.lower():
            filename = photo["filename"]  # the same file: keep its spelling
        else:
            filename = next((p.name for p in holders.get(target["id"], [])
                             if p.name.lower() == filename.lower()), filename)
        folder = ORIGINALS_DIR / target["folder"]
        changed = False
        if photo is not None:
            current = ORIGINALS_DIR / ((row["folder"] if row else None) or "") / photo["filename"]
            changed = current != f and not (current.is_file() and filecmp.cmp(current, f, shallow=False))
        dest = folder / filename
        try:
            os.replace(f, dest)
        except OSError as e:
            problems.append(f"{f.name}: couldn't move it into the folder of “{target['title']}” "
                            f"to replace the photo there ({e.strerror or e}).")
            continue
        for p in holders.get(target["id"], []):  # the one replaced, under another extension or case
            try:
                if p.exists() and not os.path.samefile(p, dest):  # (same file where case is ignored)
                    p.unlink()
            except OSError as e:
                app.logger.warning("Could not delete %s: %s", p, e)
        held[stem.lower()][target["id"]] = [dest]
        placed.append((filename, target["title"]))
        if photo is None:
            continue  # a new photo: the album's sync adds it
        if row and row["id"] != target["id"]:
            db.execute("UPDATE albums SET cover_photo_id = NULL WHERE id = ? AND cover_photo_id = ?",
                       (row["id"], photo["id"]))
            db.execute("UPDATE photo_albums SET album_id = ? WHERE photo_id = ?",
                       (target["id"], photo["id"]))
            touched += [row["id"], target["id"]]
        if changed or filename != photo["filename"]:
            width, height = photo["width"], photo["height"]
            if thumb_name(photo["filename"]) != thumb_name(filename):
                (THUMBS_DIR / thumb_name(photo["filename"])).unlink(missing_ok=True)
            try:
                with Image.open(dest) as img:
                    width, height = make_thumbnail(img, THUMBS_DIR / thumb_name(filename))
            except OSError as e:
                app.logger.warning("Could not make a thumbnail of %s: %s", filename, e)
            db.execute("UPDATE photos SET filename = ?, original_name = ?, width = ?, height = ? "
                       "WHERE id = ?", (filename, f.name if changed else photo["original_name"],
                                        width, height, photo["id"]))
        if changed:
            forget_published_copies(db, photo["id"])
            touched.append(target["id"])
        db.commit()
    return placed, touched, problems


def find_moved_photos(db):
    """Photos whose file was moved to another album's folder (e.g. over the network share):
    the file is gone from the photo's own album folder, and a file with the same name
    (case and extension ignored, as for uploads) that no photo there has yet turned up in
    exactly one other album's folder. The photo moves along to that album and keeps its
    title, caption, publish state and Meural link. Returns [(filename, from, to)]."""
    albums = db.execute("SELECT id, title, folder FROM albums WHERE folder IS NOT NULL").fetchall()
    new_files = {}  # stem (lower case) -> [(album, path)] of files no photo of that album has
    for a in albums:
        folder = ORIGINALS_DIR / a["folder"]
        if not folder.is_dir():
            continue
        have = {Path(r[0]).stem.lower() for r in db.execute(
            "SELECT p.filename FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
            "WHERE pa.album_id = ?", (a["id"],))}
        for f in folder.iterdir():
            if f.is_file() and not is_folder_junk(f) and f.suffix.lower() in IMAGE_EXTENSIONS \
                    and f.stem.lower() not in have:
                new_files.setdefault(f.stem.lower(), []).append((a, f))
    titles = {a["id"]: a["title"] for a in albums}
    moved = []
    photos = db.execute("SELECT p.*, pa.album_id, a.folder FROM photos p "
                        "JOIN photo_albums pa ON pa.photo_id = p.id "
                        "JOIN albums a ON a.id = pa.album_id WHERE a.folder IS NOT NULL").fetchall()
    for ph in photos:
        found = new_files.get(Path(ph["filename"]).stem.lower(), [])
        found = [(a, f) for a, f in found if a["id"] != ph["album_id"]]
        if len(found) != 1 or (ORIGINALS_DIR / ph["folder"] / ph["filename"]).is_file():
            continue  # still in its own folder, not found elsewhere, or in several places
        (to, f), = found
        filename = ph["filename"]
        if f.name != filename:  # e.g. other case or extension
            if clean_filename(f.name, FORMAT_OF_EXTENSION[f.suffix.lower()]) != os.path.splitext(f.name):
                continue  # a name that needs fixing: the album's sync adds it as a new photo
            filename = f.name
        db.execute("UPDATE albums SET cover_photo_id = NULL WHERE id = ? AND cover_photo_id = ?",
                   (ph["album_id"], ph["id"]))
        db.execute("UPDATE photo_albums SET album_id = ? WHERE photo_id = ?", (to["id"], ph["id"]))
        if filename != ph["filename"]:
            db.execute("UPDATE photos SET filename = ? WHERE id = ?", (filename, ph["id"]))
            if f.suffix.lower() != Path(ph["filename"]).suffix.lower():  # another file after all
                try:
                    width, height = make_thumbnail(f, THUMBS_DIR / thumb_name(filename))
                    db.execute("UPDATE photos SET width = ?, height = ? WHERE id = ?",
                               (width, height, ph["id"]))
                except OSError as e:
                    app.logger.warning("Could not make a thumbnail of %s: %s", f, e)
                forget_published_copies(db, ph["id"])
        db.commit()
        new_files[Path(ph["filename"]).stem.lower()].remove((to, f))
        moved.append((filename, titles[ph["album_id"]], to["title"]))
    return moved


def sync_all_folders(db, publish, delete_folders=False):
    """Resync with folders, for all albums at once: every folder in originals/ with photos
    that no album uses yet becomes an album named after it, a photo straight in originals/
    that's already in an album's folder replaces the one there, every album is synced with
    its folder (photos whose file is gone are removed, also when the whole folder is
    empty or gone), albums left without photos are deleted with their folder (never
    <unsorted>; with `delete_folders` also their folders, and empty folders without an
    album). When the storage holds
    no photos at all (e.g. a shared folder that isn't mounted), nothing is changed.
    Returns a summary dict."""
    summary = {"albums": 0, "added": 0, "removed": 0, "new": [], "deleted": [], "kept": [],
               "skipped": [], "errors": [], "problems": [], "meural": [], "playlists": [],
               "folders": [], "moved": [], "placed": [], "aborted": False}
    if not storage_has_photos():
        summary["aborted"] = True
        summary["errors"].append(
            f"There are no photos at all in {ORIGINALS_DIR}. Is the photo folder (or shared folder) "
            "there? Nothing was changed.")
        return summary
    for name in new_album_folders(db):
        if is_unsorted_title(name):
            summary["skipped"].append(f"“{name}”: that name is reserved for the {UNSORTED_TITLE} album.")
            continue
        db.execute("INSERT INTO albums (title, description, created_at, folder) VALUES (?, '', ?, ?)",
                   (name, now(), name))
        db.commit()
        summary["new"].append(name)
    summary["placed"], touched, problems = place_loose_photos(db)
    summary["problems"] += [f"“{UNSORTED_TITLE}”: {p}" for p in problems]
    for album_id in dict.fromkeys(touched):  # their playlists follow at the next Meural sync
        row = db.execute("SELECT title FROM albums WHERE id = ?", (album_id,)).fetchone()
        if row and cloud_mode() and album_synced(db, album_id) and row[0] not in summary["meural"]:
            summary["meural"].append(row[0])
    summary["moved"] = find_moved_photos(db)
    for _, src, dest in summary["moved"]:  # their playlists follow at the next Meural sync
        for title in (src, dest):
            row = db.execute("SELECT id FROM albums WHERE title = ?", (title,)).fetchone()
            if row and cloud_mode() and album_synced(db, row[0]) and title not in summary["meural"]:
                summary["meural"].append(title)
    albums = db.execute("SELECT * FROM albums ORDER BY folder != ?, title COLLATE NOCASE",
                        (ROOT_FOLDER,)).fetchall()
    for album in albums:
        try:
            added, removed, problems = sync_album_folder(db, album, publish, trust_folder=True)
        except OSError as e:
            summary["errors"].append(f"“{album['title']}” not synced: {e.strerror or e}")
            continue
        summary["albums"] += 1
        summary["added"] += added
        summary["removed"] += removed
        summary["problems"] += [f"“{album['title']}”: {p}" for p in problems]
        empty = album["folder"] != ROOT_FOLDER and not db.execute(
            "SELECT 1 FROM photo_albums WHERE album_id = ?", (album["id"],)).fetchone()
        if empty:
            synced = album_synced(db, album["id"])
            why = remove_empty_album(db, album, delete_folders)
            if why is None:
                summary["deleted"].append(album["title"])
                if synced:
                    summary["playlists"].append(album["title"])
            else:
                summary["kept"].append(f"“{album['title']}” is empty but wasn't deleted: {why}.")
        elif (added or removed) and cloud_mode() and album_synced(db, album["id"]) \
                and album["title"] not in summary["meural"]:
            summary["meural"].append(album["title"])
    used = {r[0].lower() for r in db.execute("SELECT folder FROM albums WHERE folder IS NOT NULL")}
    for d in sorted(ORIGINALS_DIR.iterdir(), key=lambda p: p.name.lower()) if delete_folders else []:
        if d.is_dir() and not is_folder_junk(d) and d.name.lower() not in used \
                and not any(not is_folder_junk(f) for f in d.iterdir()):
            if remove_folder_if_empty(d) is None:
                summary["folders"].append(d.name)
    return summary


def organize_album_folders():
    """Every album has a folder, holding its photos (see migrate.organize_album_folders)."""
    with closing(connect_db()) as db:
        migrate.organize_album_folders(db, ORIGINALS_DIR, free_folder_name)


def thumb_name(filename):
    return Path(filename).stem + ".jpg"


WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                    *(f"lpt{i}" for i in range(1, 10))}
IMAGE_EXTENSIONS = {e for exts in FORMAT_EXTENSIONS.values() for e in exts}
FORMAT_OF_EXTENSION = {e: fmt for fmt, exts in FORMAT_EXTENSIONS.items() for e in exts}


def clean_filename(original, fmt):
    """(stem, extension) for storing an upload under its own name, made safe for any
    file system (also a Windows or NAS share): no folders, none of < > : " / \\ | ? *
    or control characters, no leading or trailing dots and spaces. The extension is
    kept when it fits the image's format, otherwise the format's own is used."""
    name = unicodedata.normalize("NFC", (original or "").replace("\\", "/").rsplit("/", 1)[-1])
    stem, ext = os.path.splitext(name)
    if ext.lower() not in FORMAT_EXTENSIONS[fmt]:
        if ext.lower() not in IMAGE_EXTENSIONS:
            stem = name  # e.g. "IMG.1234": the dot is part of the name
        ext = ALLOWED_FORMATS[fmt]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")[:120].strip(" .")
    if not stem:
        stem = "photo"
    elif stem.lower() in WINDOWS_RESERVED:
        stem += "_"
    return stem, ext


def photo_named(db, stem, besides=None):
    """The photo stored under this name, compared without the extension (the thumbnail
    is name.jpg for any format) and without case (Windows and NAS shares ignore it)."""
    low = stem.lower()
    for r in db.execute("SELECT * FROM photos WHERE filename != ?", (besides or "",)):
        if Path(r["filename"]).stem.lower() == low:
            return r
    return None


def store_original(stream, original, fmt, album_id):
    """Save an upload in the album's folder under its own filename. A photo with the
    same name (in any album) is overwritten. Returns (filename, the photo that had that
    name or None)."""
    stem, ext = clean_filename(original, fmt)
    db = get_db()
    existing = photo_named(db, stem)
    folder = album_dir(db, album_id)
    old_path = photo_file(existing, db) if existing is not None else None
    filename = stem + ext
    if existing is not None and existing["filename"].lower() == filename.lower():
        filename = existing["filename"]  # same file; keep its spelling
    tmp = folder / f".upload-{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as out:
            shutil.copyfileobj(stream, out)
        os.replace(tmp, folder / filename)  # in one step: never a half-written photo
    finally:
        tmp.unlink(missing_ok=True)
    if old_path is not None and old_path != folder / filename:  # other extension or album
        old_path.unlink(missing_ok=True)
    return filename, existing


def forget_published_copies(db, photo_id):
    """The photo's file changed: the copies on Meural and Google Photos are replaced by
    the new file at their next sync."""
    forget_meural_copy(db, photo_id)
    # its old Google copy leaves the album at the next sync (Google can't delete it)
    db.execute("DELETE FROM google_items WHERE photo_id = ?", (photo_id,))


def forget_meural_copy(db, photo_id):
    """The photo's file changed: its Meural copy is deleted at the next sync and the new
    file is uploaded instead."""
    row = db.execute("SELECT item_id FROM meural_items WHERE photo_id = ?", (photo_id,)).fetchone()
    if row:
        drop = json.loads(db_setting(db, "meural_drop_items") or "[]")
        db_set_setting(db, "meural_drop_items", json.dumps(drop + [row["item_id"]]))
        db.execute("DELETE FROM meural_items WHERE photo_id = ?", (photo_id,))


THUMB_CROP_MIN = 20  # percent: the Thumbnail area setting (Appearance)
THUMB_REBUILD = {"running": False, "done": 0, "total": 0}  # its background rebuild


def thumb_crop():
    """The part of a photo its thumbnail shows (Settings → Appearance): a percentage of its
    width and height, around its centre. 100 is the whole photo. Read with a connection of
    its own, as thumbnails are also made outside a request."""
    with closing(connect_db()) as db:
        value = db_setting(db, "thumb_crop")
    try:
        return min(max(int(value), THUMB_CROP_MIN), 100)
    except (TypeError, ValueError):
        return 100


def make_thumbnail(source, dest, crop=None):
    """Thumbnail of an image (or image file): upright (EXIF rotation), the middle `crop`
    percent of it (default: the Thumbnail area setting), transparency flattened onto
    white. Returns the upright image's full (width, height)."""
    img = source if isinstance(source, Image.Image) else Image.open(source)
    thumb = ImageOps.exif_transpose(img)
    size = thumb.size
    crop = thumb_crop() if crop is None else crop
    if crop < 100:
        w, h = max(1, round(size[0] * crop / 100)), max(1, round(size[1] * crop / 100))
        left, top = (size[0] - w) // 2, (size[1] - h) // 2
        thumb = thumb.crop((left, top, left + w, top + h))
    thumb.thumbnail(THUMB_SIZE)
    if thumb.mode not in ("RGB", "L"):
        rgba = thumb.convert("RGBA")
        thumb = Image.new("RGB", rgba.size, "white")
        thumb.paste(rgba, mask=rgba.split()[3])
    thumb.save(dest, "JPEG", quality=85, optimize=True)
    return size


def rebuild_thumbnails(crop):
    """Make every photo's thumbnail again, after the Thumbnail area setting changed (in a
    thread of its own; progress in THUMB_REBUILD). A photo whose original can't be read
    keeps its old thumbnail."""
    try:
        with closing(connect_db()) as db:
            photos = db.execute("SELECT id, filename FROM photos").fetchall()
            THUMB_REBUILD.update(done=0, total=len(photos))
            for photo in photos:
                try:
                    with Image.open(photo_file(photo, db)) as img:
                        make_thumbnail(img, THUMBS_DIR / thumb_name(photo["filename"]), crop)
                except (OSError, Image.DecompressionBombError) as e:
                    app.logger.warning("Thumbnail of %s not remade: %s", photo["filename"], e)
                THUMB_REBUILD["done"] += 1
    finally:
        THUMB_REBUILD["running"] = False


def save_upload(file_storage, publish, album_id):
    """Validate an uploaded file as an image, store it and its thumbnail. A photo with the
    same filename is replaced. Returns (photo id, replaced)."""
    try:
        img = Image.open(file_storage.stream)
        img.verify()  # detects truncated/corrupt files
        file_storage.stream.seek(0)
        img = Image.open(file_storage.stream)
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise ValueError("not a valid image")
    if img.format not in ALLOWED_FORMATS:
        raise ValueError(f"unsupported format {img.format}")

    file_storage.stream.seek(0)
    filename, existing = store_original(file_storage.stream, file_storage.filename, img.format,
                                        album_id)

    width, height = make_thumbnail(img, THUMBS_DIR / thumb_name(filename))

    ts = now()
    db = get_db()
    if existing is not None:  # same name: this photo gets the new file, keeps its details
        if thumb_name(existing["filename"]) != thumb_name(filename):
            (THUMBS_DIR / thumb_name(existing["filename"])).unlink(missing_ok=True)
        publish_now = publish and not existing["published"]
        db.execute("UPDATE photos SET filename = ?, original_name = ?, width = ?, height = ?, "
                   "published = ?, published_at = ? WHERE id = ?",
                   (filename, file_storage.filename, width, height,
                    int(publish or existing["published"]),
                    ts if publish_now else existing["published_at"], existing["id"]))
        forget_published_copies(db, existing["id"])
        set_photo_album(existing["id"], album_id)
        db.commit()
        return existing["id"], True

    title = Path(file_storage.filename or "").stem.replace("_", " ").replace("-", " ")[:200]
    cur = db.execute(
        "INSERT INTO photos (filename, original_name, title, width, height, published, "
        "created_at, published_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (filename, file_storage.filename, title, width, height, int(publish), ts,
         ts if publish else None))
    set_photo_album(cur.lastrowid, album_id)
    db.commit()
    return cur.lastrowid, False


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
            photo_id, replaced = save_upload(f, publish, album_id)
            results.append({"name": f.filename, "ok": True, "id": photo_id, "replaced": replaced})
            if replaced:
                flash(f"{f.filename}: replaced the photo with the same name.", "ok")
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
        db.execute("UPDATE photos SET title = ?, caption = ?, keywords = ? WHERE id = ?",
                   (request.form.get("title", "")[:200],
                    request.form.get("caption", "")[:2000], keywords_from_form(), photo_id))
    if action == "save":
        flash("Saved.", "ok")
    elif action == "canvas":
        frames = canvas_frames(db) if local_mode() else []
        if not local_mode():
            flash(CLOUD_MODE_MSG, "error")
        elif not frames:
            flash("Add your Canvas's address first, under Settings → Meural Integration (Meural Local IP).", "error")
        else:
            try:
                jpeg = meural.prepare_jpeg(photo_file(photo, db), meural.LOCAL_MAX_EDGE)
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
        title = db.execute("SELECT title FROM albums WHERE id = ?", (target,)).fetchone()["title"]
        try:
            move_photo_file(db, photo, target)
        except OSError as e:
            flash(f"Not moved: {e.strerror or e}.", "error")
        else:
            set_photo_album(photo_id, target)
            flash(f"Moved to “{title}”.", "ok")
    elif action == "set_keywords":  # the photo's right-click menu (album page)
        db.execute("UPDATE photos SET keywords = ? WHERE id = ?", (keywords_from_form(), photo_id))
        flash("Keywords saved.", "ok")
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
        original = photo_file(photo, db)
        db.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
        db.commit()  # photo is gone from the site even if file removal fails below
        remove_photo_files(photo, original)
        flash("Deleted.", "ok")
    else:
        abort(400)
    db.commit()
    back = safe_next(url_for("admin"))
    return redirect(back + f"#photo-{photo_id}" if action not in ("delete", "move") else back)


def n_photos(n):
    return f"{n} photo{'' if n == 1 else 's'}"


@app.route("/admin/photos", methods=["POST"])
@login_required
def update_photos():
    """Photos dragged (one or a selection) on an album's page and dropped on another album
    (action "move": into it, with their originals) or on a keyword ("add_keyword" /
    "remove_keyword")."""
    db = get_db()
    ids = list(dict.fromkeys(i for i in request.form.getlist("photo_id", type=int) if i))[:2000]
    photos = [p for p in (db.execute("SELECT * FROM photos WHERE id = ?", (i,)).fetchone()
                          for i in ids) if p]
    if not photos:
        abort(400)
    action = request.form.get("action")
    if action == "move":
        target = album_from_form("move_to")
        if target is None:
            abort(400)
        title = db.execute("SELECT title FROM albums WHERE id = ?", (target,)).fetchone()["title"]
        moved, errors = 0, []
        for photo in photos:
            try:
                move_photo_file(db, photo, target)
            except OSError as e:
                errors.append(f"{photo['original_name'] or photo['filename']}: {e.strerror or e}")
                continue
            set_photo_album(photo["id"], target)
            db.commit()  # the file has moved: keep the database in step, photo by photo
            moved += 1
        if moved:
            flash(f"{n_photos(moved)} moved to “{title}”.", "ok")
        for e in errors[:5]:
            flash(f"Not moved: {e}.", "error")
        if len(errors) > 5:
            flash(f"… and {len(errors) - 5} more not moved.", "error")
    elif action in ("add_keyword", "remove_keyword"):
        new = parse_keywords(request.form.get("keyword"))[:1]
        if not new:
            abort(400)
        k = new[0]
        changed = full = 0
        for photo in photos:
            have = parse_keywords(photo["keywords"])
            has = k.lower() in (h.lower() for h in have)
            if action == "remove_keyword" and has:
                keep = [h for h in have if h.lower() != k.lower()]
            elif action == "add_keyword" and not has:
                if len(have) >= 30:
                    full += 1
                    continue
                keep = have + [k]
            else:
                continue
            db.execute("UPDATE photos SET keywords = ? WHERE id = ?", (", ".join(keep), photo["id"]))
            changed += 1
        db.commit()
        if action == "remove_keyword":
            flash(f"Keyword “{k}” removed from {n_photos(changed)}.", "ok")
        else:
            flash(f"Keyword “{k}” added to {n_photos(changed)}.", "ok")
        if full:
            flash(f"Not added to {n_photos(full)}: a photo has at most 30 keywords.", "error")
    else:
        abort(400)
    back = safe_next(url_for("admin"))
    return redirect(back if action == "move" else back + f"#photo-{photos[0]['id']}")


GITHUB_REPO = os.environ.get("PHOTO_GRID_GITHUB_REPO", updater.DEFAULT_REPO)
UPDATE_CHECK = {}  # last "check for updates" result


def current_version():
    return updater.installed_version(BASE_DIR, APP_VERSION)


@app.route("/admin/settings/update", methods=["POST"])
@login_required
def settings_update():
    action = request.form.get("action")
    back = redirect(url_for("settings_update_page"))
    if action == "check":
        UPDATE_CHECK.clear()
        try:
            UPDATE_CHECK.update(updater.check(GITHUB_REPO, current_version()))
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
            db_copy = updater.backup_database(DB_PATH, DATA_DIR / "backups", tag)
            how = updater.install(BASE_DIR, GITHUB_REPO, tag,
                                  DATA_DIR / "backups", log=app.logger.info)
            how += f"; database backed up to {db_copy.name}"
        except (updater.UpdateError, OSError, subprocess.SubprocessError, sqlite3.Error) as e:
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
        crop = request.form.get("thumb_crop", type=int)
        if theme not in THEMES or crop is None or not THUMB_CROP_MIN <= crop <= 100:
            abort(400)
        if theme != site_theme():
            set_setting("theme", theme)
            flash({"auto": "The site now follows each visitor's light or dark setting.",
                   "light": "The site now always uses the light theme.",
                   "dark": "The site now always uses the dark theme."}[theme], "ok")
        if crop != thumb_crop():
            if THUMB_REBUILD["running"]:
                flash("The thumbnails are still being remade. Try again when that's done.", "error")
            else:
                set_setting("thumb_crop", str(crop))
                set_setting("thumb_version", str(int(time.time())))  # new thumbnail URLs
                THUMB_REBUILD.update(running=True, done=0, total=0)
                threading.Thread(target=rebuild_thumbnails, args=(crop,), daemon=True,
                                 name="rebuild-thumbnails").start()
                flash(f"Thumbnails now show the middle {crop}% of each photo. "
                      "The existing ones are being remade.", "ok")
        return redirect(url_for("settings_appearance"))
    return render_template("settings_appearance.html", thumb_crop=thumb_crop(),
                           rebuild=THUMB_REBUILD, crop_min=THUMB_CROP_MIN)


@app.route("/admin/settings/meural", methods=["GET", "POST"])
@login_required
def settings_meural():
    if request.method == "POST":
        was_cloud, was_local = cloud_mode(), local_mode()
        cloud, local = request.form.get("meural_cloud") == "1", request.form.get("meural_local") == "1"
        set_setting("meural_cloud", "1" if cloud else "0")
        set_setting("meural_local", "1" if local else "0")
        if not local and not ha_enabled() and CANVAS_SLIDESHOW.state["running"]:
            CANVAS_SLIDESHOW.stop()  # no screen left (with Home Assistant on, it goes on there)
        if not (cloud or local) and (was_cloud or was_local):
            flash("Meural integration switched off. Your Meural login and settings are kept "
                  "for when you switch a mode back on.", "ok")
        else:
            if cloud != was_cloud:
                flash("Meural Cloud mode on: albums and views can be synced to Meural playlists."
                      if cloud else "Meural Cloud mode off: nothing is synced to Meural playlists. "
                      "What's already on the Canvas stays there.", "ok")
            if local != was_local:
                flash("Meural Local mode on: the slideshow and Show on Canvas work over your "
                      "network." if local else "Meural Local mode off: the slideshow and Show "
                      "on Canvas are off.", "ok")
        frames_changed = False
        if local_mode() and request.form.get("action") == "find":
            addresses = addresses_from_account()
            frames_changed = addresses is not None and update_canvas_frames(addresses)
        elif local_mode() and "addresses" in request.form:
            addresses = [a.strip() for a in re.split(r"[,\s]+", request.form["addresses"]) if a.strip()]
            if addresses != [f["address"] for f in canvas_frames(get_db())]:
                frames_changed = update_canvas_frames(addresses)
        if not frames_changed and not get_flashed_messages_peek():
            flash("Settings saved.", "ok")
        return redirect(url_for("settings_meural"))
    return render_template("settings_meural.html", meural_enabled=meural_enabled(),
                           cloud_on=cloud_mode(), local_on=local_mode(),
                           meural_connected=get_setting("meural_auth") is not None,
                           meural_running=MEURAL_SYNC.state["running"],
                           account=get_setting("meural_account"), pending=meural_pending_message(),
                           frames=canvas_frames(get_db()), sync=MEURAL_SYNC.state,
                           cleared=json.loads(get_setting("meural_cleared") or "null"),
                           device_name=meural.device_name, **cloud_devices())


def cloud_devices():
    """{"devices", "device_error"}: the frames on the connected Meural account."""
    client = meural_client(get_db()) if cloud_mode() else None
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
        for f in folder.rglob("*"):
            if f.is_file() and not f.name.startswith("."):
                count += 1
                size += f.stat().st_size
    return count, size


def photos_left_behind():
    return migrate.photos_left_behind(DATA_DIR, PHOTOS_DIR)


def rename_to_original_names():
    """See migrate.rename_to_original_names. Returns (renamed, missing, taken)."""
    return migrate.rename_to_original_names(
        get_db(), thumbs_dir=THUMBS_DIR, formats=ALLOWED_FORMATS, photo_file=photo_file,
        clean_filename=clean_filename, photo_named=photo_named, thumb_name=thumb_name,
        make_thumbnail=make_thumbnail)


@app.route("/admin/settings/storage", methods=["GET", "POST"])
@login_required
def settings_storage():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "rename":
            if migrate.STORAGE_MOVE["running"]:
                flash("Photos are being moved. Try again when that's done.", "error")
            else:
                renamed, skipped, taken = rename_to_original_names()
                flash(f"{renamed} photo{'' if renamed == 1 else 's'} now "
                      f"{'has its' if renamed == 1 else 'have their'} original filename."
                      + (f" {skipped} couldn't be renamed (file missing or in use)." if skipped else "")
                      + (f" {taken} keep their current name, because another photo already has "
                         "their original name." if taken else ""),
                      "ok" if not (skipped or taken) else "error")
            return redirect(url_for("settings_storage"))
        if action == "folders_sync":
            if migrate.STORAGE_MOVE["running"]:
                flash("Photos are being moved. Try again when that's done.", "error")
                return redirect(url_for("settings_storage"))
            publish = request.form.get("publish") == "1"
            delete_folders = request.form.get("delete_folders") == "1"
            set_setting("folders_sync_publish", "1" if publish else "0")
            set_setting("folders_sync_delete_folders", "1" if delete_folders else "0")
            r = sync_all_folders(get_db(), publish, delete_folders=delete_folders)
            if r["aborted"]:
                flash(r["errors"][0], "error")
                return redirect(url_for("settings_storage"))
            n = len(r["new"])
            flash(f"Synced {r['albums']} album{'' if r['albums'] == 1 else 's'} with their folders: "
                  f"{r['added']} photo{'' if r['added'] == 1 else 's'} added, {r['removed']} removed."
                  + (f" {len(r['moved'])} photo{'' if len(r['moved']) == 1 else 's'} moved to another "
                     "album: " + ", ".join(f"“{f}” to “{d}”" for f, _, d in r["moved"][:10])
                     + (f" and {len(r['moved']) - 10} more" if len(r["moved"]) > 10 else "") + "."
                     if r["moved"] else "")
                  + (f" {len(r['placed'])} photo{'' if len(r['placed']) == 1 else 's'} straight in originals "
                     f"moved into {'its' if len(r['placed']) == 1 else 'their'} album's folder, replacing "
                     "the one there: " + ", ".join(f"“{f}” to “{d}”" for f, d in r["placed"][:10])
                     + (f" and {len(r['placed']) - 10} more" if len(r["placed"]) > 10 else "") + "."
                     if r["placed"] else "")
                  + (f" {n} new album{'' if n == 1 else 's'} for new folders: "
                     + ", ".join(f"“{t}”" for t in r["new"]) + "." if n else "")
                  + (f" {len(r['deleted'])} empty album{'' if len(r['deleted']) == 1 else 's'} deleted: "
                     + ", ".join(f"“{t}”" for t in r["deleted"]) + "." if r["deleted"] else "")
                  + (" The Meural playlist of " + ", ".join(f"“{t}”" for t in r["playlists"])
                     + " is deleted at the next Meural sync." if r["playlists"] else "")
                  + (f" {len(r['folders'])} empty folder{'' if len(r['folders']) == 1 else 's'} "
                     "deleted: " + ", ".join(f"“{t}”" for t in r["folders"]) + "." if r["folders"] else "")
                  + (" Click Resync with Meural on " + ", ".join(f"“{t}”" for t in r["meural"])
                     + " to update " + ("its playlist" if len(r["meural"]) == 1 else "their playlists")
                     + " too." if r["meural"] else ""),
                  "ok" if not (r["errors"] or r["problems"] or r["skipped"] or r["kept"]) else "error")
            for msg in r["errors"] + r["skipped"] + r["kept"] + r["problems"][:20]:
                flash(msg, "error")
            if len(r["problems"]) > 20:
                flash(f"…and {len(r['problems']) - 20} more files that couldn't be added.", "error")
            return redirect(url_for("settings_storage"))
        if action != "move":
            abort(400)
        if not migrate.STORAGE_MOVE["running"] and photos_left_behind():
            threading.Thread(target=migrate.move_old_photos, daemon=True, name="move-photos",
                             args=(DATA_DIR, PHOTOS_DIR, organize_album_folders)).start()
        return redirect(url_for("settings_storage"))
    db = get_db()
    photo_count = db.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
    missing = sum(1 for r in db.execute("SELECT id, filename FROM photos").fetchall()
                  if not photo_file(r, db).is_file())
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
        left_behind=len(photos_left_behind()), move=migrate.STORAGE_MOVE,
        generated=len(migrate.photos_with_generated_names(db)), new_folders=new_album_folders(db),
        sync_publish=get_setting("folders_sync_publish") == "1",
        sync_delete_folders=get_setting("folders_sync_delete_folders") == "1")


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
                           git_checkout=updater.is_git_checkout(BASE_DIR),
                           check=UPDATE_CHECK, version_list=version_list())


def version_list():
    """The versions from the last check, for "All versions": [{tag, state, self_updating}]
    with state "installed", "newer" or "older"."""
    cur = updater.parse_version(current_version()) or (0, 0, 0)
    out = []
    for tag in UPDATE_CHECK.get("versions", []):
        v = updater.parse_version(tag)
        out.append({"tag": tag, "self_updating": v >= updater.SELF_UPDATING,
                    "state": "installed" if v == cur else "newer" if v > cur else "older"})
    return out


# ----------------------------------------------------------------------- meural
# One-way sync: each view (a set of albums) becomes a Meural playlist ("gallery")
# with the photos of its albums, optionally sent to one or more Canvas frames.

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


def slideshow_frames():
    """The Canvas frames the slideshow sends to: those set, in Local mode only."""
    with closing(connect_db()) as db:
        return canvas_frames(db) if db_setting(db, "meural_local") == "1" else []


def slideshow_to_home_assistant():
    with closing(connect_db()) as db:
        return db_setting(db, "ha_enabled") == "1"


CANVAS_SLIDESHOW = meural.LocalSlideshow(connect_db, photo_file, slideshow_frames,
                                         save_slideshow, slideshow_to_home_assistant)
SLIDESHOW_INTERVALS = [(30, "30 seconds"), (60, "1 minute"), (120, "2 minutes"),
                       (300, "5 minutes"), (600, "10 minutes"), (900, "15 minutes"),
                       (1800, "30 minutes"), (3600, "1 hour"), (10800, "3 hours")]


def resume_slideshow():
    """After a restart, carry on with the slideshow that was running."""
    db = connect_db()
    try:
        raw = db_setting(db, "canvas_slideshow")
        # the slideshow needs a screen: the Canvas (Local mode) or Home Assistant
        on = db_setting(db, "meural_local") == "1" or db_setting(db, "ha_enabled") == "1"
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
    """The old Publish page: views are on the Views page now."""
    return redirect(url_for("meural_slideshow") + "#views")


def views_context(db):
    """What the Views page (slideshow.html, _views.html) needs."""
    client = meural_client(db) if cloud_mode() else None
    devices, device_error = [], None
    if client:
        try:
            devices = client.devices()
        except meural.MeuralError as e:
            device_error = str(e)
    return {"connected": client is not None, "cloud_on": cloud_mode(), "local_on": local_mode(),
            "ha_on": ha_enabled(), "slideshow_on": local_mode() or ha_enabled(),
            "account_saved": get_setting("meural_auth") is not None,
            "devices": devices, "device_error": device_error,
            "device_name": meural.device_name, "albums": album_summaries(admin=True),
            "views": publish_views(db), "sync": MEURAL_SYNC.state}


def publish_views(db):
    """All views with their album ids and photo counts, by name."""
    views = [dict(v) for v in db.execute(
        "SELECT * FROM publish_views ORDER BY title COLLATE NOCASE, id")]
    for v in views:
        v["album_ids"] = [r[0] for r in db.execute(
            "SELECT album_id FROM publish_view_albums WHERE view_id = ?", (v["id"],))]
        c = db.execute("SELECT COUNT(*), COALESCE(SUM(p.published), 0) FROM photos p "
                       "JOIN photo_albums pa ON pa.photo_id = p.id "
                       "JOIN publish_view_albums va ON va.album_id = pa.album_id "
                       "WHERE va.view_id = ?", (v["id"],)).fetchone()
        v["photo_count"], v["published_count"] = c[0], c[1]
    return views


def view_albums_from_form(db):
    """The album ids ticked in the form, if those albums exist."""
    ids = {int(a) for a in request.form.getlist("albums") if a.isdigit()}
    return [r[0] for r in db.execute("SELECT id FROM albums ORDER BY title COLLATE NOCASE")
            if r[0] in ids]


def set_view_albums(db, view_id, album_ids):
    db.execute("DELETE FROM publish_view_albums WHERE view_id = ?", (view_id,))
    db.executemany("INSERT INTO publish_view_albums (view_id, album_id) VALUES (?, ?)",
                   [(view_id, a) for a in album_ids])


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


def run_meural_sync(view_ids, job_name, drop_galleries=()):
    """Publish the given views in the background, then delete Meural copies of
    photos no view needs any more. `drop_galleries` are playlists to delete
    first (from views that were deleted)."""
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
            replaced = json.loads(db_setting(db, "meural_drop_items") or "[]")
            for item_id in replaced:  # old copies of photos whose file was replaced
                client.delete_item(item_id)
                db.execute("DELETE FROM meural_view_items WHERE item_id = ?", (item_id,))
                db.commit()
            if replaced:
                log(f"Deleted {len(replaced)} old cop{'y' if len(replaced) == 1 else 'ies'} of "
                    "replaced photos on Meural; the new files are uploaded now.")
            db_set_setting(db, "meural_drop_items", None)
            failed = 0
            for view_id in view_ids:
                try:
                    meural.sync_view(client, db, view_id, photo_file, author, log)
                except meural.AuthError:
                    raise
                except meural.PartialSync:
                    failed += 1  # already recorded on the view
                except Exception as e:
                    failed += 1
                    log(f"View {view_id}: {e}")
                    db.execute("UPDATE publish_views SET last_sync = ?, last_result = ?, "
                               "last_ok = 0 WHERE id = ?", (now(), str(e)[:500], view_id))
                    db.commit()
            if failed:
                raise meural.MeuralError(f"{failed} view(s) didn't sync completely. "
                                         "Run the sync again to retry.")
            meural.cleanup_items(client, db, log)

    return MEURAL_SYNC.start(job_name, job)


def delete_view(db, view):
    """Delete a view, stop its slideshow, and delete its Meural playlist plus the
    photos no other view uses (at the next sync when not connected)."""
    db.execute("DELETE FROM publish_views WHERE id = ?", (view["id"],))
    db.commit()
    if CANVAS_SLIDESHOW.state.get("view_id") == view["id"]:
        CANVAS_SLIDESHOW.stop()
        flash("Its slideshow was stopped.", "ok")
    if view["gallery_id"] and (not cloud_mode() or meural_client(db) is None):
        drop = json.loads(get_setting("meural_drop_galleries") or "[]")
        set_setting("meural_drop_galleries", json.dumps(drop + [view["gallery_id"]]))
    elif view["gallery_id"] or view["last_sync"]:
        run_meural_sync(cleanup_view_ids(db), "clean-up",
                        [view["gallery_id"]] if view["gallery_id"] else [])


def unsync_view(db, view):
    """Take a view off Meural (its playlist and the photos no other view uses) but keep
    the view itself, e.g. for the slideshow."""
    db.execute("UPDATE publish_views SET on_meural = 0, gallery_id = NULL, gallery_name = NULL, "
               "last_sync = NULL, last_result = NULL, last_ok = NULL WHERE id = ?", (view["id"],))
    db.execute("DELETE FROM meural_view_items WHERE view_id = ?", (view["id"],))
    db.commit()
    run_meural_sync(cleanup_view_ids(db), "clean-up",
                    [view["gallery_id"]] if view["gallery_id"] else [])


def cleanup_view_ids(db):
    """Views to sync along with a clean-up: those on Meural, none without Cloud mode
    (then only the playlist is deleted, plus photos no view on Meural uses)."""
    if not cloud_mode():
        return []
    return [r[0] for r in db.execute("SELECT id FROM publish_views WHERE on_meural = 1")]


@app.route("/admin/albums/<int:album_id>/meural", methods=["POST"])
@login_required
def meural_send_album(album_id):
    """Sync an album to the Canvas as a playlist (action "sync", also to resync), or take
    it off Meural again ("unsync"). The playlist is the view holding just this album,
    made the first time (it then also shows under Views)."""
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        abort(404)
    back = redirect(url_for("admin", album=album_id))
    client = meural_client(db)
    if client is None:
        flash("Connect your Meural account in Settings → Meural Integration first.", "error")
        return back
    view_id = album_view_id(db, album_id)
    view = db.execute("SELECT * FROM publish_views WHERE id = ?", (view_id,)).fetchone()         if view_id else None
    action = request.form.get("action", "sync")
    if not cloud_mode():
        flash(LOCAL_MODE_MSG, "error")
        return back
    if action == "unsync":
        if view is None:
            flash(f"“{album['title']}” isn't on Meural.", "error")
        elif MEURAL_SYNC.state["running"]:
            flash("A sync is running. Try again when it's done.", "error")
        else:
            unsync_view(db, view)
            flash(f"“{album['title']}” no longer syncs to Meural. Its playlist is being "
                  "deleted from the Canvas.", "ok")
        return back
    if action != "sync":
        abort(400)
    devices = view["devices"] if view else ""
    if not devices:  # new, or taken off the frames: send it to every frame on the account
        try:
            devices = ",".join(str(d["id"]) for d in client.devices())
        except meural.MeuralError as e:
            flash(f"Couldn't load your Canvas frames: {e}", "error")
            return back
    if view is None:
        view_id = db.execute("INSERT INTO publish_views (title, created_at, devices) "
                             "VALUES (?, ?, ?)", (album["title"], now(), devices)).lastrowid
        set_view_albums(db, view_id, [album_id])
    else:
        db.execute("UPDATE publish_views SET title = ?, devices = ?, on_meural = 1 WHERE id = ?",
                   (album["title"], devices, view_id))  # the playlist follows a renamed album
    db.commit()
    if not run_meural_sync([view_id], f"“{album['title']}”"):
        flash("A sync is already running. Try again when it's done.", "error")
    return back


@app.route("/admin/meural/views", methods=["POST"])
@login_required
def create_view():
    db = get_db()
    title = request.form.get("title", "").strip()[:200]
    albums = view_albums_from_form(db)
    if not title:
        flash("Give the view a name.", "error")
        return redirect(url_for("meural_slideshow") + "#new-view")
    cur = db.execute("INSERT INTO publish_views (title, created_at, devices) VALUES (?, ?, '')",
                     (title, now()))
    set_view_albums(db, cur.lastrowid, albums)
    db.commit()
    flash(f"View “{title}” created.", "ok")
    return redirect(url_for("meural_slideshow") + f"#view-{cur.lastrowid}")


@app.route("/admin/meural/views/<int:view_id>", methods=["POST"])
@login_required
def meural_view(view_id):
    db = get_db()
    view = db.execute("SELECT * FROM publish_views WHERE id = ?", (view_id,)).fetchone()
    if view is None:
        abort(404)
    action = request.form.get("action")
    back = url_for("meural_slideshow") + f"#view-{view_id}"
    send_to = None
    if action and action.startswith("send:"):
        # "Send to <Canvas>": save the view and sync it to Meural as a playlist on that frame
        send_to = action[5:]
        if not send_to.isalnum():
            abort(400)
        action = "sync"
    if action in ("save", "sync"):
        title = request.form.get("title", "").strip()[:200] or view["title"]
        devices = [d for d in (view["devices"] or "").split(",") if d]
        if send_to and send_to not in devices:
            devices.append(send_to)
        devices = ",".join(devices)
        drafts = int(request.form.get("include_drafts") == "1")
        db.execute("UPDATE publish_views SET title = ?, devices = ?, include_drafts = ? "
                   "WHERE id = ?", (title, devices, drafts, view_id))
        set_view_albums(db, view_id, view_albums_from_form(db))
        db.commit()
        if action == "sync" and not cloud_mode():
            flash("View saved. " + LOCAL_MODE_MSG, "error")
        elif action == "sync" and meural_client(db) is None:
            flash("View saved. Connect your Meural account in Settings → Meural Integration to send it "
                  "to Meural.", "error")
        elif action == "sync":
            db.execute("UPDATE publish_views SET on_meural = 1 WHERE id = ?", (view_id,))
            db.commit()
            if not run_meural_sync([view_id], f"“{title}”"):
                flash("A sync is already running. Try again when it's done.", "error")
        else:
            flash(f"View “{title}” saved.", "ok")
    elif action == "rename":
        title = request.form.get("title", "").strip()[:200]
        if title and title != view["title"]:
            db.execute("UPDATE publish_views SET title = ? WHERE id = ?", (title, view_id))
            db.commit()
            flash(f"View “{view['title']}” renamed to “{title}”."
                  + (" Its Meural playlist follows at the next sync." if view["on_meural"] else ""), "ok")
    elif action == "delete":
        if MEURAL_SYNC.state["running"]:
            flash("A sync is running. Try again when it's done.", "error")
            return redirect(back)
        delete_view(db, view)
        flash(f"View “{view['title']}” deleted.", "ok")
        return redirect(url_for("meural_slideshow") + "#views")
    else:
        abort(400)
    return redirect(back)


@app.route("/admin/meural/sync", methods=["POST"])
@login_required
def meural_sync_all():
    ids = [r[0] for r in get_db().execute("SELECT id FROM publish_views WHERE on_meural = 1")]
    if not cloud_mode():
        flash(LOCAL_MODE_MSG, "error")
    elif meural_client() is None:
        flash("Connect your Meural account in Settings → Meural Integration first.", "error")
    elif not ids and not get_setting("meural_drop_galleries"):
        flash("There are no views to publish yet.", "error")
    elif not run_meural_sync(ids, "all views"):
        flash("A sync is already running.", "error")
    return redirect(url_for("meural_slideshow") + "#views")


@app.route("/admin/meural/clear", methods=["POST"])
@login_required
def meural_clear():
    """Take every playlist and photo off all Canvas frames (nothing is deleted
    from the Meural library) and stop sending views to them."""
    if not cloud_mode():
        flash(LOCAL_MODE_MSG, "error")
        return redirect(safe_next(url_for("settings_meural")))

    def job(log):
        with closing(connect_db()) as db:
            client = meural_client(db)
            if client is None:
                raise meural.AuthError("Not connected to Meural.")
            view_devices = {str(r["id"]): r["devices"] for r in db.execute(
                "SELECT id, devices FROM publish_views WHERE devices != ''")}
            db.execute("UPDATE publish_views SET devices = ''")
            db.commit()
            removed = {}
            try:
                removed = meural.clear_devices(client, [d["id"] for d in client.devices()], log)
            finally:
                # keep what we removed so Undo can put it back, even after a partial run
                anything = any(v["galleries"] or v["items"] for v in removed.values())
                if anything or view_devices:
                    db_set_setting(db, "meural_cleared", json.dumps(
                        {"removed": removed, "view_devices": view_devices, "at": now()}))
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
    return redirect(safe_next(url_for("meural_slideshow")))


@app.route("/admin/meural/restore", methods=["POST"])
@login_required
def meural_restore():
    if not cloud_mode():
        flash(LOCAL_MODE_MSG, "error")
        return redirect(safe_next(url_for("settings_meural")))

    def job(log):
        with closing(connect_db()) as db:
            client = meural_client(db)
            saved = json.loads(db_setting(db, "meural_cleared") or "null")
            if client is None or not saved:
                raise meural.MeuralError("Nothing to put back.")
            meural.restore_devices(client, saved["removed"], log)
            for view_id, devices in saved.get("view_devices", {}).items():
                db.execute("UPDATE publish_views SET devices = ? WHERE id = ? AND devices = ''",
                           (devices, int(view_id)))
            db.commit()
            db_set_setting(db, "meural_cleared", None)

    if not MEURAL_SYNC.start("putting photos back on the Canvas", job):
        flash("A sync is running. Try again when it's done.", "error")
    return redirect(safe_next(url_for("meural_slideshow")))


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
        if CANVAS_SLIDESHOW.state["running"] and not ha_enabled():
            CANVAS_SLIDESHOW.stop()
        flash("Canvas addresses removed."
              + (" The slideshow goes on in Home Assistant." if CANVAS_SLIDESHOW.state["running"] else ""),
              "ok")
    return True


@app.route("/admin/slideshow")
@login_required
def meural_slideshow():
    context = views_context(get_db())
    keywords = {}  # a view has the keywords of the photos it shows
    for r in get_db().execute(
            "SELECT v.id, p.keywords FROM publish_views v "
            "JOIN publish_view_albums va ON va.view_id = v.id "
            "JOIN photo_albums pa ON pa.album_id = va.album_id JOIN photos p ON p.id = pa.photo_id "
            "WHERE p.keywords != '' AND (p.published = 1 OR v.include_drafts)"):
        keywords.setdefault(r[0], []).append(r[1])
    for v in context["views"]:
        v["keywords"] = all_keywords(keywords.get(v["id"], []))
    sort = chosen_sort("name")
    return render_template("slideshow.html", frames=canvas_frames(get_db()),
                           slideshow=CANVAS_SLIDESHOW.state, intervals=SLIDESHOW_INTERVALS,
                           slideshow_last={"shuffle": get_setting("slideshow_shuffle") == "1",
                                           "include_drafts": get_setting("slideshow_include_drafts") == "1"},
                           sort=sort, view_groups=sort_groups(
                               context["views"], sort, lambda v: v["title"],
                               lambda v: v["created_at"], lambda v: v["keywords"]),
                           **context)


@app.route("/admin/views/<int:view_id>")
@login_required
def view_page(view_id):
    """The photos of a view: those of its albums, as the slideshow and Meural get them
    (drafts only if the view includes them)."""
    db = get_db()
    view = db.execute("SELECT * FROM publish_views WHERE id = ?", (view_id,)).fetchone()
    if view is None:
        abort(404)
    photos = db.execute(
        PHOTOS_SQL + " JOIN publish_view_albums va ON va.album_id = pa.album_id "
        "WHERE va.view_id = ? AND (p.published = 1 OR ?) "
        "ORDER BY p.published_at DESC, p.id DESC", (view_id, view["include_drafts"])).fetchall()
    in_albums = db.execute(
        "SELECT a.id, a.title FROM albums a JOIN publish_view_albums va ON va.album_id = a.id "
        "WHERE va.view_id = ? ORDER BY a.title COLLATE NOCASE", (view_id,)).fetchall()
    sort, keyword = chosen_sort("date"), keyword_arg()
    return render_template("index.html", photos=photos, view=view, in_albums=in_albums,
                           sort=sort, keyword=keyword,
                           keywords=all_keywords(p["keywords"] for p in photos),
                           groups=sorted_photos(photos, sort, keyword))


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
    elif action == "start" and not (local_mode() or ha_enabled()):
        flash(CLOUD_MODE_MSG, "error")
    elif action == "start":
        view_id = request.form.get("view_id", type=int)
        interval = request.form.get("interval", type=int)
        if interval not in dict(SLIDESHOW_INTERVALS) or not get_db().execute(
                "SELECT 1 FROM publish_views WHERE id = ?", (view_id,)).fetchone():
            abort(400)
        if not slideshow_frames() and not ha_enabled():
            flash("Add your Canvas first, or switch on Home Assistant in Settings.", "error")
            return back
        shuffle = request.form.get("shuffle") == "1"
        include_drafts = request.form.get("include_drafts") == "1"
        set_setting("slideshow_shuffle", "1" if shuffle else "0")
        set_setting("slideshow_include_drafts", "1" if include_drafts else "0")
        CANVAS_SLIDESHOW.start({"view_id": view_id, "interval": interval,
                                "shuffle": shuffle, "include_drafts": include_drafts})
        time.sleep(1)
        flash("Slideshow started.", "ok")
    else:
        abort(400)
    return back


@app.route("/admin/slideshow/status")
@login_required
def slideshow_status():
    """The slideshow's photo on show, for the Views page to keep its thumbnail current."""
    st = CANVAS_SLIDESHOW.state
    cur = st.get("current") or {}
    photo = None
    if cur.get("filename"):
        photo = {"id": cur["id"], "title": cur.get("title") or f"photo {cur['id']}",
                 "thumb": url_for("image", kind="thumb", name=cur["filename"],
                                  v=get_setting("thumb_version") or None),
                 "url": url_for("photo_page", photo_id=cur["id"])}
    return jsonify(running=st["running"], view_id=st.get("view_id"), photo=photo,
                   sent_at=st.get("sent_at"), note=st.get("note"), error=st.get("error"))


@app.route("/admin/meural/status")
@login_required
def meural_status():
    return jsonify(MEURAL_SYNC.state)


# --------------------------------------------------------------- home assistant
# The slideshow's photo on show, for Home Assistant: its Generic Camera integration
# fetches /ha/<token>/photo.jpg (a picture card shows it), a REST sensor can read the
# title and caption from photo.json, and a REST command can POST next. Home Assistant
# can't log in, and the slideshow may show drafts, so the links hold a secret token.

def ha_token():
    """The secret in the Home Assistant links, made when first needed."""
    token = get_setting("ha_token")
    if not token:
        token = secrets.token_urlsafe(24)
        set_setting("ha_token", token)
    return token


def check_ha_token(token):
    """404 unless Home Assistant is on and the link's token is right."""
    saved = get_setting("ha_token") or ""
    if not (ha_enabled() and saved and secrets.compare_digest(token, saved)):
        abort(404)


_HA_PLACEHOLDER = {}


def ha_placeholder():
    """A dark picture saying the slideshow hasn't shown a photo yet."""
    if "jpeg" not in _HA_PLACEHOLDER:
        img = Image.new("RGB", (1280, 720), (24, 24, 27))
        draw = ImageDraw.Draw(img)
        text = f"{app.config['SITE_TITLE']}\nStart the slideshow on the Views page"
        font = ImageFont.load_default(size=40)
        box = draw.multiline_textbbox((0, 0), text, font=font, align="center", spacing=16)
        draw.multiline_text(((1280 - box[2]) / 2, (720 - box[3]) / 2), text, font=font,
                            fill=(170, 170, 178), align="center", spacing=16)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85)
        _HA_PLACEHOLDER["jpeg"] = out.getvalue()
    return _HA_PLACEHOLDER["jpeg"]


@app.route("/ha/<token>/photo.jpg")
def ha_photo(token):
    check_ha_token(token)
    resp = app.response_class(CANVAS_SLIDESHOW.image or ha_placeholder(), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/ha/<token>/photo.json")
def ha_info(token):
    check_ha_token(token)
    shown = CANVAS_SLIDESHOW.shown or {}
    return jsonify(running=CANVAS_SLIDESHOW.state["running"], title=shown.get("title") or "",
                   caption=shown.get("caption") or "", album=shown.get("album") or "",
                   view=shown.get("view") or "", photo_id=shown.get("id"),
                   shown_at=shown.get("shown_at"))


@app.route("/ha/<token>/next", methods=["POST"])
def ha_next(token):
    check_ha_token(token)
    if not CANVAS_SLIDESHOW.state["running"]:
        return jsonify(ok=False, error="The slideshow isn't running."), 409
    CANVAS_SLIDESHOW.next()
    return jsonify(ok=True)


@app.route("/admin/settings/homeassistant", methods=["GET", "POST"])
@login_required
def settings_homeassistant():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save":
            on = request.form.get("ha_enabled") == "1"
            was = ha_enabled()
            set_setting("ha_enabled", "1" if on else "0")
            if on:
                ha_token()
            if on and not was:
                flash("Home Assistant on. Add the camera in Home Assistant with the link below, then "
                      "start the slideshow on the Views page.", "ok")
            elif was and not on:
                if CANVAS_SLIDESHOW.state["running"] and not slideshow_frames():
                    CANVAS_SLIDESHOW.stop()  # it has no screen left
                flash("Home Assistant off: the links below stop working.", "ok")
            else:
                flash("Settings saved.", "ok")
        elif action == "new_token":
            set_setting("ha_token", secrets.token_urlsafe(24))
            flash("New links made: the old ones stop working. Update them in Home Assistant.", "ok")
        else:
            abort(400)
        return redirect(url_for("settings_homeassistant"))
    on = ha_enabled()
    token = ha_token() if on else None
    base = request.host_url.rstrip("/")
    return render_template(
        "settings_homeassistant.html", ha_on=on, slideshow=CANVAS_SLIDESHOW.state,
        photo_url=f"{base}/ha/{token}/photo.jpg" if on else None,
        info_url=f"{base}/ha/{token}/photo.json" if on else None,
        next_url=f"{base}/ha/{token}/next" if on else None,
        local_host=google_photos.is_loopback(request.host))


# ---------------------------------------------------------------- google photos
# One-way sync: an album becomes a Google Photos album holding its published photos.
# Set up in Settings → Google Photos, with an OAuth client of the user's own Google
# Cloud project (see google_photos for what the API allows).

GOOGLE_SYNC = meural.SyncRunner("google-sync")


def google_config(db=None):
    """(client id, client secret) of the user's Google Cloud project."""
    db = db or get_db()
    return db_setting(db, "google_client_id"), db_setting(db, "google_client_secret")


def save_google_auth(auth):
    """Persist refreshed tokens; called from request and sync threads."""
    with closing(connect_db()) as db:
        db_set_setting(db, "google_auth", json.dumps(auth))


def google_client(db=None):
    db = db or get_db()
    raw = db_setting(db, "google_auth")
    client_id, secret = google_config(db)
    if not (raw and client_id and secret):
        return None
    return google_photos.GooglePhotos(json.loads(raw), client_id, secret, save_google_auth)


def google_link(db, album_id):
    """The album's Google Photos sync, if it ever had one."""
    return db.execute("SELECT * FROM google_albums WHERE album_id = ?", (album_id,)).fetchone()


def google_synced(db, album_id):
    link = google_link(db, album_id)
    return bool(link and link["active"])


def run_google_sync(album_ids, job_name):
    """Sync the given albums to Google Photos in the background. False if a sync is
    already running."""
    def job(log):
        with closing(connect_db()) as db:
            client = google_client(db)
            if client is None:
                raise google_photos.AuthError("Not connected to Google Photos.")
            client.log = log
            failed = 0
            for album_id in album_ids:
                try:
                    google_photos.sync_album(client, db, album_id, photo_file, log)
                except google_photos.AuthError:
                    raise
                except google_photos.PartialSync:
                    failed += 1  # already recorded on the album
                except Exception as e:
                    failed += 1
                    log(f"Album {album_id}: {e}")
                    db.execute("UPDATE google_albums SET last_sync = ?, last_result = ?, "
                               "last_ok = 0 WHERE album_id = ?", (now(), str(e)[:500], album_id))
                    db.commit()
            if failed:
                raise google_photos.GoogleError(f"{failed} album(s) didn't sync completely. "
                                                "Run the sync again to retry.")

    return GOOGLE_SYNC.start(job_name, job)


def google_pending_login():
    """The Google login waiting for its answer (the address Google sent the browser to)."""
    pending = session.get("google_login")
    if pending and pending.get("expires", 0) < time.time():
        session.pop("google_login", None)
        return None
    return pending


def finish_google_login(address):
    """Finish connecting with the address Google sent the browser to (its query string
    on the callback, or the whole address pasted on the settings page)."""
    pending = google_pending_login()
    client_id, secret = google_config()
    try:
        code = google_photos.code_from_redirect(address, pending)
        auth, email = google_photos.finish_login(client_id, secret, code, pending)
    except google_photos.GoogleError as e:
        flash(str(e), "error")
        return
    except requests.RequestException:
        flash("Couldn't reach Google. Check the server's internet connection and try again.", "error")
        return
    session.pop("google_login", None)
    save_google_auth(auth)
    set_setting("google_account", email or "your Google account")
    flash(f"Connected to Google Photos as {email or 'your Google account'}. Click Sync with "
          "Google Photos on an album's Manage page to publish it.", "ok")


@app.route("/admin/settings/google", methods=["GET", "POST"])
@login_required
def settings_google():
    db = get_db()
    back = redirect(url_for("settings_google"))
    if request.method == "GET":
        client_id, secret = google_config(db)
        albums = db.execute(
            "SELECT g.*, a.title FROM google_albums g JOIN albums a ON a.id = g.album_id "
            "WHERE g.active = 1 ORDER BY a.title COLLATE NOCASE").fetchall()
        return render_template(
            "settings_google.html", client_id=client_id or "", has_secret=bool(secret),
            connected=google_client(db) is not None, account=get_setting("google_account"),
            pending=google_pending_login(), albums=albums, sync=GOOGLE_SYNC.state,
            loopback=google_photos.is_loopback(request.host),
            redirect_uri=google_photos.redirect_uri(request.host, url_for("google_callback")))
    action = request.form.get("action")
    if action == "save":
        client_id = request.form.get("client_id", "").strip()
        secret = request.form.get("client_secret", "").strip()
        old_id, old_secret = google_config(db)
        if not client_id.endswith(".apps.googleusercontent.com"):
            flash("That isn't a Client ID: it ends in .apps.googleusercontent.com.", "error")
        elif not (secret or old_secret):
            flash("Enter the Client secret too.", "error")
        else:
            db_set_setting(db, "google_client_id", client_id)
            if secret:
                db_set_setting(db, "google_client_secret", secret)
            if client_id != old_id and db_setting(db, "google_auth"):
                db_set_setting(db, "google_auth", None)  # that login belongs to the old client
                db_set_setting(db, "google_account", None)
                flash("Saved. The Client ID changed, so connect to Google Photos again.", "ok")
            else:
                flash("Saved. Now click Connect to Google Photos." if not db_setting(db, "google_auth")
                      else "Saved.", "ok")
        return back
    if action == "connect":
        client_id, secret = google_config(db)
        if not (client_id and secret):
            flash("Enter the Client ID and secret of your Google Cloud project first.", "error")
            return back
        url, pending = google_photos.start_login(client_id, request.host, url_for("google_callback"))
        session["google_login"] = pending
        return redirect(url)
    if action == "paste":
        finish_google_login(request.form.get("address", ""))
        return back
    if action == "cancel":
        session.pop("google_login", None)
        return back
    if GOOGLE_SYNC.state["running"]:
        flash("A Google Photos sync is running. Try again when it's done.", "error")
        return back
    if action == "disconnect":
        raw = db_setting(db, "google_auth")
        if raw:
            google_photos.revoke(json.loads(raw))
        db_set_setting(db, "google_auth", None)
        db_set_setting(db, "google_account", None)
        flash("Disconnected from Google Photos. The albums and photos already in Google Photos "
              "stay there.", "ok")
    elif action == "sync_all":
        ids = [r[0] for r in db.execute("SELECT album_id FROM google_albums WHERE active = 1")]
        if google_client(db) is None:
            flash("Connect to Google Photos first.", "error")
        elif not ids:
            flash("No album syncs to Google Photos yet. Click Sync with Google Photos on an "
                  "album's Manage page.", "error")
        else:
            run_google_sync(ids, f"{len(ids)} album{'' if len(ids) == 1 else 's'} to Google Photos")
    else:
        abort(400)
    return back


@app.route("/admin/google/callback")
@login_required
def google_callback():
    """Where Google sends the browser back after the login, when it's on this computer."""
    finish_google_login(request.query_string.decode())
    return redirect(url_for("settings_google"))


@app.route("/admin/albums/<int:album_id>/google", methods=["POST"])
@login_required
def google_send_album(album_id):
    """Sync an album to its own Google Photos album (action "sync", also to resync), or
    stop syncing it ("unsync"). The Google album stays: the API can't delete it."""
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        abort(404)
    back = redirect(url_for("admin", album=album_id))
    if google_client(db) is None:
        flash("Connect to Google Photos in Settings → Google Photos first.", "error")
        return back
    if GOOGLE_SYNC.state["running"]:
        flash("A Google Photos sync is running. Try again when it's done.", "error")
        return back
    action = request.form.get("action", "sync")
    link = google_link(db, album_id)
    if action == "unsync":
        if not (link and link["active"]):
            flash(f"“{album['title']}” doesn't sync to Google Photos.", "error")
        else:
            db.execute("UPDATE google_albums SET active = 0 WHERE album_id = ?", (album_id,))
            db.commit()
            flash(f"“{album['title']}” no longer syncs to Google Photos. Its album in Google "
                  "Photos stays as it is; delete it there if you don't want it any more.", "ok")
        return back
    if action != "sync":
        abort(400)
    if link is None:
        db.execute("INSERT INTO google_albums (album_id) VALUES (?)", (album_id,))
    else:
        db.execute("UPDATE google_albums SET active = 1 WHERE album_id = ?", (album_id,))
    db.commit()
    run_google_sync([album_id], f"“{album['title']}” to Google Photos")
    return back


@app.route("/admin/google/status")
@login_required
def google_status():
    return jsonify(GOOGLE_SYNC.state)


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


init_db()
with closing(connect_db()) as _db:
    migrate.one_album_per_photo(_db, ensure_unsorted_album())
organize_album_folders()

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
