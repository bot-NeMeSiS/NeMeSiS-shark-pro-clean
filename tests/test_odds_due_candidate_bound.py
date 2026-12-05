"""Owned due/lease admission across the existing 3000-row candidate bound."""
from contextlib import closing
from datetime import timedelta
import sqlite3
import pytest
from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import store,ENV,NOW,payload,query


def blocked_cohort(path,count,blocker,target_history):
    with closing(odds._connect(path)) as conn, conn:
        odds._ensure_schema(conn)
        earlier=NOW+timedelta(days=1)
        conn.executemany("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status,home_team,away_team) VALUES(?,?,?,?,?,'NS','Owned Home','Owned Away')",
            [('af-'+str(10000+i),str(10000+i),'API-Football',earlier.date().isoformat(),earlier.isoformat()) for i in range(count)])
        conn.executemany('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at,lease_token,lease_until) VALUES(?,?,?,?,?,?)',
            [(str(10000+i),'AVAILABLE' if blocker=='next_due' else 'FETCHING',odds._stamp(NOW-timedelta(hours=1)),
              odds._stamp(NOW+timedelta(hours=1)) if blocker=='next_due' else '',
              'OWNED_LEASE' if blocker=='lease' else '',odds._stamp(NOW+timedelta(seconds=90)) if blocker=='lease' else '') for i in range(count)])
        if target_history:
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,?,?,?)',
                ('501','AVAILABLE',odds._stamp(NOW-timedelta(hours=4)),odds._stamp(NOW-timedelta(seconds=1))))


@pytest.mark.parametrize('count,blocker,target_history',[(2999,'next_due',True),(3000,'next_due',True),(3000,'lease',False)])
def test_due_fixture_keeps_an_existing_slot_behind_ineligible_attempts(store,count,blocker,target_history):
    blocked_cohort(store,count,blocker,target_history)
    before=query(store,'SELECT fixture_id,status,next_due_at,lease_token,lease_until FROM '+odds.STATE_TABLE+" WHERE fixture_id!='501' ORDER BY fixture_id")
    calls=[]
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params,timeout))
        return payload(int(params['fixture']))
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result['selected_fixture_ids']==['501'], 'Not-due/leased rows consumed the candidate bound before current claim admission'
    assert calls==[('odds',{'fixture':'501'},4)]
    assert result['external_calls']==1 and result['snapshots_inserted']==1
    assert result['due_count']==1 and result['eligible_count']<=3000
    assert query(store,'SELECT fixture_id,status,next_due_at,lease_token,lease_until FROM '+odds.STATE_TABLE+" WHERE fixture_id!='501' ORDER BY fixture_id")==before
    assert query(store,'SELECT match_id,home_price,draw_price,away_price FROM odds_snapshots')==[('af-501','2.1','3.25','3.8')]
    assert query(store,'SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE)==[(1,1)]
    assert query(store,'SELECT SUM(estimated_calls),SUM(actual_calls) FROM api_usage_guard')==[(1,1)]


@pytest.mark.parametrize('field',['next_due_at','lease_until'])
@pytest.mark.parametrize('clock,blocked',[
    (None,False),('',False),('invalid',False),('2026-10-19T13:00:00',False),
    ('2026-10-19T12:00:00Z',False),('2026-10-19T14:00:00+02:00',False),
    ('2026-10-19T12:00:00.000001Z',True),('2026-10-19T11:59:59.999999Z',False),
    ('2026-10-19T14:00:00.000001+02:00',True),
    (b'2026-10-19T13:00:00Z',False),(True,False),(1,False),
])
def test_due_order_uses_the_same_aware_clock_contract(store,field,clock,blocked):
    blocked_cohort(store,2999,'next_due',False)
    early=NOW+timedelta(days=1,minutes=1)
    with closing(odds._connect(store)) as conn, conn:
        # 2999 earlier DUE rows make the last place depend on502's actual state.
        conn.execute('UPDATE '+odds.STATE_TABLE+' SET next_due_at=NULL')
        conn.execute("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status) VALUES('af-502','502','API-Football',?,?,'NS')",(early.date().isoformat(),early.isoformat()))
        conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,'+field+') VALUES(?,?,?)',('502','AVAILABLE',clock))
    with closing(odds._connect(store)) as conn:
        rows=odds._candidates(conn,NOW,14)
        ids={x['fixture_id'] for x in rows}
        # 501 is later. It survives only when502 is truly blocked; unknown/naive
        # evidence remains nonblocking exactly as in the current claim parser.
        assert ('501' in ids) is blocked
        assert ('502' in ids) is (not blocked)


