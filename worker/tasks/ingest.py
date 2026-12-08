"""
Real YouTube ingest using yt-dlp.

Public entry point: `download_video(job_id, youtube_url, job_dir)`.
It is called from worker.tasks.dummy.process_video — not a Celery task
itself, just a piece of the pipeline.

Responsibilities:
  1. Extract metadata WITHOUT downloading and validate:
     - is_live == True -> reject (returns user-facing message from
                          shared.constants.LIVE_STREAM_REJECT_MESSAGE)
     - duration > the job's max_video_hours * 3600 -> reject (see
       resolve_max_video_hours: stamped per job by the API, 5 h for
       regular users; MAX_VIDEO_HOURS is the fallback for older jobs)
     Completed past livestreams (is_live=False OR was_live=True) are
     allowed normally.
  2. Persist video_title and duration_sec on the job document.
  3. Download <=360p video + a small speech-quality audio stream, merge to
     mp4, retries=3, resume enabled, progress hook -> throttled Mongo writes.
  4. Upload the mp4 to R2 (key: shared.constants.r2_key_source_video).
     Persist artifacts.source_video_key.
  5. Return the local Path of the downloaded video (caller passes it to
     the audio task and is responsible for cleanup at the end of the
     pipeline).

Steps 1-3 hold a proxy lease (worker/utils/proxy_pool.py): one download per
proxy IP at a time, and a job waits while every proxy is busy. If YouTube
blocks the proxy or it fails to connect, steps 1-3 run again on another
proxy (_download_via_proxies), up to _MAX_PROXY_TRIES proxies in all.

Failures raise IngestError with a user-facing message. The caller
(process_video in dummy.py) catches it and marks the job FAILED.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from worker.db import get_db
from worker.state import progress, transition
from worker.utils import proxy_pool, ytdlp_runner
from worker.utils.storage import upload_file
from shared.constants import (
    JobStatus,
    LIVE_STREAM_REJECT_MESSAGE,
    r2_key_source_video,
)

logger = logging.getLogger(__name__)

# Cached path to the cookies file written from the YOUTUBE_COOKIES env var.
# Lazy-initialised the first time _maybe_add_cookies() runs, then reused for
# every subsequent yt-dlp call in this worker process. We can't put cookies
# in job_dir because _extract_info() runs *before* job_dir is even created.
_COOKIES_FILE_PATH: str | None = None

# yt-dlp runs in its own interpreter (see worker/utils/ytdlp_runner.py for
# why). modal_app.py builds this Python 3.11 venv; anywhere it doesn't exist
# (local dev, the legacy Celery/Docker worker) we fall back to the current
# interpreter, which then needs yt-dlp installed as before.
_YTDLP_PYTHON_DEFAULT = "/opt/ytdlp/bin/python"

# Every media byte flows through the proxy (YouTube binds the signed CDN URL
# to the proxy IP, so we can't download direct), so download as little as
# the pipeline needs: 360p video for the final cut, and a speech-quality
# audio stream — diarization downsamples to 16 kHz mono anyway. Measured on a
# 3 h show (2026-12-06): 134 (360p avc1) 299 MiB + 250 (opus 65k) 84 MiB,
# versus 664 MiB for the muxed format 18 that our old player_client list
# forced. [protocol=https] skips the HLS copies of the same streams, which
# are ~3x bigger. avc1 is the safest codec to merge into mp4. The final
# "best" is the muxed format 18 (YouTube serves no higher muxed format); it
# catches e.g. vertical videos, whose 360p rendition is 640 px tall.
_VIDEO_360 = "bestvideo[height<=360][vcodec^=avc1][protocol=https]"
_FORMAT = "/".join([
    f"{_VIDEO_360}+bestaudio[acodec=opus][abr<=80][protocol=https]",
    f"{_VIDEO_360}+bestaudio[abr<=80][protocol=https]",
    "bestvideo[height<=360][protocol=https]+bestaudio[protocol=https]",
    "best[height<=360]",
    "best",
])

# Errors that are usually the proxy's fault, not the video's: retried on
# another proxy. LOGIN_REQUIRED is left out on purpose — a video that really
# needs a sign-in would fail on every proxy and rest them all.
_PROXY_FAULTS = ("YOUTUBE_BLOCKED", "NETWORK_ERROR")
_MAX_PROXY_TRIES = 3


class IngestError(Exception):
    """
    User-facing ingest failure. `code` matches job.error.code.

    `raw` is yt-dlp's own error text, when there is one. It's saved on the job
    as error.raw for diagnosis; the API's JobError model drops it, so users
    never see it.
    """

    def __init__(self, code: str, message: str, raw: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.raw = raw


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def download_video(job_id: str, youtube_url: str, job_dir: Path) -> Path:
    """Download a YouTube video to local disk and mirror it to R2."""
    transition(
        job_id, JobStatus.DOWNLOADING.value,
        stage="downloading", percent=0.0,
        message="Starting download...",
    )

    title, duration_sec = _download_via_proxies(job_id, youtube_url, job_dir)

    # ---- 3. Find the produced file --------------------------------------
    # With merge_output_format=mp4 yt-dlp should land on source.mp4.
    # Fall back to whatever source.* exists, in case the merge step
    # produced a different container.
    local_path = job_dir / "source.mp4"
    if not local_path.exists():
        candidates = sorted(job_dir.glob("source.*"))
        if not candidates:
            raise IngestError(
                "DOWNLOAD_FAILED",
                "Download completed but no output file was produced.",
            )
        local_path = candidates[0]

    # ---- 4. Upload to R2 ------------------------------------------------
    progress(job_id, percent=99.0, message="Uploading to storage...")
    r2_key = r2_key_source_video(job_id)
    try:
        upload_file(str(local_path), r2_key)
    except Exception as exc:  # noqa: BLE001
        raise IngestError("UPLOAD_FAILED", f"Could not upload to storage: {exc}") from exc

    get_db().jobs.update_one(
        {"job_id": job_id},
        {"$set": {"artifacts.source_video_key": r2_key}},
    )

    progress(job_id, percent=100.0, message="Download complete")
    try:
        size_mb = local_path.stat().st_size / 1_000_000.0
    except OSError:
        size_mb = 0.0
    logger.info(
        "ingest[%s] downloaded %r (%.1fs duration, %.1f MB) -> %s",
        job_id, title, duration_sec, size_mb, r2_key,
    )
    return local_path


def _download_via_proxies(job_id: str, youtube_url: str, job_dir: Path) -> tuple[str, int]:
    """
    Steps 1-3 under a proxy lease (worker/utils/proxy_pool.py): one download
    per proxy IP at a time. The lease covers everything that talks to
    YouTube, the metadata probe and the download, and is released before the
    R2 upload, which doesn't.

    On a _PROXY_FAULTS error, rest that proxy and start again on one this job
    hasn't tried, up to _MAX_PROXY_TRIES proxies. A partial download is
    resumed (continue_dl). Any other error is about the video: raised at once.
    """
    def _waiting() -> None:
        progress(job_id, percent=0.0, message="Waiting for another download to finish...")

    tries = min(_MAX_PROXY_TRIES, len(proxy_pool.configured_proxies()))
    tried: list[str] = []
    while True:
        with proxy_pool.lease(job_id, on_wait=_waiting, avoid=tried) as proxy_url:
            try:
                return _probe_and_download(job_id, youtube_url, job_dir, proxy_url)
            except IngestError as exc:
                if proxy_url is None or exc.code not in _PROXY_FAULTS:
                    raise
                proxy_pool.cool_down(job_id, proxy_url)
                tried.append(proxy_url)
                if len(tried) >= tries:
                    raise
                logger.warning(
                    "ingest[%s] %s; retrying on another proxy (%d of %d)",
                    job_id, exc.code, len(tried) + 1, tries,
                )
        progress(job_id, percent=0.0, message="Retrying the download...")


def _probe_and_download(
    job_id: str, youtube_url: str, job_dir: Path, proxy_url: str | None,
) -> tuple[str, int]:
    """Steps 1-2: validate the video's metadata, then download it. Returns (title, duration_sec)."""
    # ---- 1. Metadata + validation ---------------------------------------
    info = _extract_info(youtube_url, proxy_url)

    if info.get("is_live") is True:
        raise IngestError("LIVE_STREAM", LIVE_STREAM_REJECT_MESSAGE)

    db = get_db()
    duration_sec = int(info.get("duration") or 0)
    job_doc = db.jobs.find_one({"job_id": job_id}, {"max_video_hours": 1, "_id": 0})
    max_hours = resolve_max_video_hours(job_doc, os.environ.get("MAX_VIDEO_HOURS"))
    if duration_sec > max_hours * 3600:
        raise IngestError(
            "TOO_LONG",
            f"Video exceeds maximum allowed length of {max_hours} hours",
        )

    title = (info.get("title") or info.get("id") or "Unknown")[:500]

    db.jobs.update_one(
        {"job_id": job_id},
        {"$set": {"video_title": title, "duration_sec": duration_sec}},
    )
    progress(
        job_id, percent=2.0,
        message=f"Downloading: {title[:60]}",
    )

    # ---- 2. Download with progress hook ---------------------------------
    out_template = str(job_dir / "source.%(ext)s")
    state = {"last_pct": 2.0, "last_t": 0.0}  # 2% = the "Downloading: <title>" write above

    def _hook(d: dict[str, Any]) -> None:
        # Called with the runner's progress lines throughout the download.
        # We throttle Mongo writes to either every 5% or every 2s, whichever
        # comes first, so high-bandwidth downloads don't hammer the DB.
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        done = d.get("downloaded_bytes") or 0
        if total <= 0:
            return
        # Cap at 99% during download; we'll set 100% after upload. The
        # video and audio streams download one after the other, each
        # reporting its own 0-100%, so never move the bar backwards: it
        # holds near 99% while the (much smaller) audio part runs.
        pct = max(state["last_pct"], min(99.0, (done / total) * 100.0))
        now = time.time()
        if pct - state["last_pct"] >= 5.0 or (now - state["last_t"]) > 2.0:
            try:
                progress(
                    job_id, percent=pct,
                    message=f"Downloading... {pct:.0f}%",
                )
            except Exception:  # noqa: BLE001
                logger.exception("progress hook failed (non-fatal)")
            state["last_pct"] = pct
            state["last_t"] = now

    ydl_opts: dict[str, Any] = {
        "format": _FORMAT,
        "outtmpl": out_template,
        "merge_output_format": "mp4",
        "continue_dl": True,
        "retries": 3,
        "fragment_retries": 3,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        # No "player_client" override: yt-dlp's default clients are re-tuned
        # almost every release as YouTube changes (2026.11.23, 2026.12.06),
        # while a hardcoded list goes stale. Ours (tv, web_embedded,
        # android_vr) was broken by 2026-12: android_vr 403s, web_embedded
        # needs a PO token, tv returns DRM formats. The defaults also offer
        # the separate DASH audio/video streams without a PO token.
    }
    _maybe_add_proxy(ydl_opts, proxy_url)
    _maybe_add_cookies(ydl_opts)

    _run_ytdlp(youtube_url, ydl_opts, download=True, on_progress=_hook)
    return title, duration_sec


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def resolve_max_video_hours(job_doc: dict[str, Any] | None, env_value: str | None) -> int:
    """
    This job's length cap in hours. The API stamps `max_video_hours` on every
    job it creates (5 h for regular users, MAX_VIDEO_HOURS for admins — see
    backend/app/services/limits.py); jobs created before that field existed
    fall back to the MAX_VIDEO_HOURS env var, then 15.
    """
    value = (job_doc or {}).get("max_video_hours")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return int(value)
    try:
        return int(env_value) if env_value else 15
    except ValueError:
        return 15


