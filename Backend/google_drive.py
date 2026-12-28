"""Google Drive integration for Study Planner.

Server-side only: OAuth (authorization code + PKCE), encrypted refresh-token
storage, Drive folder management, file upload/import/metadata sync. No tokens or
secrets are ever returned to the browser.

Uses Google REST APIs via requests/urllib (no googleapiclient dependency).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

try:
    import requests
except Exception:  # optional dependency in some local envs
    requests = None

import db

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
SCOPES = ["openid", "email", "profile", DRIVE_SCOPE]

# Exact MIME allow-list; broad text/image prefixes would admit active formats
# such as HTML and SVG.
ALLOWED_MIME_TYPES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.presentation",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/json",
    "application/zip",
    "application/x-zip-compressed",
    "text/plain",
    "text/markdown",
    "text/csv",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "video/mp4",
}
PREVIEW_MIME_TYPES = {
    "application/pdf",
    "text/plain",
    "text/csv",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
}
MAX_UPLOAD_BYTES = int(os.environ.get("GOOGLE_DRIVE_MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
RESOURCE_CATEGORIES = ["Lecture Notes", "Textbooks", "Past Questions", "Assignments", "Personal Notes", "Other Resources"]


class DriveError(Exception):
    def __init__(self, message, *, status=None, code=None, reauth=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.reauth = reauth


# ----------------------------------------------------------------- config

def _cfg(name, db_key=None):
    return (os.environ.get(name) or db.get_app_config(db_key or name.lower()) or "").strip()


def client_id():
    return _cfg("GOOGLE_CLIENT_ID", "google_client_id")


def client_secret():
    return _cfg("GOOGLE_CLIENT_SECRET", "google_client_secret")


def api_key():
    return _cfg("GOOGLE_API_KEY", "google_api_key")


def picker_api_key():
    # Picker uses a browser key; fall back to generic API key.
    return _cfg("GOOGLE_PICKER_API_KEY", "google_picker_api_key") or api_key()


def token_encryption_key():
    return (os.environ.get("GOOGLE_TOKEN_ENCRYPTION_KEY") or "").strip()


def token_encryption_configured():
    dedicated = token_encryption_key()
    flask_secret = (os.environ.get("SECRET_KEY") or "").strip()
    secret = dedicated or flask_secret
    return (
        len(flask_secret.encode("utf-8")) >= 32
        and flask_secret != "study-planner-dev-secret"
        and len(secret.encode("utf-8")) >= 32
        and secret != "study-planner-dev-secret"
    )


def configured():
    return bool(client_id() and client_secret() and token_encryption_configured())


def redirect_uri(request_url_root):
    explicit = _cfg("GOOGLE_DRIVE_REDIRECT_URI", "google_drive_redirect_uri")
    if explicit:
        return explicit
    # Stable default; must be registered in Google Cloud Console.
    return request_url_root.rstrip("/") + "/oauth/google-drive/callback"


# ------------------------------------------------------------- crypto
# A dedicated key is preferred; otherwise use an explicitly configured strong
# SECRET_KEY to preserve existing deployments without accepting the dev default.

def _secret_bytes():
    dedicated = token_encryption_key()
    flask_secret = (os.environ.get("SECRET_KEY") or "").strip()
    secret = dedicated or flask_secret
    if (
        len(flask_secret.encode("utf-8")) < 32
        or flask_secret == "study-planner-dev-secret"
        or len(secret.encode("utf-8")) < 32
        or secret == "study-planner-dev-secret"
    ):
        raise RuntimeError(
            "Google Drive token encryption requires a strong, explicitly "
            "configured SECRET_KEY and either that key or a separate "
            "GOOGLE_TOKEN_ENCRYPTION_KEY."
        )
    return secret.encode("utf-8")


def _cipher_key():
    secret = _secret_bytes()
    salt = hashlib.sha256(b"study-planner:google-drive-refresh-token:v1").digest()[:16]
    return hashlib.pbkdf2_hmac("sha256", secret, salt, 200_000, dklen=32)


def encrypt_token(plaintext):
    if not plaintext:
        return ""
    key = _cipher_key()
    nonce = os.urandom(12)
    payload = plaintext.encode("utf-8")
    stream = b"".join(
        hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        for i in range((len(payload) // 32) + 1)
    )[: len(payload)]
    cipher = bytes(a ^ b for a, b in zip(payload, stream))
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return ".".join(base64.urlsafe_b64encode(x).decode("ascii") for x in (nonce, tag, cipher))


def decrypt_token(value):
    if not value:
        return None
    try:
        nonce_b, tag_b, cip_b = value.split(".")
        nonce = base64.urlsafe_b64decode(nonce_b.encode("ascii"))
        tag = base64.urlsafe_b64decode(tag_b.encode("ascii"))
        cipher = base64.urlsafe_b64decode(cip_b.encode("ascii"))
    except Exception:
        return None
    key = _cipher_key()
    expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        return None
    stream = b"".join(
        hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        for i in range((len(cipher) // 32) + 1)
    )[: len(cipher)]
    return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")


# ------------------------------------------------------------- OAuth

def new_state():
    return secrets.token_urlsafe(32)


def new_code_verifier():
    return secrets.token_urlsafe(64)


def code_challenge(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_auth_url(*, client_id_value, redirect_uri_value, state, code_verifier, login_hint=None):
    params = {
        "client_id": client_id_value,
        "redirect_uri": redirect_uri_value,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
        "state": state,
        "code_challenge": code_challenge(code_verifier),
        "code_challenge_method": "S256",
    }
    if login_hint:
        params["login_hint"] = login_hint
    return AUTH_ENDPOINT + "?" + urlencode(params)


def exchange_code(*, code, redirect_uri_value, code_verifier):
    data = {
        "client_id": client_id(),
        "client_secret": client_secret(),
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri_value,
        "code_verifier": code_verifier,
    }
    return _token_request(data)


def refresh_access_token(refresh_token):
    data = {
        "client_id": client_id(),
        "client_secret": client_secret(),
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    return _token_request(data)


def _token_request(data):
    try:
        resp = requests.post(TOKEN_ENDPOINT, data=data, timeout=20)
    except requests.RequestException as exc:
        raise DriveError(f"Could not reach Google: {exc}") from exc
    payload = _json(resp)
    if resp.status_code >= 400:
        err = payload.get("error") if isinstance(payload, dict) else None
        desc = payload.get("error_description") if isinstance(payload, dict) else None
        reauth = err in {"invalid_grant", "invalid_client"}
        raise DriveError(desc or err or "Google token request failed.", status=resp.status_code, code=err, reauth=reauth)
    return payload


def fetch_userinfo(access_token):
    try:
        resp = requests.get(USERINFO_ENDPOINT, headers={"Authorization": f"Bearer {access_token}"}, timeout=20)
    except requests.RequestException as exc:
        raise DriveError(f"Could not reach Google: {exc}") from exc
    payload = _json(resp)
    if resp.status_code >= 400:
        raise DriveError("Could not verify Google account.", status=resp.status_code)
    return payload


def revoke_token(token):
    if not token:
        return
    try:
        requests.post("https://oauth2.googleapis.com/revoke", params={"token": token}, timeout=15)
    except requests.RequestException:
        return


# ------------------------------------------------------------- DB helpers

def _now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_connection(user_id):
    return db._query_one("SELECT * FROM google_drive_connections WHERE user_id = ?", (user_id,))


def get_connection_masked(user_id):
    row = get_connection(user_id)
    if not row:
        return None
    return {
        "connected": row.get("status") == "connected",
        "status": row.get("status") or "disconnected",
        "google_email": row.get("google_email") or "",
        "root_folder_id": row.get("root_folder_id") or "",
        "root_folder_name": row.get("root_folder_name") or "Study Planner",
        "last_synced_at": row.get("last_synced_at"),
        "connected_at": row.get("connected_at"),
        "last_error": row.get("last_error") or "",
        "scopes": row.get("scopes") or "",
    }


def upsert_connection(user_id, *, google_account_id, google_email, refresh_token=None, access_token_expiry=None, scopes=None, status="connected"):
    existing = get_connection(user_id)
    now = _now_iso()
    if (
        existing
        and existing.get("google_account_id") != google_account_id
        and not refresh_token
    ):
        raise DriveError(
            "Google did not provide a refresh token for the new account. "
            "Disconnect the previous account and reconnect.",
            status=409,
        )
    enc = encrypt_token(refresh_token) if refresh_token else (existing.get("encrypted_refresh_token") if existing else None)
    conn = db._conn_context()
    try:
        if existing:
            conn.execute(
                "UPDATE google_drive_connections SET google_account_id=?, google_email=?, encrypted_refresh_token=?, access_token_expiry=?, scopes=?, status=?, last_error=NULL, connected_at=COALESCE(connected_at, ?), updated_at=? WHERE user_id=?",
                (google_account_id, google_email, enc, access_token_expiry, scopes, status, now, now, user_id),
            )
        else:
            conn.execute(
                "INSERT INTO google_drive_connections (id,user_id,google_account_id,google_email,encrypted_refresh_token,access_token_expiry,scopes,status,connected_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, user_id, google_account_id, google_email, enc, access_token_expiry, scopes, status, now, now, now),
            )
        conn.commit()
    finally:
        conn.close()
    return get_connection(user_id)


def mark_connection_status(user_id, status, last_error=None):
    now = _now_iso()
    db._execute(
        "UPDATE google_drive_connections SET status=?, last_error=?, updated_at=? WHERE user_id=?",
        (status, (last_error or "")[:500], now, user_id),
    )


def ensure_sync_state(user_id, connection_id):
    """Return the user's sync-state row, creating/updating it when needed."""
    row = db._query_one("SELECT id FROM drive_sync_state WHERE user_id=?", (user_id,))
    now = _now_iso()
    if row:
        db._execute(
            "UPDATE drive_sync_state SET connection_id=?, updated_at=? WHERE user_id=?",
            (connection_id, now, user_id),
        )
        return row["id"]
    rid = uuid.uuid4().hex
    try:
        db._execute(
            "INSERT INTO drive_sync_state (id,user_id,connection_id,sync_status,updated_at) VALUES (?,?,?,?,?)",
            (rid, user_id, connection_id, "idle", now),
        )
    except Exception:
        # A concurrent request or worker may have created the row first.
        existing = db._query_one("SELECT id FROM drive_sync_state WHERE user_id=?", (user_id,))
        if not existing:
            raise
        rid = existing["id"]
        db._execute(
            "UPDATE drive_sync_state SET connection_id=?, updated_at=? WHERE user_id=?",
            (connection_id, now, user_id),
        )
    return rid


