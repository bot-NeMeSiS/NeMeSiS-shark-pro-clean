"""Owned current App selection; cached LIVE rows cannot stand in for all prematch subjects."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest
from engines import api_football_live_tracker_engine as live
from engines import api_football_prediction_engine as prediction
from engines import forecast_prematch_cache as cache
from engines.cron_request_budget import CronRequestBudget
from test_statistics_refresh_integration import statistics_db, fixture_payload, offline


@pytest.mark.parametrize('live_count',[158,159,160])
def test_due_prematch_subject_is_not_hidden_by_a_full_recent_live_cohort(
        statistics_db,app_module,live_count,monkeypatch):
    assert app_module.local_safe_mode_enabled()
    now=datetime.now(timezone.utc)
    primary='550000';target='559999'
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        for i in range(live_count):
            fid=550000+i
            raw=fixture_payload(fid,status='1H')
            raw['fixture']['date']=(now-timedelta(minutes=30)).isoformat()
            raw['teams']['home']['id']=1000000+2*i
            raw['teams']['away']['id']=1000001+2*i
            assert live._upsert_fixture(conn,raw)==1
        raw=fixture_payload(int(target),status='NS')
        raw['fixture'].update(date=(now+timedelta(hours=3)).isoformat(),status={'short':'NS','elapsed':None})
        raw['teams']['home']['id']=2000000;raw['teams']['away']['id']=2000001
        raw['goals']={'home':None,'away':None}
        assert live._upsert_fixture(conn,raw)==1
        conn.execute('UPDATE matches SET updated_at=?',((now-timedelta(minutes=1)).isoformat(),))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',(now.isoformat(),primary))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',((now-timedelta(hours=1)).isoformat(),target))
        row=dict(conn.execute('SELECT * FROM matches WHERE external_id=?',(target,)).fetchone())
        assert prediction.native_match(row,now)['fixture_id']==target
    calls=[];reader=cache.prematch_candidates
    def tracked(*args):
        result=reader(*args);calls.append(len(result));return result
    monkeypatch.setattr(cache,'prematch_candidates',tracked)
    assert app_module._api_football_deep_enrichment_candidates(limit=1)==[primary]
    assert calls==[]
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert roles['primary']=={'match_id':'af-'+primary,'fixture_id':primary}
    assert roles.get('forecast')=={'match_id':'af-'+target,'fixture_id':target}
    # A full recent pool with an unpriced highest-band subject must also look
    # for a priced same-band subject outside it. A smaller pool needs no fallback.
    assert calls==([1] if live_count>=159 else [])
    if live_count==160:
        # A caller's planning read cannot borrow another runner's persisted lease.
        with sqlite3.connect(statistics_db) as conn:
            prediction.ensure_schema(conn)
            conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,lease_token,lease_until) VALUES(?,?,?,?,?)',
                (target,'af-'+target,'{}','another-owned-runner',(now+timedelta(minutes=1)).isoformat()))
        assert 'forecast' not in app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
        with sqlite3.connect(statistics_db) as conn:
            assert conn.execute('SELECT lease_token FROM '+prediction.TABLE+' WHERE fixture_id=?',(target,)).fetchone()[0]=='another-owned-runner'
            conn.execute('DELETE FROM '+prediction.TABLE+' WHERE fixture_id=?',(target,))
        # Same existing two-call cap: status and one legitimate forecast. No extra
        # provider lane, synthetic price, publication or manual operation.
        from engines import api_exploitation_engine as deep
        physical=[]
        def fake(endpoint,params=None,timeout=18):
            physical.append((endpoint,params))
            if endpoint=='status':
                return {'ok':True,'response':{'subscription':{'plan':'Pro'},'requests':{}},'quota':{}}
            assert endpoint=='predictions' and params=={'fixture':target}
            item={'league':{'id':140,'season':now.year},'teams':{'home':{'id':2000000},'away':{'id':2000001}},
                'predictions':{'winner':{'id':2000001},'win_or_draw':False,
                    'percent':{'home':'10%','draw':'20%','away':'70%'},'advice':'Owned synthetic forecast'}}
            return {'ok':True,'http_status':200,'response':[item],
                'raw':{'get':'predictions','parameters':params,'errors':[],'response':[item]}}
        monkeypatch.setattr(deep,'_api_get',fake)
        result=deep.run_api_exploitation_cycle(statistics_db,
            fixture_ids=[v['fixture_id'] for v in roles.values()],selection_roles=roles,
            deep_limit=1,max_external_calls=2)
        assert result['metrics']['external_calls']==len(physical)==2
        assert result['metrics']['predictions_inserted']==1
        assert physical==[('status',None),('predictions',{'fixture':target})]
        records=prediction.read_predictions(statistics_db,now=datetime.now(timezone.utc))
        assert len(records)==1 and records[0]['fixture_id']==target
        # The next existing quote round receives both markets for THIS identity.
        # Only the transport is simulated; writer and private consumer are real.
        from engines import api_football_odds_engine as odds, client_combi_store as store
        from test_api_football_odds_refresh import ENV, payload
        quotation_at=(now+timedelta(minutes=5)).replace(microsecond=0)
        monkeypatch.setattr(odds,'_now',lambda:quotation_at)
        quote_calls=[]
        def quotation(endpoint,params,timeout):
            quote_calls.append((endpoint,params))
            assert params=={'fixture':target}
            value=payload(fixture_id=int(target),update=quotation_at.isoformat())
            value['response'][0]['bookmakers'][0]['bets'].append({'name':'Double Chance','values':[
                {'value':'Home/Draw','odd':'1.30'},{'value':'Draw/Away','odd':'1.90'},{'value':'Home/Away','odd':'1.25'}]})
            return value
        quote_result=odds.refresh_api_football_odds_if_due(statistics_db,env=ENV,transport=quotation)
        assert quote_result['external_calls']==len(quote_calls)==1
        assert quote_result['snapshots_inserted']==2
        with sqlite3.connect(statistics_db) as conn:
            conn.execute('INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES(?,?,?,?,?,?)',
                ('owned-forecast-consumer','owned-forecast@example.invalid','unused-owned-session','ELITE','ELITE',now.isoformat()))
        center=store.read_center(statistics_db,'owned-forecast-consumer',now=quotation_at,
            catalogue_filters={'q':'Club Norte '+target})
        matches=center['catalogue']['matches']
        assert len(matches)==1 and matches[0]['id']=='af-'+target
        legs=[leg for group in matches[0]['groups'] for leg in group['choices']]
        assert len(legs)==6 and all(leg['eligible'] and leg['observed_at']==quotation_at.isoformat() for leg in legs)
        assert {leg['market'] for leg in legs}=={'1X2','DOUBLE_CHANCE'}
        assert center['candidates']==[]  # Provider evidence did not approve SHARK.


@pytest.fixture
def prematch(statistics_db):
    now=datetime.now(timezone.utc)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        raw=fixture_payload(559999,status='NS')
        raw['fixture'].update(date=(now+timedelta(hours=3)).isoformat(),status={'short':'NS','elapsed':None})
        raw['goals']={'home':None,'away':None}
        assert live._upsert_fixture(conn,raw)==1
    return statistics_db,now


def read_pool(pair):
    path,now=pair
    return cache.prematch_candidates(path,now,(now-timedelta(days=2)).date().isoformat(),(now+timedelta(days=3)).date().isoformat())


@pytest.mark.parametrize('bad',['identity','coverage','naive','nul','oversize'])
def test_fallback_projection_does_not_create_native_authority(prematch,bad):
    path,now=prematch
    with sqlite3.connect(path) as conn:
        raw=json.loads(conn.execute('SELECT raw_json FROM matches').fetchone()[0])
        if bad=='identity':raw['fixture']['id']=True
        elif bad=='coverage':raw['league']['coverage']={'predictions':False}
        elif bad=='naive':raw['fixture']['date']=now.replace(tzinfo=None).isoformat()
        elif bad=='oversize':raw['unused_padding']='x'*200001
        packed=json.dumps(raw)+(('\0'+'x'*250000) if bad=='nul' else '')
        conn.execute('UPDATE matches SET raw_json=?',(packed,))
    pool=read_pool(prematch)
    assert not any(prediction.native_match(row,now) for row in pool)


def test_projection_preserves_native_large_integer_and_unicode_without_wide_columns(prematch,monkeypatch):
    path,now=prematch;fid='123456789012345678901234'
    with sqlite3.connect(path) as conn:
        raw=json.loads(conn.execute('SELECT raw_json FROM matches').fetchone()[0])
        raw['fixture']['id']=int(fid);raw['unused_padding']='汉'*50000
        conn.execute('ALTER TABLE matches ADD COLUMN owned_wide_unrelated BLOB')
        book='庄'*120;stamp=now.isoformat()
        hint=json.dumps({'provider':'API-Football','source':'API-Football','market':'1X2',
            'bookmaker':book,'home':'2','draw':'3','away':'4','odds_updated_at':stamp,
            'last_update':stamp,'unused':'汉'*2000},ensure_ascii=False)
        assert len(hint)<5000 and len(hint.encode())>5000
        conn.execute('UPDATE matches SET id=?,external_id=?,home_team=?,raw_json=?,owned_wide_unrelated=?,bookmaker=?,odds_h2h_json=?,odds_updated_at=?,updated_at=?',
            ('af-'+fid,fid,'家'*100,json.dumps(raw,ensure_ascii=False),sqlite3.Binary(b'x'*(4*1024*1024)),book,hint,stamp,'0'*(1024*1024)))
    real_connect=sqlite3.connect;read_columns=[]
    def connect(*args,**kwargs):
        conn=real_connect(*args,**kwargs)
        def guard(action,table,column,db,trigger):
            if action==sqlite3.SQLITE_READ:
                read_columns.append((table,column))
                if column=='owned_wide_unrelated':return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(guard);return conn
    monkeypatch.setattr(cache,'sqlite3',SimpleNamespace(connect=connect,Row=sqlite3.Row,Error=sqlite3.Error))
    rows=read_pool(prematch)
    assert len(rows)==1 and prediction.native_match(rows[0],now)['fixture_id']==fid
    assert rows[0]['home_team']=='家'*100 and len(rows[0]['raw_json'].encode())<8192
    assert rows[0]['updated_at'] is None  # Unknown legacy metadata did not become a fresh clock.
    from engines.prediction_opportunity_hint import cached_1x2_hint
    assert cached_1x2_hint(rows[0],now) is True
    assert ('matches','owned_wide_unrelated') not in read_columns


@pytest.mark.parametrize('mode',['late','sqlite_error'])
def test_unavailable_or_late_read_nominates_nothing_and_closes_its_own_connection(prematch,monkeypatch,mode):
    path,_=prematch;before=hashlib.sha256(__import__('pathlib').Path(path).read_bytes()).hexdigest()
    clock=SimpleNamespace(value=0.0);connections=[]
    class Observed(sqlite3.Connection):
        def execute(self,sql,*args,**kwargs):
            result=super().execute(sql,*args,**kwargs)
            if sql.startswith('SELECT '):
                if mode=='sqlite_error':raise sqlite3.OperationalError('OWNED_READ_UNAVAILABLE')
                clock.value=1.0
            return result
    original=sqlite3.connect
    def connect(*args,**kwargs):
        conn=original(*args,factory=Observed,**kwargs);connections.append(conn);return conn
    monkeypatch.setattr(cache,'sqlite3',SimpleNamespace(connect=connect,Row=sqlite3.Row,Error=sqlite3.Error))
    monkeypatch.setattr(cache,'CronRequestBudget',lambda seconds:CronRequestBudget(seconds,clock=lambda:clock.value))
    assert read_pool(prematch)==[] and len(connections)==1
    with pytest.raises(sqlite3.ProgrammingError):connections[0].execute('SELECT 1')
    assert hashlib.sha256(__import__('pathlib').Path(path).read_bytes()).hexdigest()==before


def test_exhausted_parent_budget_never_opens_fallback(prematch,monkeypatch):
    def forbidden(*args,**kwargs):pytest.fail('exhausted read opened SQLite')
    monkeypatch.setattr(cache,'sqlite3',SimpleNamespace(connect=forbidden,Error=sqlite3.Error))
    with CronRequestBudget(.1):
        assert read_pool(prematch)==[]


def test_missing_or_legacy_storage_is_unknown_without_creation(tmp_path):
    now=datetime.now(timezone.utc);missing=tmp_path/'missing.sqlite'
    assert cache.prematch_candidates(missing,now,'2026-01-01','2026-12-31')==[]
    assert not missing.exists()
    with sqlite3.connect(missing) as conn:conn.execute('CREATE TABLE unrelated(v)')
    before=missing.read_bytes()
    assert cache.prematch_candidates(missing,now,'2026-01-01','2026-12-31')==[]
    assert missing.read_bytes()==before


def test_fallback_keeps_the_160_bound_and_never_nominates_deferred_ns(prematch,app_module,monkeypatch):
    path,now=prematch
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        for i in range(161):
            raw=fixture_payload(600000+i,status='NS')
            raw['fixture'].update(date=(now+timedelta(hours=3)).isoformat(),status={'short':'NS','elapsed':None})
            raw['goals']={'home':None,'away':None}
            assert live._upsert_fixture(conn,raw)==1
    assert len(read_pool(prematch))==160
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        prediction.ensure_schema(conn)
        for row in conn.execute('SELECT id,external_id FROM matches').fetchall():
            conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,next_due_at) VALUES(?,?,?,?)',
                (row['external_id'],row['id'],'{}',(now+timedelta(hours=1)).isoformat()))
    assert read_pool(prematch)==[]
    legacy=app_module._api_football_deep_enrichment_candidates(limit=1)
    calls=[];original=cache.prematch_candidates
    def tracked(*args):
        value=original(*args);calls.append(len(value));return value
    monkeypatch.setattr(cache,'prematch_candidates',tracked)
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert calls==[0]
    assert roles['primary']['fixture_id']==legacy[0] and 'forecast' not in roles


@pytest.mark.parametrize('blocked_count', [158, 159, 160])
@pytest.mark.parametrize('field', ['next_due_at', 'lease_until'])
def test_due_subject_is_not_hidden_behind_deferred_ns_rows(
        prematch, app_module, monkeypatch, blocked_count, field):
    path, now = prematch
    primary = '550000'
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        prediction.ensure_schema(conn)
        for i in range(blocked_count):
            fid = str(550000+i)
            raw = fixture_payload(int(fid), status='NS')
            raw['fixture'].update(date=(now+timedelta(hours=2)).isoformat(),
                                  status={'short':'NS','elapsed':None})
            raw['goals'] = {'home':None,'away':None}
            assert live._upsert_fixture(conn,raw)==1
            conn.execute('INSERT INTO '+prediction.TABLE+
                '(fixture_id,match_id,identity_json,lease_token,'+field+') VALUES(?,?,?,?,?)',
                (fid,'af-'+fid,'{}','another-owned-runner',(now+timedelta(hours=1)).isoformat()))
        conn.execute('UPDATE matches SET updated_at=?',((now-timedelta(minutes=1)).isoformat(),))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',
                     (now.isoformat(),primary))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',
                     ((now-timedelta(hours=1)).isoformat(),'559999'))
    legacy = app_module._api_football_deep_enrichment_candidates(limit=1)
    calls = []
    original = cache.prematch_candidates
    def tracked(*args):
        value = original(*args)
        calls.append(len(value))
        return value
    monkeypatch.setattr(cache,'prematch_candidates',tracked)
    roles = app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert legacy == [primary]
    assert roles['primary']=={'match_id':'af-'+primary,'fixture_id':primary}
    assert roles.get('forecast')=={'match_id':'af-559999','fixture_id':'559999'}
    # A full unpriced recent pool may consult the bounded cached reader even
    # when its due subject is visible; a below-cap pool never needs that read.
    assert calls == ([1] if blocked_count>=159 else [])
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM '+prediction.TABLE+
            " WHERE lease_token='another-owned-runner'").fetchone()[0]==blocked_count


@pytest.mark.parametrize('field', ['next_due_at','lease_until'])
@pytest.mark.parametrize('kind,blocked', [('future',True),('offset_future',True),
    ('fraction_future',True),('equal',False),('past',False),('naive',False),
    ('missing',False),('invalid',False),('blob',False)])
def test_prefilter_uses_the_original_due_clock_contract(prematch,field,kind,blocked):
    path,now=prematch
    values={'future':(now+timedelta(seconds=60)).isoformat(),
        'offset_future':(now+timedelta(seconds=60)).astimezone(timezone(timedelta(hours=5,minutes=30))).isoformat(),
        'fraction_future':(now+timedelta(microseconds=1)).isoformat(),
        'equal':now.isoformat(),'past':(now-timedelta(seconds=1)).isoformat(),
        'naive':(now+timedelta(seconds=60)).replace(tzinfo=None).isoformat(),
        'missing':None,'invalid':'unverified-clock','blob':sqlite3.Binary(b'2026-12-10T00:00:00Z')}
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        row=dict(conn.execute('SELECT * FROM matches').fetchone())
        prediction.ensure_schema(conn)
        conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,'+field+') VALUES(?,?,?,?)',
            ('559999','af-559999','{}',values[kind]))
    expected=[] if blocked else ['559999']
    assert [row['external_id'] for row in read_pool(prematch)]==expected
    assert [row['external_id'] for row in prediction.due_prediction_rows(path,[row],now=now)]==expected


def test_lease_acquired_after_prefilter_still_blocks_reader_and_writer(prematch):
    path,now=prematch
    rows=read_pool(prematch)
    assert len(rows)==1 and rows[0]['external_id']=='559999'
    with sqlite3.connect(path) as conn:
        prediction.ensure_schema(conn)
        conn.execute('INSERT INTO '+prediction.TABLE+
            '(fixture_id,match_id,identity_json,lease_token,lease_until) VALUES(?,?,?,?,?)',
            ('559999','af-559999','{}','new-owned-owner',(now+timedelta(minutes=1)).isoformat()))
    assert prediction.due_prediction_rows(path,rows,now=now)==[]
    def forbidden(*args,**kwargs):pytest.fail('a scheduling hint borrowed a new lease')
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        count,forecast,trace=prediction.sync_prediction(conn,rows[0],forbidden,now)
        assert count==0 and forecast is None
        assert trace=={'requested':False,'reason':'not_due_or_leased','external_calls':0}
        assert conn.execute('SELECT lease_token FROM '+prediction.TABLE).fetchone()[0]=='new-owned-owner'


def test_unknown_receipt_schema_is_not_treated_as_no_deferrals(prematch):
    path,_=prematch
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE '+prediction.TABLE+'(fixture_id TEXT PRIMARY KEY)')
    before=__import__('pathlib').Path(path).read_bytes()
    assert read_pool(prematch)==[]
    assert __import__('pathlib').Path(path).read_bytes()==before


@pytest.mark.parametrize('field', ['next_due_at','lease_until'])
@pytest.mark.parametrize('storage', ['text','blob'])
def test_oversized_state_is_unknown_not_copied_into_clock_callback(prematch,monkeypatch,field,storage):
    path,_=prematch
    wide='x'*300000
    with sqlite3.connect(path) as conn:
        prediction.ensure_schema(conn)
        conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,'+field+') VALUES(?,?,?,?)',
            ('559999','af-559999','{}',wide if storage=='text' else sqlite3.Binary(wide.encode())))
    original=sqlite3.connect;received=[]
    class Observed(sqlite3.Connection):
        def create_function(self,name,n,callback,**kwargs):
            if name=='nemesis_forecast_deferred':
                original_callback=callback
                def bounded(*args):
                    received.extend(args)
                    return original_callback(*args)
                callback=bounded
            return super().create_function(name,n,callback,**kwargs)
    def connect(*args,**kwargs):return original(*args,factory=Observed,**kwargs)
    monkeypatch.setattr(cache,'sqlite3',SimpleNamespace(connect=connect,Row=sqlite3.Row,Error=sqlite3.Error))
    assert read_pool(prematch)==[]
    assert all(value is None or len(value.encode())<=128 for value in received)


@pytest.mark.parametrize('recent_count', [159, 160])
@pytest.mark.parametrize('stored_count', [prediction.MAX_ROWS-1, prediction.MAX_ROWS])
def test_full_receipt_store_does_not_hide_an_existing_due_subject(
        prematch, app_module, recent_count, stored_count):
    path, now = prematch
    primary = '550000'
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        prediction.ensure_schema(conn)
        for i in range(recent_count):
            raw = fixture_payload(550000+i, status='NS')
            raw['fixture'].update(date=(now+timedelta(hours=2)).isoformat(),
                                  status={'short':'NS','elapsed':None})
            raw['goals'] = {'home':None,'away':None}
            assert live._upsert_fixture(conn,raw)==1
        conn.executemany('INSERT INTO '+prediction.TABLE+
            '(fixture_id,match_id,identity_json) VALUES(?,?,?)',
            [(str(900000+i),'af-'+str(900000+i),'{}') for i in range(stored_count-1)]
            + [('559999','af-559999','{}')])
        conn.execute('UPDATE matches SET updated_at=?',((now-timedelta(minutes=1)).isoformat(),))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',(now.isoformat(),primary))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',
                     ((now-timedelta(hours=1)).isoformat(),'559999'))
    roles = app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert roles['primary'] == {'match_id':'af-'+primary,'fixture_id':primary}
    if stored_count == prediction.MAX_ROWS:
        physical = []
        def fake(endpoint,params,timeout):
            physical.append((endpoint,params))
            assert endpoint == 'predictions' and params == {'fixture':'559999'}
            item = {'league':{'id':140,'season':now.year},
                'teams':{'home':{'id':10},'away':{'id':20}},
                'predictions':{'winner':{'id':20},'win_or_draw':False,
                    'percent':{'home':'10%','draw':'20%','away':'70%'}}}
            return {'ok':True,'response':[item],
                'raw':{'get':'predictions','parameters':params,'errors':[],'response':[item]}}
        with sqlite3.connect(path) as conn:
            conn.row_factory=sqlite3.Row
            row=dict(conn.execute('SELECT * FROM matches WHERE external_id=?',(primary,)).fetchone())
            count,forecast,trace=prediction.sync_prediction(conn,row,fake,now)
            assert count==0 and forecast is None and trace=={
                'requested':False,'reason':'store_capacity','external_calls':0}
            assert physical==[]
            row=dict(conn.execute("SELECT * FROM matches WHERE external_id='559999'").fetchone())
            count,forecast,trace=prediction.sync_prediction(conn,row,fake,now)
            assert count==1 and forecast is None and trace['persisted']==1
            assert trace['requested'] is True and trace['external_calls']==1
            conn.commit()
            assert conn.execute('SELECT COUNT(*) FROM '+prediction.TABLE).fetchone()[0]==stored_count
        assert physical==[('predictions',{'fixture':'559999'})]
    expected='559999' if stored_count==prediction.MAX_ROWS else primary
    assert roles.get('forecast')=={'match_id':'af-'+expected,'fixture_id':expected}


def test_capacity_filled_after_planning_is_still_rechecked_by_the_writer(prematch):
    path,now=prematch
    with sqlite3.connect(path) as conn:
        prediction.ensure_schema(conn)
        conn.executemany('INSERT INTO '+prediction.TABLE+
            '(fixture_id,match_id,identity_json) VALUES(?,?,?)',
            [(str(900000+i),'af-'+str(900000+i),'{}') for i in range(prediction.MAX_ROWS-1)])
    pool=read_pool(prematch)
    assert len(pool)==1 and prediction.due_prediction_rows(path,pool,now=now)==pool
    with sqlite3.connect(path) as other:
        other.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json) VALUES(?,?,?)',
                      ('999999','af-999999','{}'))
    assert read_pool(prematch)==[] and prediction.due_prediction_rows(path,pool,now=now)==[]
    def forbidden(*args,**kwargs):pytest.fail('a stale planning read bypassed store capacity')
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        count,forecast,trace=prediction.sync_prediction(conn,pool[0],forbidden,now)
        assert count==0 and forecast is None and trace=={
            'requested':False,'reason':'store_capacity','external_calls':0}
        assert conn.execute('SELECT COUNT(*) FROM '+prediction.TABLE).fetchone()[0]==prediction.MAX_ROWS


def test_capacity_hint_never_reads_wide_history_or_changes_owned_storage(prematch,monkeypatch):
    path,now=prematch
    with sqlite3.connect(path) as conn:
        prediction.ensure_schema(conn)
        conn.executemany('INSERT INTO '+prediction.TABLE+
            '(fixture_id,match_id,identity_json) VALUES(?,?,?)',
            [(str(900000+i),'af-'+str(900000+i),'{}') for i in range(prediction.MAX_ROWS-1)]
            + [('559999','af-559999','{}')])
        conn.execute('UPDATE '+prediction.TABLE+' SET forecast_json=? WHERE fixture_id=?',
                     ('x'*(2*1024*1024),'559999'))
    before=__import__('pathlib').Path(path).read_bytes()
    original=sqlite3.connect;connections=[]
    def connect(*args,**kwargs):
        conn=original(*args,**kwargs);connections.append(conn)
        def guard(action,table,column,db,trigger):
            if action==sqlite3.SQLITE_READ and table==prediction.TABLE and column in {
                    'forecast_json','identity_json','payload_hash','received_at','status','lease_token'}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(guard);return conn
    own_sqlite=SimpleNamespace(connect=connect,Row=sqlite3.Row,Error=sqlite3.Error)
    monkeypatch.setattr(cache,'sqlite3',own_sqlite)
    monkeypatch.setattr(prediction,'sqlite3',own_sqlite)
    pool=read_pool(prematch)
    assert len(pool)==1 and pool[0]['external_id']=='559999'
    assert prediction.due_prediction_rows(path,pool,now=now)==pool
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError):conn.execute('SELECT 1')
    assert __import__('pathlib').Path(path).read_bytes()==before
