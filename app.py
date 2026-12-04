#!/usr/bin/env python3
"""Local web app for extracting clips from large Google Photos videos via HTTP Range seeking."""

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import OrderedDict
from typing import Any, Dict, Optional

from gphotos_api import (
    GooglePhotosAuth,
    fetch_thumbnail,
    list_picked_videos,
    picker_api_request,
    resolve_video_stream,
)
from media_worker import ClipJobManager, extract_frame, find_binary, probe_video_metadata

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
SECRETS_DIR = os.path.join(BASE_DIR, ".secrets")
DEFAULT_CLIPS_DIR = os.path.join(BASE_DIR, "clips")
LAST_SESSION_PATH = os.path.join(SECRETS_DIR, "last_session.json")
QUEUE_PATH = os.path.join(SECRETS_DIR, "queue.json")


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that ignores normal browser disconnect/keep-alive resets."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class AppState:
    def __init__(self, port: int):
        self.port = port
        self.auth = GooglePhotosAuth(SECRETS_DIR)
        self.jobs = ClipJobManager(os.path.join(SECRETS_DIR, "history.json"))
        self.lock = threading.Lock()
        self._resolve_locks: Dict[str, threading.Lock] = {}
        self.active_session_id: Optional[str] = None
        self.pending_session_id: Optional[str] = None
        self.session_ids: list = []
        self.items: Dict[str, Dict[str, Any]] = {}
        self.stream_cache: Dict[str, Dict[str, Any]] = {}
        self.metadata_cache: Dict[str, Dict[str, Any]] = {}
        self.removed_ids: set = set()
        self.thumb_cache: Dict[str, tuple] = {}
        self.frame_cache: "OrderedDict[tuple, bytes]" = OrderedDict()
        self.frame_slots = threading.BoundedSemaphore(3)
        self.queue: list = []
        self.jobs.set_resolver(self.resolve_for_worker)
        self._load_queue()
        self._restore_last_session()

    def _load_queue(self) -> None:
        if not os.path.isfile(QUEUE_PATH):
            return
        try:
            with open(QUEUE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self.queue = data
        except Exception:
            pass

    def get_queue(self) -> list:
        with self.lock:
            return list(self.queue)

    def set_queue(self, items: list) -> None:
        clean = [
            {
                "item_id": str(c.get("item_id", "")),
                "source_name": str(c.get("source_name", "")),
                "start_sec": float(c["start_sec"]),
                "end_sec": float(c["end_sec"]),
                "filename": str(c.get("filename", "clip.mp4")),
                "reencode": bool(c.get("reencode", False)),
                "prefer_original": bool(c.get("prefer_original", False)),
            }
            for c in items
            if "start_sec" in c and "end_sec" in c
        ]
        with self.lock:
            self.queue = clean
        try:
            os.makedirs(SECRETS_DIR, exist_ok=True)
            with open(QUEUE_PATH, "w", encoding="utf-8") as f:
                json.dump(clean, f, indent=2)
            os.chmod(QUEUE_PATH, 0o600)
        except OSError:
            pass

    def _restore_last_session(self) -> None:
        if not os.path.isfile(LAST_SESSION_PATH) or not self.auth.is_signed_in():
            return
        try:
            with open(LAST_SESSION_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            session_ids = data.get("session_ids")
            if not session_ids and data.get("session_id"):
                session_ids = [data["session_id"]]
            if not session_ids:
                return
            removed = set(data.get("removed_ids") or [])
            token = self.auth.get_valid_token()
            self.removed_ids = removed
            restored_sids = []
            merged: Dict[str, Dict[str, Any]] = {}
            for sid in session_ids:
                try:
                    videos = list_picked_videos(sid, token)
                    restored_sids.append(sid)
                    for v in videos:
                        if v["id"] not in removed:
                            merged[v["id"]] = {**v, "_session_id": sid}
                except Exception:
                    continue
            if restored_sids:
                self.session_ids = restored_sids
                self.active_session_id = restored_sids[-1]
                self.items = merged
        except Exception:
            pass

    def save_last_session(self, session_id: Optional[str] = None, clear: bool = False) -> None:
        try:
            if clear:
                self.removed_ids.clear()
                self.session_ids.clear()
                self.pending_session_id = None
                self.active_session_id = None
                if os.path.isfile(LAST_SESSION_PATH):
                    os.remove(LAST_SESSION_PATH)
                return
            with self.lock:
                if session_id and session_id not in self.session_ids:
                    self.session_ids.append(session_id)
                sids = list(self.session_ids)
                removed = sorted(self.removed_ids)
            if not sids:
                return
            os.makedirs(SECRETS_DIR, exist_ok=True)
            with open(LAST_SESSION_PATH, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session_id": sids[-1],
                        "session_ids": sids,
                        "removed_ids": removed,
                    },
                    f,
                )
            os.chmod(LAST_SESSION_PATH, 0o600)
        except OSError:
            pass

    def _public_videos_locked(self) -> list:
        return [
            {
                "id": it["id"],
                "filename": it["filename"],
                "mimeType": it["mimeType"],
                "createTime": it.get("createTime"),
                "width": it.get("width"),
                "height": it.get("height"),
                "fps": it.get("fps"),
                "duration": (self.metadata_cache.get(it["id"]) or {}).get("duration"),
            }
            for it in self.items.values()
        ]

    def merge_session_videos(self, session_id: str, videos: list) -> tuple:
        added_ids = []
        with self.lock:
            if session_id not in self.session_ids:
                self.session_ids.append(session_id)
            self.active_session_id = session_id
            if self.pending_session_id == session_id:
                self.pending_session_id = None
            for v in videos:
                vid = v["id"]
                self.removed_ids.discard(vid)
                self.items[vid] = {**v, "_session_id": session_id}
                self.metadata_cache.pop(vid, None)
                for key in [k for k in self.stream_cache if isinstance(k, tuple) and k[0] == vid]:
                    self.stream_cache.pop(key, None)
                added_ids.append(vid)
            public_videos = self._public_videos_locked()
        self.save_last_session(session_id)
        return public_videos, added_ids

    def _refresh_session_items(self, item_id: Optional[str] = None) -> None:
        if not self.auth.is_signed_in():
            return
        with self.lock:
            sids = list(self.session_ids)
            target_sid = self.items.get(item_id, {}).get("_session_id") if item_id else None
        ordered_sids = []
        if target_sid:
            ordered_sids.append(target_sid)
        for sid in reversed(sids):
            if sid not in ordered_sids:
                ordered_sids.append(sid)
        if not ordered_sids and self.active_session_id:
            ordered_sids.append(self.active_session_id)
        if not ordered_sids:
            return
        try:
            token = self.auth.get_valid_token()
            for sid in ordered_sids:
                try:
                    videos = list_picked_videos(sid, token)
                except Exception:
                    continue
                if videos:
                    with self.lock:
                        for v in videos:
                            if v["id"] not in self.removed_ids:
                                self.items[v["id"]] = {**v, "_session_id": sid}
                    if target_sid == sid:
                        return
        except Exception:
            pass

    def remove_video(self, item_id: str) -> tuple:
        with self.lock:
            self.items.pop(item_id, None)
            self.metadata_cache.pop(item_id, None)
            for key in [k for k in self.stream_cache if isinstance(k, tuple) and k[0] == item_id]:
                self.stream_cache.pop(key, None)
            self.removed_ids.add(item_id)
            filtered_queue = [c for c in self.queue if c.get("item_id") != item_id]
            queue_changed = len(filtered_queue) != len(self.queue)
            videos = self._public_videos_locked()
            has_sids = bool(self.session_ids or self.active_session_id)
        if has_sids:
            self.save_last_session()
        if queue_changed:
            self.set_queue(filtered_queue)
        return videos, self.get_queue()

    def get_resolved_stream(
        self,
        item_id: str,
        force_refresh: bool = False,
        prefer_original: bool = False,
    ) -> Dict[str, Any]:
        with self.lock:
            item = self.items.get(item_id)
            item_lock = self._resolve_locks.setdefault(item_id, threading.Lock())
        if not item:
            raise KeyError("Video item not found in current session.")

        cache_key = (item_id, bool(prefer_original))
        with item_lock:
            with self.lock:
                cached = self.stream_cache.get(cache_key)
                item = self.items.get(item_id, item)
            if cached and not force_refresh and (time.time() - cached["resolved_at"] < 900):
                return cached
            token = self.auth.get_valid_token()
            if force_refresh:
                self._refresh_session_items(item_id)
                with self.lock:
                    item = self.items.get(item_id, item)
            try:
                resolved = resolve_video_stream(item["baseUrl"], token, prefer_original=prefer_original)
            except Exception:
                if not force_refresh:
                    self._refresh_session_items(item_id)
                    with self.lock:
                        item = self.items.get(item_id, item)
                    resolved = resolve_video_stream(item["baseUrl"], token, prefer_original=prefer_original)
                else:
                    raise
            with self.lock:
                self.stream_cache[cache_key] = resolved
            return resolved

    def get_frame(self, item_id: str, at_sec: float, width: int) -> bytes:
        key = (item_id, round(at_sec, 1), width)
        with self.lock:
            if key in self.frame_cache:
                self.frame_cache.move_to_end(key)
                return self.frame_cache[key]
        with self.frame_slots:
            info = self.get_resolved_stream(item_id)
            token = self.auth.get_valid_token() if info["needs_auth"] else None
            data = extract_frame(info["url"], info["needs_auth"], token, at_sec, width)
        with self.lock:
            self.frame_cache[key] = data
            while len(self.frame_cache) > 600:
                self.frame_cache.popitem(last=False)
        return data

    def get_thumbnail(self, item_id: str) -> tuple:
        with self.lock:
            cached = self.thumb_cache.get(item_id)
            item = self.items.get(item_id)
        if cached:
            return cached
        if not item:
            raise KeyError("Video item not found in current session.")
        result = fetch_thumbnail(item["baseUrl"], self.auth.get_valid_token())
        with self.lock:
            self.thumb_cache[item_id] = result
        return result

    def resolve_for_worker(self, item_id: str, force_refresh: bool = False, prefer_original: bool = False):
        info = self.get_resolved_stream(
            item_id, force_refresh=force_refresh, prefer_original=prefer_original
        )
        token = self.auth.get_valid_token() if info["needs_auth"] else None
        return info["url"], info["needs_auth"], token, bool(info["supports_range"])


def _read_json_body(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0 or length > 2_000_000:
        raise ValueError("Invalid request body length.")
    raw = handler.rfile.read(length).decode("utf-8")
    return json.loads(raw)


def _send_json(handler: BaseHTTPRequestHandler, payload: Any, status: int = 200) -> None:
    body = json.dumps(payload).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _send_bytes(handler: BaseHTTPRequestHandler, body: bytes, content_type: str) -> None:
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "private, max-age=3600")
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _send_html(handler: BaseHTTPRequestHandler, html: str, status: int = 200) -> None:
    body = html.encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def make_handler(state: AppState):
    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _request_allowed(self) -> bool:
            """Block requests from other websites (CSRF) and DNS-rebinding attacks."""
            hosts = {f"127.0.0.1:{state.port}", f"localhost:{state.port}"}
            if self.headers.get("Host", "") not in hosts:
                self.send_error(HTTPStatus.FORBIDDEN, "Unexpected Host header")
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in hosts}:
                self.send_error(HTTPStatus.FORBIDDEN, "Cross-origin request blocked")
                return False
            return True

        def do_HEAD(self) -> None:
            if not self._request_allowed():
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/api/video/") and parsed.path.endswith("/stream"):
                item_id = urllib.parse.unquote(parsed.path[len("/api/video/") : -len("/stream")].strip("/"))
                self._proxy_video(item_id, head_only=True)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_GET(self) -> None:
            if not self._request_allowed():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/":
                    index_path = os.path.join(STATIC_DIR, "index.html")
                    with open(index_path, "r", encoding="utf-8") as f:
                        _send_html(self, f.read())
                    return

                if path in ("/icon.svg", "/favicon.ico"):
                    icon_path = os.path.join(STATIC_DIR, "icon.svg")
                    with open(icon_path, "rb") as f:
                        body = f.read()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if path == "/api/status":
                    ffmpeg_path = None
                    try:
                        ffmpeg_path = find_binary("ffmpeg")
                    except RuntimeError:
                        pass
                    with state.lock:
                        videos = state._public_videos_locked()
                        session_id = state.active_session_id
                    _send_json(
                        self,
                        {
                            "has_client_config": state.auth.has_client_config(),
                            "signed_in": state.auth.is_signed_in(),
                            "ffmpeg_path": ffmpeg_path,
                            "default_output_dir": DEFAULT_CLIPS_DIR,
                            "home_dir": os.path.expanduser("~"),
                            "account_email": state.auth.account_email(),
                            "active_session_id": session_id,
                            "videos": videos,
                            "queue": state.get_queue(),
                            "jobs": state.jobs.list_jobs(),
                        },
                    )
                    return

                if path == "/api/auth/start":
                    redirect_uri = f"http://127.0.0.1:{state.port}/oauth/callback"
                    auth_url = state.auth.build_auth_url(redirect_uri)
                    _send_json(self, {"auth_url": auth_url})
                    return

                if path == "/oauth/callback":
                    if "error" in qs:
                        _send_html(
                            self,
                            f"<h3>Google Sign-in Failed</h3><p>{qs['error'][0]}</p><a href='/'>Back</a>",
                            400,
                        )
                        return
                    code = qs.get("code", [""])[0]
                    oauth_state = qs.get("state", [""])[0]
                    state.auth.complete_oauth(code, oauth_state)
                    self.send_response(HTTPStatus.FOUND)
                    self.send_header("Location", "/?signed_in=1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if path == "/api/picker/poll":
                    session_id = qs.get("session_id", [""])[0] or state.pending_session_id or state.active_session_id
                    if not session_id:
                        _send_json(self, {"error": "Missing session_id"}, 400)
                        return
                    token = state.auth.get_valid_token()
                    sess = picker_api_request("GET", f"/sessions/{session_id}", token)
                    if not sess.get("mediaItemsSet"):
                        _send_json(self, {"ready": False})
                        return
                    videos = list_picked_videos(session_id, token)
                    public_videos, added_ids = state.merge_session_videos(session_id, videos)
                    _send_json(self, {"ready": True, "videos": public_videos, "added_ids": added_ids})
                    return

                if path.startswith("/api/video/") and path.endswith("/thumb"):
                    item_id = urllib.parse.unquote(path[len("/api/video/") : -len("/thumb")].strip("/"))
                    data, ctype = state.get_thumbnail(item_id)
                    _send_bytes(self, data, ctype)
                    return

                if path.startswith("/api/video/") and path.endswith("/frame"):
                    item_id = urllib.parse.unquote(path[len("/api/video/") : -len("/frame")].strip("/"))
                    at_sec = float(qs.get("t", ["0"])[0])
                    width = max(64, min(480, int(qs.get("w", ["192"])[0])))
                    data = state.get_frame(item_id, at_sec, width)
                    _send_bytes(self, data, "image/jpeg")
                    return

                if path.startswith("/api/video/") and path.endswith("/probe"):
                    item_id = urllib.parse.unquote(path[len("/api/video/") : -len("/probe")].strip("/"))
                    force = qs.get("force", ["0"])[0] == "1"
                    stream_info = state.get_resolved_stream(item_id, force_refresh=force)
                    with state.lock:
                        if force:
                            state.metadata_cache.pop(item_id, None)
                        meta = state.metadata_cache.get(item_id)
                    if meta is None:
                        token = state.auth.get_valid_token() if stream_info["needs_auth"] else None
                        meta = probe_video_metadata(stream_info["url"], stream_info["needs_auth"], token)
                        with state.lock:
                            state.metadata_cache[item_id] = meta
                    _send_json(
                        self,
                        {
                            "supports_range": stream_info["supports_range"],
                            "http_status": stream_info["status"],
                            "total_size": stream_info["total_size"],
                            "content_type": stream_info["content_type"],
                            "modifier": stream_info.get("modifier", ""),
                            **meta,
                        },
                    )
                    return

                if path.startswith("/api/video/") and path.endswith("/stream"):
                    item_id = urllib.parse.unquote(path[len("/api/video/") : -len("/stream")].strip("/"))
                    self._proxy_video(item_id, head_only=False)
                    return

                if path == "/api/jobs":
                    _send_json(self, {"jobs": state.jobs.list_jobs()})
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except KeyError as exc:
                _send_json(self, {"error": str(exc)}, 404)
            except Exception as exc:
                _send_json(self, {"error": str(exc)}, 500)

        def do_POST(self) -> None:
            if not self._request_allowed():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                if path == "/api/credentials":
                    body = _read_json_body(self)
                    if body.get("file_path"):
                        src = os.path.expanduser(body["file_path"].strip())
                        with open(src, "r", encoding="utf-8") as f:
                            raw_json = f.read()
                    elif body.get("raw_json"):
                        raw_json = body["raw_json"]
                    else:
                        _send_json(self, {"error": "Provide file_path or raw_json."}, 400)
                        return
                    info = state.auth.save_client_config(raw_json)
                    _send_json(self, {"ok": True, **info})
                    return

                if path == "/api/auth/logout":
                    state.auth.sign_out()
                    with state.lock:
                        state.items.clear()
                        state.stream_cache.clear()
                        state.metadata_cache.clear()
                    state.save_last_session(clear=True)
                    state.set_queue([])
                    _send_json(self, {"ok": True})
                    return

                if path == "/api/queue":
                    body = _read_json_body(self)
                    items = body.get("queue", [])
                    if not isinstance(items, list):
                        _send_json(self, {"error": "queue must be a list."}, 400)
                        return
                    state.set_queue(items)
                    _send_json(self, {"ok": True, "queue": state.get_queue()})
                    return

                if path == "/api/picker/start":
                    token = state.auth.get_valid_token()
                    pending_session = state.pending_session_id
                    if pending_session and pending_session not in state.session_ids:
                        try:
                            picker_api_request("DELETE", f"/sessions/{pending_session}", token)
                        except Exception:
                            pass
                    sess = picker_api_request("POST", "/sessions", token, body={})
                    with state.lock:
                        state.pending_session_id = sess["id"]
                    poll_raw = sess.get("pollingConfig", {}).get("pollInterval", "4s")
                    poll_sec = max(2.0, float(poll_raw.rstrip("s")))
                    _send_json(
                        self,
                        {
                            "session_id": sess["id"],
                            "picker_uri": sess["pickerUri"],
                            "poll_interval": poll_sec,
                        },
                    )
                    return

                if path == "/api/extract":
                    body = _read_json_body(self)
                    default_item_id = body.get("item_id", "")
                    output_dir = body.get("output_dir") or DEFAULT_CLIPS_DIR
                    reencode = bool(body.get("reencode", False))
                    default_original = bool(body.get("prefer_original", False))
                    clips = body.get("clips") or []
                    if not clips:
                        _send_json(self, {"error": "At least one clip range is required."}, 400)
                        return

                    created = []
                    for clip in clips:
                        clip_item_id = clip.get("item_id") or default_item_id
                        with state.lock:
                            item = state.items.get(clip_item_id)
                        if not item:
                            _send_json(self, {"error": "Video item not found in current session."}, 404)
                            return
                        start_sec = float(clip["start_sec"])
                        end_sec = float(clip["end_sec"])
                        duration_sec = end_sec - start_sec
                        if start_sec < 0 or duration_sec <= 0:
                            _send_json(self, {"error": "Each clip must have end > start >= 0."}, 400)
                            return
                        filename = clip.get("filename") or f"clip_{int(start_sec)}s_{int(end_sec)}s.mp4"
                        prefer_orig = bool(clip.get("prefer_original", default_original))
                        clip_reencode = bool(clip.get("reencode", reencode))
                        job = state.jobs.enqueue_job(
                            item_id=clip_item_id,
                            source_name=item["filename"],
                            start_sec=start_sec,
                            duration_sec=duration_sec,
                            output_dir=output_dir,
                            filename=filename,
                            reencode=False if prefer_orig else clip_reencode,
                            prefer_original=prefer_orig,
                        )
                        created.append(job)

                    _send_json(self, {"jobs": created})
                    return

                if path == "/api/jobs/retry":
                    body = _read_json_body(self)
                    if body.get("all_failed"):
                        retried = state.jobs.retry_all_failed()
                        _send_json(self, {"jobs": retried})
                        return
                    job_id = body.get("job_id", "")
                    if not job_id:
                        _send_json(self, {"error": "Provide job_id or all_failed."}, 400)
                        return
                    retried_job = state.jobs.retry_job(job_id)
                    _send_json(self, {"jobs": [retried_job]})
                    return

                if path == "/api/jobs/clear-done":
                    state.jobs.clear_done()
                    _send_json(self, {"jobs": state.jobs.list_jobs()})
                    return

                if path == "/api/videos/remove":
                    body = _read_json_body(self)
                    item_id = body.get("item_id", "")
                    if not item_id:
                        _send_json(self, {"error": "Provide item_id."}, 400)
                        return
                    videos, queue = state.remove_video(item_id)
                    _send_json(self, {"videos": videos, "queue": queue})
                    return

                if path == "/api/reveal":
                    body = _read_json_body(self)
                    job_id = body.get("job_id", "")
                    job = state.jobs.get_job(job_id)
                    if not job or not os.path.exists(job["output_path"]):
                        _send_json(self, {"error": "Output file not found."}, 404)
                        return
                    subprocess.Popen(["open", "-R", job["output_path"]])
                    _send_json(self, {"ok": True})
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except KeyError as exc:
                _send_json(self, {"error": str(exc)}, 404)
            except Exception as exc:
                _send_json(self, {"error": str(exc)}, 500)

        def _proxy_video(self, item_id: str, head_only: bool) -> None:
            try:
                stream_info = state.get_resolved_stream(item_id)
            except KeyError:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            except Exception as exc:
                self.send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                return

            req_headers: Dict[str, str] = {}
            range_hdr = self.headers.get("Range")
            if range_hdr:
                req_headers["Range"] = range_hdr
            if stream_info["needs_auth"]:
                req_headers["Authorization"] = f"Bearer {state.auth.get_valid_token()}"

            method = "HEAD" if head_only else "GET"
            req = urllib.request.Request(stream_info["url"], headers=req_headers, method=method)
            try:
                resp = urllib.request.urlopen(req, timeout=30)
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403, 404, 410):
                    try:
                        stream_info = state.get_resolved_stream(item_id, force_refresh=True)
                        if stream_info["needs_auth"]:
                            req_headers["Authorization"] = f"Bearer {state.auth.get_valid_token()}"
                        else:
                            req_headers.pop("Authorization", None)
                        req = urllib.request.Request(stream_info["url"], headers=req_headers, method=method)
                        resp = urllib.request.urlopen(req, timeout=30)
                    except Exception as retry_exc:
                        self.send_error(HTTPStatus.BAD_GATEWAY, str(retry_exc))
                        return
                else:
                    self.send_error(e.code, e.reason)
                    return
            except Exception as exc:
                self.send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                return

            try:
                self.send_response(resp.status)
                for hdr in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    val = resp.headers.get(hdr)
                    if val:
                        self.send_header(hdr, val)
                if not resp.headers.get("Accept-Ranges"):
                    self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

                if head_only:
                    return

                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                resp.close()

    return RequestHandler


def pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sock.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Clipper for Google Photos: local web app")
    parser.add_argument("--port", type=int, default=8765, help="Preferred localhost port")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    port = pick_port(args.port)
    state = AppState(port)
    server = QuietThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    url = f"http://127.0.0.1:{port}"
    print(f"Clipper for Google Photos running at {url}")
    print("Press Ctrl+C to stop.")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
