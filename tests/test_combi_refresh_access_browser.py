"""Finite read-only browser controls against actual own App responses/served JS."""
from contextlib import closing
from datetime import timedelta
import sqlite3
from urllib.parse import urlsplit, parse_qs

import pytest
from playwright.sync_api import expect
from test_tipster_customer_journey import customer_cohort, open_owned_page, browser, Forms, fields
from test_statistics_refresh_integration import offline
from test_prediction_receipt_admin import _login
from engines import combi_match_catalogue as catalogue


@pytest.mark.parametrize('denial', [401, 403])
def test_provider_denial_server_rechecks_existing_actor(customer_cohort, denial):
    p = customer_cohort
    client = p['clients']['elite']
    before = client.get('/api/client/combinadas?view=provider')
    assert before.status_code == 200 and 'data-provider-match' in before.json['html']
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    if denial == 401:
        with client.session_transaction() as session:
            session.clear()
    else:
        with closing(sqlite3.connect(p['db'])) as conn, conn:
            conn.execute("UPDATE users SET role='FREE',membership='FREE' WHERE id=?", (p['identities']['elite']['id'],))
    response = client.get('/api/client/combinadas?view=provider')
    assert response.status_code == denial
    assert response.json['ok'] is False
    assert 'html' not in response.json and 'provider_html' not in response.json
    assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == calls


def _buffer_next_response(page):
    # Delay only the final read of an actual App response, after its bytes
    # arrived. The production consumer/HTML/JSON and server actor stay real.
    page.evaluate('''() => {
      const original = window.fetch.bind(window);
      window.fetch = async (...args) => {
        const response = await original(...args);
        if (String(args[0]).startsWith('/api/client/combinadas?') && !window.ownedGateUsed) {
          window.ownedGateUsed = true;
          const makeReader = response.body.getReader.bind(response.body);
          response.body.getReader = () => {
            const reader = makeReader();
            return {
              async read() {
                const part = await reader.read();
                if (part.done) {
                  window.ownedBuffered = true;
                  await new Promise(resolve => { window.ownedRelease = resolve; });
                }
                return part;
              },
              cancel: (...values) => reader.cancel(...values)
            };
          };
        }
        return response;
      };
    }''')


@pytest.mark.parametrize('url,selected', [('/combinadas', False), ('/picks', False),
    ('/app', False), ('/combinadas', True)])
