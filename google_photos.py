"""Publishing albums to Google Photos, through the Google Photos Library API.

Since March 2025 an app may only add to Google Photos and manage what it created
itself: it uploads photos, creates albums, and adds, removes and describes the photos
in those albums. It can't read the rest of the library, delete a photo or an album, or
share an album. So a photo removed here is taken out of its Google album but stays in
the Google Photos library, and an album is shared from the Google Photos app.

Login is OAuth with the user's own Google Cloud project ("Desktop app" client): Google
only allows redirects to https sites and to the computer's own address (loopback), not
to a NAS on the local network, so the browser may land on an address it can't open,
which the user pastes back on the settings page.
"""

import base64
import hashlib
import json
import mimetypes
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlparse

import requests

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://photoslibrary.googleapis.com/v1"
SCOPES = ["openid", "email",
          "https://www.googleapis.com/auth/photoslibrary.appendonly",
          "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata",
          "https://www.googleapis.com/auth/photoslibrary.edit.appcreateddata"]
BATCH = 50  # most media items per batchCreate / batchAdd / batchRemove
TITLE_MAX = 500
DESCRIPTION_MAX = 1000
TIMEOUT = (10, 60)
UPLOAD_TIMEOUT = (10, 600)
GONE = (400, 403, 404)  # an album or photo deleted in Google Photos (or not this app's)


class GoogleError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class AuthError(GoogleError):
    """The login doesn't work (any more): connect again in Settings."""