def test_current_claim_rereads_state_after_candidate_snapshot(store):
    blocked_cohort(store,3000,'next_due',True)
    with closing(odds._connect(store)) as conn:
        rows=odds._candidates(conn,NOW,14)
        assert '501' in {x['fixture_id'] for x in rows}
        with closing(sqlite3.connect(store)) as other, other:
            other.execute('UPDATE '+odds.STATE_TABLE+' SET lease_token=?,lease_until=? WHERE fixture_id=?',
                ('OWNED_OTHER',odds._stamp(NOW+timedelta(seconds=90)),'501'))
        selected,reservation,blocked,due_count,reserved,_=odds._claim(conn,rows,odds._settings(ENV,None),ENV,NOW)
        assert selected==[] and reservation is None and blocked is None and due_count==reserved==0
    assert query(store,'SELECT lease_token FROM '+odds.STATE_TABLE+" WHERE fixture_id='501'")==[('OWNED_OTHER',)]
    assert query(store,'SELECT * FROM '+odds.DAILY_TABLE)==[]
    assert query(store,'SELECT * FROM api_usage_guard')==[]


def test_all_deferred_preserves_no_due_without_false_no_fixture(store):
    blocked_cohort(store,3000,'next_due',True)
    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute('UPDATE '+odds.STATE_TABLE+' SET next_due_at=?',(odds._stamp(NOW+timedelta(hours=1)),))
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=lambda *a,**k:pytest.fail('No admitted request'))
    assert result['status']=='NO_DUE_ODDS' and result['eligible_count']==3000
    assert result['due_count']==result['external_calls']==0
    assert query(store,'SELECT * FROM '+odds.DAILY_TABLE)==[]


@pytest.mark.parametrize('external_column',[True,False])
@pytest.mark.parametrize('state_layout',['absent','partial','current'])
def test_native_and_legacy_keys_optional_schema_and_read_only_admission(tmp_path,external_column,state_layout):
    path=tmp_path/'owned-legacy.sqlite'
    with closing(sqlite3.connect(path)) as c, c:
        c.execute('CREATE TABLE matches(id TEXT PRIMARY KEY,source TEXT,kickoff_iso TEXT,status TEXT'+(',external_id TEXT' if external_column else '')+')')
        earlier=odds._stamp(NOW+timedelta(days=1))
        later=odds._stamp(NOW+timedelta(days=2))
        if external_column:
            c.executemany('INSERT INTO matches VALUES(?,?,?,?,?)',[("local-"+str(i),'API-Football',earlier,'NS',str(10000+i)) for i in range(3000)])
            c.execute("INSERT INTO matches VALUES('af-501','API-Football',?,'NS',NULL)",(later,))
        else:
            c.executemany('INSERT INTO matches VALUES(?,?,?,?)',[("af-"+str(10000+i),'API-Football',earlier,'NS') for i in range(3000)])
            c.execute("INSERT INTO matches VALUES('af-501','API-Football',?,'NS')",(later,))
        if state_layout!='absent':
            c.execute('CREATE TABLE '+odds.STATE_TABLE+'(fixture_id TEXT PRIMARY KEY,next_due_at TEXT'+(',lease_until TEXT' if state_layout=='current' else '')+')')
            c.executemany('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,next_due_at) VALUES(?,?)',[(str(10000+i),odds._stamp(NOW+timedelta(hours=1))) for i in range(3000)])
    before=path.read_bytes()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        rows=odds._candidates(c,NOW,14)
        assert len(rows)==3000
        assert ('501' in {x['fixture_id'] for x in rows}) is (state_layout!='absent')
        assert c.in_transaction is False
    assert path.read_bytes()==before


