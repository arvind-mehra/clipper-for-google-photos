"""Google OAuth 2.0 (PKCE) and Google Photos Picker API client using stdlib only."""

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

# "openid email" only lets the app show which account is signed in.
SCOPE = "openid email https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
PICKER_API = "https://photospicker.googleapis.com/v1"


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop on HTTP redirects so we can inspect Location and drop Auth headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _email_from_id_token(id_token: str) -> Optional[str]:
    """Read the email claim from an ID token received directly from Google's token endpoint."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email")
    except Exception:
        return None


def _ensure_private_file(path: str) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def parse_client_secret_json(raw_json: str) -> Dict[str, Any]:
    data = json.loads(raw_json)
    cfg = data.get("installed") or data.get("web")
    if not cfg or "client_id" not in cfg or "client_secret" not in cfg:
        raise ValueError("Invalid Google OAuth JSON: missing installed/web client_id or client_secret.")
    return cfg


class GooglePhotosAuth:
    """Manages OAuth client credentials, PKCE login flow, and token refresh."""

    def __init__(self, secrets_dir: str):
        self.secrets_dir = secrets_dir
        os.makedirs(self.secrets_dir, exist_ok=True)
        self.client_path = os.path.join(self.secrets_dir, "client_secret.json")
        self.tokens_path = os.path.join(self.secrets_dir, "tokens.json")
        self._lock = threading.Lock()
        self._pending_oauth: Optional[Dict[str, str]] = None

    def has_client_config(self) -> bool:
        return os.path.isfile(self.client_path)

    def save_client_config(self, raw_json: str) -> Dict[str, Any]:
        cfg = parse_client_secret_json(raw_json)
        with self._lock:
            with open(self.client_path, "w", encoding="utf-8") as f:
                f.write(raw_json)
            _ensure_private_file(self.client_path)
        return {"client_id_prefix": cfg["client_id"][:16] + "..."}

    def load_client_config(self) -> Dict[str, Any]:
        if not os.path.isfile(self.client_path):
            raise RuntimeError("No OAuth client_secret.json configured yet.")
        with open(self.client_path, "r", encoding="utf-8") as f:
            return parse_client_secret_json(f.read())

    def _load_tokens(self) -> Optional[Dict[str, Any]]:
        if not os.path.isfile(self.tokens_path):
            return None
        with open(self.tokens_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save_tokens(self, tokens: Dict[str, Any]) -> None:
        with open(self.tokens_path, "w", encoding="utf-8") as f:
            json.dump(tokens, f, indent=2)
        _ensure_private_file(self.tokens_path)

    def is_signed_in(self) -> bool:
        tokens = self._load_tokens()
        return bool(tokens and (tokens.get("access_token") or tokens.get("refresh_token")))

    def sign_out(self) -> None:
        with self._lock:
            if os.path.isfile(self.tokens_path):
                os.remove(self.tokens_path)
            self._pending_oauth = None

    def build_auth_url(self, redirect_uri: str) -> str:
        cfg = self.load_client_config()
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        state = secrets.token_urlsafe(24)
        with self._lock:
            self._pending_oauth = {
                "state": state,
                "verifier": verifier,
                "redirect_uri": redirect_uri,
            }
        params = urllib.parse.urlencode(
            {
                "client_id": cfg["client_id"],
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": SCOPE,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent",
            }
        )
        auth_uri = cfg.get("auth_uri", "https://accounts.google.com/o/oauth2/v2/auth")
        return f"{auth_uri}?{params}"

    def complete_oauth(self, code: str, state: str) -> None:
        with self._lock:
            pending = self._pending_oauth
            self._pending_oauth = None
        if not pending or pending["state"] != state:
            raise RuntimeError("Invalid or expired OAuth state. Please try signing in again.")

        cfg = self.load_client_config()
        body = urllib.parse.urlencode(
            {
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "code": code,
                "code_verifier": pending["verifier"],
                "redirect_uri": pending["redirect_uri"],
                "grant_type": "authorization_code",
            }
        ).encode("utf-8")
        token_uri = cfg.get("token_uri", "https://oauth2.googleapis.com/token")
        req = urllib.request.Request(
            token_uri,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            tokens = json.loads(resp.read().decode("utf-8"))

        tokens["expires_at"] = time.time() + float(tokens.get("expires_in", 3600)) - 60
        email = _email_from_id_token(tokens.pop("id_token", "") or "")
        if email:
            tokens["email"] = email
        with self._lock:
            self._save_tokens(tokens)

    def account_email(self) -> Optional[str]:
        try:
            tokens = self._load_tokens()
        except Exception:
            return None
        return (tokens or {}).get("email")

    def get_valid_token(self) -> str:
        with self._lock:
            tokens = self._load_tokens()
            if not tokens:
                raise RuntimeError("Not signed in to Google Photos.")
            if tokens.get("access_token") and time.time() < float(tokens.get("expires_at", 0)):
                return tokens["access_token"]

            refresh_token = tokens.get("refresh_token")
            if not refresh_token:
                raise RuntimeError("Access token expired and no refresh_token is available. Please sign in again.")

            cfg = self.load_client_config()
            body = urllib.parse.urlencode(
                {
                    "client_id": cfg["client_id"],
                    "client_secret": cfg["client_secret"],
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                }
            ).encode("utf-8")
            token_uri = cfg.get("token_uri", "https://oauth2.googleapis.com/token")
            req = urllib.request.Request(
                token_uri,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                refreshed = json.loads(resp.read().decode("utf-8"))

            tokens["access_token"] = refreshed["access_token"]
            tokens["expires_at"] = time.time() + float(refreshed.get("expires_in", 3600)) - 60
            if refreshed.get("refresh_token"):
                tokens["refresh_token"] = refreshed["refresh_token"]
            self._save_tokens(tokens)
            return tokens["access_token"]


def picker_api_request(method: str, path: str, token: str, body: Optional[dict] = None) -> dict:
    url = f"{PICKER_API}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google Photos Picker API HTTP {e.code}: {detail}") from e


def _media_dims(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Original width/height/fps as Google reports them for the uploaded file."""
    out: Dict[str, Any] = {}
    for key in ("width", "height"):
        try:
            if meta.get(key):
                out[key] = int(meta[key])
        except (TypeError, ValueError):
            pass
    try:
        fps = (meta.get("videoMetadata") or {}).get("fps")
        if fps:
            out["fps"] = float(fps)
    except (TypeError, ValueError):
        pass
    return out


