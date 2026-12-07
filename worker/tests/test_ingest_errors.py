"""
Unit tests for worker/tasks/ingest.py::_map_ytdlp_error — the translation of
yt-dlp's error text into job.error codes and user-facing messages — and the
proxy-credential scrubbing applied to the raw text saved on the job. The
messages below are yt-dlp's real wording (str(DownloadError)). Run with:

    ./venv/bin/python worker/tests/test_ingest_errors.py
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from worker.tasks.ingest import _map_ytdlp_error, _scrub_proxy_credentials  # noqa: E402

_LOGIN_HINT = (
    "Use --cookies-from-browser or --cookies for the authentication. See  "
    "https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  "
    "for how to manually pass cookies. Also see  "
    "https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies  "
    "for tips on effectively exporting YouTube cookies"
)


def code_for(msg):
    return _map_ytdlp_error(msg)[0]


def test_bot_wall_is_a_block_not_private():
    # Reported as PRIVATE ("private or requires sign-in") before 2026-12.
    msg = f"ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you’re not a bot. {_LOGIN_HINT}"
    assert code_for(msg) == "YOUTUBE_BLOCKED"


def test_reworded_bot_wall_is_a_block_not_login():
    # YouTube's 2026-12 wording; it was reported as LOGIN_REQUIRED.
    for apostrophe in ("'", "’"):
        msg = (
            f"ERROR: [youtube] 96ZIxAM-fXQ: Sign in to confirm you{apostrophe}re human. This helps "
            f"protect our community from bots. {_LOGIN_HINT}"
        )
        assert code_for(msg) == "YOUTUBE_BLOCKED", msg


def test_rate_limit_is_a_block_not_unavailable():
    msg = (
        "ERROR: [youtube] abc: This content isn't available, try again later. The current "
        "session has been rate-limited by YouTube for up to an hour."
    )
    assert code_for(msg) == "YOUTUBE_BLOCKED"


def test_media_403_and_429_are_blocks():
    assert code_for("ERROR: unable to download video data: HTTP Error 403: Forbidden") == "YOUTUBE_BLOCKED"
    assert code_for("ERROR: [youtube] abc: Unable to download webpage: HTTP Error 429: Too Many Requests") == "YOUTUBE_BLOCKED"
    assert code_for("ERROR: [youtube] abc: Video unavailable. YouTube is requiring a captcha challenge before playback") == "YOUTUBE_BLOCKED"


def test_proxy_refusal_is_network_not_block():
    # Contains "403", but it's the proxy refusing the tunnel, not YouTube.
    msg = (
        "ERROR: [youtube] abc: Unable to download webpage: ('Unable to connect to proxy', "
        "OSError('Tunnel connection failed: 403 Forbidden'))"
    )
    assert code_for(msg) == "NETWORK_ERROR"


def test_transient_network_errors():
    for msg in (
        "ERROR: [youtube] abc: Unable to download API page: The read operation timed out",
        "ERROR: unable to download video data: [Errno 104] Connection reset by peer",
        "ERROR: [youtube] abc: Unable to download webpage: Remote end closed connection without response",
        "ERROR: unable to download video data: HTTP Error 503: Service Unavailable",
    ):
        assert code_for(msg) == "NETWORK_ERROR", msg


def test_genuine_video_states():
    cases = {
        f"ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users. {_LOGIN_HINT}": "AGE_RESTRICTED",
        f"ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video. {_LOGIN_HINT}": "PRIVATE",
        "ERROR: [youtube] abc: Join this channel to get access to members-only content like this video, and other exclusive perks.": "MEMBERS_ONLY",
        f"ERROR: [youtube] abc: Please sign in. {_LOGIN_HINT}": "LOGIN_REQUIRED",
        "ERROR: [youtube] abc: This live event will begin in 3 hours.": "NOT_STARTED",
        "ERROR: [youtube] abc: Premieres in 2 days": "NOT_STARTED",
        "ERROR: [youtube] abc: Video unavailable. This video has been removed by the uploader": "UNAVAILABLE",
        "ERROR: [youtube] abc: Video unavailable. This video is no longer available because the YouTube account associated with this video has been terminated.": "UNAVAILABLE",
        "ERROR: [youtube] abc: Video unavailable. This video is no longer available due to a copyright claim by Someone": "COPYRIGHT",
        "ERROR: [youtube] abc: The uploader has not made this video available in your country": "REGION_BLOCKED",
    }
    for msg, expected in cases.items():
        assert code_for(msg) == expected, msg


def test_age_needs_the_real_phrase():
    # The old check matched "age" inside "page"/"webpage" plus any "confirm".
    msg = "ERROR: [youtube] abc: Unable to download webpage: please confirm the request and retry"
    assert code_for(msg) != "AGE_RESTRICTED"


def test_no_formats_keeps_its_message():
    code, message = _map_ytdlp_error(
        "ERROR: [youtube] abc: Requested format is not available. Use --list-formats for a list of available formats"
    )
    assert code == "DOWNLOAD_FAILED"
    assert "no suitable format" in message


def test_unknown_errors_fall_back_with_short_text():
    code, message = _map_ytdlp_error("ERROR: something new " + "x" * 500)
    assert code == "DOWNLOAD_FAILED"
    assert message.startswith("Could not download video: something new")
    assert len(message) <= len("Could not download video: ") + 200


def test_scrub_masks_proxy_credentials():
    text = "Unable to connect to proxy http://user123:s3cret@86.109.84.22:12323 (tunnel failed)"
    scrubbed = _scrub_proxy_credentials(text)
    assert "s3cret" not in scrubbed and "user123" not in scrubbed
    assert "http://***@86.109.84.22:12323" in scrubbed
    assert _scrub_proxy_credentials("HTTP Error 403: Forbidden") == "HTTP Error 403: Forbidden"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
