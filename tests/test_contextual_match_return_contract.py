"""Own store + real Flask list/detail handlers; no production access."""
from copy import deepcopy
from html.parser import HTMLParser
from urllib.parse import parse_qs,urlsplit
import pytest
from test_directo_realtime_http import live_store

class Links(HTMLParser):
    def __init__(self,html):
        super().__init__();self.links=[];self.feed(html)
    def handle_starttag(self,tag,attrs):
        if tag=='a':self.links.append(dict(attrs))


def test_actual_list_link_preserves_origin_and_filters(live_store):
    client,put,now,attempts=live_store
    response=client.get('/directo?f=all&q=Local&date=2026-11-28')
    assert response.status_code==200
    links=[a['href'] for a in Links(response.get_data(as_text=True)).links if a.get('href','').startswith('/match/directo-http-qa')]
    assert links
    origin=parse_qs(urlsplit(links[0]).query).get('return_to',[''])[0]
    assert urlsplit(origin).path=='/directo'
    assert parse_qs(urlsplit(origin).query)=={'f':['all'],'q':['Local'],'date':['2026-11-28']}
    assert urlsplit(origin).fragment.startswith('match-return-')
    assert attempts==[]


def test_actual_detail_return_preserves_saved_context(live_store,app_module,monkeypatch):
    client,put,now,attempts=live_store
    row=put()
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    origin='/calendario?lane=today&date=2026-11-28&league=Liga+QA#match-return-0123456789abcdef'
    response=client.get('/match/directo-http-qa',query_string={'return_to':origin})
    assert response.status_code==200
    assert origin in [a.get('href') for a in Links(response.get_data(as_text=True)).links]
    assert attempts==[]


@pytest.mark.parametrize('origin', [
 '/directo?f=all&q=Local&date=2026-11-28',
 '/calendario?lane=upcoming&date=2026-11-29&league=Liga+QA&sort=time',
 '/today?tab=results','/resultados?date=2026-11-28',
 '/?q=Local','/app?tab=today','/inicio','/smart-home'])
def test_public_list_filter_round_trip(origin):
    from engines.match_return_navigation import match_link,return_destination
    result=match_link('af-123',origin)
    target=parse_qs(urlsplit(result['href']).query)['return_to'][0]
    assert target.split('#',1)[0]==origin
    assert return_destination(target)['href']==target
    assert urlsplit(result['href']).path=='/match/af-123'


@pytest.mark.parametrize('origin', [
 'https://outside.invalid/','//outside.invalid','/admin','/admin/data-center',
 '/api/automation/odds/sync','/cliente-login','/logout','/calendario/../admin',
 '/%2f%2foutside.invalid','javascript:alert(1)','/\\outside.invalid',
 '/directo\n','/directo?'+('&'.join('q=x' for _ in range(25))),
 '/calendario?q='+('x'*91),'/calendario?q=%0d%0aLocation%3Aevil'])
def test_unsafe_or_unbounded_return_is_not_a_destination(origin):
    from engines.match_return_navigation import return_destination
    assert return_destination(origin) is None


def test_filters_drop_mutation_and_credentials_and_keep_first_value():
    from engines.match_return_navigation import return_destination
    result=return_destination('/directo?f=all&f=live&q=Local&refresh=1&token=secret-placeholder&next=https://outside.invalid&return_to=/admin#other')
    assert result['href']=='/directo?f=all&q=Local'


def test_no_script_and_repeated_cards_have_safe_independent_links(app_module):
    from engines.match_return_navigation import match_link
    with app_module.app.test_request_context('/calendario?lane=upcoming&date=2026-11-29'):
        first=app_module.match_return_context('af-123')
        second=app_module.match_return_context('af-123')
        fallback=app_module.match_return_context('af-123',False)
    assert first['anchor']!=second['anchor']
    assert second['anchor'].endswith('-2')
    assert urlsplit(parse_qs(urlsplit(fallback['href']).query)['return_to'][0]).fragment==''
    assert match_link('af-123','/calendario',1000)['anchor'] is None