def _maybe_add_proxy(ydl_opts: dict[str, Any], proxy_url: str | None) -> None:
    """
    Route yt-dlp through `proxy_url`, the proxy this job leased from
    YOUTUBE_PROXY (worker/utils/proxy_pool.py). None = no proxy configured.

    Modal/RunPod run on datacenter IPs that YouTube actively blocks.
    A residential proxy routes the request through a real home IP,
    bypassing bot detection entirely.

    Set YOUTUBE_PROXY in your Modal secret to one URL, or several separated
    by commas, like:
      http://user:pass@gate.smartproxy.com:10000
      socks5h://user:pass@proxy.brightdata.com:22225
    """
    if proxy_url:
        ydl_opts["proxy"] = proxy_url


def _maybe_add_cookies(ydl_opts: dict[str, Any]) -> None:
    """
    Inject YouTube cookies into yt-dlp options if `YOUTUBE_COOKIES` is set.

    YouTube blocks downloads from cloud/datacenter IPs with HTTP 403
    ("Sign in to confirm you're not a bot"). The fix is to authenticate
    yt-dlp with a Netscape-format cookies.txt exported from a logged-in
    browser. On Modal we ship that file's contents via the
    `YOUTUBE_COOKIES` env var (part of the `justme-secrets` Modal secret).

    The cookies content is written once per process to a temp file and
    that path is reused for every subsequent yt-dlp call.

    No-op if `YOUTUBE_COOKIES` is unset or empty — tests in the Emergent
    container can still run without cookies (they'll hit the same 403,
    but that's expected here).
    """
    global _COOKIES_FILE_PATH  # noqa: PLW0603

    cookies_blob = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if not cookies_blob:
        return

    # Modal's secret-manager UI strips newlines from pasted values, which
    # mangles Netscape-format cookies (each cookie must be on its own
    # line). Workaround: users can paste a base64-encoded blob instead.
    # Auto-detect: if there are no newlines AND the blob decodes as UTF-8
    # text containing tabs, treat it as base64.
    if "\n" not in cookies_blob:
        try:
            decoded = base64.b64decode(cookies_blob, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            decoded = None
        if decoded and "\t" in decoded:
            logger.info("ingest: auto-decoded base64 YOUTUBE_COOKIES blob")
            cookies_blob = decoded

    if _COOKIES_FILE_PATH is None:
        # Write to a NamedTemporaryFile with delete=False so the path
        # survives until the process exits. yt-dlp opens it read-only.
        tmp = tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".txt",
            prefix="yt_cookies_",
            delete=False,
        )
        try:
            tmp.write(cookies_blob)
            if not cookies_blob.endswith("\n"):
                tmp.write("\n")
        finally:
            tmp.close()
        _COOKIES_FILE_PATH = tmp.name
        logger.info(
            "ingest: wrote YouTube cookies to %s (size=%d bytes, lines=%d, tabs=%d)",
            _COOKIES_FILE_PATH,
            len(cookies_blob),
            cookies_blob.count("\n") + 1,
            cookies_blob.count("\t"),
        )

    ydl_opts["cookiefile"] = _COOKIES_FILE_PATH


