"""FFprobe metadata inspection and FFmpeg background clip extraction manager."""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional


def find_binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError(f"Required binary '{name}' was not found in PATH or /opt/homebrew/bin.")


def sanitize_filename(name: str) -> str:
    base = os.path.basename(name.strip()) or "clip.mp4"
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not base:
        base = "clip"
    if not os.path.splitext(base)[1]:
        base += ".mp4"
    return base


def unique_output_path(output_dir: str, filename: str) -> str:
    os.makedirs(output_dir, exist_ok=True)
    clean_name = sanitize_filename(filename)
    stem, ext = os.path.splitext(clean_name)
    candidate = os.path.join(output_dir, clean_name)
    idx = 1
    while os.path.exists(candidate):
        candidate = os.path.join(output_dir, f"{stem}_{idx}{ext}")
        idx += 1
    return candidate


def probe_video_metadata(stream_url: str, needs_auth: bool, token: Optional[str]) -> Dict[str, Any]:
    """Run ffprobe over HTTP Range requests to inspect duration and stream metadata."""
    ffprobe = find_binary("ffprobe")
    cmd = [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams"]
    if needs_auth and token:
        cmd += ["-headers", f"Authorization: Bearer {token}\r\n"]
    cmd.append(stream_url)

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    data = json.loads(proc.stdout)
    fmt = data.get("format", {})
    video_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "video"),
        {},
    )
    audio_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "audio"),
        {},
    )
    duration = float(fmt["duration"]) if fmt.get("duration") else None
    return {
        "duration": duration,
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "video_codec": video_stream.get("codec_name"),
        "audio_codec": audio_stream.get("codec_name"),
        "fps": video_stream.get("r_frame_rate"),
    }