@pytest.mark.parametrize('origin', ['/admin/data-center','//outside.invalid','https://outside.invalid','/api/odds/sync-odds'])
def test_real_detail_ignores_forged_return(live_store,app_module,monkeypatch,origin):
    client,put,now,attempts=live_store;row=put()
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    response=client.get('/match/directo-http-qa',query_string={'return_to':origin})
    assert response.status_code==200
    links=Links(response.get_data(as_text=True)).links
    assert not any('data-match-return-link' in a for a in links)
    assert any(a.get('href')=='/calendario' for a in links)
    assert attempts==[]


@pytest.mark.parametrize('width,motion', [(320,'reduce'),(360,'no-preference'),(390,'reduce'),(768,'no-preference'),(1440,'reduce')])
def test_real_http_keyboard_return_restores_context_and_focus(live_store,app_module,monkeypatch,width,motion,tmp_path,javascript=True):
    import os,threading
    from playwright.sync_api import sync_playwright,expect
    from werkzeug.serving import make_server
    client,put,now,attempts=live_store;row=put()
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    server=make_server('127.0.0.1',0,app_module.app,threaded=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base='http://127.0.0.1:'+str(server.server_port);external=[];errors=[]
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ['NEMESIS_QA_CHROMIUM'])
            context=browser.new_context(viewport={'width':width,'height':900},reduced_motion=motion,service_workers='block',java_script_enabled=javascript)
            context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(base+'/') else (external.append(route.request.url.split('?')[0]),route.abort())[-1])
            page=context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
            page.goto(base+'/directo?f=all&q=Local&date=2026-11-28',wait_until='networkidle')
            card=page.locator('[data-match-return-anchor]').first
            anchor=card.get_attribute('id');link=card.locator('a[href^="/match/"]').last
            href=link.get_attribute('href');origin=parse_qs(urlsplit(href).query)['return_to'][0]
            assert origin.endswith('#'+anchor)
            link.focus();page.keyboard.press('Enter')
            expect(page.locator('[data-match-return-link]')).to_have_attribute('href',origin)
            back=page.locator('[data-match-return-link]');back.focus();page.keyboard.press('Enter')
            page.wait_for_url(base+origin)
            if javascript:expect(page.locator('#'+anchor+' a[href^="/match/"]').first).to_be_focused()
            else:expect(page.locator('#'+anchor)).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
            assert external==[] and errors==[] and attempts==[]
            if width in (320,1440):page.screenshot(path=str(tmp_path/('return-'+str(width)+'.png')))
            browser.close()
    finally:
        server.shutdown();thread.join(timeout=5);server.server_close()


