"""
Unit tests for worker/utils/proxy_pool.py — one download per proxy IP at a
time: parsing YOUTUBE_PROXY, credential-free labels, and the lease rules
(distinct proxies for parallel jobs, waiting, expiry, fail-open, resting a
blocked proxy, avoiding the ones a job already tried). Mongo is replaced by
a small in-memory collection. Run with:

    ./venv/bin/python worker/tests/test_proxy_pool.py
"""

import os
import pathlib
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from worker.utils import proxy_pool  # noqa: E402

P1 = "socks5h://user1:secret1@16.68.68.80:50101"
P2 = "http://user2:secret2@86.109.84.22:12323"
L1, L2 = "16.68.68.80:50101", "86.109.84.22:12323"


def _matches(doc, flt):
    for key, cond in flt.items():
        if key == "$or":
            if not any(_matches(doc, c) for c in cond):
                return False
        elif key == "$and":
            if not all(_matches(doc, c) for c in cond):
                return False
        elif isinstance(cond, dict):
            for op, value in cond.items():
                if op == "$in" and doc.get(key) not in value:
                    return False
                if op == "$lt" and (doc.get(key) is None or not doc.get(key) < value):
                    return False
                if op == "$lte" and (doc.get(key) is None or not doc.get(key) <= value):
                    return False
        elif doc.get(key) != cond:
            return False
    return True


class FakeLeases:
    """The slice of a pymongo Collection that proxy_pool uses."""

    def __init__(self):
        self.docs = {}
        self.down = False

    def update_one(self, flt, update, upsert=False):
        if self.down:
            raise RuntimeError("mongo unreachable")
        doc = next((d for d in self.docs.values() if _matches(d, flt)), None)
        if doc is None:
            if upsert:
                self.docs[flt["_id"]] = {"_id": flt["_id"], **update.get("$setOnInsert", {})}
            return
        doc.update(update.get("$set", {}))

    def find_one(self, flt, projection=None):
        if self.down:
            raise RuntimeError("mongo unreachable")
        return next(({"_id": d["_id"]} for d in self.docs.values() if _matches(d, flt)), None)

    def find_one_and_update(self, flt, update, sort=None, **_):
        if self.down:
            raise RuntimeError("mongo unreachable")
        found = [d for d in self.docs.values() if _matches(d, flt)]
        if sort:
            key, direction = sort[0]
            found.sort(key=lambda d: d[key], reverse=direction < 0)
        if not found:
            return None
        found[0].update(update["$set"])
        return {"_id": found[0]["_id"]}


@contextmanager
def pool(proxies, **settings):
    """YOUTUBE_PROXY=proxies, a fresh fake collection, and fast timings."""
    fake = FakeLeases()
    saved = {name: getattr(proxy_pool, name) for name in ("_collection", "POLL_SEC", "MAX_WAIT_SEC")}
    saved_env = os.environ.get("YOUTUBE_PROXY")
    proxy_pool._collection = lambda: fake
    proxy_pool.POLL_SEC = 0
    for name, value in settings.items():
        setattr(proxy_pool, name, value)
    os.environ["YOUTUBE_PROXY"] = proxies
    try:
        yield fake
    finally:
        for name, value in saved.items():
            setattr(proxy_pool, name, value)
        if saved_env is None:
            os.environ.pop("YOUTUBE_PROXY", None)
        else:
            os.environ["YOUTUBE_PROXY"] = saved_env


def test_parses_one_or_many_proxies():
    assert proxy_pool.configured_proxies(P1) == [P1]
    assert proxy_pool.configured_proxies(f" {P1}, {P2}\n") == [P1, P2]
    assert proxy_pool.configured_proxies(f"{P1},{P1}") == [P1]
    assert proxy_pool.configured_proxies("") == []


def test_labels_hide_credentials():
    labels = proxy_pool.proxy_labels([P1, P2])
    assert labels == {"16.68.68.80:50101": P1, "86.109.84.22:12323": P2}


def test_shared_gateway_logins_get_separate_labels():
    a = "http://login_1:pw@79.127.168.43:50100"
    b = "http://login_2:pw@79.127.168.43:50100"
    labels = proxy_pool.proxy_labels([a, b])
    assert len(labels) == 2
    assert all(label.startswith("79.127.168.43:50100#") for label in labels)
    assert not any("login" in label or "pw" in label for label in labels)


def test_no_proxy_configured_yields_none():
    with pool("") as fake:
        with proxy_pool.lease("job-a") as url:
            assert url is None
    assert fake.docs == {}


def test_two_jobs_get_different_proxies():
    with pool(f"{P1},{P2}"):
        with proxy_pool.lease("job-a") as a, proxy_pool.lease("job-b") as b:
            assert {a, b} == {P1, P2}


def test_proxy_is_free_again_after_the_download():
    with pool(P1) as fake:
        with proxy_pool.lease("job-a"):
            assert fake.docs["16.68.68.80:50101"]["holder"] == "job-a"
        assert fake.docs["16.68.68.80:50101"]["holder"] is None