def disconnect_connection(user_id, *, revoke=True):
    row = get_connection(user_id)
    if not row:
        return False
    token = decrypt_token(row.get("encrypted_refresh_token") or "")
    if revoke and token:
        revoke_token(token)
    conn = db._conn_context()
    try:
        for sql in (
            "DELETE FROM drive_sync_state WHERE user_id=?",
            "DELETE FROM academic_resources WHERE user_id=?",
            "DELETE FROM drive_folders WHERE user_id=?",
            "DELETE FROM google_drive_connections WHERE user_id=?",
        ):
            conn.execute(sql, (user_id,))
        conn.commit()
    finally:
        conn.close()
    return True


def _get_refresh_token(row):
    tok = decrypt_token(row.get("encrypted_refresh_token") or "")
    if not tok:
        raise DriveError("Google Drive needs to be reconnected.", reauth=True)
    return tok


def get_access_token(user_id):
    row = get_connection(user_id)
    if not row or row.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    refresh = _get_refresh_token(row)
    payload = refresh_access_token(refresh)
    access = payload.get("access_token")
    if not access:
        raise DriveError("Google did not return an access token.", reauth=True)
    expires_in = int(payload.get("expires_in") or 3600)
    expiry = int(time.time()) + max(60, expires_in - 60)
    new_refresh = payload.get("refresh_token")
    enc = encrypt_token(new_refresh) if new_refresh else row.get("encrypted_refresh_token")
    db._execute(
        "UPDATE google_drive_connections SET encrypted_refresh_token=?, access_token_expiry=?, status='connected', last_error=NULL, updated_at=? WHERE user_id=?",
        (enc, expiry, _now_iso(), user_id),
    )
    return access


