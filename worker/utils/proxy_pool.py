"""
One download per proxy IP at a time, across every worker container.

YOUTUBE_PROXY holds one proxy URL, or several separated by commas. Before
ingest talks to YouTube it leases a proxy no other job is using, and gives
it back once the download is done. A job that finds every proxy busy waits.

Why: with max_containers=2, two jobs used to download through the same IP
at the same moment. IPRoyal refused the second tunnel ("Tunnel connection
failed: 403"), and parallel bursts from one IP are the kind of traffic
YouTube flags. With as many proxies as containers nobody ever waits; with
one proxy the second job waits for the first download (minutes), not for
the whole job.

The leases live in Mongo (`proxy_leases`, one doc per proxy keyed by its
host:port, never the credentials) because the containers share nothing
else. A lease expires LEASE_TTL after its last heartbeat, so a container
that dies mid-download frees its proxy within minutes.

A proxy YouTube blocks, or that fails to connect, is rested for COOLDOWN
(cool_down(); ingest then retries the job on another proxy). Jobs skip a
resting proxy while any other is usable, and wait for a busy healthy one
rather than take it. YouTube's walls are often short (16.68.68.80 was walled
for under an hour on 2026-12-07 and 12-08), so it comes back on its own
when COOLDOWN ends; if it is still walled, the next job rests it again.
When every proxy is resting, a job takes the one resting longest anyway
instead of waiting out the hour.

Best-effort by design: if Mongo errors, or a job has waited MAX_WAIT_SEC,
the download goes ahead on a proxy anyway (the old behaviour) rather than
failing the job.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator
from urllib.parse import urlsplit

from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

from worker.db import get_db

logger = logging.getLogger(__name__)

_COLLECTION = "proxy_leases"

LEASE_TTL = timedelta(minutes=5)
HEARTBEAT_SEC = 60.0
POLL_SEC = 15.0
WAIT_NOTICE_SEC = 60.0      # how often a waiting job refreshes its progress message
MAX_WAIT_SEC = 45 * 60.0    # a download takes minutes; this long means something is stuck
COOLDOWN = timedelta(hours=1)

# last_used_at of a proxy that has never been leased, so it sorts first.
_NEVER = datetime(1970, 1, 1, tzinfo=timezone.utc)


def configured_proxies(value: str | None = None) -> list[str]:
    """The proxy URLs in YOUTUBE_PROXY (comma or whitespace separated), deduped, in order."""
    raw = os.environ.get("YOUTUBE_PROXY", "") if value is None else value
    urls: list[str] = []
    for url in re.split(r"[\s,]+", raw.strip()):
        if url and url not in urls:
            urls.append(url)
    return urls


def proxy_labels(urls: list[str]) -> dict[str, str]:
    """
    label -> URL. The label is the proxy's host:port, safe to log and store.
    URLs that share a host:port (a gateway with one login per IP) get a short
    hash of the URL appended so each still has its own lease.
    """
    hostports = [_hostport(url) for url in urls]
    labels: dict[str, str] = {}
    for url, hostport in zip(urls, hostports):
        if hostports.count(hostport) > 1:
            hostport = f"{hostport}#{hashlib.sha256(url.encode()).hexdigest()[:6]}"
        labels[hostport] = url
    return labels


@contextmanager
def lease(
    job_id: str,
    on_wait: Callable[[], None] | None = None,
    avoid: Iterable[str] = (),
) -> Iterator[str | None]:
    """
    Yield a proxy URL no other job is downloading through, held until the
    with-block exits. Yields None when no proxy is configured. `on_wait` is
    called (at most every WAIT_NOTICE_SEC) while every proxy is busy.
    `avoid` holds proxy URLs this job already failed on, skipped unless
    they are all there is.
    """
    labels = proxy_labels(configured_proxies())
    if not labels:
        yield None
        return

    avoided = set(avoid)
    candidates = [label for label, url in labels.items() if url not in avoided] or list(labels)
    label = _acquire(job_id, candidates, on_wait)
    if label is None:
        # Fail open: no lease, but the download still goes ahead.
        yield labels[candidates[0]]
        return

    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(label, job_id, stop), daemon=True)
    beat.start()
    try:
        yield labels[label]
    finally:
        stop.set()
        beat.join(timeout=5)
        _release(label, job_id)


def cool_down(job_id: str, proxy_url: str) -> None:
    """Rest `proxy_url` for COOLDOWN: YouTube blocked it, or it failed to connect."""
    label = next((label for label, url in proxy_labels(configured_proxies()).items() if url == proxy_url), None)
    if label is None:
        return
    try:
        _collection().update_one(
            {"_id": label},
            {"$set": {"cooldown_until": datetime.now(timezone.utc) + COOLDOWN}},
        )
    except Exception:  # noqa: BLE001
        logger.warning("ingest[%s] could not rest proxy %s", job_id, label, exc_info=True)
        return
    logger.warning("ingest[%s] resting proxy %s for %.0f min", job_id, label, COOLDOWN.total_seconds() / 60)


def _hostport(url: str) -> str:
    parts = urlsplit(url if "://" in url else f"http://{url}")
    try:
        port = parts.port
    except ValueError:
        port = None
    host = parts.hostname or "proxy"
    return f"{host}:{port}" if port else host


def _collection() -> Collection:
    return get_db()[_COLLECTION]


def _acquire(job_id: str, labels: list[str], on_wait: Callable[[], None] | None) -> str | None:
    """Lease a free proxy, waiting while all are busy. None = go ahead without a lease."""
    try:
        _ensure_docs(labels)
    except Exception:  # noqa: BLE001
        logger.warning("ingest[%s] proxy leases unavailable; downloading without one", job_id, exc_info=True)
        return None

    started = time.monotonic()
    last_notice: float | None = None
    while True:
        try:
            label = _try_claim(labels, job_id)
        except Exception:  # noqa: BLE001
            logger.warning("ingest[%s] proxy lease failed; downloading without one", job_id, exc_info=True)
            return None

        waited = time.monotonic() - started
        if label is not None:
            if last_notice is None:
                logger.info("ingest[%s] using proxy %s", job_id, label)
            else:
                logger.info("ingest[%s] using proxy %s after waiting %.0fs", job_id, label, waited)
            return label

        if waited >= MAX_WAIT_SEC:
            logger.warning(
                "ingest[%s] every proxy still busy after %.0f min; downloading anyway",
                job_id, waited / 60,
            )
            return None

        now = time.monotonic()
        if last_notice is None or now - last_notice >= WAIT_NOTICE_SEC:
            if last_notice is None:
                logger.info("ingest[%s] every proxy is busy; waiting", job_id)
            last_notice = now
            if on_wait is not None:
                try:
                    on_wait()
                except Exception:  # noqa: BLE001
                    logger.exception("proxy wait notice failed (non-fatal)")
        time.sleep(POLL_SEC)


def _ensure_docs(labels: list[str]) -> None:
    coll = _collection()
    for label in labels:
        try:
            coll.update_one(
                {"_id": label},
                {"$setOnInsert": {
                    "holder": None, "expires_at": None, "last_used_at": _NEVER, "cooldown_until": None,
                }},
                upsert=True,
            )
        except DuplicateKeyError:
            pass  # another container inserted it first


def _try_claim(labels: list[str], job_id: str) -> str | None:
    """
    Atomically lease the least recently used proxy that is free, expired, or
    already this job's (a Modal retry of the same job), and not resting.
    If every one of `labels` is resting, take the free one resting longest.
    None if all are busy.
    """
    now = datetime.now(timezone.utc)
    coll = _collection()
    free = {"$or": [{"holder": None}, {"holder": job_id}, {"expires_at": {"$lt": now}}]}
    healthy = {"$or": [{"cooldown_until": None}, {"cooldown_until": {"$lte": now}}]}
    claim = {"$set": {"holder": job_id, "expires_at": now + LEASE_TTL, "last_used_at": now}}

    doc = coll.find_one_and_update(
        {"_id": {"$in": labels}, "$and": [free, healthy]},
        claim,
        sort=[("last_used_at", 1)],
        projection={"_id": 1},
        return_document=ReturnDocument.AFTER,
    )
    if doc is None and coll.find_one({"_id": {"$in": labels}, **healthy}, {"_id": 1}) is None:
        doc = coll.find_one_and_update(
            {"_id": {"$in": labels}, **free},
            claim,
            sort=[("cooldown_until", 1)],
            projection={"_id": 1},
            return_document=ReturnDocument.AFTER,
        )
    return doc["_id"] if doc else None


def _heartbeat(label: str, job_id: str, stop: threading.Event) -> None:
    while not stop.wait(HEARTBEAT_SEC):
        try:
            _collection().update_one(
                {"_id": label, "holder": job_id},
                {"$set": {"expires_at": datetime.now(timezone.utc) + LEASE_TTL}},
            )
        except Exception:  # noqa: BLE001
            logger.warning("ingest[%s] proxy lease heartbeat failed", job_id, exc_info=True)


def _release(label: str, job_id: str) -> None:
    try:
        _collection().update_one(
            {"_id": label, "holder": job_id},
            {"$set": {"holder": None, "expires_at": None}},
        )
    except Exception:  # noqa: BLE001
        # The lease expires on its own within LEASE_TTL.
        logger.warning("ingest[%s] could not release proxy %s", job_id, label, exc_info=True)