def test_buffered_response_cannot_reconfirm_after_offline(browser, customer_cohort, url, selected):
    p = customer_cohort
    context, page, requests, errors = open_owned_page(browser, p, url=url, assets_from_app=True)
    try:
        root = page.locator('[data-combi-as-of]')
        assert root.count() == 1
        assert root.locator('a[data-provider-valid-until][href],input[data-market-choice]:enabled').count() > 0
        assert any('/static/combinadas.js?v=combi-access-boundary-1' in x for x in requests)
        original = None
        if selected:
            card = root.locator('[data-market-match]').first
            card.locator('details.ns-market-quotes>summary').click()
            choice = card.locator('input[data-market-choice]:enabled').first
            choice.check()
            original = (choice.input_value(), choice.get_attribute('data-combi-evidence'), choice.get_attribute('data-combi-valid-until'))
        before_calls = len(p['odds_attempts']), len(p['prediction_attempts'])
        _buffer_next_response(page)
        p['current'][0] += timedelta(minutes=5)
        page.clock.run_for(300001)
        page.wait_for_function('window.ownedBuffered === true')
        context.set_offline(True)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('Sin conexión')
        page.evaluate('window.ownedRelease()')
        page.wait_for_timeout(50)
        expect(root.locator('a[data-provider-valid-until][href],input[data-market-choice]:enabled:not(:checked)')).to_have_count(0)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('Sin conexión')
        if selected:
            expect(choice).to_be_checked()
            expect(choice).to_have_attribute('data-combi-unconfirmed', 'true')
            assert (choice.input_value(), choice.get_attribute('data-combi-evidence'), choice.get_attribute('data-combi-valid-until')) == original
        read_count = sum('/api/client/combinadas?' in x for x in requests)
        page.evaluate("window.dispatchEvent(new Event('online'))")
        p['current'][0] += timedelta(seconds=31)
        page.clock.run_for(31000)
        assert sum('/api/client/combinadas?' in x for x in requests) == read_count
        with page.expect_response('**/api/client/combinadas?*'):
            context.set_offline(False)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('actualizado')
        assert sum('/api/client/combinadas?' in x for x in requests) == read_count + 1
        if selected:
            checked = root.locator('input[name=pick_ids]:checked')
            assert checked.count() == 1
            assert (checked.input_value(), checked.get_attribute('data-combi-evidence'), checked.get_attribute('data-combi-valid-until')) == original
            assert checked.get_attribute('data-combi-unconfirmed') is None
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == before_calls
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize('url', ['/picks', '/app', '/combinadas'])
@pytest.mark.parametrize('denial', [401, 403])
def test_actual_denial_retires_restricted_provider_content(browser, customer_cohort, url, denial):
    p = customer_cohort
    context, page, requests, errors = open_owned_page(browser, p,
        url=url + ('?q=Owned+HTTP' if url == '/combinadas' else ''), assets_from_app=True)
    try:
        root = page.locator('[data-combi-as-of]')
        marker = '[data-market-match]' if url == '/combinadas' else '[data-provider-match]'
        assert root.locator(marker).count() == 3
        if url != '/combinadas':
            root.locator('a[data-provider-valid-until][href]').first.focus()
        before_calls = len(p['odds_attempts']), len(p['prediction_attempts'])
        if denial == 401:
            with p['clients']['elite'].session_transaction() as session:
                session.clear()
        else:
            with closing(sqlite3.connect(p['db'])) as conn, conn:
                conn.execute("UPDATE users SET role='FREE',membership='FREE' WHERE id=?", (p['identities']['elite']['id'],))
        observed = []
        def verify_response(route):
            response = p['clients']['elite'].get('/api/client/combinadas?view=' + ('catalogue' if url == '/combinadas' else 'provider'))
            observed.append(response.status_code)
            assert response.status_code == denial
            route.fulfill(status=response.status_code, content_type='application/json', body=response.data)
        page.route('**/api/client/combinadas?*', verify_response)
        p['current'][0] += timedelta(minutes=5)
        page.clock.run_for(300001)
        page.wait_for_timeout(50)
        assert observed == [denial]
        expect(root.locator(marker)).to_have_count(0)
        expect(root.locator('a[data-provider-valid-until][href]')).to_have_count(0)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('sesión o acceso ha cambiado')
        if url != '/combinadas':
            assert root.locator('[data-combi-refresh-status]').evaluate('(e)=>e===document.activeElement')
        link = root.get_by_role('link', name='Comprobar acceso', exact=True)
        destination = urlsplit(link.get_attribute('href'))
        assert not destination.netloc and destination.path == url
        if url == '/combinadas':
            assert parse_qs(destination.query)['q'] == ['Owned HTTP']
            assert root.locator('input[name=q]').input_value() == 'Owned HTTP'
        assert page.locator('h1').count() > 0
        p['current'][0] += timedelta(seconds=31)
        page.clock.run_for(31000)
        page.evaluate("window.dispatchEvent(new Event('online'))")
        page.wait_for_timeout(50)
        assert observed == [denial]
        p['current'][0] += timedelta(seconds=270)
        with page.expect_response('**/api/client/combinadas?*'):
            page.clock.run_for(270000)
        assert observed == [denial, denial]
        expect(root.locator(marker)).to_have_count(0)
        p['current'][0] += timedelta(seconds=301)
        page.clock.run_for(301000)
        assert observed == [denial, denial], 'second denial retains the existing ten-minute backoff'
        if denial == 401:
            p['clients']['elite'] = _login(p['a'], {'client': p['identities']['elite']}, p['password'], 'client')
        else:
            with closing(sqlite3.connect(p['db'])) as conn, conn:
                conn.execute("UPDATE users SET role='ELITE',membership='ELITE' WHERE id=?", (p['identities']['elite']['id'],))
        page.unroute('**/api/client/combinadas?*', verify_response)
        with page.expect_response(lambda response: urlsplit(response.url).path == url):
            root.get_by_role('link', name='Comprobar acceso', exact=True).click()
        page.wait_for_load_state('networkidle')
        expect(root).to_have_attribute('data-combi-refresh-started', 'true')
        expect(root.locator(marker)).to_have_count(3)
        if url == '/combinadas':
            assert root.locator('input[name=q]').input_value() == 'Owned HTTP'
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == before_calls
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize('url', ['/picks', '/app'])
def test_temporary_read_failure_keeps_labelled_history_until_new_server_read(browser, customer_cohort, monkeypatch, url):
    p = customer_cohort
    context, page, requests, errors = open_owned_page(browser, p, url=url, assets_from_app=True)
    try:
        root = page.locator('[data-combi-as-of]')
        cards = root.locator('[data-provider-match]')
        before = cards.all_inner_texts()
        # Emulate a browser that ignores the relational selector. Retiring the
        # link must also remove the positive status from the accessible DOM.
        page.evaluate("""() => {
            for (const sheet of document.styleSheets) {
                for (let i=sheet.cssRules.length-1;i>=0;i--) {
                    const rule = sheet.cssRules[i];
                    if (rule.selectorText?.includes(':has(') &&
                        rule.selectorText.includes('.ns-quote-current')) sheet.deleteRule(i);
                }
            }
        }""")
        def original_terms():
            return cards.evaluate_all("""ns => ns.map(card => [
                card.dataset.providerMatch, card.querySelector('header').textContent,
                card.querySelector('.ns-jornada-selection').textContent,
                card.querySelector('.ns-jornada-quote b').textContent,
                card.querySelector('.ns-quote-book').textContent,
                card.querySelector('.ns-jornada-quote small').textContent,
                card.querySelector('.ns-jornada-quote time').dateTime,
                card.querySelector('[data-provider-original-advice]').textContent
            ])""")
        terms = original_terms()
        assert len(terms) == 3 and all('Vigente' in item for item in before)
        expect(cards.locator('.ns-quote-current:visible')).to_have_count(3)
        original = catalogue.provider_opportunities
        def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError('Owned temporary quote read failure')
        monkeypatch.setattr(catalogue, 'provider_opportunities', unavailable)
        calls = len(p['odds_attempts']), len(p['prediction_attempts'])
        p['current'][0] += timedelta(minutes=5)
        page.clock.run_for(300001)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('Lectura histórica conservada')
        # The historical price, clock and forecast stay identical. Only the
        # defunct action changes to an explicit unconfirmed state until recovery.
        assert any('Añadir al borrador' in item for item in before)
        assert original_terms() == terms
        expect(cards.locator('.ns-quote-current')).to_have_count(0)
        expect(cards.locator('.ns-jornada-quote a[aria-disabled=true]:not([href])')).to_have_count(3)
        assert [' '.join(item.split()) for item in cards.all_inner_texts()] == [
            ' '.join(item.replace('Vigente', '').replace(
                'Añadir al borrador', 'Vigencia sin confirmar · vuelve a revisar').split())
            for item in before]
        expect(root.locator('a[data-provider-valid-until][href]')).to_have_count(0)
        monkeypatch.setattr(catalogue, 'provider_opportunities', original)
        # The asynchronous failure records its deadline after the first timer
        # tick; advance beyond that deadline's next one-second timer tick.
        p['current'][0] += timedelta(seconds=301)
        page.clock.run_for(301000)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('actualizado')
        assert cards.all_inner_texts() == before
        assert original_terms() == terms
        expect(cards.locator('.ns-quote-current:visible')).to_have_count(3)
        expect(cards.locator('.ns-jornada-quote a[href]:not([aria-disabled=true])')).to_have_count(3)
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == calls
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize('denial', [401, 403])
def test_denial_retires_pending_preview_without_saving_or_replaying(browser, customer_cohort, denial):
    p = customer_cohort
    client = p['clients']['elite']
    entry = Forms(client.get('/combinadas').get_data(as_text=True))
    submitted = fields(entry.manual())
    submitted['pick_ids'] = [next(c['value'] for c in entry.choices if c['match_id'] == 'af-' + str(fid) and 'disabled' not in c) for fid in p['fids'][:2]]
    preview = client.post(entry.manual()['attrs']['action'], data=submitted)
    assert preview.status_code == 200
    save = Forms(preview.get_data(as_text=True)).save()
    assert client.post(save['attrs']['action'], data=fields(save)).status_code == 303
    context, page, requests, errors = open_owned_page(browser, p, url='/combinadas', assets_from_app=True, allow_preview_post=True)
    try:
        for fid in p['fids'][:2]:
            card = page.locator('[data-market-match="af-' + str(fid) + '"]')
            card.locator('details.ns-market-quotes>summary').click()
            card.locator('input[data-market-choice]:enabled').first.check()
        page.locator('#combi-manual-builder').get_by_role('button', name='Revisar combinada', exact=True).click()
        page.wait_for_selector('#combi-preview')
        assert page.locator('#combi-preview input[name=revision]').count() == 1
        original_stake = page.locator('#combi-manual-builder input[name=stake]').input_value()
        page.locator('#combi-preview button[type=submit]').focus()
        assert p['owned_preview_posts'] == ['/combinadas']
        history = page.locator('#combinadas-guardadas')
        assert history.locator('details').count() == 1
        with closing(sqlite3.connect(p['db'])) as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_combi_drafts'").fetchone()
            saved = conn.execute('SELECT id,payload_json FROM client_combi_drafts').fetchall() if exists else None
        if denial == 401:
            with p['clients']['elite'].session_transaction() as session:
                session.clear()
        else:
            with closing(sqlite3.connect(p['db'])) as conn, conn:
                conn.execute("UPDATE users SET role='FREE',membership='FREE' WHERE id=?", (p['identities']['elite']['id'],))
        p['current'][0] += timedelta(minutes=5)
        page.clock.run_for(300001)
        expect(page.locator('[data-combi-refresh-status]')).to_contain_text('sesión o acceso ha cambiado')
        assert page.locator('[data-combi-refresh-status]').evaluate('(e)=>e===document.activeElement')
        assert page.locator('#combi-preview').inner_text() == ''
        assert page.locator('#combi-preview input,#combi-preview button,#combi-preview a').count() == 0
        assert page.locator('#combi-manual-builder input[name=pick_ids]').count() == 0
        assert page.locator('#combi-manual-builder input[name=stake]').input_value() == original_stake
        assert history.locator('details,a[href*="borrador="]').count() == 0
        assert 'se conservan' in history.inner_text()
        assert p['owned_preview_posts'] == ['/combinadas']
        with closing(sqlite3.connect(p['db'])) as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_combi_drafts'").fetchone()
            assert (conn.execute('SELECT id,payload_json FROM client_combi_drafts').fetchall() if exists else None) == saved
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize('url,gesture', [
    ('/combinadas', 'select'), ('/combinadas', 'search'), ('/picks', 'search'),
    ('/app', 'expire'), ('/picks', 'temporary'),
])
def test_refresh_discard_reports_edit_and_keeps_stronger_warning(browser, customer_cohort, monkeypatch, url, gesture):
    p = customer_cohort
    context, page, requests, errors = open_owned_page(browser, p, url=url, assets_from_app=True)
    try:
        root = page.locator('[data-combi-as-of]')
        status = root.locator('[data-combi-refresh-status]')
        expect(status).to_have_attribute('role', 'status')
        attempts = len(p['odds_attempts']), len(p['prediction_attempts'])
        if gesture == 'temporary':
            def unavailable(*args, **kwargs):
                raise sqlite3.OperationalError('Owned temporary quote read failure')
            with monkeypatch.context() as patch:
                patch.setattr(catalogue, 'provider_opportunities', unavailable)
                p['current'][0] += timedelta(minutes=5)
                page.clock.fast_forward(300001)
                expect(status).to_contain_text('Lectura histórica conservada')
        else:
            p['current'][0] += timedelta(minutes=5)
            page.clock.fast_forward(300001)
            expect(status).to_contain_text('actualizado')
        _buffer_next_response(page)
        p['current'][0] += timedelta(minutes=5, seconds=1)
        page.clock.fast_forward(301000)
        page.wait_for_function('window.ownedBuffered === true')
        root.locator('[data-combi-options]').evaluate('(n) => { window.ownedFirst = n.firstElementChild; }')
        if gesture == 'select':
            card = root.locator('[data-market-match]').first
            card.locator('details.ns-market-quotes>summary').click()
            field = card.locator('input[data-market-choice]:enabled').first
            field.check()
            selection = (field.input_value(), field.get_attribute('data-combi-evidence'),
                         field.get_attribute('data-combi-valid-until'))
        else:
            root.locator('.ns-market-search>summary' if url == '/combinadas' else '.ns-jornada-filter-panel>summary').click()
            field = root.locator('input[name=q]')
            field.fill('Owned HTTP')
        field.focus()
        if gesture == 'expire':
            assert root.locator('a[data-provider-valid-until][href]').count() > 0
            page.clock.set_system_time(p['current'][0] + timedelta(hours=4))
            page.clock.run_for(1001)
            expect(status).to_contain_text('han dejado de estar disponibles')
        page.evaluate('''() => new Promise(resolve => {
            window.ownedRelease();
            const pipe = new MessageChannel();
            pipe.port1.onmessage = () => resolve(true);
            pipe.port2.postMessage(null);
        })''')
        if gesture == 'expire':
            expect(status).to_contain_text('han dejado de estar disponibles')
            expect(root.locator('a[data-provider-valid-until][href]')).to_have_count(0)
        elif gesture == 'temporary':
            expect(status).to_contain_text('Lectura histórica conservada')
            expect(root.locator('a[data-provider-valid-until][href]')).to_have_count(0)
        else:
            expect(status).to_contain_text('La vista no se actualizó')
            expect(status).not_to_contain_text('actualizado')
        expect(field).to_be_focused()
        assert page.evaluate('window.ownedFirst.isConnected')
        if gesture == 'select':
            expect(field).to_be_checked()
            assert (field.input_value(), field.get_attribute('data-combi-evidence'),
                    field.get_attribute('data-combi-valid-until')) == selection
        else:
            expect(field).to_have_value('Owned HTTP')
        assert sum('/api/client/combinadas?' in x for x in requests) == 2
        if gesture != 'expire':
            field.blur()
            p['current'][0] += timedelta(minutes=5, seconds=1)
            page.clock.fast_forward(301000)
            expect(status).to_contain_text('actualizado')
            assert sum('/api/client/combinadas?' in x for x in requests) == 3
            if gesture == 'select':
                retained = root.locator('input[name=pick_ids]:checked')
                expect(retained).to_have_count(1)
                assert retained.input_value() == selection[0]
            else:
                assert parse_qs(urlsplit(next(x for x in reversed(requests)
                                             if '/api/client/combinadas?' in x)).query)['q'] == ['Owned HTTP']
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == attempts
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


