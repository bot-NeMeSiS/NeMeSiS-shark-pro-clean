"""Real runner/claim with owned SQLite and explicit simulated transport only."""
from datetime import timedelta
import sqlite3
import pytest
from engines import api_football_odds_engine as odds
from engines.v935_launch_trust_engine import get_odds_freshness
from test_api_football_odds_refresh import store,ENV,NOW,payload,query


def add_discovery(path,now,count=20):
    with sqlite3.connect(path) as c:
        for i in range(count):
            kickoff=now+timedelta(hours=23,minutes=i)
            c.execute("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status,home_team,away_team) VALUES(?,?,?,?,?,'NS','Owned Home','Owned Away')",
                ('af-'+str(600+i),str(600+i),'API-Football',kickoff.date().isoformat(),kickoff.isoformat()))


def warmed_renewal(path,monkeypatch):
    kickoff=NOW+timedelta(minutes=25)
    with sqlite3.connect(path) as c:
        c.execute("UPDATE matches SET match_date=?,kickoff_iso=? WHERE id='af-501'",(kickoff.date().isoformat(),kickoff.isoformat()))
    clock=[NOW-timedelta(hours=4)];calls=[]
    monkeypatch.setattr(odds,'_now',lambda:clock[0])
    def transport(endpoint,params,timeout):
        assert endpoint=='odds' and timeout==4
        calls.append((clock[0],params['fixture']))
        return payload(int(params['fixture']),update=clock[0].isoformat())
    warm=odds.refresh_api_football_odds_if_due(path,env=ENV,transport=transport)
    assert warm['external_calls']==1 and warm['snapshots_inserted']==1
    assert odds._parse_stamp(query(path,'SELECT next_due_at FROM '+odds.STATE_TABLE+" WHERE fixture_id='501'")[0][0])<NOW
    original=query(path,"SELECT odds_updated_at FROM matches WHERE id='af-501'")[0][0]
    assert get_odds_freshness(original,NOW,odds=2.1,source='API-Football')['is_publishable'] is False
    return clock,calls,transport,kickoff


@pytest.mark.parametrize('limit',[1,2])
def test_due_renewal_is_served_before_kickoff_despite_new_later_fixtures(store,monkeypatch,limit):
    clock,calls,transport,kickoff=warmed_renewal(store,monkeypatch)
    add_discovery(store,NOW)
    seen=[]
    for minutes in range(0,31,5):
        clock[0]=NOW+timedelta(minutes=minutes)
        result=odds.refresh_api_football_odds_if_due(store,env=ENV,limit=limit,transport=transport)
        assert result['external_calls']<=limit
        seen.extend((clock[0],fid) for fid in result['selected_fixture_ids'])
    renewed=[at for at,fid in calls[1:] if fid=='501' and at<kickoff]
    assert renewed, 'A due previously stored quote lost its entire pre-match renewal window to new later fixtures'
    assert any(fid!='501' for _,fid in seen),'Discovery must retain an executable path'
    original=query(store,"SELECT odds_updated_at FROM matches WHERE id='af-501'")[0][0]
    assert odds._parse_stamp(original)>=NOW
    assert get_odds_freshness(original,renewed[0],odds=2.1,source='API-Football')['is_publishable'] is True
    with sqlite3.connect(store) as c:
        feature=c.execute('SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE+' WHERE day_utc=?',(NOW.date().isoformat(),)).fetchone()
        shared=c.execute('SELECT SUM(estimated_calls),SUM(actual_calls) FROM api_usage_guard').fetchone()
    assert feature==(len(calls),len(calls)) and shared==feature


def test_revisits_keep_existing_near_kickoff_priority_and_discovery_keeps_a_slot(store,monkeypatch):
    clock,calls,transport,_=warmed_renewal(store,monkeypatch)
    add_discovery(store,NOW,count=2)
    far=NOW+timedelta(days=2)
    with sqlite3.connect(store) as c:
        c.execute("UPDATE matches SET match_date=?,kickoff_iso=? WHERE id='af-600'",(far.date().isoformat(),far.isoformat()))
        c.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,?,?,?)',
            ('600','NO_DATA',odds._stamp(NOW-timedelta(hours=5)),odds._stamp(NOW-timedelta(hours=1))))
    clock[0]=NOW
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert set(result['selected_fixture_ids'])=={'501','601'}
    assert result['external_calls']==2


