"""OWNED App selection + natural runners; no real provider or productive data."""
from datetime import datetime,timedelta,timezone
from pathlib import Path
import sys,sqlite3,json
import pytest
from test_statistics_refresh_integration import statistics_db,fixture_payload,offline
from test_prediction_admission_roles import transport as deep_transport
from engines import api_football_live_tracker_engine as live
from engines import api_football_prediction_engine as prediction
from engines import api_exploitation_engine as deep
from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import ENV,payload


def seed(path,count):
    now=datetime.now(timezone.utc);kick=now.replace(second=0,microsecond=0)+timedelta(days=2)
    kick=kick.replace(minute=kick.minute//5*5)
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        for i in range(count+1):
            fid=99002 if i==0 else 100000+i
            value=fixture_payload(fid,status='NS')
            value['fixture'].update(date=(kick if i==0 else kick-timedelta(minutes=1)).isoformat(),status={'short':'NS','elapsed':None})
            value['goals']={'home':None,'away':None}
            value['teams']['home'].update(id=30 if i==0 else 1000000+2*i,name='Granada' if i==0 else 'Club Norte '+str(fid))
            value['teams']['away'].update(id=40 if i==0 else 1000001+2*i,name='Malaga' if i==0 else 'Club Sur '+str(fid))
            assert live._upsert_fixture(conn,value)==1
        conn.execute("UPDATE matches SET updated_at=? WHERE id!='af-99002'",((now-timedelta(hours=1)).isoformat(),))
        conn.execute("UPDATE matches SET updated_at=? WHERE id='af-99002'",(now.isoformat(),))
    return now,kick


def test_owned_forecast_subject_survives_odds_cap_and_receives_an_existing_slot(statistics_db,app_module,monkeypatch):
    now,kick=seed(statistics_db,3000)
    monkeypatch.setenv('API_FOOTBALL_DAILY_CALL_BUDGET','120')
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert roles['forecast']=={'match_id':'af-99002','fixture_id':'99002'}
    calls=deep_transport(monkeypatch)
    result=deep.run_api_exploitation_if_due(statistics_db,fixture_ids=[v['fixture_id'] for v in roles.values()],selection_roles=roles,deep_limit=1)
    assert result['metrics']['predictions_inserted']==1 and len(calls)<=7
    # Odds keeps its original earlier lane; this is its next existing full round.
    quote_round=now+timedelta(minutes=5)
    assert prediction.read_predictions(statistics_db,now=quote_round)[0]['fixture_id']=='99002'
    monkeypatch.setattr(odds,'_now',lambda:quote_round)
    attempts=[]
    def fake(endpoint,params,timeout):
        attempts.append((endpoint,params,timeout));return payload(fixture_id=int(params['fixture']),update=odds._stamp(now))
    refreshed=odds.refresh_api_football_odds_if_due(statistics_db,env=ENV,transport=fake)
    assert refreshed['external_calls']==len(attempts)<=2
    assert any(params=={'fixture':'99002'} for _,params,_ in attempts)
    with sqlite3.connect(statistics_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM odds_snapshots WHERE match_id='af-99002'").fetchone()[0]==1


@pytest.mark.parametrize('count',[2999,3000])
def test_owned_current_forecast_is_not_lost_before_due_fairness(statistics_db,app_module,monkeypatch,count):
    now,kick=seed(statistics_db,count)
    monkeypatch.setenv('API_FOOTBALL_DAILY_CALL_BUDGET','120')
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    calls=deep_transport(monkeypatch)
    result=deep.run_api_exploitation_if_due(statistics_db,fixture_ids=[v['fixture_id'] for v in roles.values()],selection_roles=roles,deep_limit=1)
    assert result['metrics']['predictions_inserted']==1 and len(calls)<=7
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        # All early rows remain legitimate, native and upcoming; due histories
        # cannot bring the forecast through this earlier SQL admission cut.
        for index,at in enumerate((now+timedelta(seconds=30),kick-timedelta(minutes=5))):
            if index:
                # The last prematch window needs a genuinely renewed receipt,
                # not an expired two-day-old forecast relabeled as current.
                monkeypatch.setattr(prediction,'utc_now',lambda:at)
                match=dict(conn.execute("SELECT * FROM matches WHERE id='af-99002'").fetchone())
                renewed,_,trace=prediction.sync_prediction(conn,match,deep._api_get,at)
                conn.commit()
                assert renewed==1 and trace['external_calls']==1
            candidates=odds._candidates(conn,at,14)
            assert len(candidates)<=3000
            assert '99002' in {x['fixture_id'] for x in candidates}


@pytest.fixture
def current_forecast(statistics_db,app_module,monkeypatch):
    now,kick=seed(statistics_db,1)
    monkeypatch.setenv('API_FOOTBALL_DAILY_CALL_BUDGET','120')
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    calls=deep_transport(monkeypatch)
    result=deep.run_api_exploitation_cycle(statistics_db,fixture_ids=[v['fixture_id'] for v in roles.values()],selection_roles=roles,deep_limit=1,max_external_calls=2)
    assert result['metrics']['predictions_inserted']==1 and len(calls)==2
    return statistics_db,now+timedelta(seconds=30),kick


def test_reservation_positions_preserve_all_four_nonempty_turns():
    at=datetime.now(timezone.utc);rows=[]
    for fid,previous,forecast in [('rf',True,True),('df',False,True),('ro',True,False),('do',False,False)]:
        rows.append({'fixture_id':fid,'kickoff_at':at+timedelta(days=1),
            'last_attempt_at':odds._stamp(at-timedelta(hours=1)) if previous else '',
            'forecast_received_at':odds._stamp(at) if forecast else ''})
    actual=[odds._select_due_fairly(rows,1,index,at)[0]['fixture_id'] for index in range(8)]
    assert actual==['rf','df','ro','do','rf','df','ro','do']
    assert [r['fixture_id'] for r in odds._select_due_fairly(rows,4,0,at)]==['rf','df','ro','do']


@pytest.mark.parametrize('bad',['expired','future','hash','identity','no_supported_selection','new_native_team','new_kickoff','coverage_false','closed_match','receipt_oversize','raw_nul','raw_oversize'])
def test_invalid_forecast_never_becomes_price_or_priority_authority(current_forecast,bad):
    path,at,kick=current_forecast
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        previous=dict(conn.execute('SELECT * FROM '+prediction.TABLE+" WHERE fixture_id='99002'").fetchone())
        body=json.loads(previous['forecast_json'])
        if bad=='expired':conn.execute('UPDATE '+prediction.TABLE+' SET received_at=?',((at-prediction.RECEIPT_TTL).isoformat(),))
        elif bad=='future':conn.execute('UPDATE '+prediction.TABLE+' SET received_at=?',((at+timedelta(minutes=1)).isoformat(),))
        elif bad=='hash':conn.execute('UPDATE '+prediction.TABLE+" SET payload_hash='invalid'")
        elif bad=='identity':conn.execute('UPDATE '+prediction.TABLE+" SET identity_json='{}'")
        elif bad=='no_supported_selection':
            body['forecast'].update(market=None,selection=None);packed=prediction.packed(body)
            conn.execute('UPDATE '+prediction.TABLE+' SET forecast_json=?,payload_hash=?',(packed,prediction.hashlib.sha256(packed.encode()).hexdigest()))
        elif bad=='receipt_oversize':
            packed='x'*(prediction.MAX_BYTES+1)
            conn.execute('UPDATE '+prediction.TABLE+' SET forecast_json=?,payload_hash=?',(packed,prediction.hashlib.sha256(packed.encode()).hexdigest()))
        else:
            row=dict(conn.execute("SELECT * FROM matches WHERE id='af-99002'").fetchone());raw=json.loads(row['raw_json'])
            if bad=='new_native_team':
                raw['teams']['home']['id']=31
                conn.execute("UPDATE matches SET home_team_id='31' WHERE id='af-99002'")
            elif bad=='new_kickoff':
                raw['fixture']['date']=(kick+timedelta(hours=1)).isoformat()
                conn.execute("UPDATE matches SET kickoff_iso=? WHERE id='af-99002'",(raw['fixture']['date'],))
            elif bad=='coverage_false':raw['league']['coverage']={'predictions':False}
            elif bad=='closed_match':
                raw['fixture']['status']['short']='FT'
                conn.execute("UPDATE matches SET status='FT' WHERE id='af-99002'")
            elif bad=='raw_oversize':raw['unused_padding']='汉'*200001
            packed=json.dumps(raw,ensure_ascii=False)
            if bad=='raw_nul':packed+='\x00'+'x'*250000
            conn.execute("UPDATE matches SET raw_json=? WHERE id='af-99002'",(packed,))
        conn.commit();before=conn.total_changes
        assert odds._forecast_quote_targets(conn,at)=={}
        assert conn.total_changes==before and not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM odds_snapshots WHERE match_id='af-99002'").fetchone()[0]==0


@pytest.mark.parametrize('field',['next_due_at','lease_until'])
def test_future_due_or_lease_is_not_consumed_by_forecast_priority(current_forecast,monkeypatch,field):
    path,at,_=current_forecast;future=odds._stamp(at+timedelta(hours=1))
    with sqlite3.connect(path) as conn:
        odds._ensure_schema(conn)
        conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,'+field+") VALUES('99002','AVAILABLE',?)",(future,))
    monkeypatch.setattr(odds,'_now',lambda:at);calls=[]
    def fake(endpoint,params,timeout):calls.append(params['fixture']);return payload(fixture_id=int(params['fixture']),update=odds._stamp(at))
    result=odds.refresh_api_football_odds_if_due(path,env={**ENV,'API_FOOTBALL_ODDS_FIXTURES_PER_TICK':'1'},transport=fake)
    assert calls==['100001'] and result['external_calls']==1
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT '+field+' FROM '+odds.STATE_TABLE+" WHERE fixture_id='99002'").fetchone()[0]==future


def test_hint_reads_only_native_fields_and_preserves_unicode(current_forecast):
    path,at,_=current_forecast
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        raw=json.loads(conn.execute("SELECT raw_json FROM matches WHERE id='af-99002'").fetchone()[0]);raw['unused_padding']='汉'*50000
        conn.execute('ALTER TABLE matches ADD COLUMN owned_wide_unrelated BLOB')
        conn.execute("UPDATE matches SET raw_json=?,owned_wide_unrelated=? WHERE id='af-99002'",(json.dumps(raw,ensure_ascii=False),sqlite3.Binary(b'x'*4*1024*1024)))
        conn.commit()
        reads=[]
        def guard(action,table,column,db,trigger):
            if action==sqlite3.SQLITE_READ:
                reads.append((table,column))
                if table=='matches' and column=='owned_wide_unrelated':return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(guard)
        targets=odds._forecast_quote_targets(conn,at)
        assert set(targets)=={'99002'} and targets['99002']['home']=='Granada'
        assert ('matches','owned_wide_unrelated') not in reads


def test_hint_does_not_commit_or_rollback_callers_transaction(current_forecast):
    path,at,_=current_forecast
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row;conn.execute('CREATE TABLE owned_caller(value TEXT)');conn.commit()
        conn.execute('BEGIN IMMEDIATE');conn.execute("INSERT INTO owned_caller VALUES('pending')")
        assert set(odds._forecast_quote_targets(conn,at))=={'99002'}
        assert conn.in_transaction
        conn.rollback()
        assert conn.execute('SELECT COUNT(*) FROM owned_caller').fetchone()[0]==0


def test_lost_claim_transaction_propagates_before_new_reservations(current_forecast):
    path,at,_=current_forecast
    class Lost(sqlite3.Connection):
        def execute(self,sql,*a,**kw):
            if sql.startswith('SELECT ') and 'FROM '+prediction.TABLE+" WHERE status='AVAILABLE'" in sql and self.in_transaction:
                self.rollback()
                raise sqlite3.OperationalError('OWNED_TRANSACTION_LOST')
            return super().execute(sql,*a,**kw)
    with sqlite3.connect(path,factory=Lost) as conn:
        conn.row_factory=sqlite3.Row;odds._ensure_schema(conn);conn.commit()
        before=conn.execute('SELECT COUNT(*) FROM api_usage_guard').fetchone()[0]
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-99002'").fetchone());row.update(fixture_id='99002',kickoff_at=odds._fixture_clock(row))
        with pytest.raises(sqlite3.OperationalError,match='OWNED_TRANSACTION_LOST'):
            odds._claim(conn,[row],odds._settings(ENV,1),ENV,at)
        assert not conn.in_transaction
        assert conn.execute('SELECT COUNT(*) FROM api_usage_guard').fetchone()[0]==before
        assert conn.execute('SELECT COUNT(*) FROM '+odds.STATE_TABLE).fetchone()[0]==0


def test_missing_forecast_store_is_read_only_ordinary_fallback(current_forecast):
    path,at,_=current_forecast
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row;conn.execute('DROP TABLE '+prediction.TABLE);conn.commit();before=conn.total_changes
        assert odds._forecast_quote_targets(conn,at)=={}
        assert conn.total_changes==before
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name=?",(prediction.TABLE,)).fetchone() is None
