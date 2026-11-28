"""Bound actual team identity retention using synthetic local-only lookup results."""
import json
import tracemalloc
import pytest


@pytest.fixture
def isolated_identities(app_module, monkeypatch):
    # Preserve the real cache implementation without retaining another test's
    # identities or changing its owner after this isolated case.
    monkeypatch.setattr(app_module, "TEAM_IDENTITY_CACHE", type(app_module.TEAM_IDENTITY_CACHE)())
    monkeypatch.setattr(app_module, "one", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "fetch_thesportsdb_team", lambda *a, **k: pytest.fail("no provider"))
    monkeypatch.setattr(app_module, "fetch_thesportsdb_team_by_id", lambda *a, **k: pytest.fail("no provider"))
    return app_module


def test_actual_team_resolver_retention_stops_at_4096(isolated_identities):
    app = isolated_identities
    observations = []
    tracemalloc.start()
    try:
        for index in range(8192):
            name = f"Cache QA {index:06d} " + "N" * 100
            result = app.resolve_team(name)
            assert result["name"] and result["key"]
            if index in (4095, 8191):
                current, peak = tracemalloc.get_traced_memory()
                observations.append({"lookups": index + 1,
                                     "retained_entries": len(app.TEAM_IDENTITY_CACHE),
                                     "python_current_bytes": current, "python_peak_bytes": peak})
        print("TEAM_CACHE_MEASUREMENT " + json.dumps(observations, sort_keys=True))
        assert len(app.TEAM_IDENTITY_CACHE) <= 4096, observations
    finally:
        tracemalloc.stop()


def test_recent_identity_survives_eviction_and_caller_mutation(isolated_identities):
    app = isolated_identities
    names = [f"Seed QA {index:04d}" for index in range(4096)]
    keys = [app.canonical_team_key(name) + ":0" for name in names]
    app.TEAM_IDENTITY_CACHE.update(
        (key, {"name": name, "key": key[:-2]}) for key, name in zip(keys, names))
    returned = app.resolve_team(names[0])
    returned["name"] = "caller-only-mutation"
    app.resolve_team("New local identity")
    assert len(app.TEAM_IDENTITY_CACHE) == 4096
    assert keys[0] in app.TEAM_IDENTITY_CACHE
    assert keys[1] not in app.TEAM_IDENTITY_CACHE
    assert app.resolve_team(names[0])["name"] == names[0]


def test_evicted_identity_reloads_only_local_database(isolated_identities, monkeypatch):
    app = isolated_identities
    app.resolve_team("Reload QA")
    key = app.canonical_team_key("Reload QA") + ":0"
    app.TEAM_IDENTITY_CACHE.pop(key)
    lookups = []
    def local_read(sql, params):
        lookups.append((sql, params))
        return {"key": params[0], "name": "Reload QA", "country": "Espana", "source": "local teams"}
    monkeypatch.setattr(app, "one", local_read)
    first = app.resolve_team("Reload QA")
    second = app.resolve_team("Reload QA")
    assert first == second and len(lookups) == 1
    assert lookups[0] == ("SELECT * FROM teams WHERE key=?", (app.canonical_team_key("Reload QA"),))
    assert first is not second



def test_slow_local_miss_does_not_hold_identity_index_lock(isolated_identities, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    app = isolated_identities
    app.resolve_team("Hot QA")
    started, release = Event(), Event()
    def delayed_local_read(*a, **k):
        started.set()
        assert release.wait(10), "test must release local read"
        return None
    monkeypatch.setattr(app, "one", delayed_local_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        miss = pool.submit(app.resolve_team, "Cold QA")
        try:
            assert started.wait(5)
            hit = pool.submit(app.resolve_team, "Hot QA")
            assert hit.result(timeout=5)["name"] == "Hot QA"
        finally:
            release.set()
        assert miss.result(timeout=5)["name"] == "Cold QA"


def test_concurrent_hits_and_evictions_keep_cache_bounded(isolated_identities):
    from concurrent.futures import ThreadPoolExecutor
    app = isolated_identities
    for index in range(4096):
        name = f"Seed QA {index:04d}"
        key = app.canonical_team_key(name)
        app.TEAM_IDENTITY_CACHE[key + ":0"] = {"name": name, "key": key}
    def read_hot():
        for _ in range(256):
            assert app.resolve_team("Seed QA 0000")["name"] == "Seed QA 0000"
    def add_cold():
        for index in range(256):
            assert app.resolve_team(f"Cold concurrent QA {index}")["name"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(read_hot), pool.submit(add_cold)]
        for task in tasks:
            task.result(timeout=10)
    assert len(app.TEAM_IDENTITY_CACHE) <= 4096
