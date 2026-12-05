"""Owned actual-App Combinadas compact view; browse-only local form, no provider or production."""
import sys,json,secrets,sqlite3,re
from datetime import datetime,timedelta,timezone
from pathlib import Path
import pytest
from engines import client_combi_store as store
from engines.api_football_odds_engine import _persist_fixture
from browser_http_server import owned_http_server
from test_combi_routes_and_browser import browser

_loaded=sys.modules.get('app')
pytestmark=pytest.mark.skipif(not(_loaded and _loaded.local_safe_mode_enabled()),reason='Requires original LOCAL SAFE supervisor')


@pytest.fixture
def compact_cohort(app_module,monkeypatch):
    a=app_module
    assert a.local_safe_mode_enabled() and Path(a.DB_PATH).resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    c=a.app.test_client();assert c.get('/combinadas').status_code==200
    fixed=datetime.fromisoformat('2026-12-01T22:54:58+00:00')
    prefix='QACompactb2a577e292'
    users={plan:prefix+'-'+plan for plan in ('FREE','PRO','ELITE','ADMIN')}
    user=users['ELITE'];ids=[]
    read=store.read_center;clock={'now':fixed}
    from engines import madrid_time_engine
    monkeypatch.setattr(madrid_time_engine,'madrid_now',lambda:clock['now'].astimezone(madrid_time_engine.MADRID_TZ))
    monkeypatch.setattr(store,'read_center',lambda *args,**kwargs:read(*args,**{**kwargs,'now':clock['now']}))
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.row_factory=sqlite3.Row
        for plan,user_id in users.items():
            conn.execute('INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES(?,?,?,?,?,?)',
                (user_id,user_id+'@example.invalid','unused-owned-session',plan,plan,fixed.isoformat()))
        for i in range(8):
            fid=str(910000001+i);mid=prefix+'-'+str(i);ids.append(mid)
            kickoff=fixed+timedelta(days=1,minutes=i)
            home=prefix+' Local '+str(i);away=prefix+' Away '+str(i)
            raw={'fixture':{'id':int(fid),'date':kickoff.isoformat(),'status':{'short':'NS','elapsed':None}},
                'league':{'id':39,'name':'Premier League','country':'England','season':2026},
                'teams':{'home':{'id':50000+i,'name':home},'away':{'id':60000+i,'name':away}},'goals':{'home':None,'away':None}}
            conn.execute('INSERT INTO matches(id,external_id,sport_key,match_date,kickoff_iso,home_team,away_team,home_team_id,away_team_id,status,competition_name,competition_id,country,source,raw_json,updated_at,last_synced_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (mid,fid,'soccer',kickoff.date().isoformat(),kickoff.isoformat(),home,away,str(50000+i),str(60000+i),'NS','Premier League','39','England','api_football_live',json.dumps(raw),fixed.isoformat(),fixed.isoformat()))
            match=dict(conn.execute('SELECT * FROM matches WHERE id=?',(mid,)).fetchone());match['fixture_id']=fid
            response={'fixture':{'id':int(fid)},'update':(fixed-timedelta(hours=4)).isoformat(),'bookmakers':[
                {'id':900+j,'name':'Owned book '+str(j),'bets':[{'id':1,'name':'Match Winner','values':[
                    {'value':'Home','odd':'1.80'},{'value':'Draw','odd':'3.10'},{'value':'Away','odd':'4.20'}]}]} for j in range(8)]}
            assert _persist_fixture(conn,match,response,fixed)['inserted']==8
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute('INSERT INTO picks(id,match_id,home_team,away_team,market,selection,odds,bookmaker,status,membership_required,source,reasoning,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (prefix+'-private-draft',ids[0],prefix+' Local 0',prefix+' Away 0','1x2','1','1.80','Owned book 0','draft','ELITE','API-Football','OWNED_PRIVATE_COMPACT_CANARY',fixed.isoformat()))
    with c.session_transaction() as sess:
        sess.update(user_id=user,user_role='ELITE',membership='ELITE',user_membership='ELITE')
    cookie_name=a.app.config.get('SESSION_COOKIE_NAME','session');cookie=c.get_cookie(cookie_name)
    try:
        with owned_http_server(a.app) as server:
            yield dict(a=a,base=f'http://127.0.0.1:{server.server_port}',query=prefix,ids=ids,
                cookie_name=cookie_name,cookie=cookie.value,fixed=fixed.isoformat(),users=users,user=user,clock=clock)
    finally:
        with sqlite3.connect(a.DB_PATH) as conn:
            conn.executemany('DELETE FROM odds_snapshots WHERE match_id=?',[(x,) for x in ids])
            conn.executemany('DELETE FROM matches WHERE id=?',[(x,) for x in ids])
            conn.execute('DELETE FROM picks WHERE id=?',(prefix+'-private-draft',))
            conn.executemany('DELETE FROM users WHERE id=?',[(x,) for x in users.values()])
        a.invalidate_v934_realtime_cache('v934:sports:')


@pytest.mark.parametrize('width,height',[(320,844),(360,844),(390,844),(768,900),(1345,638),(1440,900)])
def test_owned_actual_combinadas_initial_read_is_compact(browser,compact_cohort,tmp_path,width,height):
    p=compact_cohort
    context=browser.new_context(viewport={'width':width,'height':height},java_script_enabled=False)
    context.add_cookies([{'name':p['cookie_name'],'value':p['cookie'],'url':p['base'],'httpOnly':True}])
    context.route('**/*',lambda route:route.continue_() if route.request.method=='GET' and route.request.url.startswith(p['base']+'/') else route.abort())
    try:
        page=context.new_page();response=page.goto(p['base']+'/combinadas?q='+p['query'],wait_until='networkidle')
        assert response.status==200
        assert page.get_by_role('region',name='Elige próximos partidos',exact=True).count()==1
        cards=page.locator('[data-market-match]')
        assert cards.count()==8
        choices=cards.locator('input[data-market-choice]')
        assert choices.count()==192
        metrics=page.evaluate('''() => ({height:document.documentElement.scrollHeight,first_card_y:document.querySelector('[data-market-match]').getBoundingClientRect().top+scrollY,first_title_bottom:document.querySelector('[data-market-match] h3').getBoundingClientRect().bottom+scrollY,visible_choices:[...document.querySelectorAll('input[data-market-choice]')].filter(e=>e.getClientRects().length).length,total_choices:document.querySelectorAll('input[data-market-choice]').length,enabled_choices:document.querySelectorAll('input[data-market-choice]:enabled').length,overflow:document.documentElement.scrollWidth>innerWidth})''')
        print('OWNED_COMBI_COMPACT',json.dumps({'width':width,'viewport_height':height,**metrics},sort_keys=True),'fixed',p['fixed'])
        assert metrics['total_choices']==192 and metrics['enabled_choices']==0
        page.screenshot(path=str(tmp_path/'owned-combi-current.png'))
        assert metrics['visible_choices']==0
        nav=page.locator('.v933-mobile-bottom-nav')
        usable_bottom=min(height,nav.bounding_box()['y']) if nav.is_visible() else height
        assert metrics['first_title_bottom']<usable_bottom
        assert metrics['height']<16444/2
        assert metrics['overflow'] is False
        before_ids=choices.evaluate_all('(els)=>els.map(e=>e.value)')
        summary=cards.first.locator('details.ns-market-quotes>summary')
        accessible=summary.aria_snapshot()
        print('OWNED_QUOTES_ACCESSIBILITY',accessible)
        assert 'Cuotas de ' in accessible
        assert cards.first.locator('h3').inner_text().split(' vs ')[0].strip() in accessible
        assert summary.bounding_box()['height']>=44
        summary.focus();page.keyboard.press('Enter')
        assert cards.first.locator('details.ns-market-quotes').get_attribute('open') is not None
        assert sum(choice.is_visible() for choice in choices.all())==24
        assert choices.evaluate_all('(els)=>els.map(e=>e.value)')==before_ids
        assert cards.first.locator('.ns-market-book').count()==8
        assert cards.first.locator('input[data-market-choice]:enabled').count()==0
        assert cards.first.locator('details.ns-market-quotes').inner_text().count('Hora de cuota confirmada por proveedor')==8
        assert cards.first.locator('details.ns-market-quotes').inner_text().count('Cuotas no utilizables ahora')==9
        page.keyboard.press('Enter')
        assert cards.first.locator('details.ns-market-quotes').get_attribute('open') is None
        assert summary.evaluate('(el)=>el===document.activeElement') is True
    finally:context.close()

@pytest.mark.parametrize('plan',['FREE','PRO','ELITE','ADMIN'])
def test_actual_roles_keep_access_and_private_draft_boundaries(compact_cohort,plan):
    p=compact_cohort;c=p['a'].app.test_client()
    with c.session_transaction() as sess:
        sess.update(user_id=p['users'][plan],user_role=plan,membership=plan,user_membership=plan)
    response=c.get('/combinadas',query_string={'q':p['query']})
    assert response.status_code==200
    body=response.get_data(as_text=True)
    assert 'OWNED_PRIVATE_COMPACT_CANARY' not in body
    assert ('id="combi-manual-builder"' in body) is (plan!='FREE')
    assert body.count('data-market-choice')==(192 if plan!='FREE' else 0)


def fresh_quote(p):
    fixed=datetime.fromisoformat(p['fixed'])
    with sqlite3.connect(p['a'].DB_PATH) as conn:
        conn.row_factory=sqlite3.Row
        row=dict(conn.execute('SELECT * FROM matches WHERE id=?',(p['ids'][0],)).fetchone())
        row['fixture_id']=row['external_id']
        response={'fixture':{'id':int(row['external_id'])},'update':(fixed-timedelta(minutes=2)).isoformat(),
            'bookmakers':[{'id':900,'name':'Owned book 0','bets':[{'id':1,'name':'Match Winner',
            'values':[{'value':'Home','odd':'1.80'},{'value':'Draw','odd':'3.10'},{'value':'Away','odd':'4.20'}]}]}]}
        assert _persist_fixture(conn,row,response,fixed+timedelta(seconds=1))['inserted']==1
    p['clock']['now']=fixed+timedelta(minutes=1)


def own_draft_count(p):
    with sqlite3.connect(p['a'].DB_PATH) as conn:
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE name='client_combi_drafts'").fetchone()
        return conn.execute('SELECT COUNT(*) FROM client_combi_drafts WHERE user_id=?',(p['user'],)).fetchone()[0] if exists else 0


@pytest.mark.parametrize('javascript',[False,True])
def test_fresh_selection_remains_open_and_checked_after_real_browse(browser,compact_cohort,javascript):
    from urllib.parse import parse_qs,urlsplit
    p=compact_cohort;fresh_quote(p);before=own_draft_count(p)
    context=browser.new_context(viewport={'width':390,'height':844},java_script_enabled=javascript,reduced_motion='reduce')
    context.add_cookies([{'name':p['cookie_name'],'value':p['cookie'],'url':p['base'],'httpOnly':True}])
    def owned_route(route):
        request=route.request
        valid=request.url.startswith(p['base']+'/') and (request.method=='GET' or (
            request.method=='POST' and urlsplit(request.url).path=='/combinadas' and parse_qs(request.post_data or '').get('action')==['browse']))
        route.continue_() if valid else route.abort()
    context.route('**/*',owned_route)
    try:
        page=context.new_page()
        # This cohort deliberately freezes the real server reader in December1.
        # The expiry-aware browser must share that owned clock, not CI wall time.
        if javascript:page.clock.set_fixed_time(int(p['clock']['now'].timestamp()*1000))
        assert page.goto(p['base']+'/combinadas?q='+p['query'],wait_until='networkidle').status==200
        assert 'OWNED_PRIVATE_COMPACT_CANARY' not in page.content()
        first=page.locator('[data-market-match]').first
        first.locator('.ns-market-quotes>summary').click()
        allowed=first.locator('input[data-market-choice]:enabled')
        assert allowed.count()==3
        chosen=allowed.first;value=chosen.get_attribute('value');chosen.check()
        page.locator('.ns-market-search>summary').click()
        with page.expect_navigation(wait_until='domcontentloaded') as navigation:
            page.locator('button[name=action][value=browse]').click()
        assert navigation.value.status==200
        retained=page.locator('[data-market-match]').first
        assert retained.locator('.ns-market-quotes').get_attribute('open') is not None
        assert retained.locator('input[data-market-choice]:checked').count()==1
        assert retained.locator('input[data-market-choice]:checked').get_attribute('value')==value
        assert retained.locator('input[data-market-choice]:checked').is_enabled()
        assert page.locator('[data-market-match]').count()==8
        assert page.locator('[data-market-match] input[data-market-choice]').count()==192
        assert own_draft_count(p)==before
    finally:context.close()

@pytest.mark.parametrize('scope,stamp,label',[
    ('PROVIDER_QUOTE_TIME','2026-12-01T22:52:58+00:00','Hora de cuota confirmada por proveedor'),
    ('RECEIPT_ONLY','2026-12-01T22:52:58+00:00','Hora de recepción; hora de cuota no confirmada'),
    ('UNKNOWN','2026-12-01T22:52:58+00:00','Hora registrada; origen no confirmado'),
    ('PROVIDER_QUOTE_TIME',None,'Hora no disponible'),
])
def test_catalogue_clock_label_uses_its_own_scope(app_module,scope,stamp,label):
    from engines.combi_advisor_engine import assess_pick
    now=datetime.fromisoformat('2026-12-01T22:54:58+00:00')
    match=dict(id='owned-clock-display',home_team='Local QA',away_team='Visitante QA',
        sport_key='soccer',status='NS',kickoff_iso=(now+timedelta(days=1)).isoformat())
    pick=dict(id='owned-display',match_id=match['id'],market='1x2',selection='1',status='published')
    leg=assess_pick(pick,match,dict(observed_at=stamp,clock_scope=scope,source='QA <script>clock</script>',
        bookmaker='Owned book',odds='1.8'),{'membership':'ELITE'},now=now)
    catalogue=dict(q='',day='2026-12-02',total=1,page=1,pages=1,matches=[{
        'id':match['id'],'home':match['home_team'],'away':match['away_team'],
        'competition':'Owned league','kickoff':match['kickoff_iso'],'source':'Owned QA',
        'match_url':'/match/'+match['id'],'groups':[{'bookmaker':'Owned book','choices':[leg]}]}])
    with app_module.app.test_request_context('/combinadas'):
        macro=app_module.app.jinja_env.get_template('components/combi_match_catalogue.html').module.match_catalogue
        html=macro(catalogue,[])
    assert label in html
    status=re.search(r'<p role="status">(.*?)</p>',html,re.S).group(1)
    assert 'Fecha: 2026-12-02' in status
    if scope!='PROVIDER_QUOTE_TIME' or not stamp:
        assert 'Hora de cuota confirmada por proveedor' not in html
    assert '<script>clock</script>' not in html
    if stamp:assert '&lt;script&gt;clock&lt;/script&gt;' in html

@pytest.mark.parametrize('width,height',[(320,844),(1345,638)])
def test_actual_partial_catalogue_is_honest_and_first_fixture_discoverable(browser,compact_cohort,width,height):
    p=compact_cohort;fixed=datetime.fromisoformat(p['fixed'])
    filler=[p['query']+'-future-'+str(i) for i in range(1994)]
    try:
        with sqlite3.connect(p['a'].DB_PATH) as conn:
            # Published admission excludes terminal rows before LIMIT. Use real
            # owned upcoming identities, keeping the eight quoted fixtures first.
            fields='id,external_id,sport_key,match_date,kickoff_iso,home_team,away_team,home_team_id,away_team_id,status,competition_name,competition_id,country,source,raw_json,updated_at,last_synced_at'.split(',')
            original=dict(zip(fields,conn.execute('SELECT '+','.join(fields)+' FROM matches WHERE id=?',(p['ids'][0],)).fetchone()))
            for i,mid in enumerate(filler):
                row=dict(original);fid=920000000+i;kickoff=fixed+timedelta(days=2,minutes=i)
                home=p['query']+' Future '+str(i);away='Owned future opponent '+str(i)
                native=json.loads(original['raw_json'])
                native['fixture'].update(id=fid,date=kickoff.isoformat())
                native['teams']={'home':{'id':70000+i,'name':home},'away':{'id':80000+i,'name':away}}
                row.update(id=mid,external_id=str(fid),match_date=kickoff.date().isoformat(),kickoff_iso=kickoff.isoformat(),
                    home_team=home,away_team=away,home_team_id=str(70000+i),away_team_id=str(80000+i),raw_json=json.dumps(native))
                conn.execute('INSERT INTO matches('+','.join(fields)+') VALUES('+','.join('?' for _ in fields)+')',[row[field] for field in fields])
        center=store.read_center(p['a'].DB_PATH,p['user'],catalogue_filters={'q':p['query']},now=fixed)
        assert center['catalogue']['truncated'] is True
        assert center['catalogue']['scan_limit']==2000 and center['catalogue']['total']==2000
        context=browser.new_context(viewport={'width':width,'height':height},java_script_enabled=False)
        context.add_cookies([{'name':p['cookie_name'],'value':p['cookie'],'url':p['base'],'httpOnly':True}])
        context.route('**/*',lambda route:route.continue_() if route.request.method=='GET' and route.request.url.startswith(p['base']+'/') else route.abort())
        try:
            page=context.new_page();assert page.goto(p['base']+'/combinadas?q='+p['query'],wait_until='networkidle').status==200
            catalogue=page.locator('[data-combi-catalogue]')
            assert re.search(r'(?:límite|parcial).{0,80}2000',catalogue.inner_text())
            assert page.locator('[data-market-match]').count()==24
            assert set(p['ids']).issubset(set(page.locator('[data-market-match]').evaluate_all('(els)=>els.map(el=>el.dataset.marketMatch)')))
            assert page.locator('input[data-market-choice]').count()==192
            first=page.locator('[data-market-match] h3').first.bounding_box()
            nav=page.locator('.v933-mobile-bottom-nav')
            usable_bottom=min(height,nav.bounding_box()['y']) if nav.is_visible() else height
            assert first['y']+first['height']<usable_bottom, {'first_title':first,'usable_bottom':usable_bottom}
            search=page.locator('.ns-market-search>summary');search.focus();page.keyboard.press('Enter')
            assert 'este total no representa todo el catálogo' in catalogue.inner_text()
        finally:context.close()
    finally:
        with sqlite3.connect(p['a'].DB_PATH) as conn:
            conn.executemany('DELETE FROM matches WHERE id=?',[(mid,) for mid in filler])
