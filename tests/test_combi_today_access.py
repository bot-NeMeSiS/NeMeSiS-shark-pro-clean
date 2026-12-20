"""Own App/SQLite: expose existing day filter, retain original selections."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
from urllib.parse import parse_qs

import pytest

from engines import api_football_live_tracker_engine as live
from engines import api_football_odds_engine as odds
from engines import client_combi_store as client_store
from engines.combi_advisor_engine import CombiError
from test_client_availability_clarity import clarity, open_page
from test_statistics_refresh_integration import fixture_payload
from test_tipster_customer_journey import Forms, fields, browser


@pytest.fixture
def day_cohort(clarity):
    p=clarity
    at=p['current'][0]
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        conn.row_factory=sqlite3.Row
        conn.execute('DELETE FROM odds_snapshots')
        for mid in p['mids'][:2]:
            raw=json.loads(conn.execute('SELECT raw_json FROM matches WHERE id=?',(mid,)).fetchone()[0])
            raw['league'].update(id=141,name='Segunda División',country='Spain',season=2026)
            raw['fixture']['date']=(at+timedelta(hours=2)).isoformat()
            assert live._upsert_fixture(conn,raw)==1
            m=dict(conn.execute('SELECT * FROM matches WHERE id=?',(mid,)).fetchone())
            m['fixture_id']=mid[3:]
            q={'fixture':{'id':int(mid[3:])},'update':(at-timedelta(minutes=2)).isoformat(),
               'bookmakers':[{'id':991,'name':'Casa propia de prueba','bets':[{'id':1,'name':'Match Winner',
               'values':[{'value':'Home','odd':'1.80'},{'value':'Draw','odd':'3.10'},{'value':'Away','odd':'4.20'}]}]}]}
            assert odds._persist_fixture(conn,m,q,at)['inserted']==1
        for i in range(11):
            raw=fixture_payload(992020001+i,status='NS')
            raw['league'].update(id=140,name='La Liga',country='Spain',season=2026)
            raw['fixture']['date']=(at+timedelta(days=1,minutes=20+i)).isoformat()
            raw['teams']['home'].update(id=89000+i*2,name='Equipo principal de la jornada '+str(i))
            raw['teams']['away'].update(id=89001+i*2,name='Visitante de primera división '+str(i))
            raw['fixture']['status']={'short':'NS','long':'Not Started','elapsed':None}
            raw['goals']={'home':None,'away':None}
            assert live._upsert_fixture(conn,raw)==1
    p['a'].invalidate_v934_realtime_cache('v934:sports:')
    return p


def _catalogue(p,url='/combinadas'):
    response=p['clients']['ELITE'].get(url)
    assert response.status_code==200
    cat=p['captured'][-1][1]['center']['catalogue']
    return response,cat


def _eligible(cat):
    return [leg for m in cat['matches'] for g in m['groups'] for leg in g['choices'] if leg['eligible']]


@pytest.mark.parametrize('width,height',[(390,844),(320,844),(1350,538)])
@pytest.mark.parametrize('javascript',[False,True])
def test_zero_upcoming_page_exposes_existing_today_filter(browser,day_cohort,tmp_path,width,height,javascript):
    p=day_cohort
    response,cat=_catalogue(p)
    assert cat['total']==26 and cat['page']==1 and len(cat['matches'])==24
    assert not _eligible(cat) and not ({m['id'] for m in cat['matches']} & set(p['mids'][:2]))
    assert all(m['competition']=='La Liga' for m in cat['matches'])
    context,page,requests,errors=open_page(browser,p,'/combinadas',width=width,height=height,javascript=javascript)
    try:
        select=page.locator('select[name="date_mode"]')
        shortcut=page.get_by_role('button',name='Hoy en Madrid',exact=True)
        assert shortcut.is_visible()  # Baseline: only a closed filter offered Today.
        assert page.locator('details.ns-market-search').get_attribute('open') is None
        assert select.input_value()=='upcoming'
        assert 'Hoy en Madrid' in select.text_content()
        assert page.get_by_role('button',name='Siguiente',exact=True).is_visible()
        assert page.locator('[data-market-match]').count()==24
        assert page.locator('input[data-market-choice]:enabled').count()==0
        geometry=page.evaluate('''() => {
          const box=e=>{const r=e.getBoundingClientRect();return {top:r.top,bottom:r.bottom,width:r.width,height:r.height}};
          const select=document.querySelector('[data-combi-today-access]');
          const nav=[...document.querySelectorAll('nav')].find(e=>getComputedStyle(e).position==='fixed'&&e.getBoundingClientRect().top>innerHeight/2);
          return {select:box(select),bottom:nav?box(nav):null,width:innerWidth,scrollWidth:document.documentElement.scrollWidth};
        }''')
        assert geometry['scrollWidth']<=width
        assert geometry['select']['top']>=0
        assert geometry['select']['bottom'] <= (geometry['bottom']['top'] if geometry['bottom'] else height)
        page.keyboard.press('Tab')
        for _ in range(35):
            if shortcut.evaluate('(e)=>document.activeElement===e'):break
            page.keyboard.press('Tab')
        assert shortcut.evaluate('(e)=>document.activeElement===e')
        assert shortcut.get_attribute('name')=='browse_day' and shortcut.get_attribute('value')=='today'
        posted=[]
        def native_browse(route):
            req=route.request
            if req.method!='POST':return route.fallback()
            fields=parse_qs(req.post_data or '')
            assert fields.get('browse_day')==['today'] and fields.get('csrf_token')
            assert fields.get('mode')==['manual'] and fields.get('action') in (None,['browse'])
            posted.append(fields)
            reply=p['clients']['ELITE'].post('/combinadas',data=req.post_data,
                content_type='application/x-www-form-urlencoded')
            return route.fulfill(status=reply.status_code,body=reply.data,
                headers={k:v for k,v in reply.headers.items() if k.lower() not in {'content-length','set-cookie'}})
        page.route('**/combinadas',native_browse)
        with page.expect_navigation(wait_until='domcontentloaded') as navigation:page.keyboard.press('Enter')
        assert navigation.value.status==200 and len(posted)==1
        assert page.locator('select[name="date_mode"]').input_value()=='today'
        assert page.locator('input[data-market-choice]:enabled').count()==6
        assert {m['id'] for m in p['captured'][-1][1]['center']['catalogue']['matches']}==set(p['mids'][:2])
        assert not errors and not p['attempts']
        (tmp_path/'geometry.json').write_text(json.dumps(geometry,indent=2))
        page.screenshot(path=str(tmp_path/'catalogue-today-access.png'))
    finally:context.close()


def test_today_browse_keeps_original_selection_amount_filters_and_saved_draft(day_cohort):
    p=day_cohort;c=p['clients']['ELITE']
    response,cat=_catalogue(p,'/combinadas?date_mode=today')
    assert {m['id'] for m in cat['matches']}==set(p['mids'][:2]) and len(_eligible(cat))==6
    legs=[next(leg for leg in _eligible(cat) if leg['match_id']==mid) for mid in p['mids'][:2]]
    values=fields(Forms(response.get_data(as_text=True)).manual())
    values.update(pick_ids=[leg['id'] for leg in legs],date_mode='today',stake='0,25')
    preview=c.post('/combinadas',data=values)
    assert preview.status_code==200
    saved=c.post('/combinadas',data=fields(Forms(preview.get_data(as_text=True)).save()))
    assert saved.status_code==303
    with closing(sqlite3.connect(p['db'])) as conn:
        drafts=conn.execute('SELECT id,payload_json FROM client_combi_drafts WHERE user_id=?',(p['users']['ELITE']['id'],)).fetchall()
    assert len(drafts)==1
    page2,_=_catalogue(p,'/combinadas?page=2')
    values=fields(Forms(page2.get_data(as_text=True)).manual())
    values.update(browse_day='today',pick_ids=[legs[0]['id']],date_mode='upcoming',day='2026-12-25',page='2',q='Club',league='Segunda División',stake='0,25')
    browsed=c.post('/combinadas',data=values)
    assert browsed.status_code==200
    ctx=p['captured'][-1][1]
    assert ctx['form_state']['selected']==[legs[0]['id']] and ctx['form_state']['stake']=='0,25'
    assert ctx['center']['catalogue']['q']=='Club' and ctx['center']['catalogue']['league']=='Segunda División'
    assert ctx['center']['catalogue']['date_mode']=='today'
    choices=Forms(browsed.get_data(as_text=True)).choices
    assert any(x['value']==legs[0]['id'] and 'checked' in x for x in choices)
    assert next(x for x in _eligible(ctx['center']['catalogue']) if x['id']==legs[0]['id'])==legs[0]
    with closing(sqlite3.connect(p['db'])) as conn:
        assert conn.execute('SELECT id,payload_json FROM client_combi_drafts WHERE user_id=?',(p['users']['ELITE']['id'],)).fetchall()==drafts
    reopened=c.get('/combinadas?borrador='+drafts[0][0])
    assert reopened.status_code==200 and p['captured'][-1][1]['review']['can_prepare'] is True
    assert p['captured'][-1][1]['review']['blocked_count']==0


def test_positive_today_keeps_return_control_and_denied_roles_private(browser,day_cohort):
    p=day_cohort
    context,page,_,errors=open_page(browser,p,'/combinadas?date_mode=today',javascript=False)
    try:
        assert page.locator('input[data-market-choice]:enabled').count()==6
        assert not page.locator('[data-combi-today-access]').count()
        summary=page.locator('details.ns-market-search>summary')
        assert summary.is_visible()
        summary.focus();page.keyboard.press('Enter')
        assert page.locator('select[name="date_mode"]').is_visible()
        assert page.locator('select[name="date_mode"]').input_value()=='today'
        assert 'Volver a próximos días' in page.locator('details.ns-market-search>summary').inner_text()
        assert not errors
    finally:context.close()
    for role in ('FREE','ANON'):
        response=p['clients'][role].get('/combinadas')
        assert response.status_code==200
        assert b'data-combi-today-access' not in response.data
        assert b'id="combi-manual-builder"' not in response.data


def test_existing_positive_upcoming_search_stays_collapsible(browser,day_cohort):
    p=day_cohort
    context,page,_,errors=open_page(browser,p,'/combinadas?match_id='+p['mids'][0],javascript=False)
    try:
        assert page.locator('input[data-market-choice]:enabled').count()>0
        assert page.locator('details.ns-market-search').get_attribute('open') is None
        assert page.locator('[data-combi-today-access]').count()==0
        assert not errors
    finally:context.close()


def test_day_control_renders_only_existing_materialized_data(day_cohort,monkeypatch):
    p=day_cohort
    _,upcoming=_catalogue(p)
    _,today=_catalogue(p,'/combinadas?date_mode=today')
    ctx=dict(p['captured'][-1][1])
    connections=[]
    def forbidden(*args,**kwargs):
        connections.append(True)
        pytest.fail('A display-only day control must not read SQLite')
    with p['a'].app.test_request_context('/combinadas'), monkeypatch.context() as patch:
        patch.setattr(sqlite3,'connect',forbidden)
        macro=p['a'].app.jinja_env.get_template('components/combi_match_catalogue.html').make_module(ctx).match_catalogue
        assert 'data-combi-today-access' in macro(upcoming,[])
        assert 'data-combi-today-access' not in macro(today,[])
        assert 'data-combi-today-access' not in macro({**upcoming,'state':'READ_UNAVAILABLE'},[])
        limited=macro({**upcoming,'quote_truncated':True},[])
        assert 'data-combi-today-access' not in limited
        assert 'No se han podido verificar todas las revisiones' in limited
    assert connections==[] and not p['attempts']


def test_explicit_date_and_filters_are_never_automatically_replaced(day_cohort):
    p=day_cohort
    response,cat=_catalogue(p,'/combinadas?day=2026-12-25&q=Club&league=Segunda+Divisi%C3%B3n')
    assert cat['date_mode']=='explicit' and cat['day']=='2026-12-25'
    assert cat['q']=='Club' and cat['league']=='Segunda División'
    text=response.get_data(as_text=True)
    assert 'name="day" value="2026-12-25"' in text
    assert 'name="q" value="Club"' in text
    assert 'name="league" value="Segunda División"' in text
    assert 'data-combi-today-access' in text and 'Filtrar hoy no garantiza cuotas' in text


def test_unverified_read_does_not_claim_zero_options_or_offer_day_browse(day_cohort,monkeypatch):
    p=day_cohort
    def unavailable(*args,**kwargs):
        raise CombiError('STORAGE_UNAVAILABLE','No se puede confirmar el catálogo.',503)
    monkeypatch.setattr(client_store,'read_center',unavailable)
    response=p['clients']['ELITE'].get('/combinadas')
    assert response.status_code==503
    text=response.get_data(as_text=True)
    assert 'data-combi-today-access' not in text and 'id="combi-manual-builder"' not in text
    assert 'Esta página no ofrece selecciones utilizables' not in text
    assert 'No se puede confirmar el catálogo.' in text


@pytest.mark.parametrize('width,height',[(390,844),(1350,538)])
def test_visible_browse_action_keeps_pointer_and_native_keyboard_access(browser,day_cohort,tmp_path,width,height):
    p=day_cohort
    context,page,_,errors=open_page(browser,p,'/combinadas',width=width,height=height,javascript=False)
    try:
        button=page.get_by_role('button',name='Hoy en Madrid',exact=True)
        proof=button.evaluate('''e => {
          const r=e.getBoundingClientRect();const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
          const nav=[...document.querySelectorAll('nav')].find(n=>getComputedStyle(n).position==='fixed'&&n.getBoundingClientRect().top>innerHeight/2);
          return {top:r.top,bottom:r.bottom,height:r.height,centerHitsButton:hit===e||e.contains(hit),navTop:nav?nav.getBoundingClientRect().top:innerHeight};
        }''')
        assert proof['height']>=44 and proof['bottom']<=proof['navTop'] and proof['centerHitsButton']
        for _ in range(45):
            if button.evaluate('(e)=>document.activeElement===e'):break
            page.keyboard.press('Tab')
        assert button.evaluate('(e)=>document.activeElement===e')
        assert not errors
        (tmp_path/'browse-action.json').write_text(json.dumps(proof,indent=2))
    finally:context.close()

