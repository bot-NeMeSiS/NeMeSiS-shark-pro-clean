"""Actual own App document/assets; missing/partial boot never freezes LIVE."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import json
import os
import sqlite3

import pytest

from test_directo_render_context import owned_directo, client_for
from test_combi_routes_and_browser import browser
from test_v1000_auth_layout_browser import auth_server
from engines import v934_realtime_sports_engine as cache


@pytest.mark.parametrize('width,mode,lane', [(1345,'missing','live'),(320,'empty','live'),
    (390,'partial','live'),(390,'good','live'),(1345,'good','live'),(390,'missing','break')])
def test_real_directo_boot_has_independent_protection(browser, owned_directo, width, mode, lane):
    a,path,_,_=owned_directo
    assert a.local_safe_mode_enabled()
    assert Path(path).resolve().is_relative_to(a.LOCAL_SAFE_DATA_DIR)
    if lane == 'break':
        with sqlite3.connect(path) as conn:
            raw=json.loads(conn.execute('SELECT raw_json FROM matches WHERE id=?',('af-980000021',)).fetchone()[0])
            raw['fixture']['status']={'short':'HT','elapsed':45}
            conn.execute('UPDATE matches SET status=?,minute=?,raw_json=? WHERE id=?',('HT',45,json.dumps(raw),'af-980000021'))
    client=client_for(owned_directo,'ELITE')
    cache.invalidate_realtime_cache()
    reply=client.get('/directo?f='+lane)
    assert reply.status_code==200
    origin='http://directo-owned.test'
    polls=[];errors=[];external=[]
    root=Path(a.__file__).resolve().parent
    def route_local(route):
        req=route.request;url=urlsplit(req.url)
        if url.hostname!='directo-owned.test':
            external.append(req.url);return route.abort()
        if url.path=='/directo':
            return route.fulfill(status=200,body=reply.data,headers={k:v for k,v in reply.headers.items()
                if k.lower() not in {'content-length','set-cookie'}})
        if url.path=='/static/v934-realtime.js' and mode!='good':
            if mode=='missing':return route.fulfill(status=503,content_type='text/plain',body='Own unavailable asset')
            code="document.querySelector('[data-v934-directo]').dataset.v934Started='true';" if mode=='partial' else ''
            return route.fulfill(status=200,content_type='application/javascript',body=code)
        if url.path=='/api/realtime/sports':
            polls.append(req.url);return route.fulfill(status=503,content_type='application/json',body='{}')
        if url.path.startswith('/static/'):
            file=(root/url.path.lstrip('/')).resolve()
            if file.is_relative_to(root/'static') and file.is_file():return route.fulfill(path=file)
        return route.abort()
    context=browser.new_context(viewport={'width':width,'height':844},locale='es-ES',timezone_id='Europe/Madrid',service_workers='block')
    context.route('**/*',route_local)
    page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
    page.clock.install()
    try:
        assert page.goto(origin+'/directo?f='+lane,wait_until='load').status==200
        def claim():
            return page.evaluate('''() => [document.querySelectorAll('[data-canonical-live="true"]').length,
              [...document.querySelectorAll('[data-v934-minute]')].filter(n=>n.getClientRects().length).length]''')
        first=claim()
        if mode!='good':assert first==[0,0]
        for ms in (46000,79000,180000):page.clock.fast_forward(ms)
        assert claim()==[0,0]
        assert not errors and not external
        score=page.locator('[data-v934-score]').first
        assert score.inner_text().strip()=='1 - 0'
        assert page.locator('[data-realtime-freshness] time').first.inner_text().strip()
        assert page.locator('a[href^="/match/af-980000021"]').first.is_visible()
        if mode=='good':
            assert first==[1,1] and polls
        else:
            assert not polls
            notice=page.locator('[data-directo-notice]')
            assert notice.is_visible() and notice.get_attribute('role')=='status'
            assert 'automática no disponible' in notice.inner_text()
            retry=page.locator('[data-directo-refresh-list]')
            assert retry.is_visible() and retry.get_attribute('href')=='/directo?f='+lane
            assert 'Último marcador' in page.locator('[data-v934-status]').first.inner_text()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
    finally:context.close()


@pytest.mark.parametrize('mode', ['missing','partial','early','nojs'])
def test_normal_get_recovers_real_boot_without_duplicate_pollers(browser, owned_directo, mode):
    a,path,_,_=owned_directo
    client=client_for(owned_directo,'ELITE')
    cache.invalidate_realtime_cache()
    root=Path(a.__file__).resolve().parent
    active=[mode];polls=[];documents=[];scripts=[];errors=[];external=[]
    def route_local(route):
        req=route.request;url=urlsplit(req.url)
        if url.hostname!='directo-owned.test':
            external.append(req.url);return route.abort()
        if url.path=='/directo':
            response=client.get('/directo?q=Real+Madrid')
            assert response.status_code==200
            documents.append(response.data)
            return route.fulfill(status=200,body=response.data,headers={k:v for k,v in response.headers.items()
                if k.lower() not in {'content-length','set-cookie'}})
        if url.path=='/api/realtime/sports':
            polls.append(req.url);return route.fulfill(status=503,content_type='application/json',body='{}')
        if url.path.startswith('/static/'):
            scripts.append(req.url)
            file=(root/url.path.lstrip('/')).resolve()
            if url.path=='/static/v934-realtime.js' and active[0]!='good':
                if active[0]=='missing':return route.fulfill(status=503,body='Own unavailable')
                body="document.querySelector('[data-v934-directo]').dataset.v934Started='true';" if active[0]=='partial' else ''
                return route.fulfill(status=200,content_type='application/javascript',body=body)
            if file.is_relative_to(root/'static') and file.is_file():return route.fulfill(path=file)
        return route.abort()
    context=browser.new_context(viewport={'width':390,'height':844},java_script_enabled=mode!='nojs',
        locale='es-ES',timezone_id='Europe/Madrid',service_workers='block')
    context.route('**/*',route_local)
    if mode=='early':context.add_init_script((root/'static/v934-realtime.js').read_text(encoding='utf-8'))
    page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
    if mode!='nojs':page.clock.install()
    try:
        page.goto('http://directo-owned.test/directo?q=Real+Madrid',wait_until='load')
        if mode=='nojs':
            assert page.locator('noscript p').is_visible(), page.locator('noscript p').evaluate('(e)=>({html:e.outerHTML,style:getComputedStyle(e).display,box:e.getBoundingClientRect().toJSON()})')
            assert 'Sin JavaScript, esta página conserva la lectura y la hora originales.' in page.locator('noscript p').inner_text()
            assert page.locator('noscript a').get_attribute('href')=='/directo?q=Real+Madrid'
            assert not polls
            return
        if mode!='early':
            assert page.locator('[data-canonical-live="true"]').count()==0
            retry=page.locator('[data-directo-refresh-list]')
            assert retry.is_visible() and retry.get_attribute('href')=='/directo?q=Real+Madrid'
            active[0]='good'
            # An ordinary new document, not another controller or a forced job.
            page.reload(wait_until='load')
            assert len(documents)==2
        assert page.locator('[data-v934-directo]').get_attribute('data-v934-started')=='true'
        assert page.locator('[data-directo-live-count-state]').count()==1
        assert page.locator('[data-canonical-live="true"]').count()==1
        assert page.locator('[data-v934-score]').first.inner_text().strip()=='1 - 0'
        assert any('v937-sports-lifecycle.js?v=' in s and 'directo-boot-guard-1' in s for s in scripts)
        import hashlib
        digest=hashlib.sha256((root/'static/v934-realtime.js').read_bytes()).hexdigest()
        version=a.realtime_script_version()
        # Windows path.stat/fstat can disagree on legacy st_ctime. The existing
        # guard then omits immutable caching; never invent a version in the test.
        # The Linux publication lane must deliver the exact current-byte digest.
        if os.name!='nt' or version:assert version==digest
        primary=[urlsplit(s) for s in scripts if urlsplit(s).path=='/static/v934-realtime.js']
        assert primary and all(parse_qs(s.query)==({'v':[version]} if version else {}) for s in primary)
        page.evaluate('for(let i=0;i<5;i++)window.NemesisRealtimeBoot()')
        # A request event precedes the route callback; wait for its response so
        # the count observes a completed poll, not a Playwright dispatch race.
        with page.expect_response('**/api/realtime/sports*',timeout=5000):page.clock.fast_forward(46000)
        assert len(polls)==1
        page.clock.fast_forward(80000)
        assert page.locator('[data-canonical-live="true"]').count()==0
        assert not errors and not external
    finally:context.close()
