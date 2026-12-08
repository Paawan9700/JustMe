"""
Unit tests for worker/tasks/ingest.py::_download_via_proxies — retrying a
download on another proxy when YouTube blocks one or it fails to connect,
and failing at once on errors that are about the video. The proxy pool and
the yt-dlp step are faked. Run with:

    ./venv/bin/python worker/tests/test_ingest_retry.py
"""

import pathlib
import sys
from contextlib import contextmanager

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from worker.tasks import ingest  # noqa: E402
from worker.tasks.ingest import IngestError  # noqa: E402

P1, P2, P3, P4 = (f"socks5h://u:p@10.0.0.{n}:1080" for n in (1, 2, 3, 4))


class FakePool:
    """The slice of proxy_pool that ingest uses: lease, cool_down, configured_proxies."""

    def __init__(self, proxies):
        self.proxies = proxies
        self.leased = []
        self.rested = []

    def configured_proxies(self):
        return list(self.proxies)

    @contextmanager
    def lease(self, job_id, on_wait=None, avoid=()):
        url = next((p for p in self.proxies if p not in avoid), None)
        self.leased.append(url)
        yield url

    def cool_down(self, job_id, proxy_url):
        self.rested.append(proxy_url)


@contextmanager
def fakes(proxies, outcomes):
    """
    `outcomes` is what each attempt does in turn: an error code to raise, or
    None to succeed.
    """
    fake = FakePool(proxies)
    attempts = iter(outcomes)

    def probe_and_download(job_id, youtube_url, job_dir, proxy_url):
        code = next(attempts)
        if code:
            raise IngestError(code, f"{code} message")
        return "A title", 3600

    saved = {name: getattr(ingest, name) for name in ("proxy_pool", "_probe_and_download", "progress")}
    ingest.proxy_pool = fake
    ingest._probe_and_download = probe_and_download
    ingest.progress = lambda *a, **k: None
    try:
        yield fake
    finally:
        for name, value in saved.items():
            setattr(ingest, name, value)


def run():
    return ingest._download_via_proxies("job-a", "https://www.youtube.com/watch?v=abc", pathlib.Path("/tmp"))


def raises(code):
    try:
        run()
    except IngestError as exc:
        assert exc.code == code, exc.code
        return
    raise AssertionError(f"expected {code}")


def test_blocked_proxy_is_rested_and_the_next_one_succeeds():
    with fakes([P1, P2, P3], ["YOUTUBE_BLOCKED", None]) as pool:
        assert run() == ("A title", 3600)
        assert pool.leased == [P1, P2]
        assert pool.rested == [P1]


def test_network_error_is_retried_too():
    with fakes([P1, P2], ["NETWORK_ERROR", None]) as pool:
        assert run() == ("A title", 3600)
        assert pool.rested == [P1]


def test_video_errors_fail_at_once():
    for code in ("PRIVATE", "TOO_LONG", "LIVE_STREAM", "LOGIN_REQUIRED", "UNAVAILABLE", "DOWNLOAD_FAILED"):
        with fakes([P1, P2], [code]) as pool:
            raises(code)
            assert pool.leased == [P1], code
            assert pool.rested == [], code


def test_gives_up_after_three_proxies():
    with fakes([P1, P2, P3, P4], ["YOUTUBE_BLOCKED"] * 3) as pool:
        raises("YOUTUBE_BLOCKED")
        assert pool.leased == [P1, P2, P3]
        assert pool.rested == [P1, P2, P3]


def test_one_proxy_means_no_retry():
    with fakes([P1], ["YOUTUBE_BLOCKED"]) as pool:
        raises("YOUTUBE_BLOCKED")
        assert pool.leased == [P1]
        assert pool.rested == [P1]


def test_no_proxy_configured_means_no_retry():
    with fakes([], ["YOUTUBE_BLOCKED"]) as pool:
        raises("YOUTUBE_BLOCKED")
        assert pool.leased == [None]
        assert pool.rested == []


def test_last_error_is_the_one_raised():
    with fakes([P1, P2], ["YOUTUBE_BLOCKED", "NETWORK_ERROR"]):
        raises("NETWORK_ERROR")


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
