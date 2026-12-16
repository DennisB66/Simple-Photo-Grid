"""Meural Canvas (NETGEAR) cloud client and one-way view (set of albums) -> Meural playlist sync.

The Meural cloud API is not officially documented. Endpoints and the login flow
follow open-source clients (ha-meural, meural-curator). Login goes through
NETGEAR Accounts (AWS Cognito); the resulting token is sent as
"Authorization: Token <token>" to api.meural.com.
"""

import base64
import io
import json
import os
import random
import re
import threading
import time
import uuid
from datetime import datetime, timezone

import requests
from PIL import Image, ImageOps

API_BASE = os.environ.get("PHOTO_GRID_MEURAL_API", "https://api.meural.com/v1").rstrip("/")
API_VERSION = os.environ.get("PHOTO_GRID_MEURAL_API_VERSION", "4")
COGNITO_URL = "https://cognito-idp.eu-west-1.amazonaws.com/"
COGNITO_CLIENT_ID = "487bd4kvb1fnop6mbgk8gu5ibf"
NETGEAR_URL = "https://accounts2.netgear.com"
NETGEAR_APP_ID = "3ui6nklcaqoij8inrkm06gfk4s"
TIMEOUT = 60  # login calls
API_TIMEOUT = (15, 180)  # (connect, read): Meural sometimes takes over a minute to answer
RETRY_STATUS = (429, 502, 503, 504)
RETRY_WAITS = (3, 10, 30)  # seconds before the 2nd, 3rd and 4th attempt
UPLOAD_MAX_EDGE = 3840  # Canvas II panels are 1920x1080; keep headroom for zoom/crop


class MeuralError(Exception):
    def __init__(self, message, status=None, short=None):
        super().__init__(message)
        self.status = status
        self.short = short or (f"HTTP {status}" if status else message)


class AuthError(MeuralError):
    pass


class PartialSync(MeuralError):
    """Some photos of a view failed; the result is already recorded."""


class ChallengeRequired(MeuralError):
    """Login needs a code (e-mail/SMS/authenticator). `state` resumes it."""

    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


# ------------------------------------------------------------------- helpers

def _find(obj, *keys):
    """First value for any of `keys`, searching nested dicts."""
    if isinstance(obj, dict):
        for k in keys:
            if obj.get(k):
                return obj[k]
        for v in obj.values():
            found = _find(v, *keys)
            if found:
                return found
    return None


