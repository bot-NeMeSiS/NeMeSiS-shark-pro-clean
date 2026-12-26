"""One finite actual-App HTTP acceptance; only disposable SQLite and fake transport."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import datetime as datetime_module
from hashlib import sha256
from html.parser import HTMLParser
import json
import pytest
from pathlib import Path
import secrets
import sqlite3
import sys
from itertools import count
from urllib.parse import urlsplit, parse_qs, urlencode

from flask import template_rendered
from werkzeug.security import generate_password_hash
from test_prediction_receipt_admin import _login
from test_statistics_refresh_integration import fixture_payload, offline
from test_api_football_odds_refresh import ENV, payload
from engines import api_football_live_tracker_engine as live
from engines import api_football_prediction_engine as prediction
from engines import api_football_odds_engine as odds
from engines import api_exploitation_engine as deep
from engines import client_combi_store as store
from engines import combi_draft_review as draft_review
from engines import madrid_time_engine
from engines import match_record_archive
from browser_http_server import owned_http_server
from test_combi_routes_and_browser import browser

_OWNED_COHORT_DAYS = count()


def _newer_unquoted_receipts(p, count=9):
    """Fill the same twelve-receipt window with real parsed OWNED subjects."""
    p['current'][0] += timedelta(minutes=1)
    at=p['current'][0]
    mids=[]
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        conn.row_factory=sqlite3.Row
        for index in range(count):
            fid=p['fids'][0]+100+index
            native=fixture_payload(fid,status='NS')
            native['league']['season']=at.year
            native['fixture'].update(date=(at+timedelta(hours=24,minutes=index)).isoformat(),
                                     status={'short':'NS','elapsed':None})
            native['goals']={'home':None,'away':None}
            native['teams']['home'].update(id=20000+2*index,name='Owned Unquoted Home '+str(index))
            native['teams']['away'].update(id=20001+2*index,name='Owned Unquoted Away '+str(index))
            assert live._upsert_fixture(conn,native)==1
            row=dict(conn.execute('SELECT * FROM matches WHERE id=?',('af-'+str(fid),)).fetchone())
            subject=prediction.native_match(row,at);assert subject is not None
            response={'teams':native['teams'],'league':native['league'],'predictions':{
                'winner':{'id':native['teams']['home']['id']},'win_or_draw':False,
                'percent':{'home':'50%','draw':'30%','away':'20%'}}}
            status,forecast=prediction.parse_response({'ok':True,'response':[response],
                'raw':{'get':'predictions','parameters':{'fixture':str(fid)},'errors':[]}},subject)
            assert status=='AVAILABLE'
            body=prediction.packed({'contract':prediction.CONTRACT,'identity':subject,'forecast':forecast})
            conn.execute('INSERT INTO '+prediction.TABLE+'(fixture_id,match_id,identity_json,received_at,status,forecast_json,payload_hash) VALUES(?,?,?,?,?,?,?)',
                         (str(fid),subject['match_id'],prediction.packed(subject),(at-timedelta(seconds=index)).isoformat(),
                          status,body,sha256(body.encode()).hexdigest()))
            mids.append(subject['match_id'])
    return mids


class Forms(HTMLParser):
    def __init__(self, html):
        super().__init__(); self.forms=[]; self.form=None; self.choices=[]; self.match=None; self.csrf=None
        self.feed(html)
    def handle_starttag(self, tag, attrs):
        attrs=dict(attrs)
        if tag=='form':
            self.form={'attrs':attrs,'inputs':[]};self.forms.append(self.form)
        if tag=='article' and 'data-market-match' in attrs:self.match=attrs['data-market-match']
        if tag=='meta' and attrs.get('name')=='csrf-token':self.csrf=attrs.get('content')
        if tag=='input':
            if self.form is not None:self.form['inputs'].append(attrs)
            if 'data-market-choice' in attrs:self.choices.append({**attrs,'match_id':self.match})
    def handle_endtag(self, tag):
        if tag=='form':self.form=None
        if tag=='article':self.match=None
    def manual(self):
        return next(f for f in self.forms if f['attrs'].get('id')=='combi-manual-builder')
    def save(self):
        return next(f for f in self.forms if any(i.get('name')=='action' and i.get('value')=='save' for i in f['inputs']))


def fields(form):
    out={}
    for item in form['inputs']:
        if item.get('name') and item.get('type')!='checkbox' and 'disabled' not in item:
            if item['name']=='pick_ids':out.setdefault('pick_ids',[]).append(item.get('value',''))
            else:out[item['name']]=item.get('value','')
    return out


@pytest.fixture
def customer_cohort(app_module, monkeypatch, request):
    a=app_module; db=Path(a.DB_PATH).resolve()
    assert a.local_safe_mode_enabled() and db.is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    # Keep the original App/blueprint database binding. No DB, route, actor or auth rebinding.
    a.seed_core(); live.ensure_live_tracker_schema(str(db))
    # A finite own-day scenario at midday keeps the real daily pacing gate
    # meaningful. Near UTC midnight its original60/day allocation legitimately
    # releases too few slots for this three-fixture acceptance cohort. No
    # budget, due/lease, pacing function or physical-call guard is overridden.
    # App is session-scoped. Give each finite scenario its own UTC day instead
    # of accumulating its simulated reservations into another scenario's day.
    # Every original budget, pacing check and stored reservation stays intact.
    scenario=getattr(request,'param',{})
    # Anchor the first journey to the Madrid calendar day, including the hour
    # after local midnight when UTC would still seed yesterday's featured match.
    day = datetime.now(madrid_time_engine.MADRID_TZ).date()
    final_at = (datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).replace(hour=12)
                + timedelta(days=next(_OWNED_COHORT_DAYS)))
    current=[final_at-timedelta(minutes=10)]
    native=datetime
    class ClockMeta(type):
        def __instancecheck__(cls,value):return isinstance(value,native)
    class OwnedClock(native,metaclass=ClockMeta):
        @classmethod
        def now(cls,tz=None):return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
        @classmethod
        def utcnow(cls):return current[0].replace(tzinfo=None)
        @classmethod
        def today(cls):return cls.now()
    # The real candidate selector imports datetime inside its call. Freeze that
    # same clock as its consumers; keep monotonic deadlines and all gates real.
    monkeypatch.setattr(datetime_module,'datetime',OwnedClock)
    monkeypatch.setattr(deep,'datetime',OwnedClock)
    monkeypatch.setattr(deep,'_today',lambda:current[0].date())
    monkeypatch.setattr(live,'datetime',OwnedClock)
    monkeypatch.setattr(match_record_archive,'datetime',OwnedClock)
    monkeypatch.setattr(a,'datetime',OwnedClock)
    monkeypatch.setattr(prediction,'utc_now',lambda:current[0])
    monkeypatch.setattr(odds,'_now',lambda:current[0])
    monkeypatch.setattr(store,'datetime',OwnedClock)
    monkeypatch.setattr(draft_review,'datetime',OwnedClock)
    monkeypatch.setattr(madrid_time_engine,'madrid_now',lambda:current[0].astimezone(madrid_time_engine.MADRID_TZ))
    for name,value in {'API_FOOTBALL_KEY':'synthetic-owned-http-key',
                       'ENABLE_API_FOOTBALL_PROVIDER':'true','ENABLE_API_SPORTS_NETWORK_CALLS':'true',
                       'API_FOOTBALL_DAILY_CALL_BUDGET':'120'}.items():monkeypatch.setenv(name,value)
    password=secrets.token_urlsafe(30); prefix='owned-http-'+secrets.token_hex(8)
    identities={name:{'id':prefix+'-'+name,'email':prefix+'-'+name+'@example.invalid'} for name in ('elite','other','pro','free')}
    first=900000000+secrets.randbelow(90000000)
    fids=tuple(first+i for i in range(3))
    with closing(sqlite3.connect(db)) as conn,conn:
        conn.execute('DELETE FROM picks');conn.execute('DELETE FROM matches')
        # Each case owns a fresh three-subject cohort. Historical receipts for
        # subjects removed by the preceding case must not fill the unchanged
        # top12 reader window. No due/lease/budget is reset or widened.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(prediction.TABLE,)).fetchone():
            conn.execute('DELETE FROM '+prediction.TABLE)
        for name,user in identities.items():
            plan='FREE' if name=='free' else 'PRO' if name=='pro' else 'ELITE'
            conn.execute('INSERT INTO users(id,name,username,email,password_hash,role,membership,membership_source,membership_expires_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                         (user['id'],'Owned HTTP '+name,user['id'],user['email'],generate_password_hash(password),plan,plan,
                          'LOCAL_SAFE_QA',(final_at+timedelta(days=30)).isoformat(),final_at.isoformat()))
        for index,fid in enumerate(fids):
            row=fixture_payload(fid,status='NS')
            row['league']['season']=final_at.year
            kickoff=final_at+timedelta(hours=2 if scenario.get('same_day') else 24,minutes=index)
            row['fixture'].update(date=kickoff.isoformat(),status={'short':'NS','elapsed':None})
            row['goals']={'home':None,'away':None}
            home=('Club Atlético de la Jornada del Norte ' if scenario.get('long_names') else 'Owned HTTP Home ')+str(index)
            away=('Real Unión Deportiva de la Costa del Sur ' if scenario.get('long_names') else 'Owned HTTP Away ')+str(index)
            row['teams']['home'].update(id=8000+index*2,name=home)
            row['teams']['away'].update(id=8001+index*2,name=away)
            assert live._upsert_fixture(conn,row)==1
    prediction_attempts=[];odds_attempts=[];rounds=[];changed=[False]
    def simulated_deep(endpoint,params=None,timeout=18):
        if endpoint=='status':return {'ok':True,'response':{'subscription':{'plan':'Pro'},'requests':{}},'quota':{}}
        if endpoint!='predictions':return {'ok':True,'http_status':200,'response':[]}
        fid=str(params['fixture']);prediction_attempts.append({'at':current[0].isoformat(),'fixture_id':fid})
        with closing(sqlite3.connect(db)) as conn:
            conn.row_factory=sqlite3.Row
            row=dict(conn.execute('SELECT * FROM matches WHERE external_id=?',(fid,)).fetchone())
        home,away=int(row['home_team_id']),int(row['away_team_id'])
        percentages=dict(zip(map(str,fids),(('45%','45%','10%'),('10%','20%','70%'),('10%','45%','45%'))))[fid]
        value={'league':{'id':140,'season':final_at.year},'teams':{'home':{'id':home},'away':{'id':away}},
               'predictions':{'winner':{'id':home if fid==str(fids[0]) else away},'win_or_draw':fid!=str(fids[1]),
                              'percent':dict(zip(('home','draw','away'),percentages)),
                              'advice':'Owned synthetic HTTP acceptance'}}
        return {'ok':True,'http_status':200,'response':[value],
                'raw':{'get':'predictions','parameters':params,'errors':[],'response':[value]}}
    def simulated_odds(endpoint,params,timeout):
        odds_attempts.append({'at':current[0].isoformat(),'fixture_id':str(params['fixture']),'changed':changed[0]})
        result=payload(fixture_id=int(params['fixture']),update=current[0].isoformat())
        book=result['response'][0]['bookmakers'][0]
        if changed[0]:book['bets'][0]['values'][2]['odd']='4.00'
        book['bets'].append({'id':9912,'name':'Double Chance','values':[
            {'value':'Home/Draw','odd':'1.40' if changed[0] else '1.30'},
            {'value':'Draw/Away','odd':'2.00' if changed[0] else '1.90'},
            {'value':'Home/Away','odd':'1.25'}]})
        return result
    monkeypatch.setattr(deep,'_api_get',simulated_deep)
    for index in range(3):
        current[0]=final_at-timedelta(minutes=10-index*5)
        roles=a._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
        assert roles.get('forecast')
        enriched=deep.run_api_exploitation_if_due(str(db),fixture_ids=[v['fixture_id'] for v in roles.values()],selection_roles=roles,deep_limit=1)
        assert enriched.get('metrics',{}).get('predictions_inserted')==1,enriched
        assert enriched['metrics']['external_calls']<=7
        quoted=odds.refresh_api_football_odds_if_due(str(db),env=ENV,transport=simulated_odds)
        assert quoted['external_calls']<=2
        rounds.append({'at':current[0].isoformat(),'roles':roles,'forecast':enriched['capabilities']['predictions'],
                       'odds_calls':quoted['external_calls'],'captures':quoted['snapshots_inserted']})
    assert {attempt['fixture_id'] for attempt in odds_attempts}==set(map(str,fids)),rounds
    a.invalidate_v934_realtime_cache('v934:sports:')
    clients={name:_login(a,{'client':user},password,'client') for name,user in identities.items()}
    try:
        yield dict(a=a,db=db,current=current,final_at=final_at,fids=fids,clients=clients,
                   identities=identities,password=password,changed=changed,simulated_odds=simulated_odds,
                   odds_attempts=odds_attempts,prediction_attempts=prediction_attempts)
    finally:
        monkeypatch.undo()
        # A lazily imported module can bind the temporary datetime class while
        # this case runs. Restore that alias too; no case inherits its clock.
        for module in tuple(sys.modules.values()):
            if module is not None and vars(module).get('datetime') is OwnedClock:
                module.datetime=native


def test_current_quoted_forecasts_survive_newer_informative_receipts(customer_cohort,tmp_path):
    p=customer_cohort
    newest=_newer_unquoted_receipts(p)
    calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
    expected={'af-'+str(fid) for fid in p['fids']}
    with closing(sqlite3.connect(p['db'])) as conn:
        conn.row_factory=sqlite3.Row
        # The public informational reader retains its existing default six.
        ordinary=prediction._read_predictions_from_connection(conn,now=p['current'][0])
        assert [f['match_id'] for f in ordinary]==newest[:6]
        before=conn.total_changes
        service=store._provider_service(conn,store.actor(conn,p['identities']['elite']['id'],p['current'][0]),p['current'][0])
        assert conn.total_changes==before
    actual={item['forecast']['match_id'] for item in service['provider_opportunities'] if item['quotes']}
    assert actual==expected, {'offered':actual,'expected':expected,'visible':[f['match_id'] for f in service['provider_predictions']]}
    assert len(service['provider_predictions'])==len(service['provider_opportunities'])==6
    assert sum(not item['quotes'] for item in service['provider_opportunities'])==3
    assert len(service['provider_proposals'])>=2
    captured=[]
    def observe(sender,template,context,**kwargs):captured.append(context)
    template_rendered.connect(observe,p['a'].app,weak=False)
    try:
        for path in ('/app','/picks'):
            page=p['clients']['elite'].get(path)
            assert page.status_code==200
            data=captured[-1]['data']
            assert {i['forecast']['match_id'] for i in data['provider_opportunities'] if i['quotes']}==expected
            assert len(data['provider_opportunities'])==6
        drafts=[]
        c=p['clients']['elite']
        for proposal in service['provider_proposals'][:2]:
            assert {leg['match_id'] for leg in proposal['legs']} <= expected
            response=c.get(proposal['handoff_url']);assert response.status_code==200
            ctx=captured[-1]
            manual=Forms(response.get_data(as_text=True)).manual()
            response=c.post(manual['attrs']['action'],data={**fields(manual),'pick_ids':ctx['form_state']['selected']})
            assert response.status_code==200
            preview=captured[-1]['preview'];assert preview and preview['probability'] is None
            assert [(l['match_id'],l['market'],l['selection'],l['odds'],l['observed_at']) for l in preview['legs']]==[
                (l['match_id'],l['market'],l['selection'],l['odds'],l['observed_at']) for l in proposal['legs']]
            save=Forms(response.get_data(as_text=True)).save()
            response=c.post(save['attrs']['action'],data=fields(save));assert response.status_code==303
            saved=store.read_center(str(p['db']),p['identities']['elite']['id'],now=p['current'][0])['saved']
            draft=next(d for d in saved if d['id'] not in {d['id'] for d in drafts});drafts.append(draft)
            assert draft['payload']==preview
            response=c.get('/combinadas?borrador='+draft['id']);assert response.status_code==200
            review=captured[-1]['review']
            assert review['can_prepare'] and review['changed_count']==review['blocked_count']==0
            assert p['clients']['other'].get('/api/client/combinadas/'+draft['id']+'/review').status_code==404
        assert len({d['id'] for d in drafts})==2
    finally:template_rendered.disconnect(observe,p['a'].app)
    assert (len(p['odds_attempts']),len(p['prediction_attempts']))==calls
    (tmp_path/'current-offer-window.json').write_text(json.dumps({
        'owned_only':True,'raw_window':12,'visible_limit':6,'quoted_fixture_ids':sorted(expected),
        'informative_without_quote':3,'proposals':len(service['provider_proposals']),
        'extra_transport_calls_on_read':0,'routes':['/app','/picks'],'http_saved_reopened_revalidated_drafts':2,
    },indent=2),encoding='utf-8')


@pytest.mark.parametrize('case',['closed','old_original','foreign_id','missing_dc','wide_payload','read_error'])
def test_offer_window_never_prioritizes_unusable_quotes(customer_cohort,case):
    p=customer_cohort;newest=_newer_unquoted_receipts(p);at=p['current'][0]
    calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
    with closing(sqlite3.connect(p['db'])) as conn:
        conn.row_factory=sqlite3.Row;conn.execute('BEGIN')
        user=store.actor(conn,p['identities']['elite']['id'],at)
        for row in conn.execute('SELECT * FROM odds_snapshots').fetchall():
            body=json.loads(row['payload_json'])
            if case=='closed':body['market_closed']=True
            if case=='old_original':body['odds_updated_at']=body['last_update']=(at-timedelta(hours=4)).isoformat()
            if case=='wide_payload':body['unused']='x'*2000001
            conn.execute('UPDATE odds_snapshots SET payload_json=? WHERE id=?',(json.dumps(body),row['id']))
        if case=='foreign_id':conn.execute("UPDATE odds_snapshots SET external_id='9999999999'")
        if case=='missing_dc':conn.execute("DELETE FROM odds_snapshots WHERE market='double_chance'")
        if case=='read_error':conn.execute('ALTER TABLE odds_snapshots RENAME COLUMN created_at TO own_missing_created_at')
        changes=conn.total_changes
        service=store._provider_service(conn,user,at)
        assert conn.in_transaction and conn.total_changes==changes
        quoted={item['forecast']['match_id'] for item in service['provider_opportunities'] if item['quotes']}
        assert quoted==({'af-'+str(p['fids'][1])} if case=='missing_dc' else set())
        assert len(service['provider_predictions'])==len(service['provider_opportunities'])==6
        assert not service['provider_proposals']
        if not quoted:assert [f['match_id'] for f in service['provider_predictions']]==newest[:6]
        if case=='wide_payload':assert service['provider_read_state']=='READ_LIMIT'
        if case=='read_error':assert service['provider_read_state']=='READ_UNAVAILABLE'
        conn.rollback()
    assert (len(p['odds_attempts']),len(p['prediction_attempts']))==calls


def test_offer_window_retains_top_twelve_and_default_reader_bounds(customer_cohort):
    p=customer_cohort;newest=_newer_unquoted_receipts(p,count=10);at=p['current'][0]
    with closing(sqlite3.connect(p['db'])) as conn:
        conn.row_factory=sqlite3.Row
        ordinary=prediction._read_predictions_from_connection(conn,now=at,limit=99)
        assert [f['match_id'] for f in ordinary]==newest[:6]
        assert len(prediction._read_predictions_from_connection(conn,now=at,limit=99,_composition_window=True))==6
        window=prediction._read_predictions_from_connection(conn,now=at,limit=99,
            native_reader=prediction.canonical,_composition_window=True)
        assert len(window)==12
        assert 'af-'+str(p['fids'][0]) not in {f['match_id'] for f in window}
        for role in ('elite','pro','free'):
            service=store._provider_service(conn,store.actor(conn,p['identities'][role]['id'],at),at)
            if role=='free':
                assert service['provider_read_state']=='LOCKED' and not service['provider_predictions']
                continue
            assert len(service['provider_predictions'])==len(service['provider_opportunities'])==6
            assert {i['forecast']['match_id'] for i in service['provider_opportunities'] if i['quotes']}=={
                'af-'+str(fid) for fid in p['fids'][1:]}
            assert ('af-'+str(p['fids'][0])) not in {f['match_id'] for f in service['provider_predictions']}
            if role=='pro':assert not service['provider_proposals']


def test_offer_window_duplicate_cached_subject_does_not_expand_public_cards(customer_cohort):
    p=customer_cohort;_newer_unquoted_receipts(p);at=p['current'][0]
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        conn.row_factory=sqlite3.Row
        # A legacy/corrupt extra row may repeat a still-valid bound receipt.
        # It cannot buy another visible slot or duplicate the informational card.
        row=dict(conn.execute('SELECT * FROM '+prediction.TABLE+' ORDER BY received_at DESC LIMIT 1').fetchone())
        row['fixture_id']='999999999999'
        row['received_at']=(at-timedelta(microseconds=1)).isoformat()
        conn.execute('INSERT INTO '+prediction.TABLE+'('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))
        user=store.actor(conn,p['identities']['elite']['id'],at)
        service=store._provider_service(conn,user,at)
        mids=[f['match_id'] for f in service['provider_predictions']]
        assert len(mids)==len(set(mids))==len(service['provider_opportunities'])==6
        assert set(mids)=={item['forecast']['match_id'] for item in service['provider_opportunities']}


def test_exposed_forecast_renewal_keeps_an_existing_fair_turn(customer_cohort,tmp_path):
    p=customer_cohort;newer=_newer_unquoted_receipts(p,count=6)
    # Six newer receipts fit the existing one-forecast/five-minute cadence.
    p['current'][0]=p['final_at']+timedelta(minutes=31)
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        for index,mid in enumerate(newer):
            conn.execute('UPDATE '+prediction.TABLE+' SET received_at=? WHERE match_id=?',
                         ((p['final_at']+timedelta(minutes=30-index*5)).isoformat(),mid))
        conn.row_factory=sqlite3.Row
        service=store._provider_service(conn,store.actor(conn,p['identities']['elite']['id'],p['current'][0]),p['current'][0])
        exposed={item['forecast']['fixture_id'] for item in service['provider_opportunities'] if item['quotes']}
    assert exposed==set(map(str,p['fids']))
    # Natural quote expiry makes these previously exposed subjects due. No
    # cooldown, lease, pacing counter or receipt is reset to obtain this turn.
    p['current'][0]=p['final_at']+timedelta(hours=3,seconds=1)
    at=p['current'][0]
    control=p['fids'][0]+500
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        conn.row_factory=sqlite3.Row
        native=fixture_payload(control,status='NS')
        native['fixture'].update(date=(at+timedelta(hours=1)).isoformat(),status={'short':'NS','elapsed':None})
        native['league']['season']=at.year
        native['teams']['home'].update(id=30000,name='Owned Ordinary Renewal Home')
        native['teams']['away'].update(id=30001,name='Owned Ordinary Renewal Away')
        native['goals']={'home':None,'away':None}
        assert live._upsert_fixture(conn,native)==1
        previous=p['final_at']-timedelta(hours=4)
        conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,lease_token,lease_until) VALUES(?,?,?,?,?)',
                     (str(control),'FETCHING',odds._stamp(previous),'owned-history',''))
        odds._finish(conn,{'fixture_id':str(control),'lease_token':'owned-history'},'NO_DATA',odds._settings(ENV,None),previous,observed=True)
        due={fid:conn.execute('SELECT next_due_at FROM '+odds.STATE_TABLE+' WHERE fixture_id=?',(fid,)).fetchone()[0] for fid in exposed}
        assert all(odds._parse_stamp(stamp)<=at for stamp in due.values())
        before_targets=sorted(odds._forecast_quote_targets(conn,at))
    before=len(p['odds_attempts'])
    result=odds.refresh_api_football_odds_if_due(str(p['db']),env=ENV,transport=p['simulated_odds'])
    attempted={item['fixture_id'] for item in p['odds_attempts'][before:]}
    (tmp_path/'exposed-renewal-turn.json').write_text(json.dumps({
        'owned_only':True,'previously_exposed':sorted(exposed),'due_at':due,
        'forecast_priority_hints':before_targets,'attempted':sorted(attempted),
        'external_calls':result['external_calls'],'same_two_call_limit':result['external_calls']<=2,
        'production_cause_established':False,
    },indent=2),encoding='utf-8')
    assert result['external_calls']==len(attempted)==2
    assert attempted & exposed, {'attempted':attempted,'exposed_due':exposed,'priority_hints':before_targets}
    assert attempted-exposed, 'Keep the other existing discovery/ordinary turn too'
    refreshed=store.read_provider_service(str(p['db']),p['identities']['elite']['id'],now=at)
    renewed=[item for item in refreshed['provider_opportunities']
             if item['forecast']['fixture_id'] in attempted & exposed and item['quotes']]
    assert renewed
    for item in renewed:
        assert all(leg['market']==item['forecast']['market'] and leg['selection']==item['forecast']['selection']
                   and prediction.clock(leg['observed_at'])==at for leg in item['quotes'])


def test_forecast_quotes_are_actionable_in_the_current_customer_journey(customer_cohort,tmp_path):
    p=customer_cohort;a=p['a'];db=p['db'];clients=p['clients'];fids=p['fids']
    rendered=[]
    def capture(sender,template,context,**kwargs):
        rendered.append((template.name,context))
    template_rendered.connect(capture,a.app,weak=False)
    try:
        a.invalidate_v934_realtime_cache('v934:sports:')
        c=clients['elite']
        home=c.get('/',follow_redirects=True);assert home.status_code==200
        home_template=rendered[-1][0]
        picks=c.get('/picks');assert picks.status_code==200
        data=rendered[-1][1]['data']
        forecasts=data.get('provider_predictions') or []
        assert {f['fixture_id'] for f in forecasts}==set(map(str,fids))
        page=c.get('/combinadas?q=Owned+HTTP');assert page.status_code==200
        center=rendered[-1][1]['center']
        choices=[leg for match in center['catalogue']['matches'] for group in match['groups'] for leg in group['choices']]
        offered={(leg['match_id'],leg['market'],leg['selection']):leg for leg in choices if leg['eligible']}
        for f in forecasts:
            leg=offered[f['match_id'],f['market'],f['selection']]
            assert leg['odds'] and leg['observed_at'] and leg['bookmaker']
        assert center['capabilities']['can_suggest'] is True
        assert center['candidates']==[]  # No editorial approval is created.
        gaps={
            'forecast_current_offers':len(data.get('provider_opportunities') or [])>=3,
            'two_current_forecast_proposals':len(center.get('provider_proposals') or [])>=2,
        }
        assert all(gaps.values()), {
            'owned_home_template':home_template,'forecast_count':len(forecasts),
            'same_fixture_market_selection_quotes':3,'eligible_choices':len(offered),
            'editorial_approved_count':len(center['candidates']),'missing':gaps,
        }
        empty=c.get('/picks?q=No-owned-fixture-has-this-name');assert empty.status_code==200
        empty_body=empty.get_data(as_text=True)
        assert 'No hay predicciones del proveedor disponibles para esta consulta' in empty_body
        assert '<details class="v933-panel"><summary>Pronósticos editoriales SHARK' in empty_body
        scope='Owned scope & "review"'
        scoped=c.get('/picks',query_string={'league':scope});assert scoped.status_code==200
        assert rendered[-1][1]['data']['provider_league']==scope
        filter_form=next(f for f in Forms(scoped.get_data(as_text=True)).forms
                         if 'data-provider-service-form' in f['attrs'])
        assert fields(filter_form)['league']==scope  # Native submit and existing poller must retain this scope.
        for item in data['provider_opportunities']:
            assert item['quotes'] and all(leg['market']==item['forecast']['market'] and
                leg['selection']==item['forecast']['selection'] for leg in item['quotes'])
            assert item['quotes'][0]['handoff_url'] in picks.get_data(as_text=True).replace('&amp;','&')
            leg=item['quotes'][0]
            handoff=c.get(leg['handoff_url']);assert handoff.status_code==200
            assert rendered[-1][1]['form_state']['selected']==[leg['id']]
        calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
        drafts=[];pending=[]
        for proposal in center['provider_proposals'][:2]:
            response=c.get(proposal['handoff_url']);assert response.status_code==200
            ctx=rendered[-1][1];assert set(ctx['form_state']['selected'])=={leg['id'] for leg in proposal['legs']}
            manual=Forms(response.get_data(as_text=True)).manual()
            values={**fields(manual),'pick_ids':ctx['form_state']['selected']}
            response=c.post(manual['attrs']['action'],data=values);assert response.status_code==200
            preview=rendered[-1][1]['preview'];assert preview and preview['probability'] is None
            assert [(l['match_id'],l['market'],l['selection'],l['odds'],l['observed_at']) for l in preview['legs']]==[
                (l['match_id'],l['market'],l['selection'],l['odds'],l['observed_at']) for l in proposal['legs']]
            save=Forms(response.get_data(as_text=True)).save();saved_values=fields(save)
            response=c.post(save['attrs']['action'],data=saved_values);assert response.status_code==303
            saved=store.read_center(str(db),p['identities']['elite']['id'],now=p['current'][0])['saved']
            draft=next(d for d in saved if d['id'] not in {d['id'] for d in drafts});drafts.append(draft)
            assert draft['payload']==preview
            response=c.get('/combinadas?borrador='+draft['id']);assert response.status_code==200
            review=rendered[-1][1]['review'];assert review['can_prepare'] and review['changed_count']==review['blocked_count']==0
            assert clients['other'].get('/api/client/combinadas/'+draft['id']+'/review').status_code==404
            # A fresh preview, not a replayed successful save, exercises revision validation.
            response=c.post(manual['attrs']['action'],data=values);assert response.status_code==200
            pending.append(fields(Forms(response.get_data(as_text=True)).save()))
        assert len(drafts)==2 and len({d['id'] for d in drafts})==2
        def originals():
            with sqlite3.connect(db) as conn:
                return dict(conn.execute('SELECT id,payload_json FROM client_combi_drafts WHERE user_id=?',(p['identities']['elite']['id'],)))
        original=originals()
        for plan in ('pro','free'):
            response=clients[plan].get('/api/client/combinadas?view=provider')
            assert response.status_code==(200 if plan=='pro' else 403)
            if plan=='pro':assert 'data-provider-match' in response.get_json()['html'] and 'data-provider-proposal=' not in response.get_json()['html']
        response=c.get('/api/client/combinadas?view=provider');assert response.status_code==200
        assert response.get_json()['external_calls']==0 and response.headers['Cache-Control']=='private, no-store'
        assert (len(p['odds_attempts']),len(p['prediction_attempts']))==calls
        # A later natural producer simulation keeps its normal due/lease admission.
        with sqlite3.connect(db) as conn:
            due=min(datetime.fromisoformat(r[0]) for r in conn.execute('SELECT next_due_at FROM '+odds.STATE_TABLE+' WHERE fixture_id IN (?,?,?)',tuple(map(str,fids))))
        p['current'][0]=due+timedelta(seconds=1);p['changed'][0]=True
        renewed=odds.refresh_api_football_odds_if_due(str(db),env=ENV,transport=p['simulated_odds'])
        assert 1<=renewed['external_calls']<=2
        stale=c.get(center['provider_proposals'][-1]['handoff_url']);assert stale.status_code==200
        assert rendered[-1][1]['form_state']['selected']==[]
        assert any(c.post('/api/client/combinadas/save',json=values).status_code==409 for values in pending)
        assert originals()==original
        p['current'][0]+=timedelta(hours=4)
        response=c.get('/api/client/combinadas?view=provider');assert response.status_code==200
        assert 'data-provider-valid-until=' not in response.get_json()['html']
        for draft in drafts:
            response=c.get('/api/client/combinadas/'+draft['id']+'/review')
            assert response.status_code==200 and response.get_json()['review']['can_prepare'] is False
        assert originals()==original
        (tmp_path/'jornada-http-result.json').write_text(json.dumps({'scope':'OWNED actual App only',
            'fixtures':list(map(str,fids)),'drafts':[d['id'] for d in drafts],'originals_preserved':True,
            'provider_network_calls':0,'editorial_approvals_created':0,'production_acceptance':False}),encoding='utf-8')
    finally:
        template_rendered.disconnect(capture,a.app)


def open_owned_page(browser,p,*,width=390,height=900,javascript=True,url='/picks',
                    assets_from_app=False,brand_fault=None,delay_product_client=False,allow_preview_post=False,
                    reduced_motion='reduce',initial_script=None,native_clock=False):
    context=browser.new_context(viewport={'width':width,'height':height},
        java_script_enabled=javascript,reduced_motion=reduced_motion)
    if initial_script:
        context.add_init_script(initial_script)
    page=context.new_page();requests=[];errors=[]
    if javascript and not native_clock:
        page.clock.install(time=p['current'][0]-timedelta(seconds=1))
        page.clock.pause_at(p['current'][0])
    root=Path(__file__).resolve().parents[1]
    def handle(route):
        request=route.request;target=urlsplit(request.url)
        if target.hostname!='jornada-owned.test':
            p.setdefault('unexpected_browser_requests',[]).append((request.method,target.hostname,target.path))
            return route.abort()
        if request.method=='POST' and target.path=='/api/growth/funnel-event':
            # Existing optional base-page analytics is outside this consumer's
            # contract. Record it, but never forward any browser write to App.
            p.setdefault('stubbed_base_analytics',[]).append(target.path)
            return route.fulfill(status=204,body='')
        if allow_preview_post and request.method=='POST' and target.path=='/combinadas':
            submitted=parse_qs(request.post_data or '')
            assert submitted.get('mode')==['manual'] and submitted.get('action') in (None,['preview'])
            assert submitted.get('csrf_token') and submitted.get('pick_ids')
            p.setdefault('owned_preview_posts',[]).append(target.path)
            response=p['clients']['elite'].post(target.path,data=request.post_data,
                content_type='application/x-www-form-urlencoded')
            return route.fulfill(status=response.status_code,body=response.data,
                headers={k:v for k,v in response.headers.items() if k.lower() not in {'content-length','set-cookie'}})
        if request.method!='GET':
            p.setdefault('unexpected_browser_requests',[]).append((request.method,target.hostname,target.path))
            return route.abort()
        requests.append(target.path+('?'+target.query if target.query else ''))
        if delay_product_client and target.path=='/static/v937-product-client.js' and 'owned-reconcile' not in target.query:
            return route.fulfill(status=200,body='',content_type='application/javascript')
        if brand_fault and brand_fault['enabled'] and target.path in {
            '/static/img/approved-identity/nemesis-approved-mark-128.webp',
            '/static/img/approved-identity/nemesis-approved-mark-256.webp',
        } | ({'/static/img/app-icons/app-icon-128.png'} if brand_fault.get('fallback') else set()):
            p.setdefault('brand_fault_paths',[]).append(target.path)
            return route.fulfill(status=404,body='OWNED failed image',content_type='text/plain')
        if target.path.startswith('/static/') and not assets_from_app:
            path=(root/target.path.lstrip('/')).resolve()
            assert path.is_relative_to(root/'static')
            import mimetypes
            return route.fulfill(status=200 if path.is_file() else 404,
                body=path.read_bytes() if path.is_file() else b'',
                content_type=mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
        # Preserve this read-only consumer header: without it the actual App
        # cannot validate a browser's retained original selection on recovery.
        forwarded={key:value for key,value in request.headers.items() if key.lower()=='x-combi-selections'}
        response=p['clients']['elite'].get(target.path+('?'+target.query if target.query else ''),headers=forwarded)
        return route.fulfill(status=response.status_code,body=response.data,
            headers={k:v for k,v in response.headers.items() if k.lower() not in {'content-length','set-cookie'}})
    page.on('pageerror',lambda error:errors.append(str(error)))
    context.route('**/*',handle)
    assert page.goto('http://jornada-owned.test'+url,wait_until='networkidle').status==200
    assert not p.get('unexpected_browser_requests')
    return context,page,requests,errors


@pytest.mark.parametrize('plan', ['elite','pro','free'])
def test_authenticated_app_entry_reaches_current_provider_drafts(customer_cohort,plan,tmp_path):
    p=customer_cohort;a=p['a'];c=p['clients'][plan];rendered=[]
    def captured(sender,template,context,**kwargs):rendered.append((template.name,context))
    template_rendered.connect(captured,a.app,weak=False)
    try:
        a.invalidate_v934_realtime_cache('v934:sports:')
        calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
        response=c.get('/app');assert response.status_code==200
        assert rendered[-1][0]=='client_app_center.html'
        data=rendered[-1][1]['data'];body=response.get_data(as_text=True)
        if plan=='free':
            assert not data.get('provider_opportunities') and 'data-provider-match=' not in body
            assert (len(p['odds_attempts']),len(p['prediction_attempts']))==calls
            return
        opportunities=data.get('provider_opportunities') or []
        assert {o['forecast']['fixture_id'] for o in opportunities}==set(map(str,p['fids']))
        assert body.count('data-provider-match=')==3
        assert not data['v925_picks']['picks']  # Provider forecasts do not approve editorial SHARK.
        for item in opportunities:
            forecast=item['forecast'];leg=item['quotes'][0]
            assert leg['match_id']==forecast['match_id'] and leg['market']==forecast['market']
            assert leg['selection']==forecast['selection'] and leg['odds'] and leg['observed_at']
        if plan=='elite':
            proposals=data['provider_proposals'];assert len(proposals)>=2
            drafts=[]
            for proposal in proposals[:2]:
                response=c.get(proposal['handoff_url']);assert response.status_code==200
                ctx=rendered[-1][1]
                assert set(ctx['form_state']['selected'])=={l['id'] for l in proposal['legs']}
                manual=Forms(response.get_data(as_text=True)).manual()
                response=c.post(manual['attrs']['action'],data={**fields(manual),'pick_ids':ctx['form_state']['selected']})
                assert response.status_code==200
                preview=rendered[-1][1]['preview'];assert preview and preview['probability'] is None
                save=Forms(response.get_data(as_text=True)).save()
                response=c.post(save['attrs']['action'],data=fields(save));assert response.status_code==303
                saved=store.read_center(str(p['db']),p['identities']['elite']['id'],now=p['current'][0])['saved']
                draft=next(d for d in saved if d['id'] not in {v['id'] for v in drafts})
                assert draft['payload']==preview;drafts.append(draft)
                response=c.get('/combinadas?borrador='+draft['id']);assert response.status_code==200
                review=rendered[-1][1]['review']
                assert review['can_prepare'] and review['changed_count']==review['blocked_count']==0
                assert p['clients']['other'].get('/api/client/combinadas/'+draft['id']+'/review').status_code==404
            assert len({d['id'] for d in drafts})==2
            (tmp_path/'app-entry-current-drafts.json').write_text(json.dumps({
                'scope':'OWNED actual authenticated App only','fixtures':list(map(str,p['fids'])),
                'drafts':[d['id'] for d in drafts],'editorial_approvals':0,'production_acceptance':False}),encoding='utf-8')
        assert (len(p['odds_attempts']),len(p['prediction_attempts']))==calls
    finally:template_rendered.disconnect(captured,a.app)


def test_authenticated_app_projection_failure_is_unknown_not_empty(customer_cohort,monkeypatch):
    p=customer_cohort;reader=store.read_provider_service
    def missing_own_projection(path,user_id='',**kwargs):
        assert Path(path).resolve()==p['db']
        assert user_id==p['identities']['elite']['id']
        return reader(p['db'].parent/'owned-missing-provider-storage.sqlite',user_id,**kwargs)
    monkeypatch.setattr(store,'read_provider_service',missing_own_projection)
    calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
    response=p['clients']['elite'].get('/app')
    assert response.status_code==200
    body=response.get_data(as_text=True)
    assert 'No hemos podido confirmar la lectura actual.' in body
    assert 'No hay predicciones del proveedor disponibles para esta consulta.' not in body
    assert 'data-provider-valid-until=' not in body and 'data-provider-proposal=' not in body
    assert (len(p['odds_attempts']),len(p['prediction_attempts']))==calls


@pytest.mark.parametrize('unregistered',[False,True])
def test_canonical_brand_assets_deliver_through_cold_authenticated_app(customer_cohort,monkeypatch,unregistered):
    from io import BytesIO
    from PIL import Image
    p=customer_cohort;a=p['a'];calls=[]
    if unregistered:
        import mimetypes
        guess=mimetypes.guess_type
        def absent_registration(url,*args,**kwargs):
            return (None,None) if str(url).endswith('.webp') else guess(url,*args,**kwargs)
        monkeypatch.setattr(mimetypes,'guess_type',absent_registration)
    initialize=a.initialize_once
    def observe_init(*args,**kwargs):
        calls.append(True);return initialize(*args,**kwargs)
    monkeypatch.setattr(a,'initialize_once',observe_init)
    monkeypatch.setattr(a,'APP_INITIALIZED',False)
    monkeypatch.setattr(a,'_SEEDED_DB_PATH','')
    for path in ('/static/img/approved-identity/nemesis-approved-mark-128.webp?v=a100911afd54',
                 '/static/img/approved-identity/nemesis-approved-mark-256.webp?v=0bc771212eb6',
                 '/static/img/app-icons/app-icon-128.png'):
        response=p['clients']['elite'].get(path)
        assert response.status_code==200
        with Image.open(BytesIO(response.data)) as image:
            assert image.width>0 and image.height>0;image.verify()
        assert response.mimetype in {'image/webp','image/png'}
        head=p['clients']['elite'].head(path)
        assert head.status_code==200 and head.mimetype==response.mimetype and not head.data
    assert calls==[]  # Cold fixed assets cannot own initialization/catalogue work.


def _assert_canonical_brand_recovery(browser,customer_cohort,tmp_path,timing):
    from playwright.sync_api import expect
    p=customer_cohort;fault={'enabled':timing!='late','fallback':timing=='all_failed'}
    # Delivery is exercised through the real App, not a direct-disk image proxy.
    for path in ('/static/img/approved-identity/nemesis-approved-mark-128.webp?v=a100911afd54',
                 '/static/img/approved-identity/nemesis-approved-mark-256.webp?v=0bc771212eb6'):
        response=p['clients']['elite'].get(path)
        assert response.status_code==200 and response.mimetype=='image/webp'
        assert response.data[:4]==b'RIFF' and response.data[8:12]==b'WEBP'
    context,page,requests,errors=open_owned_page(browser,p,width=1345,height=537,url='/app',
        assets_from_app=True,brand_fault=fault,delay_product_client=timing!='late')
    try:
        images=page.locator('.ns-brand-mark img,[data-ns-assistant-open] img')
        # Header and rail share the approved macro; the launcher is the third
        # instance. Keep the hidden responsive instance in the error exercise.
        assert images.count()==3
        if timing!='late':
            page.wait_for_function("[...document.querySelectorAll('.ns-brand-mark img,[data-ns-assistant-open] img')].every(i=>i.complete&&i.naturalWidth===0)")
            page.add_script_tag(url='http://jornada-owned.test/static/v937-product-client.js?owned-reconcile=1')
        else:
            assert images.evaluate_all('(images)=>images.every(i=>i.complete&&i.naturalWidth>0)')
            fault['enabled']=True
            images.evaluate_all("images=>images.forEach(i=>{i.removeAttribute('srcset');i.src+='&owned-fault=late'})")
        for index in range(images.count()):
            try:
                if timing=='all_failed':expect(images.nth(index)).to_have_attribute('data-brand-state','unavailable',timeout=3000)
                else:expect(images.nth(index)).not_to_have_js_property('naturalWidth',0,timeout=3000)
            except AssertionError:pass  # Preserve the failed state's actual receipt below.
        state=images.evaluate_all("images=>images.map(i=>({complete:i.complete,width:i.naturalWidth,hidden:i.hidden,src:i.currentSrc}))")
        (tmp_path/('brand-'+timing+'.json')).write_text(json.dumps(state),encoding='utf-8')
        page.screenshot(path=str(tmp_path/('app-brand-'+timing+'.png')))
        if timing=='all_failed':
            assert all(i['complete'] and i['width']==0 and i['hidden'] for i in state),state
            for index in range(images.count()):expect(images.nth(index)).not_to_be_visible()
            assert page.locator('[data-brand-fallback-label]:visible').count()==2
        else:
            assert all(i['complete'] and i['width']>0 and not i['hidden'] for i in state),state
            assert all('/static/img/app-icons/' in i['src'] for i in state),state
            expect(page.locator('[data-brand-fallback-label]:visible')).to_have_count(0)
        wordmark=page.locator('.ns-brand-name:visible').first
        assert wordmark.is_visible() and wordmark.inner_text()=='NeMeSiS'
        launcher=page.locator('[data-ns-assistant-open]')
        assert launcher.get_attribute('href')=='/shark' and launcher.get_attribute('aria-label')
        if timing=='all_failed':
            label=launcher.locator('[data-brand-fallback-label]')
            assert label.inner_text()=='SHARK'
            assert label.evaluate('e=>{const r=e.getBoundingClientRect(),p=e.parentElement.getBoundingClientRect();return r.x>=p.x&&r.right<=p.right&&r.y>=p.y&&r.bottom<=p.bottom&&r.height<24;}')
        launcher.focus();assert launcher.evaluate('e=>e===document.activeElement')
        assert not errors and not p.get('unexpected_browser_requests')
    finally:context.close()


@pytest.mark.parametrize('timing',['early','late'])
def test_canonical_brand_recovers_failed_images_in_real_app(browser,customer_cohort,tmp_path,timing):
    _assert_canonical_brand_recovery(browser,customer_cohort,tmp_path,timing)


@pytest.mark.parametrize('width,height',[(390,700),(1345,537)])
@pytest.mark.parametrize('empty',[False,True])
@pytest.mark.parametrize('javascript',[False,True])
@pytest.mark.parametrize('customer_cohort',[{'same_day':True,'long_names':True}],indirect=True)
def test_authenticated_app_short_viewport_keeps_first_action_usable(browser,customer_cohort,tmp_path,width,height,empty,javascript):
    p=customer_cohort
    url='/app'+('?q=No-owned-fixture-has-this-name' if empty else '')
    context,page,requests,errors=open_owned_page(browser,p,width=width,height=height,javascript=javascript,url=url,assets_from_app=True)
    try:
        assert page.evaluate('scrollY')==0
        page.screenshot(path=str(tmp_path/f'app-observed-{width}-{height}-{empty}-{javascript}.png'),full_page=True)
        geometry=page.locator('[data-home-featured] .v933-match-card-actions a').first.bounding_box()
        (tmp_path/'app-first-action-before.json').write_text(json.dumps({'width':width,'height':height,
            'empty':empty,'javascript':javascript,'featuredAction':geometry,
            'featuredBox':page.locator('[data-home-featured]').bounding_box(),
            'editorialBox':page.locator('.ns16-featured-pick').bounding_box()}),encoding='utf-8')
        assert page.locator('[data-combi-view=provider]').count()==1
        if empty:
            assert page.get_by_text('No hay predicciones del proveedor disponibles para esta consulta.',exact=False).is_visible()
            assert page.locator('[data-provider-valid-until]').count()==0
            action=page.locator('[data-home-featured] .v933-match-card-actions a').first
        else:
            assert page.locator('[data-provider-match]').count()==3
            if width == 1345:
                jump = page.locator('.ns-jornada-jump')
                assert jump.is_visible()
                title = page.locator('#jornada-provider-title').bounding_box()
                filters = page.locator('.ns-jornada-filter-panel > summary').bounding_box()
                link = jump.bounding_box()
                assert title['x'] + title['width'] <= filters['x']
                assert filters['x'] + filters['width'] <= link['x']
                assert abs(filters['y'] - link['y']) < 10
                for target in (jump, page.locator('.ns-jornada-filter-panel > summary')):
                    assert target.evaluate('e=>{const r=e.getBoundingClientRect();return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}')
            action=page.locator('[data-provider-match] [data-provider-valid-until]').first
        rect=action.bounding_box();assert rect
        bottom=page.locator('.v933-mobile-bottom-nav')
        usable=bottom.evaluate('e=>e.getBoundingClientRect().top') if bottom.is_visible() else height
        assert rect['y']+rect['height']<usable,(rect,usable)
        assert action.evaluate('e=>e.contains(document.elementFromPoint(e.getBoundingClientRect().x+e.getBoundingClientRect().width/2,e.getBoundingClientRect().y+e.getBoundingClientRect().height/2))')
        assert action.evaluate('''e=>{const r=e.getBoundingClientRect();return [
            [r.x+4,r.y+r.height/2],[r.right-4,r.y+r.height/2],
            [r.x+r.width/2,r.y+4],[r.x+r.width/2,r.bottom-4]
        ].every(([x,y])=>e.contains(document.elementFromPoint(x,y)));}''')
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        page.screenshot(path=str(tmp_path/f'app-{width}-{height}-{empty}-{javascript}.png'),full_page=True)
        if width == 1345 and javascript and not empty:
            # Wider fallback fonts wrap both team names on shallow desktops.
            page.add_style_tag(content='body.ns-app * {font-family: Verdana !important}')
            wide = action.bounding_box()
            assert wide and wide['y'] + wide['height'] < usable
            assert action.evaluate('e=>{const r=e.getBoundingClientRect();return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}')
            status = page.locator('.ns-jornada > [data-combi-refresh-status]').bounding_box()
            title = page.locator('#jornada-provider-title').bounding_box()
            summary = page.locator('.ns-jornada-filter-panel > summary')
            assert title['x'] + title['width'] <= status['x']
            assert status['x'] + status['width'] <= summary.bounding_box()['x']
            assert summary.bounding_box()['x'] + summary.bounding_box()['width'] <= jump.bounding_box()['x']
            assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
            page.screenshot(path=str(tmp_path/'app-wide-font.png'))
        expected=urlsplit(action.get_attribute('href')).path
        assert expected in {'/combinadas',*{'/match/af-'+str(fid) for fid in p['fids']}}
        action.focus();assert action.evaluate('e=>e===document.activeElement')
        with page.expect_navigation(wait_until='networkidle'):page.keyboard.press('Enter')
        assert urlsplit(page.url).path==expected
        assert not p.get('unexpected_browser_requests') and not errors
    finally:context.close()


def test_composed_quote_view_retains_vetoes_and_bounds_transfer(customer_cohort):
    p=customer_cohort;at=p['current'][0];mid='af-'+str(p['fids'][0])
    with closing(sqlite3.connect(p['db'])) as conn:
        conn.row_factory=sqlite3.Row;conn.execute('BEGIN')
        user=store.actor(conn,p['identities']['elite']['id'],at)
        baseline=store._provider_service(conn,user,at)
        assert len(baseline['provider_proposals'])==2
        for case in ('closed','missing_original','old_original','foreign_id','other_market','wide_payload'):
            conn.execute('SAVEPOINT own_projection')
            for row in conn.execute('SELECT * FROM odds_snapshots WHERE match_id=?',(mid,)).fetchall():
                body=json.loads(row['payload_json'])
                if case=='closed':body['market_closed']=True
                if case in ('missing_original','old_original'):
                    stamp=None if case=='missing_original' else (at-timedelta(hours=4)).isoformat()
                    body['odds_updated_at']=body['last_update']=stamp
                if case=='wide_payload':body['unused']='x'*2000001
                conn.execute('UPDATE odds_snapshots SET payload_json=? WHERE id=?',(json.dumps(body),row['id']))
            if case=='foreign_id':conn.execute('UPDATE odds_snapshots SET external_id=? WHERE match_id=?',('9999999999',mid))
            if case=='other_market':conn.execute("DELETE FROM odds_snapshots WHERE match_id=? AND market='double_chance'",(mid,))
            changes=conn.total_changes
            service=store._provider_service(conn,user,at)
            assert conn.in_transaction and conn.total_changes==changes
            item=next(i for i in service['provider_opportunities'] if i['forecast']['match_id']==mid)
            assert item['quotes']==[],case
            if case=='wide_payload':
                assert service['provider_read_state']=='READ_LIMIT' and not service['provider_proposals']
            else:
                assert any(i['quotes'] for i in service['provider_opportunities'] if i['forecast']['match_id']!=mid)
            conn.execute('ROLLBACK TO own_projection');conn.execute('RELEASE own_projection')
        # Criteria remain scoped and do not silently substitute another fixture.
        service=store._provider_service(conn,user,at,filters={'q':'Home 2'})
        assert [f['fixture_id'] for f in service['provider_predictions']]==[str(p['fids'][2])]
        assert service['provider_proposals']==[]
        service=store._provider_service(conn,user,at,filters={'date_mode':'today'})
        assert not service['provider_predictions']
        conn.execute('SAVEPOINT own_quote_failure')
        conn.execute('ALTER TABLE odds_snapshots RENAME COLUMN created_at TO own_missing_created_at')
        service=store._provider_service(conn,user,at)
        assert service['provider_read_state']=='READ_UNAVAILABLE'
        assert len(service['provider_predictions'])==3
        assert len(service['provider_opportunities'])==3
        with p['a'].app.test_request_context('/picks'):
            html=p['a'].app.jinja_env.get_template('components/provider_opportunities.html').render(service=service)
        assert 'No hemos podido confirmar la lectura actual' in html
        assert html.count('data-provider-match=')==3 and 'data-provider-valid-until=' not in html
        conn.execute('ROLLBACK TO own_quote_failure');conn.execute('RELEASE own_quote_failure')
        conn.rollback()


@pytest.mark.parametrize('width',[320,360,390,768,1440])
def test_jornada_first_action_without_javascript(browser,customer_cohort,tmp_path,width):
    p=customer_cohort;context,page,requests,errors=open_owned_page(browser,p,width=width,javascript=False)
    try:
        assert page.locator('[data-provider-match]').count()==3
        assert page.locator('[data-provider-proposal]').count()==2
        action=page.locator('[data-provider-match] a[data-provider-valid-until]').first
        first_title=page.locator('[data-provider-match] h3').first
        bottom=page.locator('.v933-mobile-bottom-nav')
        usable=bottom.bounding_box()['y'] if bottom.is_visible() else 900
        assert first_title.bounding_box()['y']+first_title.bounding_box()['height']<usable
        assert action.bounding_box()['y']+action.bounding_box()['height']<usable
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        assert len({page.locator('[data-provider-match]').nth(i).get_attribute('data-provider-match') for i in range(3)})==3
        page.screenshot(path=str(tmp_path/('jornada-'+str(width)+'-nojs.png')),full_page=True)
        action.focus();assert action.evaluate('(e)=>e===document.activeElement')
        with page.expect_navigation(wait_until='networkidle'):
            page.keyboard.press('Enter')
        assert urlsplit(page.url).path=='/combinadas'
        assert page.locator('#combi-manual-builder input[name=pick_ids]:checked').count()==1
        assert page.goto('http://jornada-owned.test/picks?q=No-owned-fixture-has-this-name',wait_until='networkidle').status==200
        assert page.get_by_text('No hay predicciones del proveedor disponibles para esta consulta.',exact=False).is_visible()
        assert not page.locator('[data-pick-readiness]').is_visible()
        status=page.get_by_text('Pronósticos editoriales SHARK · estado de esta consulta',exact=True)
        status.focus();page.keyboard.press('Enter')
        assert page.locator('[data-pick-readiness]').is_visible()
        assert not p.get('unexpected_browser_requests')
        assert not errors
    finally:context.close()


def test_existing_controller_refreshes_provider_view_and_expiry_without_replacing_drafts(browser,customer_cohort):
    p=customer_cohort
    with closing(sqlite3.connect(p['db'])) as conn:
        league=conn.execute('SELECT competition_name FROM matches WHERE id=?',('af-'+str(p['fids'][0]),)).fetchone()[0]
    context,page,requests,errors=open_owned_page(browser,p,url='/picks?'+urlencode({'q':'Owned HTTP','league':league}))
    try:
        from playwright.sync_api import expect
        root=page.locator('[data-combi-view=provider]')
        expect(root).to_have_attribute('data-combi-refresh-started','true')
        basis=page.locator('[data-provider-original-advice]').first
        basis.locator('summary').click();basis.locator('summary').focus()
        before_calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
        p['current'][0]+=timedelta(minutes=5)
        page.clock.run_for(300001)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('Pronósticos y cuotas actualizados')
        assert page.locator('[data-provider-original-advice]').first.get_attribute('open') is not None
        assert page.locator('[data-provider-original-advice] summary').first.evaluate('(e)=>e===document.activeElement')
        assert sum('view=provider' in request for request in requests)==1
        refresh=next(request for request in requests if 'view=provider' in request)
        assert parse_qs(urlsplit(refresh).query)['league']==[league]
        assert parse_qs(urlsplit(refresh).query)['q']==['Owned HTTP']
        assert (len(p['odds_attempts']),len(p['prediction_attempts']))==before_calls
        p['current'][0]+=timedelta(hours=4)
        page.clock.fast_forward(4*3600000)
        expect(page.locator('[data-provider-valid-until][href]')).to_have_count(0)
        assert not p.get('unexpected_browser_requests')
        assert not errors
    finally:context.close()


# Keep the established viewport scenarios on their original own dates. Extra
# lifecycle controls run afterwards, without moving the simulated clock back.
@pytest.mark.parametrize('customer_cohort',[{'same_day':True,'long_names':True}],indirect=True)
def test_authenticated_app_owns_current_agenda_before_viewport_measurement(customer_cohort):
    p=customer_cohort;rendered=[];a=p['a']
    def capture(sender,template,context,**kwargs):rendered.append(context)
    template_rendered.connect(capture,a.app,weak=False)
    try:
        response=p['clients']['elite'].get('/app')
        assert response.status_code==200
        data=rendered[-1]['data']
        assert data['home_matchday']['today']['total']==3
        assert 'data-home-featured' in response.get_data(as_text=True)
        assert len(data['provider_proposals'])==2
    finally:template_rendered.disconnect(capture,a.app)


def test_canonical_brand_all_formats_failure_keeps_named_links(browser,customer_cohort,tmp_path):
    _assert_canonical_brand_recovery(browser,customer_cohort,tmp_path,'all_failed')




class _SurfaceScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []
        self.consumer = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if 'data-v934-realtime' in values or 'data-v934-admin-action' in values:
            self.consumer = True
        if tag == 'script' and values.get('src'):
            self.sources.append(urlsplit(values['src']))


def test_realtime_updater_loads_only_where_needed_on_client_journey(customer_cohort):
    p = customer_cohort
    a = p['a']
    clients = dict(p['clients'], anonymous=a.app.test_client())
    start = len(p['odds_attempts']), len(p['prediction_attempts'])
    version = a.realtime_script_version()
    failures = []
    for role, paths in [
        ('anonymous', ('/', '/picks', '/combinadas')),
        ('free', ('/', '/app', '/picks', '/combinadas')),
        ('pro', ('/app', '/picks', '/combinadas', '/combis', '/mi-app', '/directo', '/calendario')),
        ('elite', ('/app', '/picks', '/combinadas', '/inicio', '/panel-cliente', '/live')),
    ]:
        for path in paths:
            response = clients[role].get(path)
            assert response.status_code == 200, (role, path, response.status_code)
            page = _SurfaceScripts()
            page.feed(response.get_data(as_text=True))
            page.close()
            urls = [s for s in page.sources if s.path == '/static/v934-realtime.js']
            live = path in ('/directo', '/live')
            keep = live or path == '/calendario'
            assert page.consumer is live, (role, path)
            if len(urls) != int(keep):
                failures.append((role, path, len(urls)))
            if keep and urls:
                assert parse_qs(urls[0].query) == ({'v': [version]} if version else {})
            if path in ('/combinadas', '/combis'):
                assert sum(s.path == '/static/combinadas.js' for s in page.sources) == 1
            assert any(s.path == '/static/platform-motion.js' for s in page.sources)
    assert start == (len(p['odds_attempts']), len(p['prediction_attempts']))
    assert not failures, failures


@pytest.mark.parametrize("width,height", [(390,844), (1366,768)])
def test_fixture_early_provider_and_one_editorial_state(browser,customer_cohort,width,height):
    p=customer_cohort
    url='/match/af-'+str(p['fids'][0])
    before=(len(p['odds_attempts']),len(p['prediction_attempts']))
    context,page,requests,errors=open_owned_page(browser,p,url=url,width=width,height=height,
                                                assets_from_app=True,javascript=False)
    try:
        panel=page.locator('[data-api-football-prediction]')
        assert panel.count()==1
        box=panel.bounding_box()
        editorial=page.locator('#match-section-pick')
        print('OWNED_FIXTURE', width, box, editorial.inner_text()[:250])
        assert box['y']<height and box['y']<page.locator('[data-match-component=StatsPanel]').bounding_box()['y']
        assert 'API-Football' in panel.inner_text() and 'editorial' in editorial.locator('h2').inner_text()
        assert 'SHARK' in page.locator('#match-section-shark h2').inner_text()
        assert editorial.inner_text().count('No hay pronóstico publicado') == 1
        assert 'Owned synthetic HTTP acceptance' in panel.text_content()
        assert page.locator('body').inner_text().count('No hay pronóstico publicado')<=1
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()
    assert before==(len(p['odds_attempts']),len(p['prediction_attempts']))


@pytest.mark.parametrize('customer_cohort',[{'same_day':True},{}],indirect=True)
def test_current_quote_loses_highlight_and_action_on_its_boundary(browser,customer_cohort):
    p=customer_cohort
    ctx,page,requests,errors=open_owned_page(browser,p,url='/picks',assets_from_app=True,width=390,height=844)
    try:
        box=page.locator('.ns-jornada-quote').first
        link=box.locator('a')
        assert link.get_attribute('href')
        until=datetime.fromisoformat(link.get_attribute('data-provider-valid-until'))
        start=datetime.fromisoformat(box.locator('xpath=ancestor::article[1]').locator('header time').get_attribute('datetime'))
        original=box.locator('time').get_attribute('datetime')
        color=box.locator('strong').evaluate('(e)=>getComputedStyle(e).color')
        before=list(requests)
        page.clock.set_system_time(until-timedelta(seconds=2))
        page.clock.run_for(1000)
        assert link.get_attribute('href')
        page.clock.run_for(1001)
        assert link.get_attribute('href') is None and link.get_attribute('aria-disabled')=='true'
        after=box.locator('strong').evaluate('(e)=>getComputedStyle(e).color')
        print('OWNED_BOUNDARY',until==start,color,after,link.inner_text())
        assert color!=after
        assert ('inicio' if until==start else 'vencida') in link.inner_text().lower()
        assert box.locator('time').get_attribute('datetime')==original
        assert not link.evaluate('(e)=>e.classList.contains("is-primary")')
        assert requests==before and not errors
    finally:
        ctx.close()