def _extract_info(youtube_url: str, proxy_url: str | None) -> dict[str, Any]:
    """Metadata-only probe (no download)."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        # yt-dlp's default clients, like the download — see ydl_opts in
        # _probe_and_download().
    }
    _maybe_add_proxy(ydl_opts, proxy_url)
    _maybe_add_cookies(ydl_opts)

    return _run_ytdlp(youtube_url, ydl_opts, download=False) or {}


def _ytdlp_python() -> str:
    """Interpreter that runs yt-dlp: YTDLP_PYTHON, else the image's venv, else ours."""
    configured = os.environ.get("YTDLP_PYTHON", "").strip()
    if configured:
        return configured
    if Path(_YTDLP_PYTHON_DEFAULT).exists():
        return _YTDLP_PYTHON_DEFAULT
    return sys.executable


def _run_ytdlp(
    youtube_url: str,
    ydl_opts: dict[str, Any],
    *,
    download: bool,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any] | None:
    """
    Run yt-dlp with `ydl_opts` in its own interpreter (ytdlp_runner.py).

    Returns the sanitized info dict for a metadata probe, None for a download.
    A yt-dlp failure raises IngestError via _map_ytdlp_error, exactly as the
    in-process DownloadError did, so the error codes users see are unchanged.
    """
    cmd = [_ytdlp_python(), "-I", ytdlp_runner.__file__]
    request = json.dumps({"url": youtube_url, "opts": ydl_opts, "download": download})

    # stderr goes to a temp file, not a pipe: yt-dlp can log a lot and a full
    # pipe would block it while we're reading stdout.
    with tempfile.TemporaryFile(mode="w+") as err_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err_file,
            text=True,
        )
        info: dict[str, Any] | None = None
        error: str | None = None
        try:
            proc.stdin.write(request)
            proc.stdin.close()
            for line in proc.stdout:
                if not line.startswith(ytdlp_runner.PREFIX):
                    continue
                msg = json.loads(line[len(ytdlp_runner.PREFIX):])
                if "progress" in msg:
                    if on_progress is not None:
                        on_progress(msg["progress"])
                elif "info" in msg:
                    info = msg["info"]
                elif "error" in msg:
                    error = msg["error"]
            returncode = proc.wait()
        finally:
            # On SoftTimeLimitExceeded (or any other exception) don't leave
            # the download running behind us.
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        if error is None and returncode != 0:
            err_file.seek(0)
            tail = "".join(deque(err_file, maxlen=5)).strip()
            logger.warning("ingest: yt-dlp runner exited %d: %s", returncode, tail)
            error = tail or f"yt-dlp exited with code {returncode}"

    if error is not None:
        raw = _scrub_proxy_credentials(error)[:_RAW_ERROR_MAX_CHARS]
        logger.warning("ingest: yt-dlp failed: %s", raw)
        raise IngestError(*_map_ytdlp_error(error), raw=raw)
    return info