def fetch_thumbnail(base_url: str, token: str, size: int = 160) -> Tuple[bytes, str]:
    """Download a small cropped still for a picked item."""
    req = urllib.request.Request(
        f"{base_url}=w{size}-h{size}-c-no",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read(), resp.headers.get("Content-Type", "image/jpeg")


def list_picked_videos(session_id: str, token: str) -> List[Dict[str, Any]]:
    videos: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    while True:
        qs = urllib.parse.urlencode(
            {"sessionId": session_id, **({"pageToken": page_token} if page_token else {})}
        )
        resp = picker_api_request("GET", f"/mediaItems?{qs}", token)
        for item in resp.get("mediaItems", []):
            media_file = item.get("mediaFile", {})
            mime = media_file.get("mimeType", "")
            if item.get("type") == "VIDEO" or mime.startswith("video/"):
                videos.append(
                    {
                        "id": item["id"],
                        "filename": media_file.get("filename") or f"{item['id']}.mp4",
                        "mimeType": mime or "video/mp4",
                        "baseUrl": media_file["baseUrl"],
                        "createTime": item.get("createTime"),
                        **_media_dims(media_file.get("mediaFileMetadata") or {}),
                    }
                )
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return videos


def _probe_single_modifier(full_url: str, token: str, timeout_sec: int = 25) -> Optional[Dict[str, Any]]:
    opener = urllib.request.build_opener(NoRedirectHandler())
    current_url = full_url
    needs_auth = True

    def probe_once(target_url: str, with_auth: bool) -> Tuple[int, Dict[str, str]]:
        headers = {"Range": "bytes=0-0"}
        if with_auth:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(target_url, headers=headers, method="GET")
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}

    for _ in range(6):
        status, headers = probe_once(current_url, needs_auth)
        if status in (301, 302, 303, 307, 308) and "location" in headers:
            current_url = headers["location"]
            needs_auth = False
            continue
        if status in (401, 403) and not needs_auth:
            needs_auth = True
            status, headers = probe_once(current_url, needs_auth)

        if status not in (200, 206):
            return None

        total_size: Optional[int] = None
        content_range = headers.get("content-range", "")
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                total_size = int(tail)
        elif headers.get("content-length", "").isdigit() and status == 200:
            total_size = int(headers["content-length"])

        return {
            "url": current_url,
            "needs_auth": needs_auth,
            "status": status,
            "supports_range": status == 206 or headers.get("accept-ranges") == "bytes",
            "total_size": total_size,
            "content_type": headers.get("content-type", "video/mp4"),
            "accept_ranges": headers.get("accept-ranges", ""),
            "content_range": content_range,
            "resolved_at": time.time(),
        }

    return None