def _jwt_exp(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return int(json.loads(base64.urlsafe_b64decode(part))["exp"])
    except (IndexError, KeyError, ValueError, TypeError):
        return None


def _cognito(target, payload):
    r = requests.post(COGNITO_URL, data=json.dumps(payload), timeout=TIMEOUT, headers={
        "Content-Type": "application/x-amz-json-1.1",
        "X-Amz-Target": f"AWSCognitoIdentityProviderService.{target}"})
    try:
        body = r.json()
    except ValueError:
        body = {}
    if not r.ok:
        kind = str(body.get("__type", "")).split("#")[-1]
        msg = body.get("message") or body.get("Message") or f"HTTP {r.status_code}"
        err = AuthError(f"{kind}: {msg}" if kind else msg, r.status_code)
        err.kind = kind
        raise err
    return body


def _tokens(mode, access, refresh, expires_in):
    exp = _jwt_exp(access) or int(time.time()) + int(expires_in or 3600)
    return {"mode": mode, "access_token": access, "refresh_token": refresh, "expires_at": exp}


# --------------------------------------------------------------------- login

def _client_meta(trust_id):
    return {"trustID": trust_id, "sourceEvent": "login", "language": "en-US", "appType": "meural"}


CODE_WORDS = ("code", "otp", "email", "phone", "verification", "sms")


def login(email, password, trust_id):
    """Log in with NETGEAR/Meural credentials. Returns candidate token sets.
    Raises ChallengeRequired when a verification code is needed."""
    meta = _client_meta(trust_id)
    try:
        resp = _cognito("InitiateAuth", {
            "AuthFlow": "CUSTOM_AUTH", "ClientId": COGNITO_CLIENT_ID,
            "AuthParameters": {"USERNAME": email}, "ClientMetadata": meta})
    except AuthError as e:
        if getattr(e, "kind", "") != "UserNotFoundException" and "not found" not in str(e).lower():
            raise
        resp = _cognito("InitiateAuth", {
            "AuthFlow": "USER_PASSWORD_AUTH", "ClientId": COGNITO_CLIENT_ID,
            "AuthParameters": {"USERNAME": email, "PASSWORD": password}, "ClientMetadata": meta})
    return _continue(resp, email, password, trust_id, password_sent=False)


def answer_challenge(state, code):
    """Resume a login that stopped at ChallengeRequired."""
    name = state["name"]
    answer_key = {"SMS_MFA": "SMS_MFA_CODE", "SOFTWARE_TOKEN_MFA": "SOFTWARE_TOKEN_MFA_CODE",
                  "EMAIL_OTP": "EMAIL_OTP_CODE"}.get(name, "ANSWER")
    resp = _cognito("RespondToAuthChallenge", {
        "ChallengeName": name, "ClientId": COGNITO_CLIENT_ID, "Session": state["session"],
        "ChallengeResponses": {"USERNAME": state["email"], answer_key: code.strip()},
        "ClientMetadata": _client_meta(state["trust_id"])})
    return _continue(resp, state["email"], state.get("password"), state["trust_id"],
                     password_sent=True)


def _continue(resp, email, password, trust_id, password_sent):
    while "AuthenticationResult" not in resp:
        name = resp.get("ChallengeName")
        params = resp.get("ChallengeParameters") or {}
        asks_code = any(w in json.dumps(params).lower() for w in CODE_WORDS)
        if name == "CUSTOM_CHALLENGE" and password and not password_sent and not asks_code:
            password_sent = True
            resp = _cognito("RespondToAuthChallenge", {
                "ChallengeName": name, "ClientId": COGNITO_CLIENT_ID, "Session": resp["Session"],
                "ChallengeResponses": {"USERNAME": email, "ANSWER": password},
                "ClientMetadata": _client_meta(trust_id)})
            continue
        where = params.get("CODE_DELIVERY_DESTINATION") or params.get("email") or params.get("phone")
        raise ChallengeRequired(
            {"name": name, "session": resp.get("Session"), "email": email,
             "password": None if password_sent else password, "trust_id": trust_id},
            "NETGEAR sent a verification code" + (f" to {where}" if where else "") + ".")
    return _exchange(resp["AuthenticationResult"])


def _exchange(result):
    """Turn a Cognito login into Meural tokens. Returns candidates, best first."""
    candidates = []
    access = result["AccessToken"]
    try:
        r = requests.get(f"{NETGEAR_URL}/api/oauth/authorize", params={"client_id": NETGEAR_APP_ID},
                         headers={"Authorization": f"Bearer {access}", "Accept": "application/json"},
                         timeout=TIMEOUT)
        r.raise_for_status()
        code = _find(r.json(), "code", "authorizationCode")
        r = requests.get(f"{NETGEAR_URL}/api/oauth/token", params={"code": code},
                         headers={"Accept": "application/json", "Content-Type": "application/json"},
                         timeout=TIMEOUT)
        r.raise_for_status()
        body = r.json()
        token = _find(body, "access_token", "accessToken", "token")
        if token:
            candidates.append(_tokens("netgear", token,
                                      _find(body, "refresh_token", "refreshToken"),
                                      _find(body, "expires_in", "expiresIn")))
    except (requests.RequestException, ValueError):
        pass  # older accounts: the Cognito token works directly
    candidates.append(_tokens("cognito", access, result.get("RefreshToken"), result.get("ExpiresIn")))
    return candidates


def refresh_tokens(auth):
    rt = auth.get("refresh_token")
    if not rt:
        raise AuthError("Meural session expired. Connect your account again.")
    if auth.get("mode") == "netgear":
        r = requests.get(f"{NETGEAR_URL}/api/getAccessToken", timeout=TIMEOUT, headers={
            "Authorization": f"Bearer {rt}", "appkey": NETGEAR_APP_ID, "Accept": "application/json"})
        if not r.ok:
            raise AuthError("Meural session expired. Connect your account again.", r.status_code)
        body = r.json()
        token = _find(body, "access_token", "accessToken", "token")
        if not token:
            raise AuthError("Meural session expired. Connect your account again.")
        new = _tokens("netgear", token, _find(body, "refresh_token", "refreshToken") or rt,
                      _find(body, "expires_in", "expiresIn"))
    else:
        resp = _cognito("InitiateAuth", {"AuthFlow": "REFRESH_TOKEN_AUTH", "ClientId": COGNITO_CLIENT_ID,
                                         "AuthParameters": {"REFRESH_TOKEN": rt}})
        res = resp["AuthenticationResult"]
        new = _tokens("cognito", res["AccessToken"], res.get("RefreshToken") or rt, res.get("ExpiresIn"))
    return {**auth, **new}


# -------------------------------------------------------------------- client

class Meural:
    def __init__(self, auth, save=None, log=None):
        self.auth = dict(auth)
        self.save = save or (lambda auth: None)
        self.log = log or (lambda msg: None)
        self._lock = threading.Lock()

    def _refresh(self):
        with self._lock:
            self.auth = refresh_tokens(self.auth)
            self.save(self.auth)

    def request(self, method, path, *, params=None, json_body=None, files=None, _retry=True,
                attempts=None):
        """Call the API. Timeouts and Meural's 429/5xx answers are retried, by default
        only for calls that are safe to repeat (everything except POST)."""
        attempts = attempts or (1 if method == "POST" else len(RETRY_WAITS) + 1)
        for attempt in range(attempts):
            try:
                return self._request_once(method, path, params, json_body, files, _retry)
            except MeuralError as e:
                retryable = e.status is None or e.status in RETRY_STATUS
                if not retryable or isinstance(e, AuthError) or attempt == attempts - 1:
                    raise
                wait = RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)]
                self.log(f"Meural is slow to answer ({e.short}); trying again in {wait} s…")
                time.sleep(wait)

    def _request_once(self, method, path, params, json_body, files, _retry):
        if self.auth.get("expires_at", 0) - 60 < time.time() and self.auth.get("refresh_token"):
            self._refresh()
        headers = {"Authorization": f"Token {self.auth['access_token']}", "Accept": "application/json",
                   "x-meural-api-version": API_VERSION, "x-meural-source-platform": "web"}
        try:
            r = requests.request(method, f"{API_BASE}/{path}", params=params, json=json_body,
                                 files=files, headers=headers, timeout=API_TIMEOUT)
        except requests.Timeout:
            raise MeuralError(f"Meural didn't answer {method} {path} within "
                              f"{API_TIMEOUT[1]} seconds", short="no answer")
        except requests.RequestException as e:
            raise MeuralError(f"Can't reach Meural: {e}", short="can't connect")
        if r.status_code == 401:
            if _retry and self.auth.get("refresh_token"):
                self._refresh()
                return self._request_once(method, path, params, json_body, files, False)
            raise AuthError("Meural rejected the login. Connect your account again.", 401)
        if not r.ok:
            raise MeuralError(f"{method} {path} failed: HTTP {r.status_code} {r.text[:200]}",
                              r.status_code)
        if not r.content:
            return None
        try:
            body = r.json()
        except ValueError:
            return None
        return body.get("data", body) if isinstance(body, dict) else body

    # account
    def user(self):
        return self.request("GET", "user")

    def devices(self):
        return self.request("GET", "user/devices", params={"count": 1000}) or []

    def galleries(self):
        return self.request("GET", "user/galleries", params={"count": 1000}) or []

    # galleries (playlists)
    def create_gallery(self, name, taken=()):
        """Create a playlist. If Meural's answer gets lost, look for the playlist it
        made anyway (same name, not used by another view) before trying again."""
        name = name[:100]
        for attempt in range(3):
            try:
                return self.request("POST", "galleries", json_body={"name": name})["id"]
            except MeuralError as e:
                if not (e.status is None or e.status in RETRY_STATUS) or attempt == 2:
                    raise
                self.log(f"Meural is slow to answer ({e.short}); checking whether the playlist "
                         "was created…")
                time.sleep(RETRY_WAITS[attempt])
                for g in self.galleries():
                    if g.get("name") == name and str(g["id"]) not in taken:
                        return g["id"]

    def rename_gallery(self, gallery_id, name):
        self.request("PUT", f"galleries/{gallery_id}", json_body={"name": name[:100]})

    def delete_gallery(self, gallery_id):
        try:
            self.request("DELETE", f"galleries/{gallery_id}")
        except MeuralError as e:
            if e.status not in (403, 404):  # already gone
                raise

    def add_to_gallery(self, gallery_id, item_id):
        try:  # safe to repeat: a second add answers 409
            self.request("POST", f"galleries/{gallery_id}/items/{item_id}", attempts=4)
        except MeuralError as e:
            if e.status != 409:  # 409: already in the gallery
                raise

    def remove_from_gallery(self, gallery_id, item_id):
        try:
            self.request("DELETE", f"galleries/{gallery_id}/items/{item_id}")
        except MeuralError as e:
            if e.status not in (403, 404):  # item already gone
                raise

    # items (artworks)
    def upload_item(self, filename, jpeg_bytes):
        """Upload a photo. The file gets a unique name, which Meural uses as the item
        name until update_item runs: if an answer gets lost, that name tells us
        whether the upload went through, so retrying never makes duplicates."""
        stem = f"photogrid-{os.path.splitext(filename)[0]}-{uuid.uuid4().hex[:8]}"
        for attempt in range(3):
            try:
                data = self.request("POST", "items",
                                    files={"image": (stem + ".jpg", jpeg_bytes, "image/jpeg")})
                return data["id"]
            except MeuralError as e:
                if not (e.status is None or e.status in RETRY_STATUS) or attempt == 2:
                    raise
                self.log(f"Meural is slow to answer ({e.short}); checking whether the upload "
                         "arrived…")
                time.sleep(RETRY_WAITS[attempt])
                for item in self.request("GET", "user/items", params={"count": 1000}) or []:
                    if item.get("name") in (stem, stem + ".jpg"):
                        return item["id"]

    def update_item(self, item_id, name, description, author, year):
        fields = {"name": name[:200], "description": description[:2000], "author": author[:200],
                  "medium": "Photograph", "year": year}
        # multipart without files, as the Meural web app sends it
        self.request("PUT", f"items/{item_id}", files={k: (None, v) for k, v in fields.items()})

    def delete_item(self, item_id):
        try:
            self.request("DELETE", f"items/{item_id}")
        except MeuralError as e:
            if e.status not in (403, 404):  # already gone
                raise

    # devices
    def device_gallery_ids(self, device_id):
        gs = self.request("GET", f"devices/{device_id}/galleries", params={"count": 1000}) or []
        return {str(g["id"]) for g in gs}

    def show_gallery_on_device(self, device_id, gallery_id):
        """Put the playlist on the frame. Meural often answers 502/504 while it
        waits for the frame even though it worked, so check before failing."""
        if str(gallery_id) in self.device_gallery_ids(device_id):
            return
        try:
            self.request("POST", f"devices/{device_id}/galleries/{gallery_id}", attempts=2)
        except MeuralError as e:
            if not (e.status and e.status >= 500):
                raise
            time.sleep(3)
            if str(gallery_id) not in self.device_gallery_ids(device_id):
                raise

    def device_item_ids(self, device_id):
        items = self.request("GET", f"devices/{device_id}/items", params={"count": 1000}) or []
        return [str(i["id"]) for i in items]

    def remove_item_from_device(self, device_id, item_id):
        try:
            self.request("DELETE", f"devices/{device_id}/items/{item_id}")
        except MeuralError as e:
            if e.status not in (403, 404):
                raise

    def add_item_to_device(self, device_id, item_id):
        self.request("POST", f"devices/{device_id}/items/{item_id}", attempts=4)

    def remove_gallery_from_device(self, device_id, gallery_id):
        try:
            self.request("DELETE", f"devices/{device_id}/galleries/{gallery_id}")
        except MeuralError as e:
            if e.status not in (403, 404):
                raise

    def sync_device(self, device_id):
        self.request("POST", f"devices/{device_id}/sync", attempts=2)