_RAW_ERROR_MAX_CHARS = 2000


def _scrub_proxy_credentials(text: str) -> str:
    """Mask user:pass in any URL, in case an error message echoes the proxy URL."""
    return re.sub(r"(\w+://)[^\s/@:]+:[^\s/@]+@", r"\1***@", text)


# Error buckets, in the order _map_ytdlp_error checks them. Order matters:
#   * The proxy refusing us ("Tunnel connection failed: 403") goes before the
#     YouTube block bucket, which matches any "HTTP Error 403".
#   * The block bucket goes before the video-state buckets: the bot wall says
#     "Sign in to confirm you're not a bot" and the rate limit says "This
#     content isn't available, try again later", which the old keyword
#     checks reported as PRIVATE and UNAVAILABLE.
#   * Copyright and region go before "unavailable": YouTube words both as
#     "Video unavailable. ...".
# Phrases are matched against the lowercased message and are YouTube's / yt-dlp's
# own wording (yt_dlp/extractor/youtube/_video.py), never bare words — the old
# check for "age" also matched "page" and "webpage".
_NETWORK_ERRORS = (
    "unable to connect to proxy", "tunnel connection failed", "proxyerror",
    "proxy authentication required",
    "timed out", "connection reset", "connection aborted", "connection refused",
    "remote end closed connection", "incompleteread",
    "temporary failure in name resolution", "eof occurred in violation of protocol",
    "http error 500", "http error 502", "http error 503", "http error 504",
)
_YOUTUBE_BLOCKS = (
    "not a bot", "captcha", "rate-limited", "try again later",
    "http error 403", "http error 429", "too many requests",
    # 2026-12 rewording of the bot wall: "Sign in to confirm you're human.
    # This helps protect our community from bots." Without these it fell
    # through to LOGIN_REQUIRED on its "sign in".
    "you're human", "you’re human", "from bots",
)
_AGE_RESTRICTED = ("confirm your age", "age-restricted", "inappropriate for some users")
_MEMBERS_ONLY = (
    "members-only", "members only", "join this channel", "available to this channel's members",
)
_NOT_STARTED = ("live event will begin", "premieres in")
_REGION_BLOCKED = (
    "not made this video available in your country", "not available in your country",
    "not available from your location", "geo restriction", "geo-restricted",
)
_UNAVAILABLE = (
    "video unavailable", "has been removed", "removed by the uploader",
    "no longer available", "has been terminated", "isn't available", "is not available",
)


