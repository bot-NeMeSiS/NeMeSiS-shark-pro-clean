"""Actual public views sharing one owned cache build; no provider or browser."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import pytest

from engines import v934_realtime_sports_engine as cache
from test_statistics_refresh_integration import statistics_db, offline


@pytest.mark.parametrize("path", ["/calendar", "/picks", "/directo", "/api/realtime/sports"])
def test_calendar_does_not_wait_behind_home_cache_build(statistics_db, app_module, monkeypatch, path):
    a = app_module
    key = a._public_sports_cache_key()
    cache.invalidate_realtime_cache(key)
    entered, competing, release = threading.Event(), threading.Event(), threading.Event()
    original_builder = a._v991_validated_base_summary
    original_cache = a.cached_v934_realtime_snapshot
    owner_thread = []
    def build():
        owner_thread.append(threading.get_ident()); entered.set()
        assert release.wait(timeout=8), "Owned cache release missing"
        return original_builder()
    def read(*args, **kwargs):
        if entered.is_set() and threading.get_ident() not in owner_thread:
            competing.set()
        return original_cache(*args, **kwargs)
    monkeypatch.setattr(a, "_v991_validated_base_summary", build)
    monkeypatch.setattr(a, "cached_v934_realtime_snapshot", read)
    def get(path):
        with a.app.test_client() as client:
            return client.get(path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(get, "/")
        try:
            assert entered.wait(timeout=5)
            other = pool.submit(get, path)
            assert competing.wait(timeout=5), "Competitor did not reach actual shared cache"
            response = other.result(timeout=.5)
            assert response.status_code == 503
            assert response.headers["Cache-Control"] == "no-store"
            if path.startswith("/api/"):
                assert response.get_json()["error"] == "sports_refresh_in_progress"
                assert "matches" not in response.get_json() and "counts" not in response.get_json()
            assert not owner.done()
        finally:
            release.set()
        assert owner.result(timeout=5).status_code == 200


def test_busy_nonblocking_read_never_copies_expired_graph_or_changes_its_clock(monkeypatch):
    key = "owned:public-cache-admission:expired"
    cache.invalidate_realtime_cache(key)
    cache.cached_realtime_snapshot(key, lambda: {"provider_at": "OWNED_ORIGINAL", "score": [1, 0]})
    cache._CACHE[key]["expires_at"] = 0
    original = cache._CACHE[key]
    lock = cache._CACHE_BUILD_LOCKS[key]
    lock.acquire()
    monkeypatch.setattr(cache, "clone_snapshot", lambda *_: pytest.fail("busy read cannot clone expired data"))
    try:
        with pytest.raises(cache.SnapshotRefreshInProgress):
            cache.cached_realtime_snapshot(key, lambda: pytest.fail("duplicate builder"), wait_for_build=False)
        assert cache._CACHE[key] is original and original["expires_at"] == 0
        assert original["payload"]["provider_at"] == "OWNED_ORIGINAL"
    finally:
        lock.release(); cache.invalidate_realtime_cache(key)


def test_fresh_entry_is_available_while_an_explicit_force_builder_runs():
    key = "owned:public-cache-admission:fresh"
    cache.invalidate_realtime_cache(key)
    cache.cached_realtime_snapshot(key, lambda: {"revision": 0}, ttl_seconds=300)
    entered, release = threading.Event(), threading.Event()
    def build():
        entered.set(); assert release.wait(timeout=5)
        return {"revision": 1}
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(cache.cached_realtime_snapshot, key, build, force=True)
        try:
            assert entered.wait(timeout=5)
            value, status = cache.cached_realtime_snapshot(key, lambda: pytest.fail("duplicate"), wait_for_build=False)
            assert value == {"revision": 0} and status == "hit" and not owner.done()
        finally:
            release.set()
        assert owner.result(timeout=5)[0] == {"revision": 1}
    cache.invalidate_realtime_cache(key)


def test_publication_racing_the_miss_can_still_return_a_fresh_copy(monkeypatch):
    key = "owned:public-cache-admission:publication-race"
    cache.invalidate_realtime_cache(key)
    released = []
    class OtherOwner:
        def acquire(self, blocking):
            assert blocking is False
            with cache._CACHE_LOCK:
                cache._CACHE[key] = {"payload": {"revision": [2]}, "created_at": time.monotonic(), "expires_at": time.monotonic()+5}
            return False
        def release(self): released.append(True)
    monkeypatch.setitem(cache._CACHE_BUILD_LOCKS, key, OtherOwner())
    value, status = cache.cached_realtime_snapshot(key, lambda: pytest.fail("duplicate"), wait_for_build=False)
    assert status == "hit" and value == {"revision": [2]} and released == []
    value["revision"].append(99)
    assert cache._CACHE[key]["payload"]["revision"] == [2]
    cache.invalidate_realtime_cache(key)


@pytest.mark.parametrize("failure", ["exception", "interrupt", "clone"])
def test_nonblocking_owner_always_releases_after_failure(monkeypatch, failure):
    key = "owned:public-cache-admission:failure:"+failure
    cache.invalidate_realtime_cache(key)
    class OwnedInterrupt(BaseException): pass
    def build():
        if failure == "exception": raise ValueError("owned failure")
        if failure == "interrupt": raise OwnedInterrupt()
        return {"revision": 1}
    original_clone = cache.clone_snapshot
    if failure == "clone":
        monkeypatch.setattr(cache, "clone_snapshot", lambda *_: (_ for _ in ()).throw(RuntimeError("owned clone failure")))
    if failure in {"interrupt", "clone"}:
        with pytest.raises(OwnedInterrupt if failure == "interrupt" else RuntimeError):
            cache.cached_realtime_snapshot(key, build, wait_for_build=False)
    else:
        assert cache.cached_realtime_snapshot(key, build, wait_for_build=False)[1] == "safe_empty"
    monkeypatch.setattr(cache, "clone_snapshot", original_clone)
    value, status = cache.cached_realtime_snapshot(key, lambda: {"revision": 2}, wait_for_build=False)
    assert value == {"revision": 2} and status == "refreshed"
    cache.invalidate_realtime_cache(key)


def test_nested_busy_builder_is_not_converted_to_safe_empty_or_stale():
    key = "owned:public-cache-admission:nested"
    cache.invalidate_realtime_cache(key)
    cache.cached_realtime_snapshot(key, lambda: {"provider_at": "OWNED_OLD"})
    cache._CACHE[key]["expires_at"] = 0
    def busy(): raise cache.SnapshotRefreshInProgress("OWNED_PRIVATE_CANARY")
    with pytest.raises(cache.SnapshotRefreshInProgress):
        cache.cached_realtime_snapshot(key, busy, wait_for_build=False)
    assert cache._CACHE[key]["expires_at"] == 0 and cache._CACHE[key]["payload"]["provider_at"] == "OWNED_OLD"
    cache.invalidate_realtime_cache(key)


def test_http_busy_response_keeps_exception_details_private(app_module, monkeypatch):
    def busy(*a, **k): raise cache.SnapshotRefreshInProgress("OWNED_PRIVATE_CANARY")
    monkeypatch.setattr(app_module, "get_public_home_sports_summary", busy)
    response = app_module.app.test_client().get("/")
    assert response.status_code == 503 and response.headers["Cache-Control"] == "no-store"
    assert b"OWNED_PRIVATE_CANARY" not in response.data
