"""One owned document, actual blueprint/runner/SQLite/JS; all browser traffic intercepted."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect
from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import ENV
from test_combi_automatic_refresh_owned import automatic_cohort, T0, store
from test_combi_routes_and_browser import browser

ROOT=Path(__file__).resolve().parents[1]


def open_page(browser,p,url='/combinadas',width=390):
    context=browser.new_context(viewport={'width':width,'height':844},reduced_motion='reduce')
    page=context.new_page()
    page.clock.install(time=T0-timedelta(minutes=1))
    page.clock.pause_at(T0)
    assert page.evaluate('Date.now()')==int(T0.timestamp()*1000)
    requests=[]
    def handle(route):
        request=route.request; target=urlsplit(request.url)
        assert target.hostname=='combi-owned.test'
        requests.append((request.method,target.path,target.query))
        if target.path.startswith('/static/'):
            path=ROOT/'static'/target.path.rsplit('/',1)[-1]
            return route.fulfill(status=200,body=path.read_bytes() if path.is_file() else b'',
                content_type='application/javascript' if path.suffix=='.js' else 'text/css')
        response=p['client'].open(target.path+('?' + target.query if target.query else ''),
            method=request.method,data=request.post_data,
            headers={k:v for k,v in request.headers.items() if k.lower() not in {'host','content-length','cookie'}})
        headers={k:v for k,v in response.headers.items() if k.lower() not in {'content-length','set-cookie'}}
        route.fulfill(status=response.status_code,headers=headers,body=response.data)
    context.route('**/*',handle)
    assert page.goto('http://combi-owned.test'+url,wait_until='networkidle').status==200
    assert page.evaluate('document.visibilityState')=='visible'
    return context,page,requests


@pytest.mark.parametrize('width',[320,1440])
def test_same_document_rolls_madrid_today_and_disables_started_fixture(browser,automatic_cohort,width):
    p=automatic_cohort;context,page,requests=open_page(browser,p,'/combinadas?date_mode=today',width)
    try:
        assert page.locator('[data-market-match]').count()==0
        page.evaluate('window.originalRoot=document.querySelector("[data-combi-contract]")')
        p['clock']['now']=T0+timedelta(seconds=30)
        page.clock.run_for(10000)
        expect(page.locator('[data-market-match]')).to_have_count(1)
        page.clock.run_for(20000)
        assert page.locator('[data-market-match]').get_attribute('data-market-match')=='af-502'
        assert page.locator('input[data-market-choice]:enabled').count()==6
        assert page.evaluate('originalRoot===document.querySelector("[data-combi-contract]")')
        assert page.locator('[data-combi-catalogue]').inner_text().find('2026-10-25')>=0
        assert all(method=='GET' for method,_path,_query in requests)
        assert len(p['calls'])==2
    finally:context.close()


def test_explicit_date_is_fixed_while_open_across_midnight(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p,'/combinadas?day=2026-10-24&date_mode=today')
    try:
        p['clock']['now']=T0+timedelta(minutes=6)
        page.clock.fast_forward(360000)
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('Catálogo actualizado')
        assert page.locator('input[name=day]').input_value()=='2026-10-24'
        assert page.locator('[data-market-match]').count()==0
        assert all(method=='GET' for method,_path,_query in requests)
    finally:context.close()


def test_kickoff_disables_visible_unselected_options_without_waiting_for_a_get(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    try:
        assert page.locator('[data-market-match="af-501"] input:enabled').count()==6
        page.clock.run_for(15000)
        assert page.locator('[data-market-match="af-501"] input:enabled').count()==0
        assert page.locator('[data-market-match="af-502"] input:enabled').count()==6
        assert not any(path=='/api/client/combinadas' for _,path,_ in requests)
        assert len(p['calls'])==2
    finally:context.close()


def test_renewed_price_preserves_selection_amount_and_preview_requires_explicit_review(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    try:
        originals=[]
        for mid in ('af-501','af-502'):
            card=page.locator('[data-market-match="'+mid+'"]')
            card.locator('details.ns-market-quotes>summary').click()
            box=card.locator('input[data-market-choice]:enabled').first
            originals.append(box.input_value());box.check()
        page.locator('#combi-manual-builder input[name=stake]').fill('3.21')
        page.locator('#combi-manual-builder').get_by_role('button',name='Revisar combinada',exact=True).click()
        page.wait_for_selector('#combi-preview')
        revision=page.locator('#combi-preview input[name=revision]').input_value()
        original_prices=page.locator('#combi-preview ol').inner_text()
        page.locator('#combi-preview button[type=submit]').focus()
        with __import__('sqlite3').connect(p['path']) as conn:
            due=conn.execute('SELECT next_due_at FROM '+odds.STATE_TABLE+' WHERE fixture_id=?',('502',)).fetchone()[0]
        instant=datetime.fromisoformat(due.replace('Z','+00:00'))
        p['clock'].update(now=instant,home_price='2.70')
        result=odds.refresh_api_football_odds_if_due(p['path'],env=ENV,transport=p['transport'])
        assert result['external_calls']==1
        page.clock.fast_forward(int((instant-T0).total_seconds()*1000))
        page.wait_for_selector('[data-combi-needs-review]')
        assert page.locator('#combi-preview input[name=revision]').input_value()==revision
        assert page.locator('#combi-preview ol').inner_text()==original_prices
        assert page.locator('#combi-preview button[type=submit]').is_disabled()
        assert page.locator('[data-combi-needs-review]').evaluate('(node)=>node===document.activeElement')
        assert page.locator('#combi-manual-builder input[name=stake]').input_value()=='3.21'
        assert page.locator('[data-combi-session-selection] input:checked').evaluate_all('(nodes)=>nodes.map(n=>n.value)')==originals
        assert page.locator('[data-combi-session-selection]').inner_text().find('2.70')<0
        page.locator('[data-combi-session-selection] input').last.click()
        expect(page.locator('[data-combi-session-selection] input')).to_have_count(1)
        assert len([r for r in requests if r[0]=='POST'])==1  # Review only, never save/replay.
        assert len(p['calls'])==3
    finally:context.close()


def test_inflight_read_never_overwrites_a_new_filter(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    held=[]
    def hold(route):
        target=urlsplit(route.request.url)
        response=p['client'].get(target.path+'?'+target.query,headers={
            'X-Combi-Selections':route.request.headers.get('x-combi-selections','[]')})
        held.append((route,response))
    page.route('**/api/client/combinadas?*',hold)
    try:
        p['clock']['now']=T0+timedelta(minutes=5)
        page.clock.fast_forward(300000)
        page.wait_for_timeout(20)
        assert len(held)==1
        page.locator('.ns-market-search>summary').click()
        page.locator('input[name=q]').fill('My pending filter')
        route,response=held[0]
        route.fulfill(status=response.status_code,content_type='application/json',body=response.data)
        page.wait_for_timeout(20)
        assert page.locator('input[name=q]').input_value()=='My pending filter'
        assert page.locator('[data-market-match]').count()==2
        assert page.locator('input[name=q]').evaluate('(n)=>n===document.activeElement')
        assert len(p['calls'])==2
    finally:context.close()


def test_refresh_preserves_open_information_and_summary_keyboard_focus(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    try:
        summary=page.locator('[data-market-match="af-502"] details.ns-market-info>summary')
        summary.click();summary.focus()
        p['clock']['now']=T0+timedelta(minutes=5)
        page.clock.fast_forward(300000)
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('Catálogo actualizado')
        summary=page.locator('[data-market-match="af-502"] details.ns-market-info>summary')
        assert summary.evaluate('(node)=>node===document.activeElement')
        assert page.locator('[data-market-match="af-502"] details.ns-market-info').get_attribute('open') is not None
        assert len(p['calls'])==2
    finally:context.close()


def test_hidden_pause_and_503_are_safe_without_post_or_empty_success(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    failures=[]
    def fail(route):
        failures.append(route.request.method)
        route.fulfill(status=503,content_type='application/json',body='{"ok":false}')
    page.route('**/api/client/combinadas?*',fail)
    try:
        page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:true})")
        p['clock']['now']=T0+timedelta(minutes=5)
        page.clock.fast_forward(300000)
        assert failures==[]
        page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('No se pudo actualizar')
        assert failures==['GET']
        assert page.locator('input[data-market-choice]:enabled').count()==0
        assert page.locator('[data-market-match]').count()==2  # Not an invented empty catalogue.
        assert all(method=='GET' for method,_path,_query in requests)
        assert len(p['calls'])==2
    finally:context.close()


def test_midnight_refresh_failure_respects_backoff_instead_of_repeating_at_thirty_seconds(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p,'/combinadas?date_mode=today')
    calls=[]
    def fail(route):
        calls.append(route.request.method)
        route.fulfill(status=503,content_type='application/json',body='{"ok":false}')
    page.route('**/api/client/combinadas?*',fail)
    try:
        p['clock']['now']=T0+timedelta(seconds=30)
        page.clock.run_for(10000)
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('No se pudo actualizar')
        assert calls==['GET']
        page.clock.run_for(31000)
        page.wait_for_timeout(20)
        assert calls==['GET'],'relative midnight bypassed the failed-read backoff'
        page.clock.run_for(269000)
        page.wait_for_timeout(20)
        assert calls==['GET','GET']
        assert len(p['calls'])==2
    finally:context.close()


def test_removed_unchecked_quote_id_moves_keyboard_focus_to_status_without_changing_selection(browser,automatic_cohort):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    try:
        first=page.locator('[data-market-match="af-501"]')
        first.locator('details.ns-market-quotes>summary').click()
        chosen=first.locator('input[data-market-choice]:enabled').first
        chosen_id=chosen.input_value();chosen.check()
        second=page.locator('[data-market-match="af-502"]')
        second.locator('details.ns-market-quotes>summary').click()
        old=second.locator('input[data-market-choice]:enabled').first
        old_id=old.input_value();old.focus()
        with __import__('sqlite3').connect(p['path']) as conn:
            due=conn.execute('SELECT next_due_at FROM '+odds.STATE_TABLE+' WHERE fixture_id=?',('502',)).fetchone()[0]
        instant=datetime.fromisoformat(due.replace('Z','+00:00'))
        p['clock'].update(now=instant,home_price='2.70')
        assert odds.refresh_api_football_odds_if_due(p['path'],env=ENV,transport=p['transport'])['external_calls']==1
        page.clock.fast_forward(int((instant-T0).total_seconds()*1000))
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('Catálogo actualizado')
        assert page.locator('#combi-manual-builder input:checked').evaluate_all('(nodes)=>nodes.map(n=>n.value)')==[chosen_id]
        assert page.locator('input[name=pick_ids]').evaluate_all('(nodes)=>nodes.every(n=>n.value!=='+json.dumps(old_id)+')')
        assert page.locator('[data-combi-refresh-status]').evaluate('(node)=>node===document.activeElement')
        assert len(p['calls'])==3
    finally:context.close()

@pytest.mark.parametrize('failure_kind',['503','offline'])
def test_withdrawn_unconfirmed_choice_stays_disabled_until_valid_catalogue(
        browser,automatic_cohort,failure_kind):
    p=automatic_cohort;context,page,requests=open_page(browser,p)
    failed=[]
    try:
        ids=[]
        for mid in ('af-501','af-502'):
            card=page.locator('[data-market-match="'+mid+'"]')
            card.locator('details.ns-market-quotes>summary').click()
            box=card.locator('input[data-market-choice]:enabled').first
            ids.append(box.input_value());box.check()
        page.locator('#combi-manual-builder input[name=stake]').fill('3.21')
        page.locator('#combi-manual-builder').get_by_role('button',name='Revisar combinada',exact=True).click()
        page.wait_for_selector('#combi-preview')
        original_preview=page.locator('#combi-preview ol').inner_text()
        original_revision=page.locator('#combi-preview input[name=revision]').input_value()
        def choice(ident):
            return page.locator('#combi-manual-builder input[name=pick_ids][value='+json.dumps(ident)+']')
        for mid in ('af-501','af-502'):
            details=page.locator('[data-market-match="'+mid+'"] details.ns-market-quotes')
            if details.get_attribute('open') is None:details.locator('summary').click()
        peer=choice(ids[0]);withdrawn=choice(ids[1])
        original_deadline=peer.get_attribute('data-combi-valid-until')
        withdrawn.focus()
        def fail(route):
            failed.append(route.request.method)
            route.fulfill(status=503,content_type='application/json',body='{"ok":false}')
        if failure_kind=='503':
            page.route('**/api/client/combinadas?*',fail)
            page.evaluate("window.dispatchEvent(new Event('online'))")
            expect(page.locator('[data-combi-refresh-status]')).to_contain_text('No se pudo actualizar')
            assert failed==['GET']
        else:
            context.set_offline(True)
            expect(page.locator('[data-combi-refresh-status]')).to_contain_text('Sin conexión')
        assert withdrawn.get_attribute('data-combi-expired') is None, 'fixture must still be before kickoff'
        assert withdrawn.is_checked() and withdrawn.is_enabled() and peer.is_checked()
        assert page.locator('#combi-preview button[type=submit]').is_disabled()
        page.clock.run_for(1000)
        assert page.locator('[data-combi-usable-count]').count()==2
        assert all('Cuotas no utilizables ahora' in text for text in page.locator('[data-combi-usable-count]').all_text_contents())
        withdrawn.focus();page.keyboard.press('Space')
        assert not withdrawn.is_checked() and withdrawn.is_disabled()
        page.keyboard.press('Space')
        assert not withdrawn.is_checked() and peer.is_checked()
        assert page.locator('#combi-manual-builder input[name=stake]').input_value()=='3.21'
        if failure_kind=='503':
            p['clock']['now']=T0+timedelta(minutes=5)
            page.clock.fast_forward(300000)
            page.wait_for_timeout(20)
            assert failed==['GET','GET']
            assert withdrawn.is_disabled() and peer.is_checked()
            page.unroute('**/api/client/combinadas?*',fail)
            # Respect the second failure's existing ten-minute backoff.
            p['clock']['now']=T0+timedelta(minutes=15)
            page.clock.fast_forward(600000)
        else:
            context.set_offline(False)
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('Catálogo actualizado')
        fresh=choice(ids[1])
        assert fresh.is_enabled() and not fresh.is_checked()
        fresh.check()
        assert peer.is_checked()
        assert peer.get_attribute('data-combi-valid-until')==original_deadline
        assert page.locator('#combi-preview ol').inner_text()==original_preview
        assert page.locator('#combi-preview input[name=revision]').input_value()==original_revision
        assert page.locator('#combi-preview button[type=submit]').is_disabled()
        assert page.locator('#combi-manual-builder input[name=stake]').input_value()=='3.21'
        if failure_kind=='503':
            assert peer.get_attribute('data-combi-expired')=='true'
        else:
            assert peer.get_attribute('data-combi-unconfirmed') is None
            assert peer.locator('xpath=..').locator('[data-combi-condition-notice]').count()==0
        assert len([r for r in requests if r[0]=='POST'])==1 # Explicit review only.
        assert len(p['calls'])==2 # GETs/browser never acquired provider data.
    finally:context.close()