def _map_ytdlp_error(msg: str) -> tuple[str, str]:
    """Translate yt-dlp's stringly-typed errors into user-facing messages."""
    lower = msg.lower()

    def _has(phrases: tuple[str, ...]) -> bool:
        return any(p in lower for p in phrases)

    if _has(_NETWORK_ERRORS):
        return "NETWORK_ERROR", "A temporary network problem interrupted the download. Please try again in a few minutes."
    if _has(_YOUTUBE_BLOCKS):
        return "YOUTUBE_BLOCKED", "YouTube is temporarily blocking our downloads. This isn't a problem with your video. Please try again later."
    if _has(_AGE_RESTRICTED):
        return "AGE_RESTRICTED", "This video is age-restricted."
    if "private video" in lower or "video is private" in lower:
        return "PRIVATE", "This video is private."
    if _has(_MEMBERS_ONLY):
        return "MEMBERS_ONLY", "This video is for channel members only."
    if "sign in" in lower:
        return "LOGIN_REQUIRED", "This video can only be watched when signed in to YouTube."
    if _has(_NOT_STARTED):
        return "NOT_STARTED", "This video hasn't aired yet (an upcoming premiere or live stream). Please try again after it has finished."
    if "requested format is not available" in lower:
        return "DOWNLOAD_FAILED", "Could not download video: no suitable format found. Try a different video."
    if "copyright" in lower:
        return "COPYRIGHT", "This video is blocked for copyright reasons."
    if _has(_REGION_BLOCKED):
        return "REGION_BLOCKED", "This video is not available in our region."
    if _has(_UNAVAILABLE):
        return "UNAVAILABLE", "This video is unavailable or has been removed."
    # Fallback — keep the raw message short for the user.
    return "DOWNLOAD_FAILED", f"Could not download video: {msg.removeprefix('ERROR: ')[:200]}"


