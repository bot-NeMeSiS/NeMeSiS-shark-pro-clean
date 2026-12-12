"""One finite actual-App HTTP acceptance; only disposable SQLite and fake transport."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
import pytest
from pathlib import Path
import secrets
import sqlite3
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
from browser_http_server import owned_http_server
from test_combi_routes_and_browser import browser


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
def customer_cohort(app_module, monkeypatch):
    a=app_module; db=Path(a.DB_PATH).resolve()
    assert a.local_safe_mode_enabled() and db.is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    # Keep the original App/blueprint database binding. No DB, route, actor or auth rebinding.
    a.seed_core(); live.ensure_live_tracker_schema(str(db))
    # A finite own-day scenario at midday keeps the real daily pacing gate
    # meaningful. Near UTC midnight its original60/day allocation legitimately
    # releases too few slots for this three-fixture acceptance cohort. No
    # budget, due/lease, pacing function or physical-call guard is overridden.
    final_at=datetime.now(timezone.utc).replace(hour=12,minute=0,second=0,microsecond=0)
    current=[final_at-timedelta(minutes=10)]
    native=datetime
    class ClockMeta(type):
        def __instancecheck__(cls,value):return isinstance(value,native)
    class OwnedClock(native,metaclass=ClockMeta):
        @classmethod
        def now(cls,tz=None):return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
    monkeypatch.setattr(deep,'datetime',OwnedClock)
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
            row['fixture'].update(date=(final_at+timedelta(days=1,minutes=index)).isoformat(),status={'short':'NS','elapsed':None})
            row['goals']={'home':None,'away':None}
            row['teams']['home'].update(id=8000+index*2,name='Owned HTTP Home '+str(index))
            row['teams']['away'].update(id=8001+index*2,name='Owned HTTP Away '+str(index))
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
        assert enriched['metrics']['predictions_inserted']==1 and enriched['metrics']['external_calls']<=7
        quoted=odds.refresh_api_football_odds_if_due(str(db),env=ENV,transport=simulated_odds)
        assert quoted['external_calls']<=2
        rounds.append({'at':current[0].isoformat(),'roles':roles,'forecast':enriched['capabilities']['predictions'],
                       'odds_calls':quoted['external_calls'],'captures':quoted['snapshots_inserted']})
    clients={name:_login(a,{'client':user},password,'client') for name,user in identities.items()}
    yield dict(a=a,db=db,current=current,final_at=final_at,fids=fids,clients=clients,
               identities=identities,changed=changed,simulated_odds=simulated_odds,
               odds_attempts=odds_attempts,prediction_attempts=prediction_attempts)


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


def open_owned_page(browser,p,*,width=390,javascript=True,url='/picks'):
    context=browser.new_context(viewport={'width':width,'height':900},
        java_script_enabled=javascript,reduced_motion='reduce')
    page=context.new_page();requests=[];errors=[]
    if javascript:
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
        if request.method!='GET':
            p.setdefault('unexpected_browser_requests',[]).append((request.method,target.hostname,target.path))
            return route.abort()
        requests.append(target.path+('?'+target.query if target.query else ''))
        if target.path.startswith('/static/'):
            path=(root/target.path.lstrip('/')).resolve()
            assert path.is_relative_to(root/'static')
            import mimetypes
            return route.fulfill(status=200 if path.is_file() else 404,
                body=path.read_bytes() if path.is_file() else b'',
                content_type=mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
        response=p['clients']['elite'].get(target.path+('?'+target.query if target.query else ''))
        return route.fulfill(status=response.status_code,body=response.data,
            headers={k:v for k,v in response.headers.items() if k.lower() not in {'content-length','set-cookie'}})
    page.on('pageerror',lambda error:errors.append(str(error)))
    context.route('**/*',handle)
    assert page.goto('http://jornada-owned.test'+url,wait_until='networkidle').status==200
    assert not p.get('unexpected_browser_requests')
    return context,page,requests,errors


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