# ------------------------------------------------------------- Drive API

def _json(resp):
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text[:500]}


def _drive_headers(access_token):
    return {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}


def drive_request(method, url, access_token, *, params=None, json_body=None, data=None, headers=None, timeout=30):
    h = _drive_headers(access_token)
    if headers:
        h.update(headers)
    try:
        resp = requests.request(method, url, headers=h, params=params, json=json_body, data=data, timeout=timeout)
    except requests.RequestException as exc:
        raise DriveError(f"Could not reach Google Drive: {exc}") from exc
    if resp.status_code == 401:
        raise DriveError("Google Drive authorization expired. Please reconnect.", status=401, reauth=True)
    if resp.status_code == 403:
        payload = _json(resp)
        reason = ""
        try:
            reason = payload["error"]["errors"][0].get("reason", "")
        except Exception:
            pass
        if reason in {"insufficientPermissions", "forbidden"}:
            raise DriveError("Google Drive permission was denied. Please reconnect with the required access.", status=403, reauth=True)
        raise DriveError("Google Drive request was not allowed.", status=403, code=reason)
    if resp.status_code == 404:
        raise DriveError("The Google Drive file or folder was not found.", status=404, code="not_found")
    if resp.status_code == 429:
        raise DriveError("Google Drive rate limit reached. Please try again shortly.", status=429, code="rate_limited")
    if resp.status_code >= 400:
        payload = _json(resp)
        msg = None
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                msg = err.get("message")
            elif isinstance(err, str):
                msg = err
        raise DriveError(msg or f"Google Drive request failed ({resp.status_code}).", status=resp.status_code)
    if resp.status_code == 204 or not resp.content:
        return {}
    return _json(resp)


def drive_get(file_id, access_token, *, fields="id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,parents,trashed"):
    return drive_request("GET", f"{DRIVE_API}/files/{quote(file_id, safe='')}", access_token, params={"fields": fields, "supportsAllDrives": "false"})


def drive_list(access_token, *, q, fields="files(id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,parents,trashed)", page_size=100, page_token=None, order_by=None):
    params = {"q": q, "fields": f"nextPageToken,{fields}", "pageSize": page_size, "spaces": "drive", "supportsAllDrives": "false", "includeItemsFromAllDrives": "false"}
    if page_token:
        params["pageToken"] = page_token
    if order_by:
        params["orderBy"] = order_by
    return drive_request("GET", f"{DRIVE_API}/files", access_token, params=params)


def drive_create_folder(name, access_token, *, parent_id=None):
    body = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        body["parents"] = [parent_id]
    return drive_request("POST", f"{DRIVE_API}/files", access_token, json_body=body, params={"fields": "id,name,parents,webViewLink"})


def drive_ensure_folder(name, access_token, *, parent_id=None):
    safe_name = name.replace("'", "\\'")
    q = ["mimeType='application/vnd.google-apps.folder'", "trashed=false", f"name='{safe_name}'"]
    if parent_id:
        q.append(f"'{parent_id}' in parents")
    else:
        q.append("'root' in parents")
    found = drive_list(access_token, q=" and ".join(q), fields="files(id,name,parents,trashed)")
    files = [f for f in (found.get("files") or []) if not f.get("trashed")]
    if files:
        return files[0], False
    created = drive_create_folder(name, access_token, parent_id=parent_id)
    return created, True