def best_auth(candidates):
    """Pick the first token set that api.meural.com accepts."""
    last = None
    for auth in candidates:
        try:
            user = Meural(auth).request("GET", "user", _retry=False)
            return auth, user or {}
        except MeuralError as e:
            last = e
    raise AuthError(f"Logged in to NETGEAR, but Meural didn't accept the token ({last}).")


def device_name(d):
    return d.get("alias") or d.get("name") or d.get("productKey") or f"Canvas {d.get('id')}"


# ---------------------------------------------------------------------- sync

def prepare_jpeg(path, max_edge=UPLOAD_MAX_EDGE):
    """The original, upright, as an sRGB JPEG no larger than max_edge."""
    with Image.open(path) as img:
        img.seek(0)
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            rgba = img.convert("RGBA")
            img = Image.new("RGB", rgba.size, "black")
            img.paste(rgba, mask=rgba.split()[3])
        img = img.convert("RGB")
        img.thumbnail((max_edge, max_edge), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=92, optimize=True)
        return buf.getvalue()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


GONE = (403, 404)  # Meural answers 403 "no access" for an item deleted on its side


def view_photos(db, view_id, include_drafts):
    """The photos of all albums in the view, newest first."""
    return db.execute(
        "SELECT DISTINCT p.* FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
        "JOIN publish_view_albums va ON va.album_id = pa.album_id "
        "WHERE va.view_id = ? AND (p.published = 1 OR ?) "
        "ORDER BY COALESCE(p.published_at, p.created_at) DESC, p.id DESC",
        (view_id, int(include_drafts))).fetchall()


