"""Finite read-only browser controls against actual own App responses/served JS."""
from contextlib import closing
from datetime import timedelta
import sqlite3

import pytest
from playwright.sync_api import expect
from test_tipster_customer_journey import customer_cohort, open_owned_page, browser
from test_statistics_refresh_integration import offline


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


@pytest.mark.parametrize('url', ['/combinadas', '/picks', '/app'])
def test_buffered_response_cannot_reconfirm_after_offline(browser, customer_cohort, url):
    p = customer_cohort
    context, page, requests, errors = open_owned_page(browser, p, url=url)
    try:
        root = page.locator('[data-combi-as-of]')
        assert root.count() == 1
        assert root.locator('a[data-provider-valid-until][href],input[data-market-choice]:enabled').count() > 0
        before_calls = len(p['odds_attempts']), len(p['prediction_attempts'])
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
        p['current'][0] += timedelta(minutes=5)
        page.clock.run_for(300001)
        page.wait_for_function('window.ownedBuffered === true')
        context.set_offline(True)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('Sin conexión')
        page.evaluate('window.ownedRelease()')
        page.wait_for_timeout(50)
        expect(root.locator('a[data-provider-valid-until][href],input[data-market-choice]:enabled')).to_have_count(0)
        expect(root.locator('[data-combi-refresh-status]')).to_contain_text('Sin conexión')
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == before_calls
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize('url', ['/picks', '/app'])
@pytest.mark.parametrize('denial', [401, 403])
def test_actual_denial_retires_restricted_provider_content(browser, customer_cohort, url, denial):
    p = customer_cohort
    context, page, requests, errors = open_owned_page(browser, p, url=url)
    try:
        root = page.locator('[data-combi-view=provider]')
        assert root.locator('[data-provider-match]').count() == 3
        before_calls = len(p['odds_attempts']), len(p['prediction_attempts'])
        if denial == 401:
            with p['clients']['elite'].session_transaction() as session:
                session.clear()
        else:
            with closing(sqlite3.connect(p['db'])) as conn, conn:
                conn.execute("UPDATE users SET role='FREE',membership='FREE' WHERE id=?", (p['identities']['elite']['id'],))
        observed = []
        def verify_response(route):
            response = p['clients']['elite'].get('/api/client/combinadas?view=provider')
            observed.append(response.status_code)
            assert response.status_code == denial
            route.fulfill(status=response.status_code, content_type='application/json', body=response.data)
        page.route('**/api/client/combinadas?*', verify_response)
        p['current'][0] += timedelta(minutes=5)
        page.clock.run_for(300001)
        page.wait_for_timeout(50)
        assert observed == [denial]
        expect(root.locator('[data-provider-match]')).to_have_count(0)
        expect(root.locator('a[data-provider-valid-until][href]')).to_have_count(0)
        assert page.locator('h1').count() > 0
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == before_calls
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()
