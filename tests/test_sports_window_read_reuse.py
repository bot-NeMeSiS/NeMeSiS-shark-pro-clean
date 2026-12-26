"""Owned SQLite and a calibrated virtual clock; never production latency proof."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import pytest
from engines.cron_request_budget import CronRequestBudget
from test_directo_minute_cadence_owned import _db, _clock, _app_stubs
from tools import render_cron_master_tick as master

NOW=datetime(2026,12,4,5,20,27,tzinfo=timezone.utc)


def _owned_run(a,tmp_path,monkeypatch,*,early=True,live_error=False,calendar_finishes=False):
    path=_db(tmp_path); _clock(monkeypatch,[NOW])
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,competition_name TEXT,kickoff_iso TEXT,match_date TEXT,match_time TEXT,source TEXT,status TEXT,status_short TEXT,raw_json TEXT)")
        kickoff=NOW-timedelta(minutes=20) if early else NOW+timedelta(days=2)
        raw={"fixture":{"id":707,"date":kickoff.isoformat(),"status":{"short":"1H" if early else "NS"}}}
        conn.execute("INSERT INTO matches VALUES(?,?,?,?,?,?,?,?,?,?,?)",('af-707','Owned Home','Owned Away','Owned League',kickoff.isoformat(),kickoff.date().isoformat(),kickoff.strftime('%H:%M'),'api_football_live','1H' if early else 'NS','1H' if early else 'NS',json.dumps(raw)))
        distant=NOW+timedelta(days=2)
        conn.executemany("INSERT INTO matches VALUES(?,?,?,?,?,?,?,?,?,?,?)",((f'owned-{i}','Home '+str(i),'Away '+str(i),'Owned League',distant.isoformat(),distant.date().isoformat(),'12:00','api_football','NS','NS','{}') for i in range(1200)))
    window=a.sports_sync_window_state
    calls=_app_stubs(a,monkeypatch,path)
    queries=[]; windows=[]; elapsed=[0.0]
    class FrozenClock(datetime):
        @classmethod
        def now(cls,tz=None):
            at=NOW+timedelta(seconds=elapsed[0])
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)
    monkeypatch.setattr(a,'datetime',FrozenClock)
    def read(query,params=()):
        queries.append(query)
        with sqlite3.connect(path) as conn:
            conn.row_factory=sqlite3.Row
            return [dict(row) for row in conn.execute(query,params)]
    monkeypatch.setattr(a,'rows',read)
    def observed_window(*, scheduled_full=False):
        assert scheduled_full is (not windows)
        value=window(scheduled_full=scheduled_full);windows.append(value)
        # These are the observed 05:20Z phase costs, NOT measured owned timings.
        elapsed[0]+=(10.646 if len(windows)==1 else 10.821) if early else .2
        return value
    monkeypatch.setattr(a,'sports_sync_window_state',observed_window)
    def live(*args,**kwargs):
        calls.append('live');elapsed[0]+=4.319 if early else .2
        return {'ok':not live_error,'status':'ERROR' if live_error else 'OK','external_calls':1,'fixtures_count':1,**({'error':'owned_failure'} if live_error else {})}
    def calendar(*args,**kwargs):
        calls.append('calendar');elapsed[0]+=.005
        if not early or calendar_finishes:
            kickoff=NOW+timedelta(minutes=30) if not early else NOW-timedelta(minutes=20)
            status='NS' if not early else 'FT'
            raw={'fixture':{'id':707,'date':kickoff.isoformat(),'status':{'short':status}}}
            with sqlite3.connect(path) as conn:
                conn.execute('UPDATE matches SET kickoff_iso=?,match_date=?,match_time=?,status=?,status_short=?,raw_json=? WHERE id=?',(kickoff.isoformat(),kickoff.date().isoformat(),kickoff.strftime('%H:%M'),status,status,json.dumps(raw),'af-707'))
        return {'ok':True,'status':'OK','external_calls':0,'fixtures_count':int(not early or calendar_finishes)}
    monkeypatch.setattr(a,'sync_api_football_live_tracker',live)
    monkeypatch.setattr(a,'sync_api_football_match_window',calendar)
    return path,calls,queries,windows,elapsed


def _run(a,elapsed):
    with CronRequestBudget(clock=lambda:elapsed[0]):
        return a.bounded_sports_sync(cadence_profile='minute_v1')


def test_early_tracker_avoids_unused_second_real_window_read(app_module,tmp_path,monkeypatch):
    path,calls,queries,windows,elapsed=_owned_run(app_module,tmp_path,monkeypatch)
    result=_run(app_module,elapsed)
    assert len(windows)==1 and len(queries)==2
    assert elapsed[0]==pytest.approx(14.970) and elapsed[0]<16
    assert calls[:2]==['live','calendar'] and calls.count('live')==1
    assert result['sports_cadence']['state']=='FULL_ROUND'
    assert result['sports_cadence']['minute_claimed'] is True and result['sports_cadence']['full_round_claimed'] is True
    assert result['window_after']['observation_scope']=='BEFORE_REFRESH_REUSED'
    assert result['window_after']['checked_at_madrid']==result['window_before']['checked_at_madrid']
    assert 'observation_scope' not in result['window_before']
    assert result['window_after']['checked_at_madrid']!=app_module.datetime.now(app_module.TZ).isoformat(timespec='seconds')


def test_real_cadence_receipt_reaches_master_before_unchanged_24s_transport(app_module,tmp_path,monkeypatch):
    path,calls,queries,windows,elapsed=_owned_run(app_module,tmp_path,monkeypatch)
    monkeypatch.setenv('LIVE_MINUTE_TICKS_ENABLED','1')
    requests=[]
    class Response:
        status=200
        def __enter__(self):return self
        def __exit__(self,*args):return False
        def read(self,*args):return json.dumps(self.body).encode()
    def simulated_transport(request,timeout):
        requests.append(timeout)
        result=_run(app_module,elapsed)
        if elapsed[0]>=timeout:raise TimeoutError()
        response=Response();response.body=result;return response
    monkeypatch.setattr(master.urllib.request,'urlopen',simulated_transport)
    result=master.sports_tick('https://owned.invalid','owned-secret')
    assert requests==[24]
    assert result['sports_http']==200 and result['sports_status']=='PASS'
    assert result['sports_cadence']['state']=='FULL_ROUND' and result['sports_cadence']['full_round_claimed'] is True


def test_discovery_still_rechecks_real_cache_before_first_tracker(app_module,tmp_path,monkeypatch):
    path,calls,queries,windows,elapsed=_owned_run(app_module,tmp_path,monkeypatch,early=False)
    result=_run(app_module,elapsed)
    assert len(windows)==2 and len(queries)==4
    assert calls[:2]==['calendar','live'] and calls.count('live')==1
    assert result['window_before']['live_refresh_required'] is False
    assert result['window_after']['live_refresh_required'] is True
    assert 'observation_scope' not in result['window_after']


@pytest.mark.parametrize('error,finished',[(True,False),(False,True)])
def test_reused_observation_never_retimes_or_hides_tracker_failure(app_module,tmp_path,monkeypatch,error,finished):
    path,calls,queries,windows,elapsed=_owned_run(app_module,tmp_path,monkeypatch,live_error=error,calendar_finishes=finished)
    result=_run(app_module,elapsed)
    assert len(windows)==1 and calls.count('live')==1
    assert result['window_after']['observation_scope']=='BEFORE_REFRESH_REUSED'
    assert result['window_after']['checked_at_madrid']==windows[0]['checked_at_madrid']
    assert result['window_after']['reuse_reason']=='TRACKER_ALREADY_ATTEMPTED'
    if error:
        assert result['ok'] is False and result['live']['error']=='owned_failure'
        assert 'owned_failure' in result['errors']
    if finished:
        with sqlite3.connect(path) as conn:assert conn.execute("SELECT status FROM matches WHERE id='af-707'").fetchone()[0]=='FT'
        assert result['window_after']['live_cached_matches']==windows[0]['live_cached_matches']==1


def test_sync_window_batches_only_own_read_and_preserves_every_row(app_module, tmp_path, monkeypatch):
    from contextlib import closing
    a = app_module
    with closing(sqlite3.connect(tmp_path/'own-window.sqlite')) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE matches(id TEXT PRIMARY KEY, kickoff_iso TEXT, status TEXT, raw_json TEXT, sequence INTEGER, extra)')
        conn.executemany('INSERT INTO matches VALUES(?,?,?,?,?,?)',
            [(str(i), NOW.isoformat(), 'FT', json.dumps({'note':'é"\\\n⚽','index':i}, ensure_ascii=False),
              2**62+i, None if i%2 else '0001') for i in range(650)])
        conn.commit()
        monkeypatch.setattr(a,'request_read_db',lambda:conn)
        sql='SELECT * FROM matches ORDER BY kickoff_iso LIMIT 600'
        expected = [dict(r) for r in conn.execute(sql)]
        with a.app.test_request_context('/api/automation/sports/sync',method='POST'):
            executed=[]
            conn.set_trace_callback(executed.append)
            total = conn.total_changes
            assert a._sports_window_rows(sql)==expected
            assert any('json_group_array' in s for s in executed)
            assert not conn.in_transaction and conn.total_changes==total
            conn.execute('BEGIN')
            for value in (b'raw', 1.2345678901234567, 'x'*65537):
                conn.execute('UPDATE matches SET extra=? WHERE id=?',(value,'10'))
                assert a._sports_window_rows(sql)==[dict(r) for r in conn.execute(sql)]
                assert conn.in_transaction
            with pytest.raises(sqlite3.OperationalError,match='no such column'):
                a._sports_window_rows('SELECT * FROM matches WHERE missing_column=1 LIMIT 600')
            assert conn.in_transaction
            conn.rollback()
        with a.app.test_request_context('/directo'):
            executed.clear()
            assert a._sports_window_rows(sql)==expected
            assert not any('json_group_array' in s for s in executed)


def test_sync_window_actual_queries_equal_both_schemas(app_module,tmp_path,monkeypatch):
    from contextlib import closing
    a=app_module
    path=_db(tmp_path)
    monkeypatch.setattr(a,'DB_PATH',path)
    with closing(sqlite3.connect(path)) as db:
        db.row_factory=sqlite3.Row
        db.execute("""CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,
             competition_name TEXT,kickoff_iso TEXT,match_date TEXT,match_time TEXT,source TEXT,status TEXT,raw_json TEXT)""")
        db.execute("INSERT INTO matches VALUES(?,?,?,?,?,?,?,?,?,?)",
             ('af-707','Home','Away','League',NOW.isoformat(),NOW.date().isoformat(),
              '05:20','api_football_live','1H','{}'))
        db.commit()
        monkeypatch.setattr(a,'request_read_db',lambda:db)
        def rows(query,params=()):
            return [dict(r) for r in db.execute(query,params)]
        monkeypatch.setattr(a,'rows',rows)
        with a.app.test_request_context('/api/automation/sports/sync',method='POST'):
            class Frozen(datetime):
                @classmethod
                def now(cls,tz=None):
                    return NOW.astimezone(tz)
            monkeypatch.setattr(a,'datetime',Frozen)
            for legacy in (True,False):
                names={r[1] for r in db.execute('pragma table_info(matches)')}
                if legacy and 'status_short' in names:
                    db.execute('ALTER TABLE matches RENAME COLUMN status_short TO previous_status')
                if not legacy:
                    db.execute('ALTER TABLE matches ADD COLUMN status_short TEXT')
                with monkeypatch.context() as m:
                    m.setattr(a,'_sports_window_rows',rows)
                    expected=a.sports_sync_window_state(minute_profile=True)
                trace=[]
                db.set_trace_callback(trace.append)
                assert a.sports_sync_window_state(minute_profile=True)==expected
                assert sum('json_group_array' in q for q in trace)==2
                assert expected['no_external_calls'] and expected['complete_cached_matches']==1
                assert not db.in_transaction


def test_sync_window_wide_row_fallback_uses_its_own_snapshot(app_module, tmp_path, monkeypatch):
    from contextlib import closing
    a = app_module
    path = tmp_path / 'sports-window-wal.sqlite'
    monkeypatch.setattr(a, 'DB_PATH', str(path))
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == 'wal'
        writer.execute("CREATE TABLE matches(id TEXT PRIMARY KEY, raw_json TEXT)")
        writer.execute("INSERT INTO matches VALUES ('first', ?)", ('z'*40000,))
        writer.commit()
        query = "SELECT * FROM matches LIMIT 600"
        with a.app.test_request_context('/api/automation/sports/sync', method='POST'):
            conn = a.request_read_db()
            assert conn.execute('PRAGMA query_only').fetchone()[0] == 1
            ordinary = a.rows
            calls = []
            def read_after_commit(sql, params=()):
                assert a.request_read_db() is conn and conn.in_transaction
                calls.append(sql)
                writer.execute("UPDATE matches SET id='next', raw_json='{}'")
                writer.commit()
                return ordinary(sql, params)
            monkeypatch.setattr(a, 'rows', read_after_commit)
            assert a._sports_window_rows(query) == [{'id':'first', 'raw_json':'z'*40000}]
            assert calls == [query] and not conn.in_transaction
            assert a._sports_window_rows(query) == [{'id':'next','raw_json':'{}'}]
            assert calls == [query] and not conn.in_transaction
            assert conn.total_changes == 0