def sync_view(client, db, view_id, photo_file, author, log):
    """Make the view's Meural playlist hold exactly the photos of the view's albums."""
    link = db.execute("SELECT * FROM publish_views WHERE id = ?", (view_id,)).fetchone()
    if link is None:
        raise MeuralError("This view doesn't exist any more.")
    title = link["title"]
    log(f"“{title}”: checking Meural playlist…")

    galleries = {str(g["id"]): g for g in client.galleries()}
    gallery_id = link["gallery_id"]
    if not gallery_id or gallery_id not in galleries:
        taken = {r[0] for r in db.execute(
            "SELECT gallery_id FROM publish_views WHERE gallery_id IS NOT NULL")}
        gallery_id = str(client.create_gallery(title, taken))
        db.execute("DELETE FROM meural_view_items WHERE view_id = ?", (view_id,))
        db.execute("UPDATE publish_views SET gallery_id = ?, gallery_name = ? WHERE id = ?",
                   (gallery_id, title, view_id))
        db.commit()
        remote = set()
        log(f"“{title}”: created playlist on Meural.")
    else:
        g = galleries[gallery_id]
        if (g.get("name") or "") != title:
            try:
                client.rename_gallery(gallery_id, title)
                db.execute("UPDATE publish_views SET gallery_name = ? WHERE id = ?",
                           (title, view_id))
            except MeuralError as e:
                log(f"“{title}”: couldn't rename playlist ({e}).")
        ids = g.get("itemIds")
        remote = {str(i) for i in ids} if isinstance(ids, list) else None

    placed = {r["item_id"] for r in db.execute(
        "SELECT item_id FROM meural_view_items WHERE view_id = ?", (view_id,))}
    current = remote if remote is not None else placed

    photos = view_photos(db, view_id, link["include_drafts"])
    counts = {"uploaded": 0, "updated": 0, "added": 0}
    wanted, failed = [], []

    def sync_photo(i, p):
        name = p["title"] or os.path.splitext(p["original_name"] or "")[0] or f"Photo {p['id']}"
        meta = json.dumps([name, p["caption"], author])
        year = (p["created_at"] or _now())[:10]
        row = db.execute("SELECT * FROM meural_items WHERE photo_id = ?", (p["id"],)).fetchone()

        def set_meta(item):
            client.update_item(item, name, p["caption"], author, year)
            db.execute("UPDATE meural_items SET meta = ? WHERE photo_id = ?", (meta, p["id"]))
            db.commit()

        def upload():
            log(f"“{title}”: uploading {i}/{len(photos)} {name}")
            item = str(client.upload_item(str(p["id"]), prepare_jpeg(photo_file(p))))
            # record it before anything else can fail, so it's never uploaded twice
            db.execute("INSERT INTO meural_items (photo_id, item_id, meta, uploaded_at) "
                       "VALUES (?, ?, NULL, ?) ON CONFLICT(photo_id) DO UPDATE SET "
                       "item_id = excluded.item_id, meta = NULL, "
                       "uploaded_at = excluded.uploaded_at", (p["id"], item, _now()))
            db.commit()
            counts["uploaded"] += 1
            set_meta(item)
            return item

        if row is None:
            item_id = upload()
        else:
            item_id = row["item_id"]
            if row["meta"] != meta:
                try:
                    set_meta(item_id)
                    counts["updated"] += 1
                except MeuralError as e:
                    if e.status not in GONE:
                        raise
                    item_id = upload()  # deleted on Meural's side

        if item_id not in current:
            try:
                client.add_to_gallery(gallery_id, item_id)
            except MeuralError as e:
                if e.status not in GONE:
                    raise
                item_id = upload()  # deleted on Meural's side: upload it again
                client.add_to_gallery(gallery_id, item_id)
            counts["added"] += 1
        db.execute("INSERT OR IGNORE INTO meural_view_items (view_id, item_id) VALUES (?, ?)",
                   (view_id, item_id))
        db.commit()
        return item_id

    for i, p in enumerate(photos, 1):
        try:
            wanted.append(sync_photo(i, p))
        except AuthError:
            raise
        except (MeuralError, OSError) as e:  # one bad photo shouldn't stop the view
            failed.append(p)
            log(f"“{title}”: photo {i}/{len(photos)} failed: {e}")
            row = db.execute("SELECT item_id FROM meural_items WHERE photo_id = ?",
                             (p["id"],)).fetchone()
            if row:
                wanted.append(row["item_id"])  # keep it in the playlist; retried next sync
    uploaded, updated, added = counts["uploaded"], counts["updated"], counts["added"]
    removed = 0

    for item_id in (current | placed) - set(wanted):
        client.remove_from_gallery(gallery_id, item_id)
        db.execute("DELETE FROM meural_view_items WHERE view_id = ? AND item_id = ?",
                   (view_id, item_id))
        db.commit()
        removed += item_id in current

    devices = [d for d in (link["devices"] or "").split(",") if d]
    for device_id in devices:
        log(f"“{title}”: sending playlist to Canvas {device_id}…")
        client.show_gallery_on_device(device_id, gallery_id)
        try:
            client.sync_device(device_id)
        except MeuralError as e:
            log(f"“{title}”: Canvas {device_id} didn't accept a sync request ({e}).")

    done = len(photos) - len(failed)
    summary = (f"{done} of {len(photos)} photo{'' if len(photos) == 1 else 's'} synced · "
               f"{uploaded} uploaded, {added} added, {removed} removed"
               + (f", {updated} updated" if updated else "")
               + (f" · sent to {len(devices)} Canvas" if devices else ""))
    if failed:
        summary += (f" · {len(failed)} failed because Meural didn't respond in time. "
                    "Sync again to finish.")
    db.execute("UPDATE publish_views SET last_sync = ?, last_result = ?, last_ok = ? "
               "WHERE id = ?", (_now(), summary, int(not failed), view_id))
    db.commit()
    log(f"“{title}”: {'done' if not failed else 'partly done'}. {summary}")
    if failed:
        raise PartialSync(summary)
    return summary


