"""Actual owned catalog connection lifecycle; LOCAL SAFE only, no provider/jobs."""
import sqlite3
import pytest
from tests.test_startup_caller_lifecycle import initialization, pytestmark


def test_catalog_exception_closes_second_real_connection(initialization,monkeypatch):
    p=initialization;a=p["a"];original=a.competition_payload
    class OwnedCatalogFailure(RuntimeError): pass
    at_failure=[]
    def fail(item):
        if len(p["opened"])>=2:
            at_failure.append(sum(s.strip().upper()=="COMMIT" for s in p["trace"]))
            raise OwnedCatalogFailure("OWNED_CATALOG_FAILURE")
        return original(item)
    monkeypatch.setattr(a,"competition_payload",fail)
    with pytest.raises(OwnedCatalogFailure):
        a._seed_core_unlocked()
    assert len(p["opened"])==2
    with pytest.raises(sqlite3.ProgrammingError):
        p["opened"][0].execute("SELECT 1")
    assert at_failure==[sum(s.strip().upper()=="COMMIT" for s in p["trace"])]
    with pytest.raises(sqlite3.ProgrammingError):
        p["opened"][1].execute("SELECT 1")


def test_catalog_success_keeps_three_existing_commits_and_closes_both(initialization):
    p=initialization
    p["a"]._seed_core_unlocked()
    assert len(p["opened"])==2
    assert [s for s in p["trace"] if s.strip().upper()=="COMMIT"]==["COMMIT"]*3
    for conn in p["opened"]:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def test_catalog_failure_releases_writer_lock_and_preserves_initializer(initialization,monkeypatch):
    from contextlib import closing
    p=initialization;a=p["a"];original=a.competition_payload
    key="owned-a08-rollback"
    row=(key,"Owned A08","club","Spain","owned",1,"manual",[])
    monkeypatch.setattr(a,"COMPETITION_SEEDS",[row])
    class OwnedCatalogFailure(RuntimeError): pass
    def fail(item):
        if len(p["opened"])>=2:
            raise OwnedCatalogFailure("OWNED_CATALOG_FAILURE")
        return original(item)
    monkeypatch.setattr(a,"competition_payload",fail)
    with pytest.raises(OwnedCatalogFailure):
        a._seed_core_unlocked()
    # The first initializer's committed schema survives; the unfinished catalog
    # row must not be committed, and another owned writer must not stay blocked.
    with closing(sqlite3.connect(p["path"],timeout=0.1)) as verify, verify:
        assert verify.execute("SELECT 1 FROM sqlite_master WHERE name='matches'").fetchone()
        assert verify.execute("SELECT 1 FROM competitions WHERE key=?",(key,)).fetchone() is None
        verify.execute("""INSERT INTO competitions
            (key,name,scope,country,region,tier,source_strategy,tags_json,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",(*row[:-1],"[]",a.now_iso()))
