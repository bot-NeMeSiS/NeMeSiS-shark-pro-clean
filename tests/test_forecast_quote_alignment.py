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

def _seven_forecast_window(path,at,count=7):
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        prediction.ensure_schema(conn);odds._ensure_schema(conn)
        for index in range(count):
            fid=970601+index;value=fixture_payload(fid,status='NS')
            value['fixture']['date']=(at+timedelta(hours=2)).isoformat()
            value['league']['season']=at.year
            value['goals']={'home':None,'away':None}
            assert live._upsert_fixture(conn,value)==1
            row=dict(conn.execute('SELECT * FROM matches WHERE id=?',('af-'+str(fid),)).fetchone())
            subject=prediction.native_match(row,at);assert subject is not None
            item={'teams':value['teams'],'league':value['league'],'predictions':{
                'winner':{'id':value['teams']['home']['id']},'win_or_draw':False,
                'percent':{'home':'50%','draw':'30%','away':'20%'}}}
            status,forecast=prediction.parse_response({'ok':True,'response':[item],
                'raw':{'get':'predictions','parameters':{'fixture':str(fid)},'errors':[]}},subject)
            assert status=='AVAILABLE'
            packed=prediction.packed({'contract':prediction.CONTRACT,'identity':subject,'forecast':forecast})
            conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,received_at,status,forecast_json,payload_hash) VALUES(?,?,?,?,?,?,?)',
                (str(fid),subject['match_id'],prediction.packed(subject),(at-timedelta(minutes=index+1)).isoformat(),status,packed,prediction.hashlib.sha256(packed.encode()).hexdigest()))

@pytest.mark.parametrize('field',['next_due_at','lease_until'])
def test_six_not_due_forecasts_do_not_hide_seventh_due_hint(statistics_db,field):
    at=datetime(2026,12,11,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        for fid in range(970601,970607):
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,'+field+') VALUES(?,?,?)',
                (str(fid),'AVAILABLE',(at+timedelta(hours=1)).isoformat()))
        conn.commit();before=conn.total_changes
        client_before=prediction._read_predictions_from_connection(conn,now=at)
        assert [x['fixture_id'] for x in client_before]==[str(fid) for fid in range(970601,970607)]
        assert set(odds._forecast_quote_targets(conn,at))=={'970607'}
        assert prediction._read_predictions_from_connection(conn,now=at)==client_before
        assert conn.total_changes==before and not conn.in_transaction


def test_six_recent_discoveries_do_not_remove_due_forecast_renewal_hints(statistics_db):
    at=datetime(2026,12,13,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at,count=12)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        for fid in range(970607,970613):
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,?,?,?)',
                (str(fid),'AVAILABLE',(at-timedelta(hours=3)).isoformat(),at.isoformat()))
        conn.commit();before=conn.total_changes;statements=[]
        conn.set_trace_callback(statements.append)
        targets=odds._forecast_quote_targets(conn,at)
        conn.set_trace_callback(None)
        assert list(targets)==['970607','970601','970608','970602','970609','970603']
        assert len(targets)==6 and conn.total_changes==before and not conn.in_transaction
        # The existing native lookup also reads the scheduling state; no extra
        # per-subject state query or larger receipt window is introduced.
        lookups=[s for s in statements if ' FROM matches AS m' in s]
        assert len(lookups)==12 and all('LEFT JOIN '+odds.STATE_TABLE in s for s in lookups)
        assert not any('SELECT * FROM '+odds.STATE_TABLE in s for s in statements)


@pytest.mark.parametrize('previous',[
    None,'invalid','2026-12-13T11:00:00','2026-12-13T12:00:00.000001+00:00',
    '2026-12-13T11:00:00+00:00','2026-12-13T14:00:00+02:00',
    b'2026-12-13T11:00:00Z',False,
])
def test_hint_renewal_class_uses_the_existing_aware_attempt_clock(statistics_db,previous):
    at=datetime(2026,12,13,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at,count=7)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at) VALUES(?,?,?)',
                     ('970607','AVAILABLE',previous))
        conn.commit()
        targets=list(odds._forecast_quote_targets(conn,at))
        parsed=odds._parse_stamp(previous)
        if parsed is not None and parsed<=at:
            assert targets[0]=='970607' and len(targets)==6
        else:
            assert targets==[str(fid) for fid in range(970601,970607)]


@pytest.mark.parametrize('field',['next_due_at','lease_until'])
def test_legacy_hint_state_without_attempt_keeps_due_veto(statistics_db,field):
    at=datetime(2026,12,13,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at,count=7)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('ALTER TABLE '+odds.STATE_TABLE+' RENAME COLUMN last_attempt_at TO owned_legacy_attempt')
        for fid in range(970601,970607):
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,'+field+') VALUES(?,?,?)',
                         (str(fid),'AVAILABLE',(at+timedelta(hours=1)).isoformat()))
        conn.commit();before=conn.total_changes
        assert set(odds._forecast_quote_targets(conn,at))=={'970607'}
        assert conn.total_changes==before and not conn.in_transaction
        assert 'last_attempt_at' not in {r[1] for r in conn.execute('PRAGMA table_info('+odds.STATE_TABLE+')')}