def cleanup_items(client, db, log):
    """Delete Meural artworks we uploaded that no view needs any more."""
    keep = {r[0] for r in db.execute(
        "SELECT DISTINCT p.id FROM photos p JOIN photo_albums pa ON pa.photo_id = p.id "
        "JOIN publish_view_albums va ON va.album_id = pa.album_id "
        "JOIN publish_views v ON v.id = va.view_id "
        "WHERE v.on_meural = 1 AND (p.published = 1 OR v.include_drafts = 1)")}
    stale = [r for r in db.execute("SELECT * FROM meural_items") if r["photo_id"] not in keep]
    for r in stale:
        client.delete_item(r["item_id"])
        db.execute("DELETE FROM meural_items WHERE photo_id = ?", (r["photo_id"],))
        db.execute("DELETE FROM meural_view_items WHERE item_id = ?", (r["item_id"],))
        db.commit()
    if stale:
        n = len(stale)
        log(f"Removed {n} photo{'' if n == 1 else 's'} from your Meural library that "
            f"{'is' if n == 1 else 'are'} no longer in a view.")


def local_leftovers(ip):
    """Ask the frame itself (local network) what it still plays: [(playlist, count)].
    The frame keeps its own copies, e.g. in its built-in "Recents" playlist, even
    of photos that no longer exist on Meural. Returns None if it can't be reached."""
    if not ip:
        return None
    base = f"http://{ip}/remote/"
    try:
        found = []
        for g in requests.get(base + "get_galleries_json/", timeout=8).json().get("response") or []:
            items = requests.get(base + f"get_frame_items_by_gallery_json/{g['id']}",
                                 timeout=15).json().get("response") or []
            if items:
                found.append((g.get("name") or f"playlist {g['id']}", len(items)))
        return found
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None