@pytest.mark.parametrize('width',[320,1440])
def test_home_return_reveals_the_original_carousel_slide(live_store,app_module,width,tmp_path):
    import mimetypes,os,re
    from datetime import timedelta
    from pathlib import Path
    from flask import render_template
    from playwright.sync_api import sync_playwright,expect
    from test_home_canonical_consistency import NOW,data_for,row
    from test_home_featured_browser import _arm_auto_by_native_mouse_exit
    rows=[row('return-home-one','LIVE'),row('return-home-two','LIVE')]
    with app_module.app.test_request_context('/?q=Local',base_url='https://return-home.invalid'):
        html=render_template('home.html',data=data_for(rows),current_user=None)
    keep=('platform-motion.js','match-return-navigation.js','ui-localization.js','v930-icons.js')
    html=re.sub(r'<script\b([^>]*)>.*?</script>',lambda m:m.group(0) if 'application/json' in m[1] or any(k in m[1] for k in keep) else '',html,flags=re.S|re.I)
    from html.parser import HTMLParser
    class Cards(HTMLParser):
        def __init__(self):super().__init__();self.ids=[]
        def handle_starttag(self,tag,attrs):
            a=dict(attrs)
            if 'data-match-return-anchor' in a:self.ids.append(a['id'])
    cards=Cards();cards.feed(html);assert len(cards.ids)>=2
    target=cards.ids[1];root=Path(app_module.BASE_DIR);calls=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ['NEMESIS_QA_CHROMIUM'])
        context=browser.new_context(viewport={'width':width,'height':900},reduced_motion='reduce',service_workers='block')
        def serve(route):
            url=urlsplit(route.request.url);calls.append((route.request.method,url.path))
            if url.netloc!='return-home.invalid':return route.abort()
            if url.path=='/':return route.fulfill(status=200,content_type='text/html; charset=utf-8',body=html)
            asset=(root/url.path.lstrip('/')).resolve()
            if url.path.startswith('/static/') and asset.is_relative_to(root/'static') and asset.is_file():
                return route.fulfill(status=200,content_type=mimetypes.guess_type(asset.name)[0] or 'application/octet-stream',body=asset.read_bytes())
            return route.fulfill(status=404,body='')
        context.route('**/*',serve)
        page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
        # Only the owned browser presentation clock advances. Fixture identities,
        # source clocks, actual App handlers and native return links stay intact.
        page.clock.install(time=NOW)
        page.clock.pause_at(NOW+timedelta(seconds=1))
        page.goto('https://return-home.invalid/?q=Local#'+target,wait_until='networkidle')
        page.clock.run_for(250)  # Run the existing deferred return-focus callback.
        card=page.locator('#'+target);expect(card).to_be_visible()
        slide=card.locator('xpath=ancestor::*[@data-home-featured-slide]')
        expect(slide).to_have_attribute('aria-hidden','false')
        expect(card.locator('a[href^="/match/"]').last).to_be_focused()
        assert slide.evaluate('(node)=>!node.inert && !node.hidden')
        assert page.locator('[data-home-featured-counter]').inner_text()=='2 / 2'
        toggle=page.locator('[data-home-featured-toggle]')
        expect(toggle).to_have_attribute('aria-pressed','false')
        expect(toggle).to_be_disabled()
        expect(page.locator('[data-home-featured-playback-note]')).to_have_text('En espera')
        page.clock.run_for(9000)
        expect(card.locator('a[href^="/match/"]').last).to_be_focused()
        assert page.locator('[data-home-featured-counter]').inner_text()=='2 / 2'
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
        assert errors==[] and live_store[3]==[]
        assert all(method=='GET' and not path.startswith('/api/') for method,path in calls)
        page.screenshot(path=str(tmp_path/('home-return-'+str(width)+'.png')))
        # Returning to a known slide is not an explicit Pause. Motion permission
        # alone cannot retarget its focused link; only leaving all vetoes can.
        page.emulate_media(reduced_motion='no-preference')
        expect(toggle).to_be_enabled()
        page.clock.run_for(9000)
        expect(card.locator('a[href^="/match/"]').last).to_be_focused()
        assert page.locator('[data-home-featured-counter]').inner_text()=='2 / 2'
        _arm_auto_by_native_mouse_exit(page)
        page.clock.run_for(8999)
        assert page.locator('[data-home-featured-counter]').inner_text()=='2 / 2'
        page.clock.run_for(1)
        assert page.locator('[data-home-featured-counter]').inner_text()=='1 / 2'
        assert page.url=='https://return-home.invalid/?q=Local#'+target
        assert errors==[] and live_store[3]==[]
        assert all(method=='GET' and not path.startswith('/api/') for method,path in calls)
        browser.close()


def test_filtered_return_remains_escaped_in_actual_detail(live_store,app_module,monkeypatch):
    from urllib.parse import urlencode
    client,put,now,attempts=live_store;row=put()
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    query='<img src=x onerror=alert(1)>'
    origin='/calendario?'+urlencode({'q':query,'date':'2026-11-28'})
    response=client.get('/match/directo-http-qa',query_string={'return_to':origin})
    links=[a for a in Links(response.get_data(as_text=True)).links if 'data-match-return-link' in a]
    assert len(links)==1 and parse_qs(urlsplit(links[0]['href']).query)['q']==[query]
    assert '<img src=x' not in response.get_data(as_text=True)
    assert attempts==[]