class PartialSync(GoogleError):
    """Some photos didn't sync; the album's result says which."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _error(resp):
    try:
        err = resp.json().get("error")
        if isinstance(err, dict):
            return err.get("message") or err.get("status") or resp.reason
        return resp.json().get("error_description") or err or resp.reason
    except ValueError:
        return resp.text[:200] or resp.reason


# ------------------------------------------------------------------------- login

def is_loopback(host):
    """Whether the browser reached the site on its own computer, e.g. localhost:8000."""
    try:
        return urlparse("//" + (host or "")).hostname in ("localhost", "127.0.0.1", "::1")
    except ValueError:
        return False


def redirect_uri(browser_host, callback_path):
    """Where Google sends the browser after the login. A "Desktop app" client accepts
    any such loopback address; a "Web application" client only registered ones."""
    return (f"http://{browser_host}{callback_path}" if is_loopback(browser_host)
            else f"http://127.0.0.1{callback_path}")


def start_login(client_id, browser_host, callback_path):
    """(URL to send the browser to, pending login to keep in the session). When the
    browser is on the server's own computer, Google sends it straight back to
    callback_path there; otherwise to 127.0.0.1, which the user pastes back."""
    redirect = redirect_uri(browser_host, callback_path)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()) \
        .rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    url = AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    return url, {"state": state, "verifier": verifier, "redirect": redirect,
                 "expires": time.time() + 900}


def code_from_redirect(pasted, pending):
    """The authorization code in the address Google sent the browser to (pasted, or the
    callback's own query string). Raises GoogleError for a wrong or refused one."""
    query = parse_qs(urlparse(pasted.strip()).query if "?" in pasted else pasted.strip())
    if not pending or pending["expires"] < time.time():
        raise GoogleError("That login has expired. Click Connect again.")
    if query.get("state", [None])[0] != pending["state"]:
        raise GoogleError("That address doesn't belong to this login. Click Connect again "
                          "and paste the address you get then.")
    if "error" in query:
        raise GoogleError("Google didn't give access"
                          + ("" if query["error"][0] == "access_denied" else f" ({query['error'][0]})")
                          + ".")
    code = query.get("code", [None])[0]
    if not code:
        raise GoogleError("There's no code in that address. Paste the whole address from "
                          "your browser's address bar.")
    return code


def finish_login(client_id, client_secret, code, pending):
    """Exchange the code for tokens: (auth to store, account e-mail or None)."""
    resp = requests.post(TOKEN_URL, timeout=TIMEOUT, data={
        "client_id": client_id, "client_secret": client_secret, "code": code,
        "code_verifier": pending["verifier"], "redirect_uri": pending["redirect"],
        "grant_type": "authorization_code"})
    if resp.status_code != 200:
        raise AuthError(f"Google refused the login: {_error(resp)}", resp.status_code)
    tok = resp.json()
    if not tok.get("refresh_token"):
        raise AuthError("Google didn't give lasting access. Click Connect again.")
    granted = set(tok.get("scope", "").split())
    missing = [s.rsplit(".", 1)[-1] for s in SCOPES if s.startswith("https") and s not in granted]
    if missing:
        raise AuthError("Not all access was given (missing: " + ", ".join(missing) + "). Click "
                        "Connect again and tick every box Google shows.")
    email = None
    if tok.get("id_token"):  # straight from Google over https, so no need to verify it
        try:
            payload = tok["id_token"].split(".")[1]
            email = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email")
        except (IndexError, ValueError):
            pass
    auth = {"refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
            "expires_at": time.time() + int(tok.get("expires_in", 3600)) - 60}
    return auth, email


def revoke(auth):
    """Withdraw the access at Google (best effort: disconnecting goes on anyway)."""
    try:
        requests.post(REVOKE_URL, data={"token": auth["refresh_token"]}, timeout=TIMEOUT)
    except requests.RequestException:
        pass


# ------------------------------------------------------------------------ client

class GooglePhotos:
    def __init__(self, auth, client_id, client_secret, save=None, log=None):
        self.auth, self.client_id, self.client_secret = dict(auth), client_id, client_secret
        self.save, self.log = save, log or (lambda msg: None)

    def _token(self, force=False):
        if force or time.time() >= self.auth.get("expires_at", 0):
            resp = requests.post(TOKEN_URL, timeout=TIMEOUT, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": self.auth["refresh_token"], "grant_type": "refresh_token"})
            if resp.status_code != 200:
                why = _error(resp)
                if resp.status_code in (400, 401):
                    raise AuthError("The Google Photos login stopped working (" + why + "). "
                                    "Connect again in Settings → Google Photos.", resp.status_code)
                raise GoogleError(f"Google login failed: {why}", resp.status_code)
            tok = resp.json()
            self.auth.update(access_token=tok["access_token"],
                             expires_at=time.time() + int(tok.get("expires_in", 3600)) - 60)
            if tok.get("refresh_token"):
                self.auth["refresh_token"] = tok["refresh_token"]
            if self.save:
                self.save(self.auth)
        return self.auth["access_token"]

    def request(self, method, path, *, params=None, json_body=None, data=None, headers=None,
                timeout=TIMEOUT):
        """Call the API; refreshes the login once on 401 and waits out a 429 or 5xx."""
        url = path if path.startswith("http") else API + path
        refreshed = False
        for attempt in range(4):
            h = {"Authorization": f"Bearer {self._token()}", **(headers or {})}
            if hasattr(data, "seek"):
                data.seek(0)
            try:
                resp = requests.request(method, url, params=params, json=json_body, data=data,
                                        headers=h, timeout=timeout)
            except requests.RequestException as e:
                if attempt == 3:
                    raise GoogleError(f"Google Photos didn't respond ({e.__class__.__name__}).")
                time.sleep(2 ** attempt)
                continue
            if resp.status_code == 401 and not refreshed:
                self._token(force=True)
                refreshed = True
                continue
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 3:
                time.sleep(2 ** (attempt + 1))
                continue
            if resp.status_code == 401:
                raise AuthError("Google Photos doesn't accept the login any more. Connect again "
                                "in Settings → Google Photos.", 401)
            if resp.status_code >= 400:
                raise GoogleError(_error(resp), resp.status_code)
            return resp
        raise GoogleError("Google Photos is busy. Try again later.", 429)

    # albums
    def get_album(self, album_id):
        return self.request("GET", f"/albums/{album_id}").json()

    def create_album(self, title):
        return self.request("POST", "/albums",
                            json_body={"album": {"title": title[:TITLE_MAX]}}).json()["id"]

    def rename_album(self, album_id, title):
        self.request("PATCH", f"/albums/{album_id}", params={"updateMask": "title"},
                     json_body={"title": title[:TITLE_MAX]})

    def album_item_ids(self, album_id):
        """Ids of the photos in one of this app's albums."""
        ids, token = set(), None
        while True:
            body = {"albumId": album_id, "pageSize": 100, **({"pageToken": token} if token else {})}
            data = self.request("POST", "/mediaItems:search", json_body=body).json()
            ids.update(m["id"] for m in data.get("mediaItems", []))
            token = data.get("nextPageToken")
            if not token:
                return ids

    def add_to_album(self, album_id, item_ids):
        for i in range(0, len(item_ids), BATCH):
            self.request("POST", f"/albums/{album_id}:batchAddMediaItems",
                         json_body={"mediaItemIds": item_ids[i:i + BATCH]})

    def remove_from_album(self, album_id, item_ids):
        for i in range(0, len(item_ids), BATCH):
            self.request("POST", f"/albums/{album_id}:batchRemoveMediaItems",
                         json_body={"mediaItemIds": item_ids[i:i + BATCH]})

    # photos
    def upload(self, path, filename):
        """Upload a file's bytes; returns the upload token for create_items."""
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            return self.request("POST", "/uploads", data=f, timeout=UPLOAD_TIMEOUT, headers={
                "Content-Type": "application/octet-stream", "X-Goog-Upload-Protocol": "raw",
                "X-Goog-Upload-Content-Type": mime}).text

    def create_items(self, album_id, uploads):
        """Turn uploads [(token, filename, description)] (at most BATCH) into photos in
        the album. Returns [media item id, or GoogleError] in the same order."""
        body = {"albumId": album_id, "newMediaItems": [
            {"description": d[:DESCRIPTION_MAX], "simpleMediaItem": {"uploadToken": t, "fileName": f}}
            for t, f, d in uploads]}
        results = self.request("POST", "/mediaItems:batchCreate", json_body=body).json() \
            .get("newMediaItemResults", [])
        by_token = {r.get("uploadToken"): r for r in results}
        out = []
        for t, _, _ in uploads:
            r = by_token.get(t, {})
            item = r.get("mediaItem") or {}
            out.append(item["id"] if item.get("id") else
                       GoogleError((r.get("status") or {}).get("message") or "not created"))
        return out

    def set_description(self, item_id, description):
        self.request("PATCH", f"/mediaItems/{item_id}", params={"updateMask": "description"},
                     json_body={"description": description[:DESCRIPTION_MAX]})


# -------------------------------------------------------------------------- sync

def album_photos(db, album_id):
    """The album's published photos, oldest first: the order they're added in."""
    return db.execute(
        "SELECT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
        "WHERE pa.album_id = ? AND p.published = 1 "
        "ORDER BY COALESCE(p.published_at, p.created_at), p.id", (album_id,)).fetchall()


def description(photo):
    """What Google Photos shows under a photo: its title and caption."""
    return "\n".join(t for t in (photo["title"].strip(), photo["caption"].strip()) if t)


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def sync_album(client, db, album_id, photo_file, log):
    """Make the album's Google Photos album hold exactly its published photos: create
    the album the first time, upload new photos, update descriptions, and add or remove
    photos. A photo is uploaded once, also when it moves to another album."""
    link = db.execute("SELECT g.*, a.title FROM google_albums g JOIN albums a ON a.id = g.album_id "
                      "WHERE g.album_id = ?", (album_id,)).fetchone()
    if link is None:
        raise GoogleError("This album isn't set to sync to Google Photos.")
    title = link["title"]
    log(f"“{title}”: checking the Google Photos album…")

    remote_id, remote = link["remote_id"], None
    if remote_id:
        try:
            album = client.get_album(remote_id)
            if album.get("title") != title[:TITLE_MAX]:
                try:
                    client.rename_album(remote_id, title)
                except GoogleError as e:
                    if isinstance(e, AuthError):
                        raise
                    log(f"“{title}”: couldn't rename the Google album ({e}).")
            remote = client.album_item_ids(remote_id)
        except GoogleError as e:
            if isinstance(e, AuthError) or e.status not in GONE:
                raise
            remote_id = None  # deleted in Google Photos: make a new one
            log(f"“{title}”: the Google Photos album is gone; making a new one.")
    if not remote_id:
        remote_id = client.create_album(title)
        db.execute("DELETE FROM google_album_items WHERE album_id = ?", (album_id,))
        db.execute("UPDATE google_albums SET remote_id = ? WHERE album_id = ?", (remote_id, album_id))
        db.commit()
        remote = set()
        log(f"“{title}”: created the album in Google Photos.")

    placed = {r[0] for r in db.execute("SELECT item_id FROM google_album_items WHERE album_id = ?",
                                       (album_id,))}
    current = remote if remote is not None else placed
    photos = album_photos(db, album_id)
    known = {r["photo_id"]: r for r in db.execute(
        "SELECT * FROM google_items WHERE photo_id IN (SELECT photo_id FROM photo_albums "
        "WHERE album_id = ?)", (album_id,))}
    counts = {"uploaded": 0, "added": 0, "updated": 0, "removed": 0}
    wanted, failed = set(), []

    def placed_in_album(item_id):
        db.execute("INSERT OR IGNORE INTO google_album_items (album_id, item_id) VALUES (?, ?)",
                   (album_id, item_id))
        db.commit()
        wanted.add(item_id)

    # 1. photos already in Google Photos: descriptions, then into the album
    to_add, to_upload = [], []
    for p in photos:
        row = known.get(p["id"])
        if row is None:
            to_upload.append(p)
            continue
        if (row["description"] or "") != description(p):
            try:
                client.set_description(row["item_id"], description(p))
                db.execute("UPDATE google_items SET description = ? WHERE photo_id = ?",
                           (description(p), p["id"]))
                db.commit()
                counts["updated"] += 1
            except GoogleError as e:
                if isinstance(e, AuthError):
                    raise
                if e.status in GONE:  # deleted in Google Photos: upload it again
                    to_upload.append(p)
                    continue
                log(f"“{title}”: couldn't update the description of {p['filename']} ({e}).")
        if row["item_id"] in current:
            placed_in_album(row["item_id"])
        else:
            to_add.append(p)
    if to_add:
        try:
            client.add_to_album(remote_id, [known[p["id"]]["item_id"] for p in to_add])
            for p in to_add:
                placed_in_album(known[p["id"]]["item_id"])
            counts["added"] += len(to_add)
        except GoogleError as e:
            if isinstance(e, AuthError) or e.status not in GONE:
                raise
            for p in to_add:  # one of them is gone: find which, one by one
                try:
                    client.add_to_album(remote_id, [known[p["id"]]["item_id"]])
                    placed_in_album(known[p["id"]]["item_id"])
                    counts["added"] += 1
                except GoogleError as e1:
                    if isinstance(e1, AuthError) or e1.status not in GONE:
                        raise
                    to_upload.append(p)  # deleted in Google Photos: upload it again

    # 2. new photos: upload, then create them in the album, BATCH at a time
    for start in range(0, len(to_upload), BATCH):
        chunk, uploads = [], []
        for n, p in enumerate(to_upload[start:start + BATCH], start + 1):
            log(f"“{title}”: uploading {n}/{len(to_upload)} {p['filename']}")
            try:
                path = photo_file(p, db)
                uploads.append((client.upload(path, p["filename"]), p["filename"], description(p)))
                chunk.append(p)
            except AuthError:
                raise
            except (GoogleError, OSError) as e:
                failed.append(p)
                log(f"“{title}”: {p['filename']} failed: {e}")
        if not uploads:
            continue
        for p, result in zip(chunk, client.create_items(remote_id, uploads)):
            if isinstance(result, GoogleError):
                failed.append(p)
                log(f"“{title}”: {p['filename']} wasn't accepted: {result}")
                continue
            db.execute("INSERT INTO google_items (photo_id, item_id, description, uploaded_at) "
                       "VALUES (?, ?, ?, ?) ON CONFLICT(photo_id) DO UPDATE SET "
                       "item_id = excluded.item_id, description = excluded.description, "
                       "uploaded_at = excluded.uploaded_at",
                       (p["id"], result, description(p), _now()))
            placed_in_album(result)
            counts["uploaded"] += 1

    # 3. photos that left the album (moved, deleted, unpublished, or replaced)
    gone = sorted((current | placed) - wanted)
    if gone:
        on_google = sorted(set(gone) & current)
        try:
            client.remove_from_album(remote_id, on_google)
            counts["removed"] = len(on_google)
        except GoogleError as e:
            if isinstance(e, AuthError):
                raise
            for item_id in on_google:  # one at a time, skipping any that are gone already
                try:
                    client.remove_from_album(remote_id, [item_id])
                    counts["removed"] += 1
                except GoogleError as e1:
                    if isinstance(e1, AuthError) or e1.status not in GONE:
                        raise
        db.executemany("DELETE FROM google_album_items WHERE album_id = ? AND item_id = ?",
                       [(album_id, i) for i in gone])
        db.commit()

    done = len(photos) - len(failed)
    summary = (f"{done} of {_plural(len(photos), 'photo')} synced · {counts['uploaded']} uploaded, "
               f"{counts['added']} added, {counts['removed']} removed"
               + (f", {counts['updated']} updated" if counts["updated"] else ""))
    if failed:
        summary += f" · {len(failed)} failed. Sync again to retry."
    db.execute("UPDATE google_albums SET last_sync = ?, last_result = ?, last_ok = ? "
               "WHERE album_id = ?", (_now(), summary, int(not failed), album_id))
    db.commit()
    log(f"“{title}”: {'done' if not failed else 'partly done'}. {summary}")
    if failed:
        raise PartialSync(summary)
    return summary