def clear_devices(client, device_ids, log):
    """Take every playlist and photo off the frames. Nothing is deleted from the
    Meural library. Returns {device_id: {"galleries": [...], "items": [...]}}
    describing what was removed, for restore_devices."""
    removed = {}
    for device_id in device_ids:
        device_id = str(device_id)
        galleries = sorted(client.device_gallery_ids(device_id))
        items = client.device_item_ids(device_id)
        removed[device_id] = {"galleries": galleries, "items": items}
        log(f"Canvas {device_id}: removing {len(galleries)} playlist(s) and {len(items)} photo(s)…")
        for gallery_id in galleries:
            client.remove_gallery_from_device(device_id, gallery_id)
        for n, item_id in enumerate(items, 1):
            client.remove_item_from_device(device_id, item_id)
            if n % 25 == 0:
                log(f"Canvas {device_id}: {n}/{len(items)} photos removed…")
        left_g, left_i = client.device_gallery_ids(device_id), client.device_item_ids(device_id)
        if left_g or left_i:
            raise MeuralError(f"Canvas {device_id} still has {len(left_g)} playlist(s) and "
                              f"{len(left_i)} photo(s). Try again.")
        try:
            client.sync_device(device_id)
        except MeuralError:
            pass  # the frame also picks up changes on its own
        log(f"Canvas {device_id}: Meural no longer lists any photos or playlists on this frame.")
        time.sleep(10)  # give the frame a moment to pick up the change
        ip = (client.request("GET", f"devices/{device_id}") or {}).get("localIp")
        left = local_leftovers(ip)
        if left is None:
            log(f"Canvas {device_id}: couldn't reach the frame on your network to check what it "
                "still shows.")
        elif left:
            what = ", ".join(f"{n} in “{name}”" for name, n in left)
            leftover_log = (f"Canvas {device_id}: the frame still has its own copies of photos "
                            f"({what}). These no longer exist on Meural, so they can't be "
                            "removed from here. Restart the frame, or remove them on the frame itself.")
            log(leftover_log)
            removed[device_id]["leftover"] = what
        else:
            log(f"Canvas {device_id}: the frame is empty.")
    return removed


