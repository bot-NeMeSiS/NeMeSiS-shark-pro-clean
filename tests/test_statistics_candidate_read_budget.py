"""Owned SQLite read work obeys the existing Cron deadline; no provider I/O."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import sqlite3
import pytest
from engines import api_football_statistics_engine as stats
from engines.cron_request_budget import CronRequestBudget, CronTimeBudget
from test_api_football_statistics_refresh import ENV

NOW=datetime(2026,12,4,6,31,tzinfo=timezone.utc)


def _store(tmp_path,*,count=12000,cost=.002,interrupt=False):
    path=tmp_path/'owned-read.sqlite3'
    conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row
    elapsed=[0.0];visited=[];armed=[False]
    def compared(left,right):
        visited.append((left,right));elapsed[0]+=cost
        if interrupt and armed[0]:conn.interrupt()
        # Same order as BINARY for these ASCII ISO timestamps; instrumentation
        # advances only the owned clock, never sleeps or accesses a provider.
        return (left>right)-(left<right)
    conn.create_collation('owned_cost',compared)
    conn.execute('CREATE TABLE owned_rows(n INTEGER PRIMARY KEY)')
    conn.executemany('INSERT INTO owned_rows VALUES(?)',((i,) for i in range(1,count+1)))
    conn.execute('CREATE TABLE api_football_live_snapshots(fixture_id TEXT PRIMARY KEY,status_short TEXT,kickoff_iso TEXT,match_date TEXT,home_team_id TEXT,away_team_id TEXT,last_synced_at TEXT COLLATE owned_cost)')
    conn.executemany('INSERT INTO api_football_live_snapshots VALUES(?,?,?,?,?,?,?)',((str(i),'1H',(NOW-timedelta(minutes=20)).isoformat(),'2026-12-04','10','20',(NOW-timedelta(seconds=i)).isoformat()) for i in range(1,count+1)))
    conn.commit();elapsed[0]=0.0;visited.clear();armed[0]=True
    return path,conn,elapsed,visited


@pytest.mark.parametrize('seconds',[1,16])
def test_real_candidate_sql_stops_inside_the_original_parent_deadline(tmp_path,seconds):
    path,conn,elapsed,visited=_store(tmp_path)
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        with CronRequestBudget(seconds=seconds,clock=lambda:elapsed[0]):
            with pytest.raises(CronTimeBudget):stats._candidates(conn,NOW)
            # Keep the exhausted parent active while checking callback cleanup.
            assert conn.execute('SELECT SUM(n) FROM owned_rows').fetchone()[0]==72006000
        # Cooperative VM granularity, not a hard OS wall-time claim.
        assert elapsed[0]<seconds+2 and len(visited)<1000*(seconds+2)
        assert conn.in_transaction is False
        # A long follow-up SELECT succeeds even though the old scope expired:
        # the temporary progress callback has been removed from the owned conn.
        assert conn.execute('SELECT SUM(n) FROM owned_rows').fetchone()[0]==72006000
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='api_usage_guard'").fetchone()
        assert hashlib.sha256(path.read_bytes()).hexdigest()==before
    finally:conn.close()


def test_preclaim_read_timeout_is_unknown_coverage_and_never_reserves_or_calls(tmp_path,monkeypatch):
    path,conn,elapsed,visited=_store(tmp_path)
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(stats,'_connect',lambda p:conn if str(p)==str(path) else pytest.fail('unexpected path'))
    monkeypatch.setattr(stats,'_now',lambda:NOW)
    monkeypatch.setattr(stats,'_api_get',lambda *a,**k:pytest.fail('preclaim read called a provider'))
    with CronRequestBudget(clock=lambda:elapsed[0]):
        result=stats.refresh_api_football_statistics_if_due(str(path),env=ENV)
    assert result['status']=='TIME_BUDGET' and result['ok'] is True
    assert result['candidate_scan_performed'] is False
    assert result['eligible_count'] is None and result['due_count'] is None
    assert result['external_calls']==0 and result['items']==[] and result['selected_fixture_ids']==[]
    assert elapsed[0]<18 and len(visited)<18000
    with closing(sqlite3.connect(path)) as read:
        assert not read.execute("SELECT 1 FROM sqlite_master WHERE name IN ('api_usage_guard','api_football_statistics_refresh_state')").fetchall()
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


def test_completed_empty_read_is_known_zero(tmp_path,monkeypatch):
    path,conn,elapsed,visited=_store(tmp_path,count=0,cost=0)
    monkeypatch.setattr(stats,'_connect',lambda _:conn)
    monkeypatch.setattr(stats,'_now',lambda:NOW)
    monkeypatch.setattr(stats,'_api_get',lambda *a,**k:pytest.fail('empty read called a provider'))
    with CronRequestBudget():result=stats.refresh_api_football_statistics_if_due(str(path),env=ENV)
    assert result['status']=='SKIPPED_NO_API_FOOTBALL_FIXTURE'
    assert result['candidate_scan_performed'] is True and result['eligible_count']==0
    assert result['external_calls']==0 and not visited


def test_unrelated_native_interrupt_is_not_a_deadline(tmp_path):
    path,conn,elapsed,visited=_store(tmp_path,count=2,cost=0,interrupt=True)
    try:
        with CronRequestBudget(clock=lambda:elapsed[0]):
            with pytest.raises(sqlite3.OperationalError) as failed:stats._candidates(conn,NOW)
        assert failed.value.sqlite_errorcode==sqlite3.SQLITE_INTERRUPT
        assert elapsed[0]==0
    finally:conn.close()


def test_no_parent_budget_preserves_complete_selection(tmp_path):
    path,conn,elapsed,visited=_store(tmp_path,count=7,cost=0)
    try:
        result=stats._candidates(conn,NOW)
        assert {item['fixture_id'] for item in result}=={str(i) for i in range(1,8)}
        assert all(item['eligible'] and item['phase']=='live' and item['team_ids']=={'10','20'} for item in result)
        assert conn.in_transaction is False
    finally:conn.close()


def test_offline_guard_still_precedes_all_sql_and_provider_work(tmp_path,monkeypatch):
    monkeypatch.setattr(stats,'_connect',lambda *_:pytest.fail('OFFLINE_SAFE opened storage'))
    monkeypatch.setattr(stats,'_api_get',lambda *a,**k:pytest.fail('OFFLINE_SAFE called a provider'))
    result=stats.refresh_api_football_statistics_if_due(str(tmp_path/'absent.sqlite3'),env={**ENV,'NEMESIS_LOCAL_SAFE_MODE':'true','NEMESIS_LOCAL_MODE':'OFFLINE_SAFE','NEMESIS_OFFLINE_MODE':'true','NEMESIS_LOCAL_EXTERNAL_AUTHORIZED':'false'})
    assert result['status']=='OFFLINE_SAFE' and result['external_calls']==0
    assert not (tmp_path/'absent.sqlite3').exists()


def test_complete_read_with_expired_budget_never_initializes_or_claims(tmp_path,monkeypatch):
    path,conn,elapsed,visited=_store(tmp_path,count=1,cost=0)
    observed=stats._candidates(conn,NOW)
    assert len(observed)==1
    def completed(*args):
        elapsed[0]=16.0
        return observed
    monkeypatch.setattr(stats,'_connect',lambda _:conn)
    monkeypatch.setattr(stats,'_now',lambda:NOW)
    monkeypatch.setattr(stats,'_candidates',completed)
    monkeypatch.setattr(stats,'_ensure_schema',lambda *_:pytest.fail('expired read initialized storage'))
    monkeypatch.setattr(stats,'_claim',lambda *a,**k:pytest.fail('expired read claimed provider capacity'))
    monkeypatch.setattr(stats,'_api_get',lambda *a,**k:pytest.fail('expired read called provider'))
    with CronRequestBudget(clock=lambda:elapsed[0]):
        result=stats.refresh_api_football_statistics_if_due(str(path),env=ENV)
    assert result['status']=='TIME_BUDGET' and result['candidate_scan_performed'] is True
    assert result['eligible_count']==1 and result['due_count'] is None
    assert result['external_calls']==0 and result['selected_fixture_ids']==[]


def test_expired_entry_has_unknown_candidates_without_opening_storage(tmp_path,monkeypatch):
    monkeypatch.setattr(stats,'_connect',lambda *_:pytest.fail('expired scope opened storage'))
    monkeypatch.setattr(stats,'_api_get',lambda *a,**k:pytest.fail('expired scope called provider'))
    with CronRequestBudget(seconds=0):
        result=stats.refresh_api_football_statistics_if_due(str(tmp_path/'absent.sqlite3'),env=ENV)
    assert result['status']=='TIME_BUDGET' and result['candidate_scan_performed'] is False
    assert result['eligible_count'] is None and result['due_count'] is None
    assert result['external_calls']==0 and not (tmp_path/'absent.sqlite3').exists()
