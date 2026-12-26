"""Real customer App/browser with disposable data and simulated feeds only."""
from datetime import timedelta
from urllib.parse import urlsplit
import pytest
from playwright.sync_api import expect
from test_forecast_filtered_window import customer_cohort, persisted, open_owned_page, browser


@pytest.mark.parametrize('customer_cohort',[{'same_day':True}],indirect=True)
@pytest.mark.parametrize('width,height,js',[(320,640,False),(390,844,True),(1360,638,True)])
def test_combi_jump_opens_original_proposals(customer_cohort,browser,tmp_path,width,height,js):
    p=customer_cohort
    calls=len(p['odds_attempts']),len(p['prediction_attempts'])
    before=persisted(p)
    context,page,reqs,errors=open_owned_page(browser,p,width=width,height=height,javascript=js,assets_from_app=True)
    try:
        for i in range(2):
            if i:
                assert page.goto('http://jornada-owned.test/picks',wait_until='networkidle').status==200
            assert page.locator('[data-provider-proposal]').count()==2
            jump=page.locator('.ns-jornada-jump')
            assert jump.count()==1 and jump.is_visible()
            assert 0<jump.bounding_box()['y']+jump.bounding_box()['height']<height-70
            assert page.locator('#ns-jornada-combinadas').count()==1
            if not i:page.screenshot(path=str(tmp_path/('picks-'+str(width)+'.png')))
            document=page.locator('html').element_handle()
            count=len(reqs)
            jump.focus()
            page.keyboard.press('Enter')
            page.wait_for_url('**/picks#ns-jornada-combinadas')
            if js:page.clock.fast_forward(750)
            heading=page.locator('#ns-jornada-combinadas')
            assert 78<=heading.bounding_box()['y']<height-160
            assert heading.evaluate('(e)=>e===document.activeElement')
            # Chromium can request the declared tab icon on a fragment jump.
            # Nothing else may be fetched and the original document must survive.
            assert document.evaluate('(root)=>root===document.documentElement')
            extra=reqs[count:]
            assert len(extra)<=1 and all(urlsplit(u).path=='/static/img/app-icons/app-icon.ico'
                                         for u in extra),extra
            if not i:page.screenshot(path=str(tmp_path/('jump-'+str(width)+'.png')))
            for route in ['picks','combinadas']:
                assert page.evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth')
                if width<800:
                    launcher=page.locator('.ns-assistant-launcher').first
                    if launcher.is_visible():
                        assert launcher.bounding_box()['y']<10
                        assert launcher.evaluate('e=>[...document.querySelectorAll(".v933-mobile-header-actions a")].every(a=>a.getBoundingClientRect().right<=e.getBoundingClientRect().left)')
                if route=='picks':
                    action=page.locator('[data-provider-proposal] a').nth(i)
                    action.focus()
                    with page.expect_navigation(wait_until='networkidle'):
                        page.keyboard.press('Enter')
                    assert urlsplit(page.url).path=='/combinadas'
            assert page.locator('#combi-manual-builder input[name=pick_ids]:checked').count()==i+2
        if js:
            assert page.goto('http://jornada-owned.test/picks',wait_until='networkidle').status==200
            expect(page.locator('.ns-jornada-jump')).to_be_visible()
            p['current'][0]+=timedelta(hours=4)
            page.clock.fast_forward(4*3600000)
            expect(page.locator('[data-provider-valid-until][href]')).to_have_count(0)
            expect(page.locator('.ns-jornada-jump')).to_be_hidden()
        assert calls==(len(p['odds_attempts']),len(p['prediction_attempts'])) and before==persisted(p)
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize("customer_cohort", [{"same_day": True}], indirect=True)
@pytest.mark.parametrize("width, js", [(305, True), (320, False), (320, True)])
def test_compact_first_pick_clears_dock(customer_cohort, browser, tmp_path, width, js):
    p = customer_cohort
    before = persisted(p)
    calls = len(p["odds_attempts"]), len(p["prediction_attempts"])
    context, page, reqs, errors = open_owned_page(
        browser, p, width=width, height=640, javascript=js, assets_from_app=True)
    try:
        # 305 CSS pixels model a 320px browser with a 15px desktop scrollbar.
        card = page.locator(".ns-jornada-card").first
        action = card.locator(".ns-jornada-quote > a[href]")
        jump = page.locator(".ns-jornada-jump")
        filters = page.locator(".ns-jornada-filter-panel > summary")
        dock = page.locator(".v933-mobile-bottom-nav").bounding_box()["y"]
        assert page.evaluate("scrollY === 0 && document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        assert card.locator("time[datetime]").first.is_visible()
        assert "API-Football" in card.locator("header").text_content()
        assert card.locator(".ns-jornada-selection").is_visible()
        clock = card.locator(".ns-jornada-quote > small")
        assert "API-Football" in clock.inner_text()
        assert card.locator(".ns-jornada-quote > strong").is_visible()
        assert page.locator("[data-combi-refresh-status]").is_visible() == js
        tabs = page.locator("[data-picks-workspace-nav] a")
        assert tabs.count() == 4
        page.screenshot(path=str(tmp_path / f"picks-first-{width}-{js}.png"))
        for control in [action, filters, jump, *tabs.all()]:
            box = control.bounding_box()
            assert box and box["y"] > 0 and box["height"] >= 44
            assert box["y"] + box["height"] <= dock, (box, dock)
            assert control.evaluate("""e => {
              const r=e.getBoundingClientRect();
              return e.scrollWidth<=e.clientWidth+1 &&
                e.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2));
            }""")
        label = clock.bounding_box()
        print("PICKS_FOLD", width, js, action.bounding_box(), label, dock)
        assert label["y"] + label["height"] <= dock, (label, dock)
        if js and width == 305:
            # Account for font fallback and extra wrapping in the provider card.
            page.add_style_tag(content="body.ns-app .ns-jornada * {font-family: Verdana !important}")
            for element in (action, clock):
                box = element.bounding_box()
                assert box and 0 < box["y"] and box["y"] + box["height"] <= dock, (box, dock)
            assert action.evaluate("""e => {
              const r=e.getBoundingClientRect();
              return e.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2));
            }""")
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        original = action.get_attribute("href")
        filters.focus()
        page.keyboard.press("Enter")
        assert page.locator("[data-provider-service-form]").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        page.keyboard.press("Enter")
        assert not page.locator("[data-provider-service-form]").is_visible()
        page.keyboard.press("Tab")
        assert jump.evaluate("el => el === document.activeElement")
        assert action.get_attribute("href") == original
        assert calls == (len(p["odds_attempts"]), len(p["prediction_attempts"]))
        assert before == persisted(p)
        assert not errors and not p.get("unexpected_browser_requests")
    finally:
        context.close()

def _four_owned(p, *, another_page=False):
    from test_tipster_customer_journey import _newer_unquoted_receipts, odds, ENV, store
    _newer_unquoted_receipts(p, count=1)
    p['current'][0] += timedelta(minutes=5)
    result = odds.refresh_api_football_odds_if_due(
        str(p['db']), env=ENV, transport=p['simulated_odds'])
    assert result['snapshots_inserted'] and result['external_calls'] == 1
    if another_page:
        import sqlite3
        from contextlib import closing
        from test_tipster_customer_journey import fixture_payload, live
        with closing(sqlite3.connect(p['db'])) as db, db:
            for i in range(25):
                native = fixture_payload(p['fids'][0] + 300+i, status='NS')
                native['fixture'].update(date=(p['current'][0]+timedelta(hours=36, minutes=i)).isoformat(),
                                         status={'short':'NS','elapsed':None})
                native['league'].update(name='Owned regional', id=7000, country='Other', season=p['current'][0].year)
                native['teams']['home'].update(id=30000+2*i, name='Local '+str(i))
                native['teams']['away'].update(id=30001+2*i, name='Rival '+str(i))
                assert live._upsert_fixture(db, native) == 1
    proposals = store.read_provider_service(
        p['db'], p['identities']['elite']['id'], now=p['current'][0])['provider_proposals']
    assert [len(row['legs']) for row in proposals] == [2,3,4]
    return proposals


@pytest.mark.parametrize('width,height,js', [(320,680,False), (390,844,True), (1360,638,True)])
def test_handoff_selection_precedes_catalogue(customer_cohort, browser, tmp_path, width, height, js):
    p = customer_cohort
    proposals = _four_owned(p, another_page=True)
    before = persisted(p)
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    context, page, requests, errors = open_owned_page(
        browser, p, width=width, height=height, javascript=js, assets_from_app=True, allow_preview_post=True)
    try:
        for index, proposal in enumerate(proposals):
            if index:
                page.goto('http://jornada-owned.test/picks', wait_until='networkidle')
            jump = page.locator('[data-provider-proposal] a').nth(index)
            assert jump.get_attribute('href') == proposal['handoff_url']
            jump.focus()
            with page.expect_navigation(wait_until='networkidle'):
                page.keyboard.press('Enter')
            if index == 1:
                assert page.goto(page.url+'&page=2', wait_until='networkidle').status == 200
                assert page.locator('[data-combi-page]').get_attribute('data-combi-page') == '2'
            form = page.locator('#combi-manual-builder')
            checkboxes = form.locator('input[name=pick_ids]')
            ids = checkboxes.evaluate_all('ns=>ns.map(n=>n.value)')
            assert len(ids) == len(set(ids))
            checked = form.locator('[data-combi-session-selection] input:checked')
            expected = [leg['id'] for leg in proposal['legs']]
            assert checked.evaluate_all('ns=>ns.map(n=>n.value)') == expected
            assert form.locator('input:checked').count() == len(expected)
            stake = form.locator('input[name=stake]')
            review = form.locator('.ns-market-review-bar button')
            floor = height if width >= 1024 else page.locator('.v933-mobile-bottom-nav').bounding_box()['y']
            assert page.evaluate('scrollY===0 && document.documentElement.scrollWidth <= document.documentElement.clientWidth')
            for control in (stake, review):
                box = control.bounding_box()
                assert box['height'] >= 44 and box['y']+box['height'] <= floor, (box, floor)
                assert control.evaluate("""e=>{const r=e.getBoundingClientRect();
                  return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}""")
            first_option = form.locator('[data-combi-options]').bounding_box()['y']
            assert first_option < page.locator('[data-provider-proposals]').bounding_box()['y']
            for i, leg in enumerate(proposal['legs']):
                label = checked.nth(i).locator('..')
                assert label.bounding_box()['y'] < first_option
                for text in [leg['match'], leg['selection_label'], leg['bookmaker'], str(leg['odds']), leg['odds_source']]:
                    assert text in label.inner_text()
                assert label.locator('time[datetime]').first.get_attribute('datetime') == leg['observed_at']
                assert checked.nth(i).get_attribute('data-combi-evidence')
                assert checked.nth(i).get_attribute('data-combi-valid-until')
            print('SELECTION_FIRST', width, len(expected), stake.bounding_box()['y'],
                  review.bounding_box()['y'], checked.first.bounding_box()['y'], first_option)
            assert not p.get('owned_preview_posts')
            if index < 2:
                continue
            page.screenshot(path=str(tmp_path / ('proposal-'+str(width)+'.png')))
            stake.fill('2,15')
            page.keyboard.press('Tab')
            assert review.evaluate('e=>e===document.activeElement')
            page.keyboard.press('Tab')
            choice = checked.first.element_handle()
            assert choice.evaluate('e=>e===document.activeElement')
            page.keyboard.press('Space')
            assert checked.evaluate_all('ns=>ns.map(n=>n.value)') == expected[1:]
            page.keyboard.press('Space')
            assert checked.evaluate_all('ns=>ns.map(n=>n.value)') == expected
            assert stake.input_value() == '2,15'
            review.focus()
            with page.expect_navigation(wait_until='networkidle'):
                page.keyboard.press('Enter')
            assert p['owned_preview_posts'] == ['/combinadas']
            assert page.locator('#combi-preview').is_visible()
            assert page.locator('#combi-preview input[name=pick_ids]').evaluate_all('ns=>ns.map(n=>n.value)') == expected
        assert calls == (len(p['odds_attempts']), len(p['prediction_attempts']))
        assert not errors and not p.get('unexpected_browser_requests') and before == persisted(p)
    finally:
        context.close()


def test_handoff_502_then_server_recovery_and_local_expiry(customer_cohort, browser):
    p = customer_cohort
    url = _four_owned(p)[-1]['handoff_url']
    before = persisted(p)
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    assert b'data-combi-proposed' not in p['clients']['free'].get(url).data
    context, page, requests, errors = open_owned_page(browser, p, url=url, assets_from_app=True)
    try:
        root = page.locator('#combi-manual-builder')
        status = root.locator('[data-combi-refresh-status]')
        selected = root.locator('[data-combi-session-selection] input:checked')
        initial = selected.evaluate_all('ns=>ns.map(n=>[n.value,n.dataset.combiEvidence,n.dataset.combiValidUntil])')
        assert len(initial) == 4
        stake = root.locator('input[name=stake]')
        stake.fill('3,12')
        attempts = []
        def outage(route):
            attempts.append(route.request.method)
            if len(attempts) == 1:
                return route.fulfill(status=502, body='temporarily unavailable')
            return route.fallback()
        page.route('**/api/client/combinadas?*', outage)
        def advance(seconds):
            p['current'][0] += timedelta(seconds=seconds)
            page.clock.fast_forward(seconds * 1000)
        advance(301)
        expect(status).to_contain_text('sin vigencia confirmada')
        assert root.locator('[data-combi-proposed][data-combi-unconfirmed]').count() == 4
        advance(295)
        assert attempts == ['GET']
        advance(6)
        expect(status).to_contain_text('Catálogo actualizado')
        assert attempts == ['GET','GET']
        assert not root.locator('[data-combi-unconfirmed]').count()
        assert selected.evaluate_all('ns=>ns.map(n=>[n.value,n.dataset.combiEvidence,n.dataset.combiValidUntil])') == initial
        assert stake.input_value() == '3,12' and stake.evaluate('n=>n===document.activeElement')
        assert root.locator('input[name=pick_ids]').evaluate_all('ns=>ns.length===new Set(ns.map(n=>n.value)).size')
        # Pass the original deadline. A successful response cannot revive it.
        page.unroute('**/api/client/combinadas?*', outage)
        advance(4 * 3600)
        expect(selected).to_have_count(4)
        expect(root.locator('[data-combi-session-selection] [data-combi-expired]')).to_have_count(4)
        expect(page.locator('[data-provider-valid-until][href]')).to_have_count(0)
        assert not p.get('owned_preview_posts') and not p.get('unexpected_browser_requests') and not errors
        assert before == persisted(p) and calls == (len(p['odds_attempts']), len(p['prediction_attempts']))
    finally:
        context.close()

def test_proposal_browse_keeps_bound_legs_and_rejects_late_replay(customer_cohort):
    from test_tipster_customer_journey import Forms, fields
    p = customer_cohort
    proposal = _four_owned(p, another_page=True)[-1]
    client = p['clients']['elite']
    before = persisted(p)
    first = Forms(client.get(proposal['handoff_url']).get_data(as_text=True)).manual()
    def checked(form):
        return [(item['value'], item['data-combi-evidence'], item['data-combi-valid-until'])
                for item in form['inputs'] if 'checked' in item and 'data-combi-proposed' in item]
    expected = checked(first)
    assert len(expected) == 4
    ids = [row[0] for row in expected]
    data = {**fields(first), 'pick_ids':ids, 'page':'2', 'stake':'2,15'}
    second = client.post('/combinadas', data=data)
    assert second.status_code == 200 and b'data-combi-page="2"' in second.data
    after = Forms(second.get_data(as_text=True)).manual()
    assert checked(after) == expected
    assert fields(after)['stake'] == '2,15'
    removed = {**fields(after), 'pick_ids':ids[1:], 'action':'browse', 'q':'Sin resultados'}
    changed = client.post('/combinadas', data=removed)
    assert changed.status_code == 200
    assert checked(Forms(changed.get_data(as_text=True)).manual()) == expected[1:]
    p['current'][0] += timedelta(hours=4)
    assert b'data-combi-proposed' not in client.get(proposal['handoff_url']).data
    expired = client.post('/combinadas', data={**fields(after), 'pick_ids':ids})
    assert expired.status_code == 409 and b'id="combi-preview"' not in expired.data
    assert persisted(p) == before

def test_confirmed_message_retires_when_tab_outlives_quote(customer_cohort, browser):
    p = customer_cohort
    ctx, page, requests, errors = open_owned_page(browser, p, url='/picks', assets_from_app=True)
    try:
        status = page.locator('[data-combi-view=provider] [data-combi-refresh-status]')
        p['current'][0] += timedelta(seconds=301)
        page.clock.fast_forward(301000)
        expect(status).to_contain_text('Pronósticos y cuotas actualizados')
        assert page.locator('a[data-provider-valid-until][href]').count() > 0
        # The controller defers replacement while typing. The local expiry veto
        # still runs and must retire both links and the earlier success notice.
        page.locator('.ns-jornada-filter-panel summary').click()
        query = page.locator('[data-provider-service-form] input[name=q]')
        query.fill('texto pendiente')
        p['current'][0] += timedelta(hours=4)
        page.clock.fast_forward(4 * 3600000)
        expect(page.locator('[data-provider-valid-until][href]')).to_have_count(0)
        expect(status).to_contain_text('dejado de estar disponibles')
        assert query.input_value() == 'texto pendiente'
        assert sum('view=provider' in req for req in requests) == 1
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        ctx.close()

@pytest.mark.parametrize('case', ['price', 'closed', 'recover', 'replacement', 'offline', 'expired'])
def test_proposal_unconfirmed_after_refresh(customer_cohort, browser, case):
    from contextlib import closing
    from test_tipster_customer_journey import store, payload, odds
    import sqlite3
    import json
    p = customer_cohort
    at = p['current'][0]
    proposal = store.read_provider_service(
        p['db'], p['identities']['elite']['id'], now=at)['provider_proposals'][-1]
    ctx, page, requests, errors = open_owned_page(browser, p, url=proposal['handoff_url'], assets_from_app=True)
    try:
        # Choose the original home/result quote, and another outcome for this event.
        box = page.locator('[data-combi-proposed][value*=":2:"]')
        assert box.count() == 1
        value = box.get_attribute('value')
        event = box.get_attribute('data-market-event')
        original = box.get_attribute('data-combi-evidence')
        form = page.locator('#combi-manual-builder')
        stake = form.locator('[name=stake]')
        stake.fill('1,21')
        def change(seconds):
            p['current'][0] += timedelta(seconds=seconds)
            page.clock.fast_forward(seconds*1000)
        def alter(mode):
            with closing(sqlite3.connect(p['db'])) as db, db:
                db.row_factory = sqlite3.Row
                sid = value.split(':')[1]
                row = db.execute('SELECT * FROM odds_snapshots WHERE id=?', (sid,)).fetchone()
                raw = json.loads(row['payload_json'])
                if mode == 'replacement':
                    mid = row['match_id']
                    match = dict(db.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone())
                    match['fixture_id'] = mid[3:]
                    feed = payload(fixture_id=int(mid[3:]),update=at.isoformat())['response'][0]
                    feed['bookmakers'][0]['bets'][0]['values'][2]['odd'] = '4.00'
                    assert odds._persist_fixture(db, match, feed, at)['inserted'] == 1
                    return
                raw['suspended'] = mode == 'closed'
                price = 4.0 if mode in ('price','recover') else 3.8
                raw['away'] = raw['outcomes'][2]['price'] = price
                db.execute('UPDATE odds_snapshots SET payload_json=?,away_price=? WHERE id=?',
                           (json.dumps(raw),str(price),sid))
        rest = form.locator('[data-combi-proposed]:checked').evaluate_all('ns=>ns.map(n=>n.value)')
        rest.remove(value)
        if case == 'offline':
            page.evaluate("window.dispatchEvent(new Event('offline'))")
        elif case == 'expired':
            # Only the selected leg crosses its clock. A later selection
            # from the same match is tested separately after the refresh.
            from datetime import datetime
            until = datetime.fromisoformat(box.get_attribute('data-combi-valid-until'))
            page.clock.set_system_time(until)
            page.clock.run_for(1001)
            assert box.get_attribute('data-combi-expired') == 'true'
        else:
            alter(case)
            change(301)
            expect(form.locator('[data-combi-refresh-status]')).to_contain_text('Revisa las condiciones')
        assert box.is_checked() and box.get_attribute('data-combi-evidence') == original
        if case != 'expired':
            assert box.get_attribute('data-combi-unconfirmed') == 'true'
        if case == 'recover':
            alter('original')
            change(301)
            expect(form.locator('[data-combi-refresh-status]')).to_contain_text('no se han sustituido')
            assert box.get_attribute('data-combi-unconfirmed') is None
            assert box.is_checked() and box.get_attribute('data-combi-evidence') == original
            assert 'condiciones nuevas' not in box.locator('..').inner_text()
        else:
            if case == 'replacement':
                other = form.locator('[data-combi-options] input[data-market-event="'+event+'"][value*=":2:"]:not(:disabled)').first
                assert other.get_attribute('value') != value
                other.check()
                assert other.is_checked()
            else:
                box.focus()
                page.keyboard.press('Space')
                assert stake.evaluate('n=>document.activeElement===n')
            assert box.count() == 0
            assert form.locator('[data-combi-proposed]:checked').evaluate_all('ns=>ns.map(n=>n.value)') == rest
            if case == 'price':
                fresh = form.locator('input[value="'+value+'"]')
                assert fresh.count() == 1 and fresh.is_enabled() and not fresh.is_checked()
                assert fresh.get_attribute('data-combi-evidence') != original
        assert stake.input_value() == '1,21' and not p.get('owned_preview_posts')
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        ctx.close()

@pytest.mark.parametrize('customer_cohort', [{'long_names': True}], indirect=True)
@pytest.mark.parametrize('width,height,js', [(320,640,False),(390,844,True),(1360,638,True)])
def test_card_team_market_and_original_price(browser, customer_cohort, tmp_path, width, height, js):
    from contextlib import closing
    from datetime import datetime
    import sqlite3
    from test_tipster_customer_journey import odds, payload
    p = customer_cohort
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    ctx, page, requests, errors = open_owned_page(
        browser, p, width=width, height=height, javascript=js, assets_from_app=True)
    try:
        cards = page.locator('[data-provider-match]')
        assert cards.count() == 3
        assert page.locator('[data-picks-workspace-nav] a').evaluate_all(
            'ns=>new Set(ns.map(n=>Math.round(n.getBoundingClientRect().top))).size') == 1
        for card, code in zip(cards.all(), ['1X','2','X2']):
            names = card.locator('.ns-fixture-team > span')
            home, away = names.all_inner_texts()
            assert 'Club Atlético' in home and 'Deportiva' in away
            assert names.last.bounding_box()['y'] > names.first.bounding_box()['y']
            assert card.locator('a[href^="/match/"]').count() == 1
            assert not card.locator('img').count()
            assert 'Madrid' in card.locator('header time').inner_text()
            assert 'LaLiga' in card.locator('.ns-fixture-meta').inner_text()
            selection = card.locator('.ns-jornada-selection')
            assert selection.locator('span').inner_text().endswith(': '+code)
            assert selection.locator('strong').inner_text() == {
                '1X': home+' o empate', '2': 'Gana '+away, 'X2': 'Empate o '+away}[code]
        fid = str(p['fids'][0])
        mid = 'af-'+fid
        first = page.locator('[data-provider-match="'+mid+'"]')
        price = first.locator('.ns-jornada-quote')
        original = price.locator('time').get_attribute('datetime')
        link = price.locator('a')
        initial = link.get_attribute('href')
        assert initial and 'Vigente' in price.inner_text()
        assert 'Casa verificada' in price.inner_text() and 'API-Football' in price.inner_text()
        basis = first.locator('[data-provider-original-advice]')
        basis.locator('summary').focus()
        page.keyboard.press('Enter')
        assert basis.locator('blockquote').inner_text() == 'Owned synthetic HTTP acceptance'
        assert 'No incluye goles' in basis.inner_text() and 'SHARK' in basis.inner_text()
        assert basis.locator('dd').all_inner_texts() == ['45%', '45%', '10%']
        assert basis.locator('dt').last.inner_text().endswith('Visitante')
        assert basis.locator('dt').evaluate_all("""ns => ns.every(n => {
            const r = document.createRange(), t = n.firstChild;
            r.setStart(t, t.data.indexOf('·')+2);
            r.setEnd(t, t.length);
            return r.getClientRects().length === 1 && n.scrollWidth <= n.clientWidth+1;
        })""")
        assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        page.screenshot(path=str(tmp_path/f'prediction-{width}.png'))
        if js:
            # One new authoritative, timestamped market in the disposable fixture.
            p['current'][0] += timedelta(seconds=301)
            at = p['current'][0]
            with closing(sqlite3.connect(p['db'])) as db, db:
                db.row_factory = sqlite3.Row
                match = dict(db.execute('SELECT * FROM matches WHERE id=?',(mid,)).fetchone())
                match['fixture_id'] = fid
                feed = payload(fixture_id=int(fid), update=at.isoformat())['response'][0]
                feed['bookmakers'][0]['bets'].append({'id':9912, 'name':'Double Chance', 'values':[
                    {'value':'Home/Draw','odd':'1.41'}, {'value':'Draw/Away','odd':'2.00'},
                    {'value':'Home/Away','odd':'1.25'}]})
                assert odds._persist_fixture(db, match, feed, at)['inserted'] == 2
            page.clock.fast_forward(301000)
            expect(price.locator('strong')).to_contain_text('1.41')
            updated = price.locator('time').get_attribute('datetime')
            assert updated != original and datetime.fromisoformat(updated) == at
            assert initial != link.get_attribute('href')
            assert basis.locator('summary').evaluate('n=>document.activeElement===n && n.parentElement.open')
            end = datetime.fromisoformat(link.get_attribute('data-provider-valid-until'))
            page.clock.set_system_time(end)
            page.clock.run_for(1001)
            assert link.get_attribute('href') is None and 'vencida' in link.inner_text()
            assert not price.locator('.ns-quote-current').is_visible()
            assert price.locator('time').get_attribute('datetime') == updated
            page.screenshot(path=str(tmp_path/f'expired-{width}.png'))
            p['current'][0] = end + timedelta(seconds=301)
            page.clock.fast_forward(301000)
        else:
            p['current'][0] += timedelta(hours=4)
            assert page.goto('http://jornada-owned.test/picks').status == 200
        expect(first.locator('.ns-quote-pending')).to_be_visible()
        assert first.locator('a').count() == 1
        match_link = first.locator('h3').get_by_role('link')
        assert match_link.get_attribute('href') == '/match/'+mid
        expect(match_link).to_contain_text('Ver partido')
        expect(match_link).to_contain_text('Club Atlético')
        assert not first.locator('a[data-provider-valid-until]').count()
        page.screenshot(path=str(tmp_path/f'unquoted-{width}.png'))
        assert calls == (len(p['odds_attempts']), len(p['prediction_attempts']))
        assert not p.get('unexpected_browser_requests') and not errors
    finally:
        ctx.close()


@pytest.mark.parametrize('browse, js',[(False,False),(True,False),(False,True)])
def test_first_preview_requires_accepting_changed_price(customer_cohort, browser, browse, js):
    from contextlib import closing
    import sqlite3
    import json
    p = customer_cohort
    proposal = _four_owned(p, another_page=True)[-1]
    ctx, page, reqs, errors = open_owned_page(browser,p,width=320,height=680,javascript=js,
        assets_from_app=True,allow_preview_post=True,url=proposal['handoff_url'])
    try:
        box = page.locator('[data-combi-proposed][value*=":2:"]')
        assert box.count()==1
        value = box.get_attribute('value')
        before = box.get_attribute('data-combi-evidence')
        form = page.locator('#combi-manual-builder')
        assert '3.8' in box.locator('..').inner_text()
        all_ids = form.locator('input:checked').evaluate_all("ns=>ns.map(n=>n.value)")
        assert len(all_ids)==4
        form.locator('[name=stake]').fill('2,15')
        calls = (len(p['odds_attempts']),len(p['prediction_attempts']))
        with closing(sqlite3.connect(p['db'])) as db, db:
            sid = value.split(':')[1]
            raw = json.loads(db.execute('SELECT payload_json FROM odds_snapshots WHERE id=?',(sid,)).fetchone()[0])
            raw['away'] = raw['outcomes'][2]['price'] = 4.0
            db.execute('UPDATE odds_snapshots SET payload_json=?,away_price=? WHERE id=?',(json.dumps(raw),'4.0',sid))
        changed = persisted(p)
        button = page.locator('button[name=page][value="2"]') if browse else form.locator('.ns-market-review-bar button')
        assert button.count()==1
        button.focus()
        with page.expect_navigation(wait_until='networkidle') as nav:
            page.keyboard.press('Enter')
        code = nav.value.status
        option = form.locator('[name=pick_ids][value="'+value+'"]')
        assert not errors and not p.get('unexpected_browser_requests') and changed==persisted(p)
        assert calls == (len(p['odds_attempts']),len(p['prediction_attempts']))
        assert code==409
        assert page.locator('#combi-preview').count()==0
        assert option.count()==1 and not option.is_checked()
        assert option.get_attribute('data-combi-evidence') != before
        comparison = option.locator('..')
        assert 'Cuota elegida · 3.8' in comparison.inner_text()
        assert 'Lectura actual · Casa verificada · 4.0' in comparison.inner_text()
        assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        if browse:
            assert page.locator('[data-combi-page]').get_attribute('data-combi-page') == '2'
        assert 'ha cambiado' in page.locator('.ns-combi-error').inner_text()
        assert form.locator('input:checked').evaluate_all("ns=>ns.map(n=>n.value)") == [i for i in all_ids if i!=value]
        assert form.locator('[name=stake]').input_value()=='2,15'
        option.focus()
        page.keyboard.press('Space')
        assert option.is_checked()
        review = form.locator('.ns-market-review-bar button')
        review.focus()
        with page.expect_navigation(wait_until='networkidle') as again:
            page.keyboard.press('Enter')
        assert again.value.status == 200
        assert page.locator('#combi-preview button[type=submit]').is_visible()
        assert page.locator('#combi-preview input[name=pick_ids]').evaluate_all('ns=>ns.map(n=>n.value)') == all_ids
        assert page.locator('#combi-preview input[name=stake]').input_value() == '2.15'
        assert '4.0' in page.locator('#combi-preview ol').inner_text()
        assert '3.8' not in page.locator('#combi-preview ol').inner_text()
        assert not errors and not p.get('unexpected_browser_requests') and changed==persisted(p)
        assert calls == (len(p['odds_attempts']),len(p['prediction_attempts']))
    finally:
        ctx.close()


def test_first_preview_price_note_cannot_grant_access_or_supply_odds(customer_cohort):
    from test_tipster_customer_journey import Forms, fields
    p = customer_cohort
    proposal = _four_owned(p)[-1]
    ids = [leg['id'] for leg in proposal['legs']]
    client = p['clients']['elite']
    before = persisted(p)
    initial = fields(Forms(client.get(proposal['handoff_url']).get_data(as_text=True)).manual())
    data = {**initial,'pick_ids':ids,'odds':'99.876','stake':'1,20'}
    fresh = client.post('/combinadas',data=data)
    assert fresh.status_code == 200 and b'id="combi-preview"' in fresh.data
    assert b'99.876' not in fresh.data and b'3.8' in fresh.data
    for invalid in ('','wrong',initial['shown_choices']+'x'):
        rejected = client.post('/combinadas',data={**data,'shown_choices':invalid})
        assert rejected.status_code == 409 and b'id="combi-preview"' not in rejected.data
        assert 'Cuota anterior sin confirmar' in rejected.get_data(as_text=True)
        assert not any('checked' in field for field in Forms(rejected.get_data(as_text=True)).manual()['inputs'])
    # A note for a different account must not confirm or disclose a prior price.
    other = p['clients']['pro']
    other_csrf = Forms(other.get('/combinadas').get_data(as_text=True)).csrf
    over_limit = other.post('/combinadas',data={**data,'csrf_token':other_csrf})
    assert over_limit.status_code == 400 and b'id="combi-preview"' not in over_limit.data
    assert 'partidos distintos' in over_limit.get_data(as_text=True)
    switched = other.post('/combinadas',data={**data,'pick_ids':ids[:2],'csrf_token':other_csrf})
    assert switched.status_code == 409 and b'id="combi-preview"' not in switched.data
    assert 'Cuota elegida ·' not in switched.get_data(as_text=True)
    free = p['clients']['free']
    free_csrf = Forms(free.get('/combinadas').get_data(as_text=True)).csrf
    denied = free.post('/combinadas',data={**data,'csrf_token':free_csrf})
    assert denied.status_code == 403 and b'data-combi-proposed' not in denied.data
    assert client.post('/combinadas',data={**data,'csrf_token':''}).status_code == 403
    assert before == persisted(p)


def test_selection_receipt_retires_on_session_loss(browser, customer_cohort):
    p = customer_cohort
    proposal = _four_owned(p)[-1]
    ctx, page, reqs, errors = open_owned_page(browser, p, url=proposal['handoff_url'], assets_from_app=True)
    try:
        form = page.locator('#combi-manual-builder')
        note = form.locator('input[name=shown_choices]')
        assert note.count() == 1 and note.input_value()
        with p['clients']['elite'].session_transaction() as session:
            session.clear()
        p['current'][0] += timedelta(seconds=301)
        with page.expect_response('**/api/client/combinadas?*') as response:
            page.clock.fast_forward(301000)
        assert response.value.status == 401
        expect(note).to_have_count(0)
        expect(form.locator('[data-combi-proposed]')).to_have_count(0)
        expect(form.locator('.ns-market-review-bar button')).to_be_disabled()
        assert not errors and not p.get('unexpected_browser_requests') and not p.get('owned_preview_posts')
    finally:
        ctx.close()