@pytest.mark.parametrize('width',[320,1440])
def test_explicit_return_works_without_javascript(live_store,app_module,monkeypatch,width,tmp_path):
    test_real_http_keyboard_return_restores_context_and_focus(live_store,app_module,monkeypatch,width,'reduce',tmp_path,javascript=False)


def test_actual_calendar_filter_link_and_return(live_store,app_module,monkeypatch):
    client,put,now,attempts=live_store;row=put()
    source='/calendario?lane=live&q=Local&date='+row['match_date']
    response=client.get(source)
    assert response.status_code==200
    matches=[a['href'] for a in Links(response.get_data(as_text=True)).links if a.get('href','').startswith('/match/directo-http-qa')]
    assert matches
    origin=parse_qs(urlsplit(matches[0]).query)['return_to'][0]
    assert origin.split('#',1)[0]==source
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    detail=client.get(matches[0])
    assert detail.status_code==200
    assert origin in [a.get('href') for a in Links(detail.get_data(as_text=True)).links]
    assert attempts==[]


def test_retained_observation_returns_to_origin_without_becoming_live(live_store,app_module,monkeypatch):
    from datetime import datetime,timedelta,timezone
    client,put,now,attempts=live_store
    row=put(last_synced_at=(datetime.now(timezone.utc)-timedelta(minutes=20)).isoformat())
    response=client.get('/directo?f=all&q=Local')
    assert response.status_code==200
    matches=[a['href'] for a in Links(response.get_data(as_text=True)).links if a.get('href','').startswith('/match/directo-http-qa')]
    assert matches
    origin=parse_qs(urlsplit(matches[0]).query)['return_to'][0]
    assert origin.startswith('/directo?f=all&q=Local#match-return-')
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    detail=client.get(matches[0]);html=detail.get_data(as_text=True)
    assert detail.status_code==200
    assert origin in [a.get('href') for a in Links(html).links]
    assert 'data-canonical-live="false"' in html
    assert attempts==[]


@pytest.mark.parametrize('origin', ['/calendario?'+('x'*2048), '/calendario?q='+('\U0001f600'*90)+'&league='+('\U0001f600'*80)+'&team='+('\U0001f600'*80)])
def test_return_context_has_a_bounded_encoded_size(origin):
    from engines.match_return_navigation import return_destination
    assert return_destination(origin) is None


@pytest.mark.parametrize('source',['/today?tab=live','/resultados?date=2026-11-28','/historico'])
def test_actual_classic_list_rows_preserve_their_origin(live_store,app_module,monkeypatch,source):
    client,put,now,attempts=live_store
    row=put(status='FT' if source.startswith('/resultados') else 'LIVE')
    row['live_depth']=app_module.build_live_depth(row)
    row.update(safe_home=row['home_team'],safe_away=row['away_team'])
    if source.startswith('/resultados'):
        monkeypatch.setattr(app_module,'match_hub',lambda *_a,**_k:{
            'lane':'results','counts':{},'calendar_grouped':[],'top_leagues':[],
            'live':[],'finished':[deepcopy(row)],'with_odds':[],'with_picks':[],'favorites':[]})
    elif source=='/historico':
        monkeypatch.setattr(app_module,'v742_track_record_context',lambda:{'recent_results':[
            {'id':'own-closed-pick','match_id':row['id'],'home_team':row['home_team'],
             'away_team':row['away_team'],'result_status':'won','source':'SIMULATED_QA'}],
             'evaluable_total':1,'premium_required':False})
    else:
        original=app_module.v932_safe_dashboard_data
        def own_summary(*a,**k):
            data,summary=original(*a,**k)
            data['home_summary']={'sports_home':{'important_today':[deepcopy(row)],'live_now':[deepcopy(row)]}}
            return data,summary
        monkeypatch.setattr(app_module,'v932_safe_dashboard_data',own_summary)
    response=client.get(source)
    assert response.status_code==200
    links=[a for a in Links(response.get_data(as_text=True)).links if a.get('href','').startswith('/match/directo-http-qa')]
    assert links
    origin=parse_qs(urlsplit(links[0]['href']).query)['return_to'][0]
    assert origin.split('#',1)[0]==source
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    detail=client.get(links[0]['href'])
    assert detail.status_code==200
    assert origin in [a.get('href') for a in Links(detail.get_data(as_text=True)).links]
    assert attempts==[]


