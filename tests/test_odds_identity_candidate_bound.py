"""OWNED provider-candidate identities; no external calls or production data."""
from datetime import timedelta
import sqlite3
import pytest
from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import store, NOW, ENV, payload


def backlog(path,kind,count):
    early=NOW+timedelta(hours=1)
    with sqlite3.connect(path) as conn:
        conn.executemany("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status,home_team,away_team) VALUES(?,?,?,?,?,?,?,?)",[
            (('unknown-'+str(i)) if kind=='missing' else 'af-'+str(10000+i),
             'not-a-fixture' if kind=='missing' else str(20000+i),'API-Football',early.date().isoformat(),early.isoformat(),'NS','Local own','Away own')
            for i in range(count)])


@pytest.mark.parametrize('kind,count',[('missing',2999),('missing',3000),('conflicting',3000)])
def test_invalid_identity_does_not_consume_the_future_candidate_bound(store,kind,count):
    backlog(store,kind,count)
    with sqlite3.connect(store) as conn:
        conn.row_factory=sqlite3.Row
        sample=dict(conn.execute("SELECT * FROM matches WHERE id!='af-501' LIMIT 1").fetchone())
        assert odds._fixture_id(sample)==''
        before=conn.total_changes
        result=odds._candidates(conn,NOW,14)
        assert [x['fixture_id'] for x in result]==['501']
        assert conn.total_changes==before


def test_actual_runner_reaches_the_valid_quote_after_invalid_identity_saturation(store):
    backlog(store,'conflicting',3000)
    calls=[]
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params,timeout));return payload()
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result['status']=='OK'
    assert result['selected_fixture_ids']==['501']
    assert calls==[('odds',{'fixture':'501'},4)]
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT match_id,external_id,home_price,draw_price,away_price FROM odds_snapshots').fetchall()==[('af-501','501','2.1','3.25','3.8')]
        assert conn.execute('SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE).fetchall()==[(1,1)]
        assert conn.execute('SELECT fixture_id FROM '+odds.STATE_TABLE).fetchall()==[('501',)]



def native_client_fixture(path):
    import json
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        for column in ('sport_key','competition_id','competition_key','home_team_id','away_team_id','raw_json','country','season'):
            conn.execute('ALTER TABLE matches ADD COLUMN '+column+' TEXT')
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-501'").fetchone())
        raw={'fixture':{'id':501,'date':row['kickoff_iso'],'status':{'short':'NS'}},
             'league':{'id':99,'name':'LaLiga QA','country':'Spain','season':2026},
             'teams':{'home':{'id':101,'name':'Granada'},'away':{'id':102,'name':'Málaga'}}}
        conn.execute("UPDATE matches SET sport_key='soccer',competition_id='99',competition_name='LaLiga QA',home_team_id='101',away_team_id='102',country='Spain',season='2026',raw_json=? WHERE id='af-501'",(json.dumps(raw),))
        conn.execute('CREATE TABLE users(id TEXT PRIMARY KEY,membership TEXT,role TEXT,membership_expires_at TEXT)')
        conn.executemany('INSERT INTO users VALUES(?,?,?,?)',[('client','PRO','PRO',''),('editor','ADMIN','ADMIN','')])


@pytest.mark.parametrize('received',['fresh','empty','stale'])
def test_forecast_subject_identity_and_actual_quote_consumers_after_backlog(store,received):
    from engines.client_combi_store import read_center
    from engines.editorial_quote_publication import read_choices
    from engines.api_football_prediction_engine import native_match
    backlog(store,'conflicting',3000);native_client_fixture(store)
    with sqlite3.connect(store) as conn:
        conn.row_factory=sqlite3.Row
        match=dict(conn.execute("SELECT * FROM matches WHERE id='af-501'").fetchone())
    # Native forecast identity alone grants no price or editorial approval.
    assert native_match(match,NOW)['match_id']=='af-501'
    before=read_center(store,'client',now=NOW,catalogue_filters={'q':'Granada'})['catalogue']
    assert before['total']==1 and before['matches'][0]['groups']==[]
    calls=[]
    original=(NOW-timedelta(minutes=5) if received=='fresh' else NOW-timedelta(hours=4)).isoformat()
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params,timeout))
        if received=='empty':return {'ok':True,'http_status':200,'response':[]}
        return payload(update=original)
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert calls==[('odds',{'fixture':'501'},4)]
    assert result['external_calls']==1 and result['selected_fixture_ids']==['501']
    cat=read_center(store,'client',now=NOW,catalogue_filters={'q':'Granada'})['catalogue']
    assert cat['total']==1
    groups=cat['matches'][0]['groups']
    if received=='empty':
        assert groups==[] and result['snapshots_inserted']==0
    else:
        choices=groups[0]['choices']
        assert len(choices)==3 and result['snapshots_inserted']==1
        assert all(x['eligible'] is (received=='fresh') for x in choices)
        assert {x['observed_at'] for x in choices}=={original}
        assert {x['quote_clock_scope'] for x in choices}=={'PROVIDER_QUOTE_TIME'}
        if received=='fresh':
            assert [x['odds'] for x in choices]==['2.1','3.25','3.8']
            reviewed=read_choices(store,'editor','af-501',now=NOW)
            assert len(reviewed)==3 and {x['quote_id'] for x in reviewed}=={x['quote_id'] for x in choices}
    with sqlite3.connect(store) as conn:
        assert conn.execute("SELECT COUNT(*) FROM matches WHERE id!='af-501'").fetchone()[0]==3000
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='picks'").fetchone() is None



@pytest.mark.parametrize('internal,external,expected',[
    ('af-501','501',['501']),('af-501',None,['501']),('af-501','broken',['501']),
    ('local-legacy','501',['501']),('\u00a0af-501\t','501',['501']),
    ('\u00a0af-501\t','502',[]),('af-0501','0501',['0501']),
    ('af-501\x00','502',['502']),(sqlite3.Binary(b'af-501'),'502',['502']),
    ('legacy-'+('x'*16384),'501',['501']),('local-legacy',None,[]),
])
def test_original_native_legacy_unicode_and_scalar_identity_contract_is_preserved(store,internal,external,expected):
    with sqlite3.connect(store) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("UPDATE matches SET id=?,external_id=? WHERE id='af-501'",(internal,external))
        before=conn.total_changes
        assert [x['fixture_id'] for x in odds._candidates(conn,NOW,14)]==expected
        assert conn.total_changes==before


def test_native_encoded_identity_works_without_optional_external_column(tmp_path):
    with sqlite3.connect(tmp_path/'own.sqlite') as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('CREATE TABLE matches(id TEXT,source TEXT,kickoff_iso TEXT,status TEXT)')
        conn.execute('INSERT INTO matches VALUES(?,?,?,?)',('af-501','api_football',(NOW+timedelta(days=2)).isoformat(),'NS'))
        assert [x['fixture_id'] for x in odds._candidates(conn,NOW,14)]==['501']