def restore_devices(client, removed, log):
    """Put back what clear_devices removed. Items deleted since are skipped."""
    for device_id, what in removed.items():
        log(f"Canvas {device_id}: putting back {len(what['galleries'])} playlist(s) and "
            f"{len(what['items'])} photo(s)…")
        missing = 0
        for gallery_id in what["galleries"]:
            try:
                client.show_gallery_on_device(device_id, gallery_id)
            except MeuralError as e:
                if e.status not in GONE:
                    raise
                missing += 1
        for n, item_id in enumerate(what["items"], 1):
            try:
                client.add_item_to_device(device_id, item_id)
            except MeuralError as e:
                if e.status not in GONE:
                    raise
                missing += 1
            if n % 25 == 0:
                log(f"Canvas {device_id}: {n}/{len(what['items'])} photos back…")
        try:
            client.sync_device(device_id)
        except MeuralError:
            pass
        log(f"Canvas {device_id}: restored" + (f" ({missing} no longer exist on Meural)." if missing else "."))


class SyncRunner:
    """Runs one sync job at a time in a background thread."""

    def __init__(self, name="meural-sync"):
        self.name = name
        self._lock = threading.Lock()
        self.state = {"running": False, "log": [], "error": None, "finished_at": None, "job": None}

    def log(self, msg):
        self.state["log"] = (self.state["log"] + [msg])[-200:]

    def start(self, job_name, fn):
        with self._lock:
            if self.state["running"]:
                return False
            self.state = {"running": True, "log": [], "error": None, "finished_at": None,
                          "job": job_name, "id": uuid.uuid4().hex}

        def run():
            try:
                fn(self.log)
            except Exception as e:  # report every failure on the page
                self.state["error"] = str(e)
                self.log(f"Stopped: {e}")
            finally:
                self.state["running"] = False
                self.state["finished_at"] = _now()

        threading.Thread(target=run, daemon=True, name=self.name).start()
        return True


# ---------------------------------------------------------------------- local network
# The Canvas has its own API on the local network (http://<ip>/remote/), without any
# login. It can't manage playlists, but "postcard" shows a photo straight away, without
# the Meural cloud. The frame doesn't keep it: its own slideshow takes over at its next
# slide, unless another photo is sent first.

LOCAL_MAX_EDGE = 1920  # the Canvas II panel is 1920x1080
ADDRESS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*(:\d{1,5})?$")


def valid_address(address):
    return bool(ADDRESS_RE.match(address or ""))


def _local(address, path, method="GET", timeout=(5, 20), **kw):
    if not valid_address(address):
        raise MeuralError(f"{address!r} isn't a network address.")
    try:
        r = requests.request(method, f"http://{address}/remote/{path}", timeout=timeout, **kw)
        data = r.json()
    except requests.RequestException as e:
        raise MeuralError(f"Can't reach the Canvas at {address}: {e.__class__.__name__}")
    except ValueError:
        raise MeuralError(f"{address} answered, but doesn't look like a Meural Canvas.")
    if not r.ok or data.get("status") != "pass":
        raise MeuralError(f"The Canvas at {address} refused: {data.get('response') or r.status_code}")
    return data.get("response")


def identify_frame(address):
    """{"address", "name", "frame_id", "version"} of the Canvas at address."""
    info = _local(address, "identify/") or {}
    return {"address": address, "name": info.get("name") or info.get("alias") or address,
            "frame_id": str(info.get("frame_id") or ""), "version": info.get("version") or ""}


def frame_sleeping(address):
    return _local(address, "control_check/sleep/") is True


def send_postcard(address, jpeg):
    _local(address, "postcard/", method="POST", timeout=(5, 60),
           files={"photo": ("photo.jpg", jpeg, "image/jpeg")})


def show_on_frames(frames, jpeg, skip_sleeping=False):
    """Show jpeg on every frame. Returns (names shown on, names asleep, errors)."""
    shown, asleep, errors = [], [], []
    for f in frames:
        try:
            if skip_sleeping and frame_sleeping(f["address"]):
                asleep.append(f["name"])
                continue
            send_postcard(f["address"], jpeg)
            shown.append(f["name"])
        except MeuralError as e:
            errors.append(str(e))
    return shown, asleep, errors


