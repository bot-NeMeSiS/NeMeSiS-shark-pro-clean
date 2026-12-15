"""Real App selection, native runners and same-subject consumer on isolated data."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
import json
import sqlite3
import hashlib

import pytest

from engines import api_football_live_tracker_engine as live
from engines import api_football_odds_engine as odds
from engines import api_football_prediction_engine as prediction
from engines import forecast_prematch_cache as prematch
from engines.prediction_opportunity_hint import cached_1x2_hint
from test_statistics_refresh_integration import statistics_db, fixture_payload, offline
from test_api_football_odds_refresh import ENV, payload


@pytest.mark.parametrize('scenario',['fresh','stale','lease','due','identity','unavailable','already_visible'])
def test_due_current_same_rank_cached_price_is_not_hidden_by_full_recent_pool(statistics_db,app_module,monkeypatch,scenario):
    now=datetime.now(timezone.utc).replace(microsecond=0)
    primary='771000';future='771999';current='772000'
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        for index in range(158 if scenario=='already_visible' else 159):
            raw=fixture_payload(771000+index,status='1H')
            raw['fixture']['date']=(now-timedelta(minutes=35)).isoformat()
            assert live._upsert_fixture(conn,raw)==1
        for fid,hours in [(future,60),(current,3)]:
            raw=fixture_payload(int(fid),status='NS')
            raw['fixture'].update(date=(now+timedelta(hours=hours)).isoformat(),status={'short':'NS','elapsed':None})
            raw['goals']={'home':None,'away':None}
            assert live._upsert_fixture(conn,raw)==1
        conn.execute('UPDATE matches SET updated_at=?',(now.isoformat(),))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',((now-timedelta(hours=1)).isoformat(),current))
        conn.execute('UPDATE matches SET updated_at=? WHERE external_id=?',((now+timedelta(seconds=1)).isoformat(),primary))
    original=now-timedelta(days=1) if scenario=='stale' else now-timedelta(minutes=5)
    monkeypatch.setattr(odds,'_now',lambda:now)
    calls=[]
    def transport(endpoint,params,timeout):
        calls.append((endpoint,params))
        assert params=={'fixture':current}
        return payload(fixture_id=int(current),update=original.isoformat())
    result=odds.refresh_api_football_odds_if_due(statistics_db,env=ENV,transport=transport,limit=1)
    assert result['snapshots_inserted']==1 and len(calls)==1
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        row=dict(conn.execute('SELECT * FROM matches WHERE external_id=?',(current,)).fetchone())
        assert prediction.native_match(row,now)['fixture_id']==current
        assert cached_1x2_hint(row,now) is (scenario!='stale')
        assert prediction.clock(row['odds_updated_at'])==original
        if scenario in {'lease','due'}:
            prediction.ensure_schema(conn)
            conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,next_due_at,lease_token,lease_until) VALUES(?,?,?,?,?,?)',
                (current,'af-'+current,'{}',(now+timedelta(hours=1)).isoformat() if scenario=='due' else None,
                 'owned-unchanged-lease',(now+timedelta(minutes=1)).isoformat() if scenario=='lease' else None))
        elif scenario=='identity':
            raw=json.loads(row['raw_json']);raw['teams']['home']['id']=987654321
            conn.execute('UPDATE matches SET raw_json=? WHERE external_id=?',(json.dumps(raw),current))
        conn.commit()
        before=hashlib.sha256('\n'.join(conn.iterdump()).encode()).hexdigest()
    fallback=[];reader=prematch.prematch_candidates
    def observed(*args):
        rows=[] if scenario=='unavailable' else reader(*args)
        fallback.append([value['id'] for value in rows]);return rows
    monkeypatch.setattr(prematch,'prematch_candidates',observed)
    current_function=app_module._api_football_deep_enrichment_candidates
    roles=current_function(limit=1,with_prediction_roles=True)
    assert roles['primary']=={'match_id':'af-'+primary,'fixture_id':primary}
    expected=current if scenario in {'fresh','already_visible'} else future
    assert roles['forecast']=={'match_id':'af-'+expected,'fixture_id':expected}, {'actual':roles,'fallback':fallback}
    assert len(fallback)==(0 if scenario=='already_visible' else 1)
    assert len(calls)==1
    with sqlite3.connect(statistics_db) as conn:
        assert hashlib.sha256('\n'.join(conn.iterdump()).encode()).hexdigest()==before
    assert app_module._api_football_deep_enrichment_candidates is current_function
    physical=[]
    if scenario=='fresh':
        from engines import api_exploitation_engine as deep,client_combi_store as store
        def fake(endpoint,params=None,timeout=18):
            physical.append((endpoint,params))
            if endpoint=='status':
                return {'ok':True,'response':{'subscription':{'plan':'Pro'},'requests':{}},'quota':{}}
            assert endpoint=='predictions' and params=={'fixture':current}
            item={'league':{'id':140,'season':now.year},'teams':{'home':{'id':10},'away':{'id':20}},
                  'predictions':{'winner':{'id':10},'win_or_draw':False,
                  'percent':{'home':'50%','draw':'30%','away':'20%'},'advice':'Owned same-subject forecast'}}
            return {'ok':True,'http_status':200,'response':[item],
                    'raw':{'get':'predictions','parameters':params,'errors':[],'response':[item]}}
        monkeypatch.setattr(deep,'_api_get',fake)
        result=deep.run_api_exploitation_cycle(statistics_db,fixture_ids=[value['fixture_id'] for value in roles.values()],
            selection_roles=roles,deep_limit=1,max_external_calls=2)
        assert result['metrics']['external_calls']==len(physical)==2
        assert result['metrics']['predictions_inserted']==1
        assert physical==[('status',None),('predictions',{'fixture':current})]
        with sqlite3.connect(statistics_db) as conn:
            conn.execute('INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES(?,?,?,?,?,?)',
                ('owned-current','owned-current@example.invalid','unused-owned-session','ELITE','ELITE',now.isoformat()))
        consumer_at=datetime.now(timezone.utc)
        consumer=store.read_provider_service(statistics_db,'owned-current',now=consumer_at,filters={'day':(now+timedelta(hours=3)).astimezone(ZoneInfo('Europe/Madrid')).date().isoformat()})
        opportunities=consumer['provider_opportunities']
        assert len(opportunities)==1 and opportunities[0]['forecast']['fixture_id']==current
        assert opportunities[0]['state']=='CURRENT_QUOTE'
        assert opportunities[0]['forecast']['market']=='1X2' and opportunities[0]['forecast']['selection']=='1'
        assert opportunities[0]['forecast']['can_publish'] is False
        legs=opportunities[0]['quotes']
        assert len(legs)==1 and legs[0]['match_id']=='af-'+current and legs[0]['market']=='1X2'
        assert legs[0]['selection']=='1' and Decimal(legs[0]['odds'])==Decimal('2.10')
        assert legs[0]['bookmaker']=='Casa verificada' and legs[0]['odds_source']=='API-Football'
        assert legs[0]['quote_clock_scope']=='PROVIDER_QUOTE_TIME'
        assert prediction.clock(legs[0]['observed_at'])==original
        assert legs[0]['eligible'] is True and legs[0]['handoff_url'].startswith('/combinadas?pick=')