def resolve_original_dv_url(base_url: str, token: str, timeout_sec: int = 20) -> Dict[str, Any]:
    """Resolve the redirect target for =dv without consuming or streaming the file."""
    opener = urllib.request.build_opener(NoRedirectHandler())
    current_url = f"{base_url}=dv"
    needs_auth = True

    for _ in range(4):
        headers = {"Authorization": f"Bearer {token}"} if needs_auth else {}
        req = urllib.request.Request(current_url, headers=headers, method="GET")
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                return {
                    "url": current_url,
                    "needs_auth": needs_auth,
                    "status": resp.status,
                    "supports_range": False,
                    "total_size": None,
                    "content_type": resp.headers.get("content-type", "video/mp4"),
                    "accept_ranges": "",
                    "content_range": "",
                    "modifier": "dv",
                    "resolved_at": time.time(),
                }
        except urllib.error.HTTPError as e:
            hdrs = {k.lower(): v for k, v in e.headers.items()}
            if e.code in (301, 302, 303, 307, 308) and "location" in hdrs:
                return {
                    "url": hdrs["location"],
                    "needs_auth": False,
                    "status": 200,
                    "supports_range": False,
                    "total_size": None,
                    "content_type": "video/mp4",
                    "accept_ranges": "",
                    "content_range": "",
                    "modifier": "dv",
                    "resolved_at": time.time(),
                }
            raise RuntimeError(f"Original stream (=dv) returned HTTP {e.code}") from e

    raise RuntimeError("Failed to resolve original (=dv) stream redirect.")


def resolve_video_stream(
    base_url: str,
    token: str,
    modifiers: Tuple[str, ...] = ("=m37", "=m22", "=m18", "=dv"),
    prefer_original: bool = False,
) -> Dict[str, Any]:
    """Resolve a playable video stream URL, preferring fast range-capable MP4 or Original =dv."""
    if prefer_original:
        return resolve_original_dv_url(base_url, token)

    last_err: Optional[Exception] = None
    attempts = []
    for mod in modifiers:
        attempts.append((mod, 20 if mod != "=dv" else 30))
        if mod == "=m37":
            attempts.append((mod, 20))

    for mod, timeout_sec in attempts:
        try:
            if mod == "=dv":
                return resolve_original_dv_url(base_url, token, timeout_sec=timeout_sec)
            info = _probe_single_modifier(f"{base_url}{mod}", token, timeout_sec=timeout_sec)
            if info:
                info["modifier"] = mod.lstrip("=")
                return info
        except Exception as exc:
            last_err = exc
            time.sleep(0.35)
            continue

    if last_err:
        raise RuntimeError(f"Failed to resolve Google Photos video stream: {last_err}") from last_err
    raise RuntimeError("Google Photos did not return a playable stream for this video.")