def extract_frame(stream_url: str, needs_auth: bool, token: Optional[str], at_sec: float, width: int = 192) -> bytes:
    """Grab one JPEG frame near at_sec. Seeks to the nearest keyframe, so only a small range is read."""
    ffmpeg = find_binary("ffmpeg")
    cmd = [ffmpeg, "-v", "error", "-noaccurate_seek", "-ss", f"{max(0.0, at_sec):.3f}"]
    if needs_auth and token:
        cmd += ["-headers", f"Authorization: Bearer {token}\r\n"]
    cmd += [
        "-i", stream_url,
        "-frames:v", "1",
        "-vf", f"scale={int(width)}:-2",
        "-q:v", "5",
        "-f", "image2", "-c:v", "mjpeg", "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=25)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("Could not extract frame.")
    return proc.stdout


class ClipJobManager:
    """Manages asynchronous FFmpeg clip extraction jobs with bounded concurrency and retry."""

    def __init__(self, history_path: Optional[str] = None, max_concurrent: int = 2):
        self._lock = threading.Lock()
        self._sema = threading.Semaphore(max_concurrent)
        self._history_path = history_path
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._resolve_fn = None
        self._load_history()

    def set_resolver(self, resolve_fn) -> None:
        self._resolve_fn = resolve_fn

    def _load_history(self) -> None:
        if not self._history_path or not os.path.isfile(self._history_path):
            return
        try:
            with open(self._history_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for job in saved:
                status = job.get("status")
                if status == "done":
                    if os.path.isfile(job.get("output_path", "")):
                        self._jobs[job["id"]] = job
                elif status in ("failed", "running", "queued"):
                    if status in ("running", "queued"):
                        job["status"] = "failed"
                        job["error"] = "Interrupted by server restart — click Retry."
                    self._jobs[job["id"]] = job
        except Exception:
            pass

    def _save_history_locked(self) -> None:
        if not self._history_path:
            return
        try:
            os.makedirs(os.path.dirname(self._history_path), exist_ok=True)
            saved_jobs = [
                j for j in sorted(self._jobs.values(), key=lambda x: x["created_at"], reverse=True)
                if (j.get("status") == "done" and os.path.isfile(j.get("output_path", "")))
                or j.get("status") in ("failed", "running", "queued")
            ][:150]
            with open(self._history_path, "w", encoding="utf-8") as f:
                json.dump(saved_jobs, f, indent=2)
            os.chmod(self._history_path, 0o600)
        except OSError:
            pass

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j["created_at"], reverse=True)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def enqueue_job(
        self,
        item_id: str,
        source_name: str,
        start_sec: float,
        duration_sec: float,
        output_dir: str,
        filename: str,
        reencode: bool,
        prefer_original: bool = False,
    ) -> Dict[str, Any]:
        find_binary("ffmpeg")
        expanded_dir = os.path.expanduser(output_dir)
        out_path = unique_output_path(expanded_dir, filename)
        job_id = uuid.uuid4().hex[:10]

        job = {
            "id": job_id,
            "item_id": item_id,
            "source_name": source_name,
            "output_dir": expanded_dir,
            "filename": filename,
            "output_path": out_path,
            "start_sec": start_sec,
            "duration_sec": duration_sec,
            "reencode": reencode,
            "prefer_original": prefer_original,
            "status": "queued",
            "progress": 0.0,
            "output_bytes": 0,
            "error": None,
            "created_at": time.time(),
            "finished_at": None,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._save_history_locked()

        self._spawn_worker(job_id, force_refresh=False)
        return dict(job)

    def clear_done(self) -> int:
        with self._lock:
            done_ids = [jid for jid, j in self._jobs.items() if j.get("status") == "done"]
            for jid in done_ids:
                del self._jobs[jid]
            self._save_history_locked()
            return len(done_ids)

    def retry_job(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError("Job not found.")
            if job["status"] in ("queued", "running"):
                return dict(job)
            if not job.get("item_id"):
                raise RuntimeError("Missing source video ID for retry.")
            if os.path.exists(job["output_path"]):
                job["output_path"] = unique_output_path(
                    job.get("output_dir") or os.path.dirname(job["output_path"]),
                    job.get("filename") or os.path.basename(job["output_path"]),
                )
            job["status"] = "queued"
            job["progress"] = 0.0
            job["output_bytes"] = 0
            job["error"] = None
            job["finished_at"] = None
            self._save_history_locked()
            snapshot = dict(job)

        self._spawn_worker(job_id, force_refresh=True)
        return snapshot

    def retry_all_failed(self) -> List[Dict[str, Any]]:
        with self._lock:
            failed_ids = [
                j["id"] for j in self._jobs.values()
                if j.get("status") == "failed" and j.get("item_id")
            ]
        return [self.retry_job(jid) for jid in failed_ids]

    def _spawn_worker(self, job_id: str, force_refresh: bool) -> None:
        thread = threading.Thread(
            target=self._worker_entry,
            args=(job_id, force_refresh),
            daemon=True,
        )
        thread.start()

    def _build_ffmpeg_cmd(
        self,
        stream_url: str,
        needs_auth: bool,
        token: Optional[str],
        supports_range: bool,
        start_sec: float,
        duration_sec: float,
        reencode: bool,
        out_path: str,
    ) -> List[str]:
        ffmpeg = find_binary("ffmpeg")
        cmd = [ffmpeg, "-hide_banner", "-y", "-v", "error", "-progress", "pipe:1"]
        if needs_auth and token:
            cmd += ["-headers", f"Authorization: Bearer {token}\r\n"]

        if supports_range:
            cmd += ["-ss", f"{start_sec:.3f}", "-i", stream_url]
        else:
            cmd += ["-seekable", "0", "-i", stream_url, "-ss", f"{start_sec:.3f}"]

        cmd += ["-t", f"{duration_sec:.3f}"]
        if reencode:
            cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", "18", "-c:a", "aac", "-movflags", "+faststart"]
        else:
            cmd += ["-c", "copy", "-movflags", "+faststart"]
        cmd.append(out_path)
        return cmd

    def _worker_entry(self, job_id: str, initial_force_refresh: bool) -> None:
        with self._sema:
            with self._lock:
                job = self._jobs.get(job_id)
                if not job:
                    return
                job["status"] = "running"
                job["progress"] = 0.0
                item_id = job["item_id"]
                start_sec = float(job["start_sec"])
                duration_sec = float(job["duration_sec"])
                reencode = bool(job["reencode"])
                prefer_original = bool(job.get("prefer_original", False))
                out_path = job["output_path"]

            if not self._resolve_fn:
                self._mark_failed(job_id, "Internal error: stream resolver not configured.")
                return

            last_err = ""
            for attempt in range(2):
                force = initial_force_refresh or (attempt > 0)
                try:
                    stream_url, needs_auth, token, supports_range = self._resolve_fn(
                        item_id, force, prefer_original
                    )
                    cmd = self._build_ffmpeg_cmd(
                        stream_url, needs_auth, token, supports_range,
                        start_sec, duration_sec, reencode, out_path,
                    )
                    ok, err_msg = self._execute_ffmpeg(job_id, cmd, duration_sec, out_path)
                    if ok:
                        return
                    last_err = err_msg
                except Exception as exc:
                    last_err = str(exc)

            self._mark_failed(job_id, last_err or "Extraction failed.")

    def _mark_failed(self, job_id: str, error: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job["status"] = "failed"
            job["error"] = error
            job["finished_at"] = time.time()
            self._save_history_locked()

    def _execute_ffmpeg(self, job_id: str, cmd: List[str], duration_sec: float, out_path: str) -> tuple:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_us="):
                val = line.split("=", 1)[1]
                if val.isdigit() and duration_sec > 0:
                    pct = min(99.0, (int(val) / 1_000_000.0 / duration_sec) * 100.0)
                    with self._lock:
                        self._jobs[job_id]["progress"] = round(pct, 1)
            elif line == "progress=end":
                with self._lock:
                    self._jobs[job_id]["progress"] = 100.0

        stderr_text = proc.stderr.read() if proc.stderr else ""
        code = proc.wait()
        if code == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "done"
                job["progress"] = 100.0
                job["output_bytes"] = os.path.getsize(out_path)
                job["finished_at"] = time.time()
                self._save_history_locked()
            return True, ""
        return False, stderr_text.strip() or f"ffmpeg exited with code {code}"