def _owned_saved_review(p, size):
    client = p['clients']['elite']
    entry = Forms(client.get('/combinadas').get_data(as_text=True))
    data = fields(entry.manual())
    data['pick_ids'] = [
        next(c['value'] for c in entry.choices
             if c['match_id'] == 'af-' + str(fid) and 'disabled' not in c)
        for fid in p['fids'][:size]
    ]
    preview = client.post(entry.manual()['attrs']['action'], data=data)
    assert preview.status_code == 200 and len(set(data['pick_ids'])) == size
    save = Forms(preview.get_data(as_text=True)).save()
    assert client.post(save['attrs']['action'], data=fields(save)).status_code == 303
    with closing(sqlite3.connect(p['db'])) as db:
        [(identifier, original)] = db.execute(
            'SELECT id,payload_json FROM client_combi_drafts WHERE user_id=?',
            (p['identities']['elite']['id'],)).fetchall()
    return identifier, original


@pytest.mark.parametrize('width,size,javascript', [(390, 2, True), (1440, 3, True), (320, 3, False)])
def test_saved_review_is_a_dated_read_not_a_live_quote(browser, customer_cohort, width, size, javascript):
    p = customer_cohort
    attempts = len(p['odds_attempts']), len(p['prediction_attempts'])
    key, original = _owned_saved_review(p, size)
    url = '/combinadas?borrador=' + key
    assert p['clients']['other'].get(url).status_code == 404
    api = '/api/client/combinadas/' + key + '/review'
    first = p['clients']['elite'].get(api).get_json()['review']
    assert first['can_prepare'] and len(first['comparisons']) == size
    context, page, requests, errors = open_owned_page(
        browser, p, url=url, width=width, javascript=javascript, assets_from_app=True)
    try:
        panel = page.locator('[data-combi-review]')
        prices = panel.locator('article').all_inner_texts()
        assert len(prices) == size
        original_url = page.url
        p['current'][0] += timedelta(hours=4)
        if javascript:
            page.clock.fast_forward(14401000)
            expect(page.locator('[data-combi-refresh-status]')).to_contain_text('Catálogo actualizado')
            assert sum('/api/client/combinadas?' in x for x in requests) == 1
        updated = p['clients']['elite'].get(api).get_json()['review']
        assert not updated['can_prepare'] and updated['blocked_count'] == size
        assert 'Cuota actual utilizable' not in panel.inner_text()
        assert panel.locator('article').all_inner_texts() == prices
        assert panel.locator('time[datetime]').first.get_attribute('datetime') == first['checked_at']
        assert panel.get_by_text('Cuota válida al revisar', exact=True).count() == size
        assert 'El catálogo se actualiza por separado' in panel.inner_text()
        if javascript:
            assert panel.locator('a[href="#combi-preview"]').count() == 0
            expect(page.locator('#combi-preview button[type=submit]')).to_be_disabled()
        link = panel.get_by_role('link', name='Volver a comprobar las cuotas en otra pestaña')
        assert link.get_attribute('rel') == 'noopener noreferrer'
        link.focus()
        with context.expect_page() as pending:
            page.keyboard.press('Enter')
        new = pending.value
        new.wait_for_load_state('networkidle')
        target = urlsplit(new.url)
        assert target.path == '/combinadas' and parse_qs(target.query) == {'borrador': [key]}
        assert target.fragment == 'revision-borrador'
        assert new.evaluate("window.opener === null && document.referrer === ''")
        reopened = new.locator('[data-combi-review]')
        assert reopened.get_by_text('Cuota no utilizable al revisar', exact=True).count() == size
        assert reopened.locator('time[datetime]').first.get_attribute('datetime') == updated['checked_at']
        assert reopened.locator('a[href="#combi-preview"]').count() == 0
        assert new.locator('#combi-preview button[type=submit]').count() == 0
        assert page.url == original_url and panel.locator('article').all_inner_texts() == prices
        assert all(tab.evaluate('document.documentElement.scrollWidth <= innerWidth') for tab in (page,new))
        with closing(sqlite3.connect(p['db'])) as db:
            assert db.execute('SELECT id,payload_json FROM client_combi_drafts WHERE user_id=?',
                              (p['identities']['elite']['id'],)).fetchall() == [(key, original)]
        assert attempts == (len(p['odds_attempts']), len(p['prediction_attempts']))
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize('denial', [401, 403])
def test_saved_review_is_removed_on_lost_access(browser, customer_cohort, denial):
    p = customer_cohort
    key, original = _owned_saved_review(p, 2)
    context, page, _, errors = open_owned_page(browser, p, url='/combinadas?borrador=' + key, assets_from_app=True)
    try:
        panel = page.locator('[data-combi-review]')
        assert panel.locator('article').count() == 2
        panel.locator('a').first.focus()
        if denial == 401:
            with p['clients']['elite'].session_transaction() as session:
                session.clear()
        else:
            with closing(sqlite3.connect(p['db'])) as db, db:
                db.execute("UPDATE users SET role='FREE',membership='FREE' WHERE id=?", (p['identities']['elite']['id'],))
        p['current'][0] += timedelta(minutes=5)
        page.clock.fast_forward(300001)
        status = page.locator('[data-combi-refresh-status]')
        expect(status).to_contain_text('sesión o acceso ha cambiado')
        assert panel.count() == 0
        expect(status).to_be_focused()
        assert page.locator('#combi-preview button, a[target="_blank"][href*="borrador="]').count() == 0
        with closing(sqlite3.connect(p['db'])) as db:
            assert db.execute('SELECT id,payload_json FROM client_combi_drafts WHERE user_id=?',
                              (p['identities']['elite']['id'],)).fetchall() == [(key, original)]
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()