def test_future_due_and_active_leases_are_not_selected_for_fairness(store,monkeypatch):
    clock,calls,transport,_=warmed_renewal(store,monkeypatch)
    add_discovery(store,NOW,count=3)
    due=odds._stamp(NOW+timedelta(hours=1));lease=odds._stamp(NOW+timedelta(seconds=90))
    with sqlite3.connect(store) as c:
        c.execute('UPDATE '+odds.STATE_TABLE+' SET next_due_at=? WHERE fixture_id=?',(due,'501'))
        c.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,lease_token,lease_until) VALUES(?,?,?,?,?)',('600','FETCHING',odds._stamp(NOW),'owned-lease',lease))
        c.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,?,?,?)',('601','NO_DATA',odds._stamp(NOW-timedelta(hours=1)),due))
    clock[0]=NOW
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result['selected_fixture_ids']==['602'] and result['external_calls']==1
    assert query(store,'SELECT next_due_at FROM '+odds.STATE_TABLE+" WHERE fixture_id='501'")==[(due,)]
    assert query(store,'SELECT lease_token,lease_until FROM '+odds.STATE_TABLE+" WHERE fixture_id='600'")==[('owned-lease',lease)]


@pytest.mark.parametrize('limit',[1,2])
def test_discovery_keeps_a_slot_among_many_due_revisits_across_connections(store,monkeypatch,limit):
    clock,calls,transport,_=warmed_renewal(store,monkeypatch)
    add_discovery(store,NOW,count=10)
    with sqlite3.connect(store) as c:
        for fid in range(600,609):
            c.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,?,?,?)',
                (str(fid),'NO_DATA',odds._stamp(NOW-timedelta(days=1,minutes=fid)),odds._stamp(NOW-timedelta(hours=1))))
    selected=[]
    for minutes in (0,5):
        clock[0]=NOW+timedelta(minutes=minutes)
        result=odds.refresh_api_football_odds_if_due(store,env=ENV,limit=limit,transport=transport)
        assert result['external_calls']<=limit
        selected.extend(result['selected_fixture_ids'])
    assert '609' in selected[:2]
    assert any(fid!='609' for fid in selected[:2])


def test_concurrent_single_slot_claims_share_both_classes_without_double_reservation(store,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    clock,calls,_,_=warmed_renewal(store,monkeypatch);clock[0]=NOW
    add_discovery(store,NOW)
    barrier=Barrier(2)
    def transport(endpoint,params,timeout):
        assert endpoint=='odds' and timeout==4
        barrier.wait(timeout=3)
        return payload(int(params['fixture']),update=NOW.isoformat())
    def run():return odds.refresh_api_football_odds_if_due(store,env=ENV,limit=1,transport=transport)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(run) for _ in range(2)]
        results=[f.result(timeout=5) for f in futures]
    assert all(r['status']=='OK' and r['external_calls']==1 for r in results)
    ids=[fid for r in results for fid in r['selected_fixture_ids']]
    assert len(set(ids))==2 and '501' in ids and any(fid!='501' for fid in ids)
    assert query(store,'SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE)==[(3,3)]
    assert query(store,'SELECT SUM(estimated_calls),SUM(actual_calls) FROM api_usage_guard')==[(3,3)]


@pytest.mark.parametrize('history',[None,'not-an-observation',odds._stamp(NOW+timedelta(hours=1))])
def test_unknown_or_future_history_does_not_claim_a_verified_revisit(history):
    known={'fixture_id':'501','kickoff_at':NOW+timedelta(hours=1),'last_attempt_at':odds._stamp(NOW-timedelta(hours=1))}
    unknown={'fixture_id':'502','kickoff_at':NOW+timedelta(minutes=10),'last_attempt_at':history}
    assert odds._select_due_fairly([unknown,known],1,0,NOW)==[known]
    assert odds._select_due_fairly([unknown,known],1,1,NOW)==[unknown]