def drive_upload_bytes(access_token, *, filename, content, mime_type, parent_id):
    boundary = "sp-" + uuid.uuid4().hex
    metadata = json.dumps({"name": filename, "parents": [parent_id]}).encode("utf-8")
    body = (
        (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n").encode("utf-8")
        + metadata
        + (f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n").encode("utf-8")
        + content
        + (f"\r\n--{boundary}--").encode("utf-8")
    )
    return drive_request(
        "POST",
        f"{DRIVE_UPLOAD_API}/files",
        access_token,
        params={"uploadType": "multipart", "fields": "id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,parents"},
        data=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        timeout=120,
    )


def drive_patch(file_id, access_token, *, body=None, add_parents=None, remove_parents=None):
    params = {"fields": "id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,parents"}
    if add_parents:
        params["addParents"] = add_parents
    if remove_parents:
        params["removeParents"] = remove_parents
    return drive_request("PATCH", f"{DRIVE_API}/files/{quote(file_id, safe='')}", access_token, params=params, json_body=body or {})


def drive_delete(file_id, access_token):
    drive_request("DELETE", f"{DRIVE_API}/files/{quote(file_id, safe='')}", access_token)
    return True


def drive_download(file_id, access_token):
    url = f"{DRIVE_API}/files/{quote(file_id, safe='')}"
    try:
        resp = requests.get(url, headers=_drive_headers(access_token), params={"alt": "media", "supportsAllDrives": "false"}, timeout=120, stream=True)
    except requests.RequestException as exc:
        raise DriveError(f"Could not download from Google Drive: {exc}") from exc
    if resp.status_code == 401:
        raise DriveError("Google Drive authorization expired. Please reconnect.", status=401, reauth=True)
    if resp.status_code == 404:
        raise DriveError("The Google Drive file was not found.", status=404, code="not_found")
    if resp.status_code >= 400:
        raise DriveError("Could not download the file from Google Drive.", status=resp.status_code)
    return resp


# ------------------------------------------------------------- folders/resources

def _safe_name(name, fallback="Untitled"):
    name = (name or "").strip()
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad else c for c in name).strip().strip(".")
    return (cleaned[:120] or fallback)


def ensure_root_folder(user_id, access_token, *, folder_id=None, folder_name="Study Planner"):
    """Use selected folder or create/find Study Planner root. Idempotent."""
    row = get_connection(user_id)
    if not row:
        raise DriveError("Google Drive is not connected.", reauth=True)
    if folder_id:
        meta = drive_get(folder_id, access_token, fields="id,name,mimeType,trashed")
        if meta.get("mimeType") != "application/vnd.google-apps.folder" or meta.get("trashed"):
            raise DriveError("Selected Drive item is not an available folder.")
        root = meta
    else:
        root, _ = drive_ensure_folder(_safe_name(folder_name or "Study Planner", "Study Planner"), access_token, parent_id=None)
    db._execute(
        "UPDATE google_drive_connections SET root_folder_id=?, root_folder_name=?, updated_at=? WHERE user_id=?",
        (root["id"], root.get("name") or "Study Planner", _now_iso(), user_id),
    )
    upsert_folder_record(user_id, row["id"], root["id"], root.get("name") or "Study Planner", "root", None)
    return root


def upsert_folder_record(user_id, connection_id, google_folder_id, folder_name, folder_type, parent_google_id, **meta):
    now = _now_iso()
    conn = db._conn_context()
    try:
        existing = conn.execute("SELECT id FROM drive_folders WHERE user_id=? AND google_folder_id=?", (user_id, google_folder_id)).fetchone()
        if existing:
            conn.execute(
                "UPDATE drive_folders SET connection_id=?, parent_google_id=?, folder_name=?, folder_type=?, academic_year=?, semester=?, course_id=?, course_code=?, category=?, updated_at=? WHERE user_id=? AND google_folder_id=?",
                (connection_id, parent_google_id, folder_name, folder_type, meta.get("academic_year"), meta.get("semester"), meta.get("course_id"), meta.get("course_code"), meta.get("category"), now, user_id, google_folder_id),
            )
        else:
            conn.execute(
                "INSERT INTO drive_folders (id,user_id,connection_id,google_folder_id,parent_google_id,folder_name,folder_type,academic_year,semester,course_id,course_code,category,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, user_id, connection_id, google_folder_id, parent_google_id, folder_name, folder_type, meta.get("academic_year"), meta.get("semester"), meta.get("course_id"), meta.get("course_code"), meta.get("category"), now, now),
            )
        conn.commit()
    finally:
        conn.close()


def get_folder_record(user_id, *, folder_type, course_code=None, category=None, semester=None, academic_year=None):
    q = "SELECT * FROM drive_folders WHERE user_id=? AND folder_type=?"
    params = [user_id, folder_type]
    for col, val in (("course_code", course_code), ("category", category), ("semester", semester), ("academic_year", academic_year)):
        if val is None:
            q += f" AND {col} IS NULL"
        else:
            q += f" AND {col}=?"
            params.append(val)
    return db._query_one(q, tuple(params))


def ensure_course_category_folder(user_id, access_token, *, course, category, academic_year="", semester=""):
    row = get_connection(user_id)
    if not row:
        raise DriveError("Google Drive is not connected.", reauth=True)
    root_id = row.get("root_folder_id")
    if not root_id:
        root = ensure_root_folder(user_id, access_token)
        root_id = root["id"]
        row = get_connection(user_id)

    # Validate root still exists; recreate if missing.
    try:
        root_meta = drive_get(root_id, access_token, fields="id,name,mimeType,trashed")
        if root_meta.get("trashed") or root_meta.get("mimeType") != "application/vnd.google-apps.folder":
            raise DriveError("Root folder missing", status=404)
    except DriveError as e:
        if e.status == 404:
            root = ensure_root_folder(user_id, access_token, folder_name=row.get("root_folder_name") or "Study Planner")
            root_id = root["id"]
        else:
            raise

    year = (academic_year or course.get("term") or "General").strip() or "General"
    sem = (semester or "General").strip() or "General"
    course_code = (course.get("code") or course.get("course_code") or "").strip()
    course_title = (course.get("title") or course_code).strip()
    cat = category if category in RESOURCE_CATEGORIES else "Other Resources"

    year_rec = get_folder_record(user_id, folder_type="year", academic_year=year)
    if year_rec:
        year_folder = {"id": year_rec["google_folder_id"], "name": year_rec["folder_name"]}
    else:
        year_folder, _ = drive_ensure_folder(_safe_name(year), access_token, parent_id=root_id)
        upsert_folder_record(user_id, row["id"], year_folder["id"], year_folder.get("name") or year, "year", root_id, academic_year=year)
    parent = year_folder["id"]

    sem_rec = get_folder_record(user_id, folder_type="semester", academic_year=year, semester=sem)
    if sem_rec:
        sem_folder = {"id": sem_rec["google_folder_id"], "name": sem_rec["folder_name"]}
    else:
        sem_folder, _ = drive_ensure_folder(_safe_name(sem), access_token, parent_id=parent)
        upsert_folder_record(user_id, row["id"], sem_folder["id"], sem_folder.get("name") or sem, "semester", parent, academic_year=year, semester=sem)
    parent = sem_folder["id"]

    course_rec = get_folder_record(user_id, folder_type="course", academic_year=year, semester=sem, course_code=course_code)
    course_folder_name = _safe_name(course_code or course_title)
    if course_rec:
        course_folder = {"id": course_rec["google_folder_id"], "name": course_rec["folder_name"]}
    else:
        course_folder, _ = drive_ensure_folder(course_folder_name, access_token, parent_id=parent)
        upsert_folder_record(user_id, row["id"], course_folder["id"], course_folder.get("name") or course_folder_name, "course", parent, academic_year=year, semester=sem, course_id=course.get("id"), course_code=course_code)
    parent = course_folder["id"]

    cat_rec = get_folder_record(user_id, folder_type="category", academic_year=year, semester=sem, course_code=course_code, category=cat)
    if cat_rec:
        cat_folder = {"id": cat_rec["google_folder_id"], "name": cat_rec["folder_name"]}
    else:
        cat_folder, _ = drive_ensure_folder(_safe_name(cat), access_token, parent_id=parent)
        upsert_folder_record(user_id, row["id"], cat_folder["id"], cat_folder.get("name") or cat, "category", parent, academic_year=year, semester=sem, course_id=course.get("id"), course_code=course_code, category=cat)
    return {"id": cat_folder["id"], "name": cat_folder.get("name") or cat, "academic_year": year, "semester": sem, "course_code": course_code, "category": cat}


def ensure_course_structure_for_user(user_id, access_token, courses):
    """Idempotently ensure folders for all user courses."""
    ensured = []
    for c in courses:
        for cat in RESOURCE_CATEGORIES:
            ensured.append(ensure_course_category_folder(user_id, access_token, course=c, category=cat, academic_year=(c.get("term") or "General"), semester="General"))
    return ensured


# ------------------------------------------------------------- resources

def _resource_row_to_dict(r):
    if not r:
        return None
    return {
        "id": r["id"],
        "google_file_id": r["google_file_id"],
        "title": r.get("title") or "",
        "description": r.get("description") or "",
        "mime_type": r.get("mime_type") or "",
        "file_size": r.get("file_size"),
        "academic_year": r.get("academic_year") or "",
        "semester": r.get("semester") or "",
        "course_id": r.get("course_id") or "",
        "course_code": r.get("course_code") or "",
        "category": r.get("category") or "Other Resources",
        "web_view_link": r.get("web_view_link") or "",
        "thumbnail_link": r.get("thumbnail_link") or "",
        "source": r.get("source") or "uploaded",
        "status": r.get("status") or "active",
        "last_modified_time": r.get("last_modified_time") or "",
        "created_at": r.get("created_at") or "",
        "updated_at": r.get("updated_at") or "",
        "google_parent_folder_id": r.get("google_parent_folder_id") or "",
    }


def get_resource(user_id, resource_id):
    return db._query_one("SELECT * FROM academic_resources WHERE id=? AND user_id=?", (resource_id, user_id))


def get_resource_by_drive_id(user_id, google_file_id):
    return db._query_one("SELECT * FROM academic_resources WHERE user_id=? AND google_file_id=?", (user_id, google_file_id))


def upsert_resource(user_id, connection_id, *, google_file_id, title, description="", mime_type="", file_size=None, academic_year="", semester="", course_id="", course_code="", category="Other Resources", web_view_link="", thumbnail_link="", source="uploaded", status="active", last_modified_time="", google_parent_folder_id=""):
    now = _now_iso()
    conn = db._conn_context()
    try:
        existing = conn.execute("SELECT id FROM academic_resources WHERE user_id=? AND google_file_id=?", (user_id, google_file_id)).fetchone()
        if existing:
            conn.execute(
                "UPDATE academic_resources SET connection_id=?, google_parent_folder_id=?, title=?, description=?, mime_type=?, file_size=?, academic_year=?, semester=?, course_id=?, course_code=?, category=?, web_view_link=?, thumbnail_link=?, source=?, status=?, last_modified_time=?, updated_at=? WHERE user_id=? AND google_file_id=?",
                (connection_id, google_parent_folder_id, title, description, mime_type, file_size, academic_year, semester, course_id, course_code, category, web_view_link, thumbnail_link, source, status, last_modified_time, now, user_id, google_file_id),
            )
            rid = existing["id"] if isinstance(existing, dict) else existing[0]
        else:
            rid = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO academic_resources (id,user_id,connection_id,google_file_id,google_parent_folder_id,title,description,mime_type,file_size,academic_year,semester,course_id,course_code,category,web_view_link,thumbnail_link,source,status,last_modified_time,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, user_id, connection_id, google_file_id, google_parent_folder_id, title, description, mime_type, file_size, academic_year, semester, course_id, course_code, category, web_view_link, thumbnail_link, source, status, last_modified_time, now, now),
            )
        conn.commit()
    finally:
        conn.close()
    return get_resource(user_id, rid)