@pytest.mark.parametrize('empty',[False,True])
def test_two_due_subjects_keep_two_slots_and_never_fabricate_provider_prices(store,empty):
    blocked_cohort(store,3000,'next_due',True)
    kick=odds._stamp(NOW+timedelta(days=2,hours=1))
    with closing(sqlite3.connect(store)) as c, c:
        c.execute("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status,home_team,away_team) VALUES('af-502','502','API-Football',?,?,'NS','Owned Second','Owned Opponent')",(kick[:10],kick))
    calls=[]
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params,timeout))
        return {'ok':True,'http_status':200,'response':[]} if empty else payload(int(params['fixture']))
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result['selected_fixture_ids']==['501','502']
    assert result['external_calls']==len(calls)==2
    assert query(store,'SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE)==[(2,2)]
    assert query(store,'SELECT SUM(estimated_calls),SUM(actual_calls) FROM api_usage_guard')==[(2,2)]
    assert query(store,'SELECT COUNT(*) FROM odds_snapshots')==[(0 if empty else 2,)]
    if empty:
        assert result['status']=='NO_DATA'
        assert [(x['fixture_id'],x['capture_reason']) for x in result['items']]==[('501','EMPTY_PROVIDER_RESPONSE'),('502','EMPTY_PROVIDER_RESPONSE')]
        assert query(store,"SELECT odds_h2h_json FROM matches WHERE id IN ('af-501','af-502')")==[(None,),(None,)]
    else:
        assert {r[0] for r in query(store,'SELECT match_id FROM odds_snapshots')}=={'af-501','af-502'}


def test_global_backoff_after_reading_still_vetoes_every_subject(store):
    blocked_cohort(store,3000,'next_due',True)
    with closing(odds._connect(store)) as c:
        rows=odds._candidates(c,NOW,14)
        with closing(sqlite3.connect(store)) as other, other:
            other.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,next_due_at,failure_category,provider_observed_at) VALUES(?,?,?,?,?)',
                ('*','PROVIDER_FAILURE_AUTH_OR_ACCESS',odds._stamp(NOW+timedelta(hours=1)),'AUTH_OR_ACCESS',odds._stamp(NOW)))
        selected,reservation,blocked,due,reserved,_=odds._claim(c,rows,odds._settings(ENV,None),ENV,NOW)
        assert selected==[] and reservation is None and due==reserved==0
        assert blocked['status']=='PROVIDER_FAILURE_BACKOFF'
    assert query(store,'SELECT * FROM '+odds.DAILY_TABLE)==[]
    assert query(store,'SELECT * FROM api_usage_guard')==[]


def test_cohort_read_does_not_transport_wide_provider_payload_and_uses_state_index(store):
    blocked_cohort(store,3000,'next_due',True)
    with closing(sqlite3.connect(store)) as c, c:
        c.execute('ALTER TABLE matches ADD COLUMN raw_json TEXT')
        c.execute('UPDATE matches SET raw_json=?',('OWNED_WIDE_'+'x'*4096,))
    traced=[]
    with closing(odds._connect(store)) as c:
        def authorizer(action,table,column,*rest):
            if action==sqlite3.SQLITE_READ and table=='matches' and column=='raw_json':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        c.set_authorizer(authorizer)
        c.set_trace_callback(traced.append)
        rows=odds._candidates(c,NOW,14)
        assert len(rows)==3000 and '501' in {x['fixture_id'] for x in rows}
        statements=[q for q in traced if q.startswith('SELECT m.id')]
        assert len(statements)==1 and 'raw_json' not in statements[0] and 'COUNT(' not in statements[0]
        plan=c.execute('EXPLAIN QUERY PLAN '+statements[0]).fetchall()
        assert any('SEARCH refresh' in row[-1] and 'fixture_id' in row[-1] for row in plan)
