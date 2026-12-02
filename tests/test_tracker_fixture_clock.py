"""Real saved producers, context and HTTP under an owned App clock."""
from contextlib import closing
from datetime import datetime,timedelta,timezone
import json
import sqlite3
import pytest
from engines import api_football_live_tracker_engine as tracker
from engines import api_football_statistics_engine as statistics
from engines import v935_launch_trust_engine as trust
from engines.match_context_engine import build_match_context
from test_statistics_refresh_integration import statistics_db,seed_fixtures,provider_statistics,offline


@pytest.mark.parametrize('fixture_age,stats_age',[(70,600),(70,None),(600,10),(70,10),(None,10)])
def test_fixture_truth_and_statistic_clocks_stay_independent(statistics_db,app_module,client,monkeypatch,fixture_age,stats_age):
    now=datetime.now(timezone.utc)
    observed=now-timedelta(seconds=fixture_age) if fixture_age is not None else None
    captured=now-timedelta(seconds=stats_age) if stats_age is not None else None
    original_now=trust.madrid_now
    monkeypatch.setattr(trust,'madrid_now',lambda value=None:original_now(value or now))
    initial=min(t for t in (observed,captured) if t is not None)-timedelta(seconds=1)
    monkeypatch.setattr(tracker,'_now_iso',lambda:initial.isoformat())
    match=seed_fixtures(statistics_db,[99001],status='1H')['99001']
    if captured is not None:
        # Seed the owned cache through the actual existing persistence producer.
        # Do not change OFFLINE_SAFE or give the test any provider admission.
        with closing(sqlite3.connect(statistics_db)) as conn,conn:
            statistics._ensure_schema(conn)
            assert statistics._persist(conn,'99001',provider_statistics(99001),captured)>0
            conn.execute('INSERT INTO '+statistics.STATE_TABLE+
                '(fixture_id,phase,status,last_success_at,provider_observed_at,next_due_at) VALUES(?,?,?,?,?,?)',
                ('99001','live','AVAILABLE',captured.isoformat(),captured.isoformat(),
                 (captured+timedelta(seconds=300)).isoformat()))
    if observed is not None:
        monkeypatch.setattr(tracker,'_now_iso',lambda:observed.isoformat())
        payload=json.loads(match['raw_json']);payload['fixture']['status']['elapsed']=11
        with closing(sqlite3.connect(statistics_db)) as conn,conn:
            conn.row_factory=sqlite3.Row;tracker._upsert_fixture(conn,payload)
    else:
        with sqlite3.connect(statistics_db) as conn:
            conn.execute('UPDATE api_football_live_snapshots SET last_synced_at=NULL')
            columns={r[1] for r in conn.execute('PRAGMA table_info(matches)')}
            fields=[name for name in ('last_synced_at','live_updated_at','provider_updated_at','updated_at') if name in columns]
            conn.execute('UPDATE matches SET '+','.join(name+'=NULL' for name in fields))
    monkeypatch.setattr(statistics,'_now',lambda:now)
    with closing(sqlite3.connect(statistics_db)) as conn:
        conn.row_factory=sqlite3.Row
        match=dict(conn.execute("SELECT * FROM matches WHERE id='af-99001'").fetchone())
    live=tracker.live_tracker_for_match(statistics_db,match['id'])
    expected=trust.match_status_truth(match,now=now)
    with app_module.app.test_request_context():
        cached=app_module._cached_match_statistics(match)
        refresh=statistics.statistics_refresh_state_for_match(statistics_db,match)
        context=build_match_context({'match':match,'cached_statistics':cached,'statistics_refresh':refresh},
                                   live_context=live,evaluation_time=now)
    assert context['lifecycle']['key']==expected['lifecycle']
    assert context['lifecycle']['is_live']==expected['is_live']
    assert context['lifecycle']['is_stale']==expected['is_stale']
    assert live['last_synced_at']==(observed.isoformat() if observed else '')
    assert live['fixture_updated_at']==(observed.isoformat() if observed else '')
    assert live['statistics_updated_at']==(captured.isoformat() if captured else '')
    if captured is not None:
        assert context['statistics']['updated_at']==captured.isoformat()
        assert context['statistics']['refresh']['status']==('STALE' if stats_age>300 else 'AVAILABLE')
        shots=next(i for i in context['statistics']['items'] if i['label']=='Tiros a puerta')
        assert shots['home']==shots['away']=='0'
    else:
        assert context['statistics']['available'] is False
    before=None
    with sqlite3.connect(statistics_db) as conn:before='\n'.join(conn.iterdump())
    response=client.get('/api/matches/af-99001/statistics')
    assert response.status_code==200
    api=response.get_json()
    assert api['state']['canonical_lifecycle']==api['match']['status_info']['key']==expected['lifecycle']
    assert api['state']['is_live']==expected['is_live']
    assert api['statistics_context']['updated_at']==(captured.isoformat() if captured else None)
    html=client.get('/match/af-99001').get_data(as_text=True)
    assert 'data-canonical-live="'+str(expected['is_live']).lower()+'"' in html
    with sqlite3.connect(statistics_db) as conn:assert '\n'.join(conn.iterdump())==before
    result=statistics.refresh_api_football_statistics_if_due(statistics_db,
        env={'API_FOOTBALL_KEY':'synthetic-key','NEMESIS_OFFLINE_MODE':'1'})
    assert result['status']=='OFFLINE_SAFE' and result['external_calls']==0


def test_nonlive_and_conflicting_status_keep_their_veto(statistics_db,app_module,monkeypatch):
    now=datetime.now(timezone.utc)
    monkeypatch.setattr(tracker,'_now_iso',lambda:now.isoformat())
    match=seed_fixtures(statistics_db,[99001],status='1H')['99001']
    live=tracker.live_tracker_for_match(statistics_db,match['id'])
    for status in ('FT','NS','PST','CANC'):
        payload=json.loads(match['raw_json']);payload['fixture']['status']['short']=status
        row={**match,'status':status,'raw_json':json.dumps(payload)}
        if status=='NS':row['kickoff_iso']=(now+timedelta(hours=1)).isoformat()
        expected=trust.match_status_truth(row,now=now)
        context=build_match_context({'match':row},live_context=live,evaluation_time=now)
        assert context['lifecycle']['key']==expected['lifecycle']
        assert context['lifecycle']['is_live'] is False
    conflict={**match,'provider_status':'FT'}
    expected=trust.match_status_truth(conflict,now=now)
    context=build_match_context({'match':conflict},live_context=live,evaluation_time=now)
    assert context['lifecycle']['key']==expected['lifecycle']
    assert context['lifecycle']['is_live']==expected['is_live']