def list_resources(user_id, *, course_code=None, semester=None, category=None, q=None, status=None, limit=200, offset=0):
    where = ["user_id=?"]
    params = [user_id]
    if course_code:
        where.append("course_code=?"); params.append(course_code)
    if semester:
        where.append("semester=?"); params.append(semester)
    if category:
        where.append("category=?"); params.append(category)
    if status:
        where.append("status=?"); params.append(status)
    else:
        where.append("status != 'removed'")
    if q:
        where.append("(LOWER(title) LIKE ? OR LOWER(description) LIKE ? OR LOWER(course_code) LIKE ?)")
        like = f"%{q.lower().strip()}%"
        params.extend([like, like, like])
    sql = "SELECT * FROM academic_resources WHERE " + " AND ".join(where) + " ORDER BY COALESCE(last_modified_time, updated_at, created_at) DESC LIMIT ? OFFSET ?"
    params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
    rows = db._query_all(sql, tuple(params))
    return [_resource_row_to_dict(r) for r in rows]


def delete_resource_record(user_id, resource_id):
    """Permanently remove a resource row from the database."""
    conn = db._conn_context()
    try:
        cur = conn.execute(
            "DELETE FROM academic_resources WHERE id=? AND user_id=?",
            (resource_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def mark_resource_removed(user_id, resource_id):
    # "Removed" references used to linger with status='removed'. Delete them
    # instead so they stop occupying database space.
    return delete_resource_record(user_id, resource_id)


def mark_resource_deleted(user_id, resource_id):
    # Files removed/trashed in Google Drive used to leave a status='deleted'
    # tombstone row behind. Remove the row instead so the database does not
    # accumulate references to files that no longer exist.
    return delete_resource_record(user_id, resource_id)


def update_resource_fields(user_id, resource_id, **fields):
    allowed = {"title","description","category","course_code","course_id","semester","academic_year","google_parent_folder_id","status","mime_type","file_size","web_view_link","thumbnail_link","last_modified_time"}
    sets = []; params = []
    for k,v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?"); params.append(v)
    if not sets:
        return get_resource(user_id, resource_id)
    sets.append("updated_at=?"); params.append(_now_iso())
    params.extend([resource_id, user_id])
    db._execute(f"UPDATE academic_resources SET {', '.join(sets)} WHERE id=? AND user_id=?", tuple(params))
    return get_resource(user_id, resource_id)


def allowed_upload(filename, mime_type):
    mt = (mime_type or "").lower().strip()
    ext = (os.path.splitext(filename or "")[1] or "").lower().lstrip(".")
    if ext and ext not in {"pdf","ppt","pptx","doc","docx","xls","xlsx","txt","md","csv","png","jpg","jpeg","gif","webp","mp4","zip","json"}:
        return False
    if not mt:
        guessed = mimetypes.guess_type(filename or "")[0]
        mt = (guessed or "").lower()
    return mt in ALLOWED_MIME_TYPES


def upload_resource(user_id, *, course, file_storage, category, description="", academic_year="", semester=""):
    row = get_connection(user_id)
    if not row or row.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    filename = _safe_name(file_storage.filename or "upload", "upload")
    content = file_storage.read()
    if not content:
        raise DriveError("The selected file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise DriveError(f"File is too large. Max size is {MAX_UPLOAD_BYTES // (1024*1024)} MB.")
    mime_type = (file_storage.mimetype or mimetypes.guess_type(filename)[0] or "application/octet-stream").lower()
    if not allowed_upload(filename, mime_type):
        raise DriveError("That file type is not allowed.")
    access = get_access_token(user_id)
    folder = ensure_course_category_folder(user_id, access, course=course, category=category, academic_year=academic_year, semester=semester)
    meta = drive_upload_bytes(access, filename=filename, content=content, mime_type=mime_type, parent_id=folder["id"])
    return upsert_resource(
        user_id, row["id"],
        google_file_id=meta["id"],
        title=meta.get("name") or filename,
        description=(description or "").strip(),
        mime_type=meta.get("mimeType") or mime_type,
        file_size=int(meta.get("size")) if meta.get("size") not in (None, "") else len(content),
        academic_year=folder["academic_year"],
        semester=folder["semester"],
        course_id=course.get("id") or "",
        course_code=folder["course_code"],
        category=folder["category"],
        web_view_link=meta.get("webViewLink") or "",
        thumbnail_link=meta.get("thumbnailLink") or "",
        source="uploaded",
        status="active",
        last_modified_time=meta.get("modifiedTime") or _now_iso(),
        google_parent_folder_id=folder["id"],
    )


def import_resource(user_id, *, course, google_file_id, category, description="", academic_year="", semester=""):
    row = get_connection(user_id)
    if not row or row.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    meta = drive_get(google_file_id, access)
    if meta.get("trashed"):
        raise DriveError("That Google Drive file is in trash.")
    # Keep file in original location; store reference + course association.
    folder = ensure_course_category_folder(user_id, access, course=course, category=category, academic_year=academic_year, semester=semester)
    return upsert_resource(
        user_id, row["id"],
        google_file_id=meta["id"],
        title=meta.get("name") or "Imported file",
        description=(description or "").strip(),
        mime_type=meta.get("mimeType") or "",
        file_size=int(meta.get("size")) if meta.get("size") not in (None, "") else None,
        academic_year=folder["academic_year"],
        semester=folder["semester"],
        course_id=course.get("id") or "",
        course_code=folder["course_code"],
        category=folder["category"],
        web_view_link=meta.get("webViewLink") or "",
        thumbnail_link=meta.get("thumbnailLink") or "",
        source="imported",
        status="active",
        last_modified_time=meta.get("modifiedTime") or _now_iso(),
        google_parent_folder_id=((meta.get("parents") or [folder["id"]])[:1] or [folder["id"]])[0],
    )


def preview_resource(user_id, resource_id):
    row = get_resource(user_id, resource_id)
    if not row:
        raise DriveError("Resource not found.", status=404)
    conn = get_connection(user_id)
    if not conn or conn.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    meta = drive_get(row["google_file_id"], access)
    mime = (meta.get("mimeType") or row.get("mime_type") or "").lower()
    # Google Docs editors: export/preview via webViewLink; for binary, proxy bytes.
    if mime.startswith("application/vnd.google-apps"):
        return {"kind": "link", "url": meta.get("webViewLink") or row.get("web_view_link"), "meta": meta}
    if mime not in PREVIEW_MIME_TYPES:
        raise DriveError(
            "Preview is not available for this file type. Use Download instead.",
            status=415,
        )
    # proxy for common previewable types
    return {"kind": "proxy", "meta": meta, "mime_type": mime, "name": meta.get("name") or row.get("title")}


def download_resource(user_id, resource_id):
    row = get_resource(user_id, resource_id)
    if not row:
        raise DriveError("Resource not found.", status=404)
    conn = get_connection(user_id)
    if not conn or conn.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    meta = drive_get(row["google_file_id"], access)
    mime = (meta.get("mimeType") or "").lower()
    if mime.startswith("application/vnd.google-apps"):
        # export google docs as pdf/docx where sensible
        export_mime = "application/pdf"
        url = f"{DRIVE_API}/files/{quote(row['google_file_id'], safe='')}/export"
        resp = requests.get(url, headers=_drive_headers(access), params={"mimeType": export_mime}, timeout=120)
        if resp.status_code >= 400:
            raise DriveError("This Google file cannot be downloaded in that format.", status=resp.status_code)
        name = (meta.get("name") or row.get("title") or "file") + ".pdf"
        return {"kind": "bytes", "content": resp.content, "mime_type": export_mime, "filename": name}
    resp = drive_download(row["google_file_id"], access)
    return {"kind": "stream", "response": resp, "mime_type": meta.get("mimeType") or row.get("mime_type") or "application/octet-stream", "filename": meta.get("name") or row.get("title") or "download"}


def remove_resource_reference(user_id, resource_id):
    row = get_resource(user_id, resource_id)
    if not row:
        raise DriveError("Resource not found.", status=404)
    delete_resource_record(user_id, resource_id)
    return True


def delete_resource_from_drive(user_id, resource_id):
    row = get_resource(user_id, resource_id)
    if not row:
        raise DriveError("Resource not found.", status=404)
    conn = get_connection(user_id)
    if not conn or conn.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    drive_delete(row["google_file_id"], access)
    delete_resource_record(user_id, resource_id)
    return True


def move_resource(user_id, resource_id, *, course, category, academic_year="", semester=""):
    row = get_resource(user_id, resource_id)
    if not row:
        raise DriveError("Resource not found.", status=404)
    conn = get_connection(user_id)
    if not conn or conn.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    folder = ensure_course_category_folder(user_id, access, course=course, category=category, academic_year=academic_year, semester=semester)
    old_parent = row.get("google_parent_folder_id") or ""
    drive_patch(row["google_file_id"], access, add_parents=folder["id"], remove_parents=old_parent if old_parent and old_parent != folder["id"] else None)
    return update_resource_fields(user_id, resource_id, course_code=folder["course_code"], course_id=course.get("id") or "", category=folder["category"], semester=folder["semester"], academic_year=folder["academic_year"], google_parent_folder_id=folder["id"])


def rename_resource(user_id, resource_id, *, title):
    row = get_resource(user_id, resource_id)
    if not row:
        raise DriveError("Resource not found.", status=404)
    title = _safe_name(title, row.get("title") or "Untitled")
    conn = get_connection(user_id)
    if not conn or conn.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    meta = drive_patch(row["google_file_id"], access, body={"name": title})
    return update_resource_fields(user_id, resource_id, title=meta.get("name") or title, last_modified_time=meta.get("modifiedTime") or _now_iso())


def sync_resources(user_id):
    row = get_connection(user_id)
    if not row or row.get("status") == "disconnected":
        raise DriveError("Google Drive is not connected.", reauth=True)
    access = get_access_token(user_id)
    ensure_sync_state(user_id, row["id"])
    db._execute("UPDATE drive_sync_state SET sync_status='syncing', last_error=NULL, updated_at=? WHERE user_id=?", (_now_iso(), user_id))
    try:
        state = db._query_one("SELECT * FROM drive_sync_state WHERE user_id=?", (user_id,))
        page_token = (state or {}).get("page_token")
        if not page_token:
            start = drive_request("GET", f"{DRIVE_API}/changes/startPageToken", access, params={"supportsAllDrives": "false"})
            page_token = start.get("startPageToken")
        changed_ids = []
        new_token = page_token
        while page_token:
            payload = drive_request("GET", f"{DRIVE_API}/changes", access, params={"pageToken": page_token, "fields": "nextPageToken,newStartPageToken,changes(fileId,removed,file(id,name,mimeType,size,modifiedTime,webViewLink,thumbnailLink,parents,trashed))", "spaces": "drive", "supportsAllDrives": "false", "includeItemsFromAllDrives": "false", "pageSize": 200})
            for ch in payload.get("changes") or []:
                fid = ch.get("fileId")
                if fid:
                    changed_ids.append((fid, ch.get("removed"), ch.get("file")))
            if payload.get("newStartPageToken"):
                new_token = payload.get("newStartPageToken")
                break
            page_token = payload.get("nextPageToken")
            new_token = page_token or new_token
            if not page_token:
                break
        for fid, removed, file_obj in changed_ids:
            existing = get_resource_by_drive_id(user_id, fid)
            if not existing:
                continue
            if removed or (file_obj and file_obj.get("trashed")):
                mark_resource_deleted(user_id, existing["id"])
                continue
            meta = file_obj or drive_get(fid, access)
            update_resource_fields(user_id, existing["id"], title=meta.get("name") or existing.get("title") or "Untitled", mime_type=meta.get("mimeType") or existing.get("mime_type") or "", file_size=int(meta.get("size")) if meta.get("size") not in (None, "") else existing.get("file_size"), web_view_link=meta.get("webViewLink") or existing.get("web_view_link") or "", thumbnail_link=meta.get("thumbnailLink") or existing.get("thumbnail_link") or "", last_modified_time=meta.get("modifiedTime") or existing.get("last_modified_time") or "", google_parent_folder_id=((meta.get("parents") or [existing.get("google_parent_folder_id")])[:1] or [""])[0], status="active")
        active = db._query_all("SELECT * FROM academic_resources WHERE user_id=? AND status='active'", (user_id,))
        for r in active:
            try:
                meta = drive_get(r["google_file_id"], access)
                if meta.get("trashed"):
                    mark_resource_deleted(user_id, r["id"])
                else:
                    update_resource_fields(user_id, r["id"], title=meta.get("name") or r["title"], mime_type=meta.get("mimeType") or r.get("mime_type") or "", file_size=int(meta.get("size")) if meta.get("size") not in (None, "") else r.get("file_size"), web_view_link=meta.get("webViewLink") or r.get("web_view_link") or "", thumbnail_link=meta.get("thumbnailLink") or r.get("thumbnail_link") or "", last_modified_time=meta.get("modifiedTime") or r.get("last_modified_time") or "", google_parent_folder_id=((meta.get("parents") or [r.get("google_parent_folder_id")])[:1] or [""])[0], status="active")
            except DriveError as e:
                if e.status == 404:
                    mark_resource_deleted(user_id, r["id"])
                elif e.reauth:
                    raise
                else:
                    pass
        now = _now_iso()
        db._execute("UPDATE drive_sync_state SET page_token=?, last_successful_sync=?, sync_status='idle', last_error=NULL, updated_at=? WHERE user_id=?", (new_token, now, now, user_id))
        db._execute("UPDATE google_drive_connections SET last_synced_at=?, status='connected', last_error=NULL, updated_at=? WHERE user_id=?", (now, now, user_id))
        return {"ok": True, "synced_at": now, "tracked": len(active), "changes_seen": len(changed_ids)}
    except DriveError as e:
        db._execute("UPDATE drive_sync_state SET sync_status='error', last_error=?, updated_at=? WHERE user_id=?", (str(e)[:500], _now_iso(), user_id))
        if e.reauth:
            mark_connection_status(user_id, "reauth_required", str(e))
        else:
            mark_connection_status(user_id, "error", str(e))
        raise
