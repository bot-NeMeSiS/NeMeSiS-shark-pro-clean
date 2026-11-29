"""Owned SQLite and simulated provider: existing runner/reservations only."""
from datetime import datetime,timedelta,timezone
import sqlite3
from collections import Counter
from test_api_football_odds_refresh import store,ENV,payload
from engines import api_football_odds_engine as odds

BASE=datetime(2026,11,29,tzinfo=timezone.utc)

def setup_day(store,monkeypatch):
    clock=[BASE]
    monkeypatch.setattr(odds,'_now',lambda:clock[0])
    with sqlite3.connect(store) as c:
        for fid in range(600,650):
            kick=BASE+timedelta(days=2,minutes=fid)
            c.execute("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status,home_team,away_team) VALUES(?,?,?,?,?,'NS','Own Home','Own Away')",
              ('af-'+str(fid),str(fid),'API-Football',kick.date().isoformat(),kick.isoformat()))
    return clock

def transport_for(clock,calls):
    def transport(endpoint,params,timeout):
        assert endpoint=='odds' and timeout==4
        calls.append((clock[0],params['fixture']))
        return payload(int(params['fixture']),update=clock[0].isoformat())
    return transport

def test_real_runner_spreads_same_sixty_reservations_across_utc_day(store,monkeypatch):
    clock=setup_day(store,monkeypatch);calls=[]
    env={**ENV,'API_FOOTBALL_DAILY_CALL_BUDGET':'600'}
    transport=transport_for(clock,calls)
    for minutes in range(0,1440,5):
        clock[0]=BASE+timedelta(minutes=minutes)
        odds.refresh_api_football_odds_if_due(store,env=env,transport=transport)
    assert len(calls)==60
    quarters=Counter(t.hour//6 for t,_ in calls)
    assert set(quarters)=={0,1,2,3}
    assert max(quarters.values())<=17
    with sqlite3.connect(store) as c:
        assert c.execute('SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE+' WHERE day_utc=?',(BASE.date().isoformat(),)).fetchone()==(60,60)
        assert c.execute("SELECT SUM(estimated_calls),SUM(actual_calls) FROM api_usage_guard WHERE provider='api_football'").fetchone()==(60,60)

def test_paced_tick_does_not_reserve_lease_or_call_provider(store,monkeypatch):
    clock=setup_day(store,monkeypatch);calls=[];transport=transport_for(clock,calls)
    odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    with sqlite3.connect(store) as c:
        before={t:c.execute('SELECT * FROM '+t).fetchall() for t in (odds.STATE_TABLE,odds.DAILY_TABLE,'api_usage_guard')}
    clock[0]+=timedelta(minutes=5)
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result['status']=='PACED' and result['external_calls']==0
    assert result['provider_observation_current'] is False and result['provider_quota_consulted'] is False
    assert result['budget_remaining']==58 and result['retry_after']==(BASE+timedelta(minutes=24)).isoformat().replace('+00:00','Z')
    with sqlite3.connect(store) as c:
        assert {t:c.execute('SELECT * FROM '+t).fetchall() for t in before}==before
    assert len(calls)==2

def test_due_near_kickoff_precedes_distant_unattempted_fixture(store,monkeypatch):
    clock=setup_day(store,monkeypatch);calls=[]
    kick=BASE+timedelta(hours=1)
    with sqlite3.connect(store) as c:
        c.execute("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status,home_team,away_team) VALUES('af-900','900','API-Football',?,?,'NS','Own Near','Own Away')",(kick.date().isoformat(),kick.isoformat()))
    with odds._connect(store) as c:
        odds._ensure_schema(c)
        c.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,?,?,?)',('900','AVAILABLE',(BASE-timedelta(hours=4)).isoformat(),(BASE-timedelta(hours=1)).isoformat()))
    odds.refresh_api_football_odds_if_due(store,limit=1,env=ENV,transport=transport_for(clock,calls))
    assert [fid for _,fid in calls]==['900']


def test_concurrent_ticks_cannot_spend_the_same_released_reservation(store,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    clock=setup_day(store,monkeypatch);calls=[];transport=transport_for(clock,calls)
    # Initialize owned schema before concurrent claimers, not an extra provider job.
    with odds._connect(store) as c:odds._ensure_schema(c)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(lambda _:odds.refresh_api_football_odds_if_due(store,limit=1,env=ENV,transport=transport),range(3)))
    assert len(calls)==2
    assert sorted(r['external_calls'] for r in results)==[0,1,1]
    assert [r['status'] for r in results].count('PACED')==1
    with sqlite3.connect(store) as c:
        assert c.execute('SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE).fetchone()==(2,2)

def test_feature_utc_reset_does_not_clear_shared_madrid_reservations(store,monkeypatch):
    clock=setup_day(store,monkeypatch);clock[0]=BASE+timedelta(hours=23,minutes=50);calls=[]
    transport=transport_for(clock,calls)
    odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    with sqlite3.connect(store) as c:
        c.execute('UPDATE '+odds.DAILY_TABLE+' SET estimated_calls=60,actual_calls=60')
    clock[0]=BASE+timedelta(days=1)
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result['external_calls']==2
    with sqlite3.connect(store) as c:
        assert c.execute('SELECT day_utc,estimated_calls FROM '+odds.DAILY_TABLE+' ORDER BY day_utc').fetchall()==[(BASE.date().isoformat(),60),(clock[0].date().isoformat(),2)]
        windows=c.execute('SELECT window_key,SUM(estimated_calls) FROM api_usage_guard GROUP BY window_key').fetchall()
        assert windows==[(clock[0].date().isoformat(),4)]

def test_release_boundary_does_not_borrow_the_next_slot():
    for budget in (1,2,60,500):
        assert odds._pacing_admission(BASE,budget,0)[0]==min(2,budget)
        before=BASE+timedelta(minutes=23,seconds=59)
        after=BASE+timedelta(minutes=24)
        if budget==60:
            assert odds._pacing_admission(before,budget,2)[0]==0
            assert odds._pacing_admission(after,budget,2)[0]==1
        assert odds._pacing_admission(BASE+timedelta(hours=23,minutes=59),budget,budget)[0]==0


def test_pacing_is_preserved_through_real_wrapper_and_master_without_provider_claim(app_module,monkeypatch):
    from tests.test_api_football_odds_refresh import _master_odds_result
    blocked={'ok':True,'status':'PACED','external_calls':0,'budget_scope':'LOCAL_FEATURE_PACING',
       'budget_limit':60,'budget_used':2,'budget_remaining':58,'provider_quota_consulted':False}
    raw={'ok':True,'status':'PACED','external_calls':0,'provider_results':{'api_football':blocked,
       'the_odds_api':{'status':'UNFUNDED_NOT_CONFIGURED','external_calls':0}}}
    compact,master=_master_odds_result(app_module,raw,monkeypatch)
    for result in (compact,master):
        assert result['api_football_status']=='PACED'
        assert result['api_football_budget_scope']=='LOCAL_FEATURE_PACING'
        assert result['api_football_budget_remaining']==58
        assert result['api_football_provider_quota_consulted'] is False
        assert result['api_football_provider_http'] is None
        assert result['api_football_provider_observation_current'] is False


def test_actual_runner_wrapper_and_master_keep_pacing_without_extra_call(store,app_module,monkeypatch):
    from tests.test_api_football_odds_refresh import _master_odds_result
    clock=setup_day(store,monkeypatch);calls=[];transport=transport_for(clock,calls)
    monkeypatch.setattr(app_module,'refresh_api_football_odds_if_due',lambda *a,**k:odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport))
    monkeypatch.setattr(app_module,'odds_enabled',lambda:False)
    app_module.sync_provider_odds()
    clock[0]+=timedelta(minutes=5)
    raw=app_module.sync_provider_odds()
    compact,master=_master_odds_result(app_module,raw,monkeypatch)
    assert raw['status']=='PACED' and raw['external_calls']==0
    assert len(calls)==2
    assert compact['api_football_status']==master['api_football_status']=='PACED'
    assert master['api_football_budget_remaining']==58
    assert master['api_football_provider_http'] is None
    assert master['odds_status']!='FAIL'

def test_pacing_scope_cannot_be_attested_as_an_exhausted_budget(app_module,monkeypatch):
    from tests.test_api_football_odds_refresh import _master_odds_result
    for status,scope in [('PACED','LOCAL_FEATURE_GUARD'),('DAILY_BUDGET','LOCAL_FEATURE_PACING'),('OK','LOCAL_FEATURE_PACING')]:
        raw={'ok':True,'provider_results':{'api_football':{'status':status,'budget_scope':scope,
          'budget_limit':60,'budget_used':2,'budget_remaining':58,'provider_quota_consulted':False},'the_odds_api':{'status':'UNFUNDED_NOT_CONFIGURED'}}}
        compact,master=_master_odds_result(app_module,raw,monkeypatch)
        assert compact['api_football_budget_scope']==master['api_football_budget_scope']==''
        assert compact['api_football_budget_limit'] is None
