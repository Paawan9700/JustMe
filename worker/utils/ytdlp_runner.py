"""
Standalone yt-dlp runner, executed in a SEPARATE interpreter.

Why this exists: yt-dlp >= 2026.10.26 requires Python 3.11, but the worker
image runs the ML stack on the base image's Python 3.10, and moving that stack
would reinstall torch/pyannote/whisperx unpinned. So the image carries a small
Python 3.11 venv just for yt-dlp (see modal_app.py), and worker/tasks/ingest.py
runs this file in it as a subprocess.

This file must stay importable with ONLY the stdlib + yt_dlp — it never sees
the worker package.

Protocol:
  stdin  : one JSON object {"url": str, "opts": dict, "download": bool}
  stdout : JSON lines, each prefixed with PREFIX so stray output is ignored:
             {"progress": {"downloaded_bytes", "total_bytes", "total_bytes_estimate"}}
             {"info": {...}}    metadata probe result (download=False only)
             {"error": str}     str(DownloadError) or other failure; exit code 1
  stderr : yt-dlp's own logging (the parent keeps a tail for its logs)
"""

import json
import sys
import time

PREFIX = "@@ytdlp@@ "

# Emit at most one progress line per this many seconds; the parent throttles
# its Mongo writes further.
_PROGRESS_EVERY_SEC = 1.0


def _emit(obj):
    sys.stdout.write(PREFIX + json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    req = json.load(sys.stdin)

    import yt_dlp

    last = {"t": 0.0}

    def _hook(d):
        if d.get("status") != "downloading":
            return
        now = time.time()
        if now - last["t"] < _PROGRESS_EVERY_SEC:
            return
        last["t"] = now
        _emit({"progress": {
            "downloaded_bytes": d.get("downloaded_bytes"),
            "total_bytes": d.get("total_bytes"),
            "total_bytes_estimate": d.get("total_bytes_estimate"),
        }})

    opts = dict(req["opts"])
    if req["download"]:
        opts["progress_hooks"] = [_hook]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req["url"], download=req["download"])
            if not req["download"]:
                _emit({"info": ydl.sanitize_info(info)})
    except Exception as exc:  # noqa: BLE001 — DownloadError and anything else
        _emit({"error": str(exc)})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