def test_second_job_waits_for_the_only_proxy():
    with pool(P1) as fake:
        proxy_pool._ensure_docs(["16.68.68.80:50101"])
        assert proxy_pool._try_claim(["16.68.68.80:50101"], "job-a") == "16.68.68.80:50101"
        notices = []

        def first_download_finishes():
            notices.append(1)
            proxy_pool._release("16.68.68.80:50101", "job-a")

        with proxy_pool.lease("job-b", on_wait=first_download_finishes) as url:
            assert url == P1
            assert fake.docs["16.68.68.80:50101"]["holder"] == "job-b"
        assert notices == [1]


def test_lease_of_a_dead_container_expires():
    with pool(P1) as fake:
        fake.docs["16.68.68.80:50101"] = {
            "_id": "16.68.68.80:50101", "holder": "crashed-job",
            "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1),
            "last_used_at": datetime.now(timezone.utc) - timedelta(minutes=10),
        }
        waited = []
        with proxy_pool.lease("job-b", on_wait=lambda: waited.append(1)) as url:
            assert url == P1
        assert waited == []


def test_retry_of_the_same_job_takes_its_own_lease_back():
    with pool(P1) as fake:
        proxy_pool._ensure_docs(["16.68.68.80:50101"])
        proxy_pool._try_claim(["16.68.68.80:50101"], "job-a")
        waited = []
        with proxy_pool.lease("job-a", on_wait=lambda: waited.append(1)) as url:
            assert url == P1
        assert waited == []


def test_least_recently_used_proxy_goes_first():
    with pool(f"{P1},{P2}") as fake:
        proxy_pool._ensure_docs(["16.68.68.80:50101", "86.109.84.22:12323"])
        fake.docs["16.68.68.80:50101"]["last_used_at"] = datetime.now(timezone.utc)
        with proxy_pool.lease("job-a") as url:
            assert url == P2


def test_only_the_holder_can_release():
    with pool(P1) as fake:
        proxy_pool._ensure_docs(["16.68.68.80:50101"])
        proxy_pool._try_claim(["16.68.68.80:50101"], "job-a")
        proxy_pool._release("16.68.68.80:50101", "job-b")
        assert fake.docs["16.68.68.80:50101"]["holder"] == "job-a"


def test_mongo_errors_fail_open():
    with pool(P1) as fake:
        fake.down = True
        with proxy_pool.lease("job-a") as url:
            assert url == P1


def test_waiting_too_long_fails_open_without_stealing_the_lease():
    with pool(P1, MAX_WAIT_SEC=0) as fake:
        proxy_pool._ensure_docs(["16.68.68.80:50101"])
        proxy_pool._try_claim(["16.68.68.80:50101"], "job-a")
        with proxy_pool.lease("job-b") as url:
            assert url == P1
        assert fake.docs["16.68.68.80:50101"]["holder"] == "job-a"


def _rest(fake, label, minutes):
    fake.docs[label]["cooldown_until"] = datetime.now(timezone.utc) + timedelta(minutes=minutes)


def test_a_resting_proxy_is_skipped():
    with pool(f"{P1},{P2}") as fake:
        proxy_pool._ensure_docs([L1, L2])
        proxy_pool.cool_down("job-a", P1)
        assert fake.docs[L1]["cooldown_until"] > datetime.now(timezone.utc) + timedelta(minutes=59)
        with proxy_pool.lease("job-b") as url:
            assert url == P2


def test_a_rested_proxy_comes_back_after_the_cooldown():
    with pool(f"{P1},{P2}") as fake:
        proxy_pool._ensure_docs([L1, L2])
        _rest(fake, L1, -1)
        fake.docs[L2]["last_used_at"] = datetime.now(timezone.utc)
        with proxy_pool.lease("job-a") as url:
            assert url == P1


def test_waits_for_a_busy_healthy_proxy_rather_than_a_resting_one():
    with pool(f"{P1},{P2}") as fake:
        proxy_pool._ensure_docs([L1, L2])
        _rest(fake, L1, 60)
        proxy_pool._try_claim([L2], "job-a")
        waited = []

        def first_download_finishes():
            waited.append(1)
            proxy_pool._release(L2, "job-a")

        with proxy_pool.lease("job-b", on_wait=first_download_finishes) as url:
            assert url == P2
        assert waited == [1]


def test_when_every_proxy_rests_the_longest_resting_one_is_used():
    with pool(f"{P1},{P2}") as fake:
        proxy_pool._ensure_docs([L1, L2])
        _rest(fake, L1, 50)
        _rest(fake, L2, 10)
        waited = []
        with proxy_pool.lease("job-a", on_wait=lambda: waited.append(1)) as url:
            assert url == P2
        assert waited == []


def test_avoid_skips_proxies_this_job_already_tried():
    with pool(f"{P1},{P2}") as fake:
        proxy_pool._ensure_docs([L1, L2])
        fake.docs[L2]["last_used_at"] = datetime.now(timezone.utc)
        with proxy_pool.lease("job-a", avoid=[P1]) as url:
            assert url == P2


def test_avoiding_every_proxy_still_leases_one():
    with pool(P1):
        with proxy_pool.lease("job-a", avoid=[P1]) as url:
            assert url == P1


def test_cool_down_never_raises():
    with pool(P1) as fake:
        proxy_pool.cool_down("job-a", "http://not:configured@1.2.3.4:80")
        fake.down = True
        proxy_pool.cool_down("job-a", P1)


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