def test_hint_attempt_transfer_is_bounded_and_not_price_authority(statistics_db,monkeypatch):
    at=datetime(2026,12,13,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at,count=7)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at) VALUES(?,?,?)',
                     ('970607','AVAILABLE',' '*1000000+'2026-12-13T11:00:00Z'))
        conn.commit();seen=[];parse=odds._parse_stamp
        def observe(value):
            seen.append(len(value) if isinstance(value,(str,bytes)) else 0)
            return parse(value)
        monkeypatch.setattr(odds,'_parse_stamp',observe)
        assert list(odds._forecast_quote_targets(conn,at))==[str(fid) for fid in range(970601,970607)]
        assert max(seen)<=128
        assert conn.execute('SELECT COUNT(*) FROM odds_snapshots').fetchone()[0]==0

@pytest.mark.parametrize('field',['next_due_at','lease_until'])
@pytest.mark.parametrize('stamp,blocked',[
    ('2026-12-11T13:00:00+00:00',True),
    ('2026-12-11T15:00:00+02:00',True),
    ('2026-12-11T12:00:00.000001+00:00',True),
    ('2026-12-11T12:00:00+00:00',False),
    ('2026-12-11T11:59:59+00:00',False),
    ('2026-12-11T13:00:00',False),
    ('invalid',False),(None,False),(b'2026-12-11T13:00:00Z',False),
])
def test_hint_window_preserves_original_strict_clock_semantics(statistics_db,field,stamp,blocked):
    at=datetime(2026,12,11,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        for fid in range(970601,970607):
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,'+field+') VALUES(?,?,?)',
                (str(fid),'AVAILABLE',stamp))
        conn.commit();before=conn.total_changes
        assert set(odds._forecast_quote_targets(conn,at))==(
            {'970607'} if blocked else {str(fid) for fid in range(970601,970607)})
        assert conn.total_changes==before and not conn.in_transaction

def test_scheduler_keeps_top_twelve_read_and_six_result_bounds(statistics_db):
    at=datetime(2026,12,11,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at,count=13)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        assert len(prediction._read_predictions_from_connection(conn,now=at,match_id='af-970613'))==1
        for fid in range(970601,970613):
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,next_due_at) VALUES(?,?,?)',
                (str(fid),'AVAILABLE',(at+timedelta(hours=1)).isoformat()))
        conn.commit();reads=[];conn.set_trace_callback(reads.append)
        assert odds._forecast_quote_targets(conn,at)=={}
        native_reads=[sql for sql in reads if 'WHERE m.id=' in sql]
        assert len(native_reads)<=12 and all('af-970613' not in sql for sql in native_reads)
        conn.set_trace_callback(None)
        conn.execute('DROP TABLE '+odds.STATE_TABLE);conn.commit();before=conn.total_changes
        assert len(odds._forecast_quote_targets(conn,at))==6
        assert conn.total_changes==before
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name=?",(odds.STATE_TABLE,)).fetchone() is None

def test_due_seventh_uses_one_existing_slot_and_claim_rereads_future_state(statistics_db,monkeypatch):
    at=datetime(2026,12,11,12,tzinfo=timezone.utc)
    _seven_forecast_window(statistics_db,at)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        for fid in range(970601,970607):
            conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,next_due_at) VALUES(?,?,?)',
                (str(fid),'AVAILABLE',(at+timedelta(hours=1)).isoformat()))
        conn.commit()
        candidates=odds._candidates(conn,at,14)
        assert '970607' in {row['fixture_id'] for row in candidates}
    # Another writer defers the subject after discovery, before BEGIN IMMEDIATE.
    with sqlite3.connect(statistics_db) as writer:
        writer.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,lease_until) VALUES(?,?,?)',
            ('970607','FETCHING',(at+timedelta(minutes=1)).isoformat()))
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        before=conn.execute('SELECT COUNT(*) FROM '+odds.DAILY_TABLE).fetchone()[0]
        assert odds._claim(conn,candidates,odds._settings(ENV,2),ENV,at)[0]==[]
        assert not conn.in_transaction
        assert conn.execute('SELECT COUNT(*) FROM '+odds.DAILY_TABLE).fetchone()[0]==before
        conn.execute('DELETE FROM '+odds.STATE_TABLE+" WHERE fixture_id='970607'");conn.commit()
    monkeypatch.setattr(odds,'_now',lambda:at);calls=[]
    def fake(endpoint,params,timeout):
        calls.append((endpoint,params));return payload(fixture_id=int(params['fixture']),update=odds._stamp(at))
    result=odds.refresh_api_football_odds_if_due(statistics_db,env=ENV,transport=fake)
    assert calls==[('odds',{'fixture':'970607'})] and result['external_calls']==1
    with sqlite3.connect(statistics_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM odds_snapshots WHERE match_id='af-970607'").fetchone()[0]==1
        assert conn.execute('SELECT COUNT(*) FROM '+odds.STATE_TABLE+' WHERE next_due_at=?',
            ((at+timedelta(hours=1)).isoformat(),)).fetchone()[0]==6