class LocalSlideshow:
    """Shows the photos of one view, one every `interval` seconds, on its screens: the
    Canvas frames over the local network (frames that are asleep are skipped, not woken
    up), and Home Assistant, which fetches the photo on show (`image`, a JPEG)."""

    def __init__(self, connect, photo_file, frames, save, to_home_assistant=lambda: False):
        self.connect, self.photo_file = connect, photo_file  # photo_file(row) -> Path
        self.frames, self.save = frames, save  # frames() -> [frame]; save(config or None)
        self.to_home_assistant = to_home_assistant  # () -> bool
        self._lock = threading.Lock()
        self._stop = self._wake = None
        self.state = {"running": False}
        self.image = None  # JPEG of the photo on show (kept after a stop), for Home Assistant
        self.shown = None  # that photo's {"id", "title", "caption", "album", "view", "shown_at"}

    def start(self, config):
        """config: {"view_id", "interval", "shuffle", "include_drafts"}"""
        with self._lock:
            if self._stop:
                self._stop.set(); self._wake.set()
            self._stop, self._wake = threading.Event(), threading.Event()
            self.state = {"running": True, **config, "current": None, "sent_at": None,
                          "error": None, "note": None}
            self.save(config)
            threading.Thread(target=self._run, args=(dict(config), self._stop, self._wake),
                             daemon=True, name="canvas-slideshow").start()

    def stop(self):
        with self._lock:
            if self._stop:
                self._stop.set(); self._wake.set()
            self._stop = self._wake = None
            self.state = {"running": False}
            self.save(None)

    def next(self):
        if self._wake:
            self._wake.set()

    def _photos(self, config):
        db = self.connect()
        drafts = 1 if config.get("include_drafts") else 0
        cols = "p.id, p.filename, p.title, p.caption, a.title AS album"
        try:
            if "view_id" not in config:  # a slideshow started before views (one album)
                return db.execute(
                    f"SELECT {cols} FROM photos p "
                    "JOIN photo_albums pa ON pa.photo_id = p.id JOIN albums a ON a.id = pa.album_id "
                    "WHERE pa.album_id = ? AND (p.published = 1 OR ?) ORDER BY p.id",
                    (config["album_id"], drafts)).fetchall()
            return db.execute(
                f"SELECT DISTINCT {cols} FROM photos p "
                "JOIN photo_albums pa ON pa.photo_id = p.id JOIN albums a ON a.id = pa.album_id "
                "JOIN publish_view_albums va ON va.album_id = pa.album_id "
                "WHERE va.view_id = ? AND (p.published = 1 OR ?) ORDER BY p.id",
                (config["view_id"], drafts)).fetchall()
        finally:
            db.close()

    def _view_title(self, config):
        db = self.connect()
        try:
            row = db.execute("SELECT title FROM publish_views WHERE id = ?",
                             (config.get("view_id"),)).fetchone()
            return row[0] if row else None
        finally:
            db.close()

    def _run(self, config, stop, wake):
        last, queue = None, []
        while not stop.is_set():
            state = self.state
            try:
                photos = {p["id"]: p for p in self._photos(config)}
                if not photos:
                    raise MeuralError("The view has no photos to show"
                                      + ("" if config.get("include_drafts") else " (only published photos are shown)") + ".")
                if config.get("shuffle"):
                    queue = [i for i in queue if i in photos]
                    if not queue:
                        queue = list(photos)
                        random.shuffle(queue)
                        if len(queue) > 1 and queue[0] == last:
                            queue.append(queue.pop(0))
                    pick = queue.pop(0)
                else:
                    later = [i for i in photos if last is None or i > last]
                    pick = later[0] if later else next(iter(photos))
                photo = photos[pick]
                frames, to_ha = self.frames(), self.to_home_assistant()
                if not frames and not to_ha:
                    raise MeuralError("No Canvas addresses are set.")
                jpeg = prepare_jpeg(self.photo_file(photo), LOCAL_MAX_EDGE)
                shown, asleep, errors = (show_on_frames(frames, jpeg, skip_sleeping=True)
                                         if frames else ([], [], []))
                if stop.is_set():
                    break
                last = pick
                if to_ha:
                    self.image = jpeg
                    self.shown = {"id": photo["id"], "title": photo["title"],
                                  "caption": photo["caption"], "album": photo["album"],
                                  "view": self._view_title(config), "shown_at": _now()}
                if shown or to_ha:
                    state.update(current={"id": photo["id"], "title": photo["title"],
                                          "filename": photo["filename"]}, sent_at=_now())
                state["note"] = (f"Asleep, so skipped: {', '.join(asleep)}." if asleep else None)
                state["error"] = " ".join(errors) or None
            except (MeuralError, OSError) as e:
                state["error"] = str(e)
            wake.wait(config["interval"])
            wake.clear()
