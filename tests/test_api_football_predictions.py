"""Owned SQLite and simulated provider; no productive data or provider calls."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import pytest
from engines import api_football_prediction_engine as prediction
from engines import api_exploitation_engine as deep
from engines import api_football_live_tracker_engine as live
from test_match_record_ingestion import db, fixture_payload

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def fixture(now=NOW):
    value = fixture_payload()
    value['fixture'].update(date=(now+timedelta(days=2)).isoformat(), status={'short':'NS'})
    return value


def response(fid='123', double=False):
    item={'league':{'id':1,'season':2026}, 'teams':{'home':{'id':10},'away':{'id':20}},
          'predictions':{'winner':{'id':10,'name':'Norte QA'},'win_or_draw':double,
              'percent':{'home':'60%','draw':'30%','away':'10%'},'advice':'Owned provider forecast'}}
    raw={'get':'predictions','parameters':{'fixture':fid},'errors':[],'response':[item]}
    return {'ok':True,'http_status':200,'response':raw['response'],'raw':raw}


@pytest.fixture
def subject(db,monkeypatch):
    monkeypatch.setattr(prediction,'utc_now',lambda:NOW)
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory=sqlite3.Row
        live._upsert_fixture(conn,fixture());conn.commit()
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-123'").fetchone())
    return db,row


def sync(subject,transport,now=NOW):
    path,row=subject
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory=sqlite3.Row
        result=prediction.sync_prediction(conn,row,transport,now)
        conn.commit();return result


def test_normalized_receipt_reopens_without_clock_refresh_or_writes(subject):
    path,row=subject;calls=[]
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params,timeout))
        with sqlite3.connect(path,timeout=.05) as other:
            other.execute('BEGIN IMMEDIATE');other.rollback()
        return response()
    inserted,error,trace=sync(subject,transport)
    assert inserted==1 and error is None and trace['clock_scope']=='RECEIPT_ONLY'
    assert calls==[('predictions',{'fixture':'123'},4)]
    before=hashlib.sha256(Path(path).read_bytes()).hexdigest()
    first=prediction.read_predictions(path,now=NOW)[0]
    second=prediction.read_predictions(path,match_id='af-123',now=NOW+timedelta(minutes=3))[0]
    assert first==second and first['source']=='API-Football'
    assert first['received_at']==NOW.isoformat() and first['generation_at'] is None
    assert first['market']=='1X2' and first['selection']=='1'
    assert first['can_publish'] is False and first['calibrated_for_shark'] is False
    assert not {'confidence','stake','EV'} & first.keys()
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest()==before
    assert prediction.read_predictions(path,now=NOW+timedelta(hours=24))==[]
    assert prediction.read_predictions(path,now=NOW-timedelta(seconds=1))==[]


@pytest.mark.parametrize('double,market,selection',[(False,'1X2','1'),(True,'DOUBLE_CHANCE','1X'),(None,None,None)])
def test_market_type_is_not_borrowed_from_winner(subject,double,market,selection):
    _,row=subject
    state,forecast=prediction.parse_response(response(double=double),prediction.native_match(row,NOW))
    assert state=='AVAILABLE' and (forecast['market'],forecast['selection'])==(market,selection)
    assert forecast['win_or_draw'] is double


@pytest.mark.parametrize('mutation',[
    lambda p:p['raw']['parameters'].update(fixture='999'),
    lambda p:p['raw'].update(get='odds'),
    lambda p:p['response'][0]['teams']['home'].update(id=20),
    lambda p:p['response'][0]['league'].update(id=2),
    lambda p:p['response'][0]['league'].update(season=2025),
    lambda p:p['response'][0]['predictions']['winner'].update(id=True),
    lambda p:p['response'][0]['predictions'].update(winner=False),
    lambda p:p['response'][0]['predictions'].update(percent=False),
    lambda p:p['response'][0]['predictions']['winner'].update(id=999),
    lambda p:p['response'][0]['predictions'].update(win_or_draw='true'),
    lambda p:p['response'][0]['predictions']['percent'].update(home='101%'),
    lambda p:p['response'][0]['predictions']['percent'].update(home=True),
    lambda p:p['response'][0]['predictions']['percent'].update(home='50%'),
    lambda p:p['response'][0]['predictions'].update(advice='x'*1001),
])
def test_invalid_identity_and_values_never_reach_a_customer(subject,mutation):
    payload=response();mutation(payload)
    inserted,_,trace=sync(subject,lambda *a,**k:payload)
    assert inserted==0 and trace['state'] in {'INVALID_IDENTITY','INVALID_RESPONSE'}
    assert prediction.read_predictions(subject[0],now=NOW)==[]


def test_unknown_is_not_zero_and_no_data_cannot_reuse_old_forecast(subject,monkeypatch):
    payload=response();payload['response'][0]['predictions']['percent']={'home':'0%','draw':None,'away':None}
    assert sync(subject,lambda *a,**k:payload)[0]==1
    assert prediction.read_predictions(subject[0],now=NOW)[0]['percent']=={'home':'0%','draw':None,'away':None}
    later=NOW+timedelta(hours=25);monkeypatch.setattr(prediction,'utc_now',lambda:later)
    empty=response();empty['response']=[];empty['raw']['response']=[]
    assert sync(subject,lambda *a,**k:empty,now=later)[2]['state']=='NO_DATA'
    assert prediction.read_predictions(subject[0],now=later)==[]


@pytest.mark.parametrize('field,value',[('home_team_id','999'),('status','FT'),('kickoff_iso',(NOW+timedelta(days=1)).isoformat())])
def test_current_identity_and_status_revalidation_fail_closed(subject,field,value):
    sync(subject,lambda *a,**k:response())
    with sqlite3.connect(subject[0]) as conn:
        conn.execute('UPDATE matches SET '+field+'=?',(value,))
    assert prediction.read_predictions(subject[0],now=NOW)==[]


def test_hash_and_missing_store_are_read_only(subject,tmp_path):
    path,_=subject;sync(subject,lambda *a,**k:response())
    with sqlite3.connect(path) as conn:conn.execute('UPDATE '+prediction.TABLE+" SET forecast_json=forecast_json||' '")
    assert prediction.read_predictions(path,now=NOW)==[]
    missing=tmp_path/'not-created.sqlite'
    assert prediction.read_predictions(missing,now=NOW)==[] and not missing.exists()


def test_leased_or_not_due_and_storage_cap_do_not_call_transport(subject,monkeypatch):
    sync(subject,lambda *a,**k:response())
    def forbidden(*a,**k):pytest.fail('No admitted prediction query')
    assert sync(subject,forbidden)[2]['reason']=='not_due_or_leased'
    with sqlite3.connect(subject[0]) as conn:conn.execute('DELETE FROM '+prediction.TABLE)
    monkeypatch.setattr(prediction,'MAX_ROWS',0)
    assert sync(subject,forbidden)[2]['reason']=='store_capacity'


def test_shared_budget_zero_and_pre_network_cancellation_do_not_spend(subject,monkeypatch):
    monkeypatch.setenv('API_FOOTBALL_DAILY_CALL_BUDGET','0')
    assert sync(subject,lambda *a,**k:pytest.fail('Shared admission'))[2]['reason']=='shared_budget'
    monkeypatch.setenv('API_FOOTBALL_DAILY_CALL_BUDGET','600')
    assert sync(subject,lambda *a,**k:{'ok':False,'external_calls':0})[2]['external_calls']==0
    with sqlite3.connect(subject[0]) as conn:
        assert conn.execute("SELECT estimated_calls,actual_calls FROM api_usage_guard WHERE job_key='api_football_prediction'").fetchone()==(0,0)
    assert prediction.read_predictions(subject[0],now=NOW)==[]


def test_uncertain_transport_retains_consumption_and_lease(subject):
    def uncertain(*a,**k):raise TimeoutError('Owned uncertain transport')
    with pytest.raises(TimeoutError):sync(subject,uncertain)
    with sqlite3.connect(subject[0]) as conn:
        assert conn.execute("SELECT estimated_calls,actual_calls FROM api_usage_guard WHERE job_key='api_football_prediction'").fetchone()==(1,1)
        assert conn.execute('SELECT lease_token FROM '+prediction.TABLE).fetchone()[0]


@pytest.mark.parametrize('cap,expected',[(1,False),(4,True),(6,True),(7,True)])
def test_real_deep_runner_replaces_h2h_without_adding_a_slot(subject,monkeypatch,cap,expected):
    path,row=subject;calls=[]
    monkeypatch.setattr(deep,'_api_football_enabled',lambda:True)
    def transport(endpoint,params=None,timeout=18):
        calls.append(endpoint)
        if endpoint=='status':
            return {'ok':True,'response':{'subscription':{'plan':'Pro'},'requests':{}},'quota':{}}
        return response() if endpoint=='predictions' else {'ok':True,'response':[]}
    monkeypatch.setattr(deep,'_api_get',transport)
    result=deep.run_api_exploitation_cycle(path,deep_limit=1,fixture_ids=['123'],max_external_calls=cap)
    assert len(calls)==result['metrics']['external_calls']<=cap
    assert ('predictions' in calls) is expected
    assert 'fixtures/headtohead' not in calls
    assert result['selected_fixture_ids']==['123']
    assert result['metrics']['predictions_inserted']==int(expected)


def test_existing_guarded_physical_transport_accounts_for_prediction(owned_api_transport,monkeypatch):
    guard=owned_api_transport
    monkeypatch.setenv('API_FOOTBALL_KEY','owned-test-credential')
    seen=[]
    def physical(request,timeout):
        seen.append((request.full_url,timeout))
        result=io.BytesIO(json.dumps(response()['raw']).encode());result.headers={};result.status=200
        return result
    monkeypatch.setattr(guard,'_open_once',physical)
    result=deep._api_get('predictions',{'fixture':'123'},timeout=4)
    assert result['ok'] and seen==[('https://v3.football.api-sports.io/predictions?fixture=123',4)]
    with sqlite3.connect(__import__('os').environ['DB_PATH']) as conn:
        assert conn.execute('SELECT SUM(admitted),SUM(completed) FROM af_account_days').fetchone()==(1,1)


def test_concurrent_forecast_claim_holds_one_shared_reservation(subject):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    entered,release=Event(),Event();calls=[]
    def transport(*a,**k):
        calls.append(a[0]);entered.set();assert release.wait(3);return response()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first=pool.submit(sync,subject,transport)
        assert entered.wait(3)
        second=sync(subject,lambda *a,**k:pytest.fail('Lease must prevent concurrent provider call'))
        release.set();assert first.result(timeout=3)[0]==1
    assert second[2]['reason']=='not_due_or_leased' and calls==['predictions']
    with sqlite3.connect(subject[0]) as conn:
        assert conn.execute("SELECT SUM(estimated_calls),SUM(actual_calls) FROM api_usage_guard WHERE job_key='api_football_prediction'").fetchone()==(1,1)


@pytest.mark.parametrize('row_ids',[('999','10','20'),('123','',''),('123','20','10')])
def test_deep_subject_cannot_borrow_another_fixture_or_new_slot(subject,monkeypatch,row_ids):
    path,original=subject;fid,home,away=row_ids
    row={**original,'internal_match_id':original['id'],'external_id':fid,'home_team_id':home,'away_team_id':away}
    monkeypatch.setattr(deep,'_recent_fixture_rows',lambda *a,**k:[row])
    monkeypatch.setattr(deep,'_api_football_enabled',lambda:True)
    calls=[]
    def transport(endpoint,params=None,timeout=18):
        calls.append(endpoint)
        return {'ok':True,'response':{'subscription':{},'requests':{}} if endpoint=='status' else []}
    monkeypatch.setattr(deep,'_api_get',transport)
    deep.run_api_exploitation_cycle(path,deep_limit=1,max_external_calls=7)
    assert 'predictions' not in calls



def _change_owned_prediction_claim(path, action):
    with sqlite3.connect(path) as other:
        if action == 'changed':
            other.execute('UPDATE '+prediction.TABLE+' SET lease_token=?,lease_until=? WHERE fixture_id=?',
                          ('other-owner',(NOW+timedelta(minutes=5)).isoformat(),'123'))
        elif action == 'deleted':
            other.execute('DELETE FROM '+prediction.TABLE+' WHERE fixture_id=?',('123',))
        elif action == 'ignored':
            other.execute('CREATE TRIGGER owned_ignore_forecast BEFORE UPDATE ON '+prediction.TABLE+
                          " WHEN NEW.status='AVAILABLE' BEGIN SELECT RAISE(IGNORE); END")
        return other.execute('SELECT * FROM '+prediction.TABLE+' WHERE fixture_id=?',('123',)).fetchone()


@pytest.mark.parametrize('action',['changed','deleted','ignored','unchanged'])
def test_lost_prediction_write_is_not_reported_persisted(subject,action):
    path,_=subject;calls=[];after_transport=[]
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params,timeout))
        after_transport.append(_change_owned_prediction_claim(path,action))
        return response()
    inserted,error,trace=sync(subject,transport)
    expected=int(action=='unchanged')
    assert inserted==expected and error is None
    assert trace['persisted']==expected
    assert trace['received']==1 and trace['requested'] is True and trace['external_calls']==1
    assert trace['state']=='AVAILABLE' and trace['received_at']==NOW.isoformat()
    assert calls==[('predictions',{'fixture':'123'},4)]
    with sqlite3.connect(path) as conn:
        stored=conn.execute('SELECT * FROM '+prediction.TABLE+' WHERE fixture_id=?',('123',)).fetchone()
        if not expected:assert stored==after_transport[0]
        else:assert conn.execute('SELECT status,lease_token,lease_until FROM '+prediction.TABLE).fetchone()==('AVAILABLE','','')
        assert conn.execute("SELECT estimated_calls,actual_calls FROM api_usage_guard WHERE job_key='api_football_prediction'").fetchall()==[(1,1)]
    assert len(prediction.read_predictions(path,now=NOW))==expected


@pytest.mark.parametrize('action',['changed','deleted'])
def test_actual_deep_runner_persists_the_failed_write_count_without_refund(subject,monkeypatch,action):
    path,_=subject;calls=[];after_transport=[]
    monkeypatch.setattr(deep,'_api_football_enabled',lambda:True)
    def transport(endpoint,params=None,timeout=18):
        calls.append(endpoint)
        if endpoint=='status':
            return {'ok':True,'response':{'subscription':{'plan':'Pro'},'requests':{}},'quota':{}}
        if endpoint=='predictions':
            after_transport.append(_change_owned_prediction_claim(path,action))
            return response()
        return {'ok':True,'response':[]}
    monkeypatch.setattr(deep,'_api_get',transport)
    result=deep.run_api_exploitation_cycle(path,deep_limit=1,fixture_ids=['123'],max_external_calls=7)
    assert calls.count('predictions')==1 and result['metrics']['external_calls']==len(calls)<=7
    assert result['metrics']['predictions_inserted']==0
    trace=result['capabilities']['predictions']
    assert trace['persisted']==0 and trace['received']==1 and trace['external_calls']==1
    with sqlite3.connect(path) as conn:
        stored=conn.execute('SELECT * FROM '+prediction.TABLE+' WHERE fixture_id=?',('123',)).fetchone()
        assert stored==after_transport[0]
        runs=conn.execute("SELECT payload_json FROM api_exploitation_runs WHERE scope='deep_enrichment'").fetchall()
        assert len(runs)==1
        saved=json.loads(runs[0][0])
        assert saved['capabilities']['predictions']['persisted']==0
        assert saved['metrics']['predictions_inserted']==0
        assert conn.execute("SELECT estimated_calls,actual_calls FROM api_usage_guard WHERE job_key='api_football_prediction'").fetchall()==[(1,1)]
    assert prediction.read_predictions(path,now=NOW)==[]