@pytest.mark.parametrize('kind',['calendar','results'])
def test_real_return_reopens_calendar_group_or_focuses_result_row(live_store,app_module,monkeypatch,kind):
    import os,threading
    from playwright.sync_api import sync_playwright,expect
    from werkzeug.serving import make_server
    client,put,now,attempts=live_store
    row=put(status='FT' if kind=='results' else 'LIVE')
    row['live_depth']=app_module.build_live_depth(row)
    if kind=='results':
        monkeypatch.setattr(app_module,'match_hub',lambda *_a,**_k:{'lane':'results','counts':{},
            'calendar_grouped':[],'top_leagues':[],'live':[],'finished':[deepcopy(row)],
            'with_odds':[],'with_picks':[],'favorites':[]})
    monkeypatch.setattr(app_module,'match_detail',lambda match_id,**kwargs:{'match':deepcopy(row),'related_picks':[]})
    source='/resultados?date='+row['match_date'] if kind=='results' else '/calendario?lane=live&q=Local&date='+row['match_date']
    server=make_server('127.0.0.1',0,app_module.app,threaded=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base='http://127.0.0.1:'+str(server.server_port)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ['NEMESIS_QA_CHROMIUM'])
            context=browser.new_context(viewport={'width':390,'height':900},reduced_motion='reduce',service_workers='block')
            context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(base+'/') else route.abort())
            page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(base+source,wait_until='networkidle')
            card=page.locator('[data-match-return-anchor]').first;anchor=card.get_attribute('id')
            if kind=='calendar':
                for ancestor in card.locator('xpath=ancestor::details').all():
                    if not ancestor.evaluate('(node)=>node.open'):
                        ancestor.locator(':scope > summary').focus();page.keyboard.press('Enter')
            link=card if kind=='results' else card.locator('a[href^="/match/"]').last
            link.focus();page.keyboard.press('Enter')
            back=page.locator('[data-match-return-link]');expect(back).to_be_visible()
            destination=back.get_attribute('href')
            assert destination==source+'#'+anchor
            back.focus();page.keyboard.press('Enter');page.wait_for_url(base+destination)
            target=page.locator('#'+anchor)
            expect(target if kind=='results' else target.locator('a[href^="/match/"]').first).to_be_focused()
            expect(target).to_be_visible()
            if kind=='calendar':assert target.locator('xpath=ancestor::details').evaluate_all('(nodes)=>nodes.every(node=>node.open)')
            assert errors==[] and attempts==[]
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
            browser.close()
    finally:
        server.shutdown();thread.join(timeout=5);server.server_close()


def test_return_allowlist_points_only_to_existing_public_get_pages(app_module):
    from engines.match_return_navigation import ROUTES
    adapter=app_module.app.url_map.bind('localhost')
    for path in ROUTES:
        endpoint,_args=adapter.match(path,method='GET')
        assert not path.startswith(('/admin','/api/'))
        assert not endpoint.startswith(('admin_','api_'))


@pytest.mark.parametrize('source',['/historico','/track-record'])
def test_public_results_alias_round_trip(source):
    from engines.match_return_navigation import match_link,return_destination
    href=match_link('af-123',source)['href']
    target=parse_qs(urlsplit(href).query)['return_to'][0]
    assert return_destination(target)['href'].split('#',1)[0]==source
