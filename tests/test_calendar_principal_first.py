"""Actual own App/calendar, normal client roles, native fixtures and served assets."""
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
import json
import sqlite3

import pytest
from flask import template_rendered
from test_tipster_customer_journey import customer_cohort, open_owned_page, browser
from test_statistics_refresh_integration import fixture_payload
from engines import api_football_live_tracker_engine as live
from engines.competition_presentation_engine import competition_presentation_sections


def seed_calendar(p, *, large=False):
    competitions = [(140, 'LaLiga EA Sports', 'Spain'), (141, 'Segunda División', 'Spain'),
                    (190, 'Liga F', 'Spain'), (435, 'Primera Federación - Group 1', 'Spain'),
                    (999001, 'Tercera División - Grupo propio', 'Spain')]
    if large:
        competitions += [(999002+i, 'Competición propia ' + str(i),
                          'Spain' if i < 22 else 'England' if i < 70 else 'Germany')
                         for i in range(160)]
    ids = []
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        conn.execute('DELETE FROM matches')
        for index in range(467 if large else len(competitions)):
            league_id, name, country = competitions[index % len(competitions)]
            fid = p['fids'][0] + 100 + index
            row = fixture_payload(fid, status='NS')
            row['league'].update(id=league_id, name=name, country=country, season=p['current'][0].year)
            row['fixture'].update(date=(p['current'][0] + timedelta(hours=2, minutes=index % 60)).isoformat(),
                                  status={'short': 'NS', 'elapsed': None})
            row['goals'] = {'home': None, 'away': None}
            row['teams']['home'].update(id=71000+index*2, name='Club propio local ' + str(index))
            row['teams']['away'].update(id=71001+index*2, name='Club propio visitante ' + str(index))
            assert live._upsert_fixture(conn, row) == 1
            ids.append('af-' + str(fid))
    p['a'].invalidate_v934_realtime_cache('v934:sports:')
    return ids


@pytest.mark.parametrize('role', ['elite', 'pro', 'free'])
def test_actual_calendar_keeps_laliga_then_segunda_before_minor_leagues(customer_cohort, role):
    p = customer_cohort
    ids = seed_calendar(p)
    contexts = []
    def capture(sender, template, context, **extra):
        if template.name == 'calendar.html':
            contexts.append(context)
    before_calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    template_rendered.connect(capture, p['a'].app)
    try:
        response = p['clients'][role].get('/calendario?lane=today')
    finally:
        template_rendered.disconnect(capture, p['a'].app)
    assert response.status_code == 200 and len(contexts) == 1
    calendar = contexts[0]['data']['calendar']
    rows = [league for day in calendar['day_groups'] for section in day['league_sections']
            for league in section['leagues']]
    observed = [(row['name'], row['rank']) for row in rows]
    assert len(rows) == 5, observed
    assert [row['name'] for row in rows[:2]] == ['LaLiga EA Sports', 'Segunda División'], observed
    assert {match['id'] for row in rows for match in row['matches']} == set(ids)
    assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == before_calls


def test_explicit_input_order_preserves_each_country_without_changing_other_callers():
    rows = [{'key': 'major', 'name': 'LaLiga', 'country': 'Spain', 'rank': 1},
            {'key': 'second', 'name': 'Segunda', 'country': 'Spain', 'rank': 2},
            {'key': 'minor', 'name': 'Regional', 'country': 'Spain', 'rank': 95},
            {'key': 'international', 'name': 'UEFA Champions League', 'country': 'Europe', 'tier': 90},
            {'key': 'unknown', 'name': 'Premier League', 'country': '', 'rank': 1}]
    original = deepcopy(rows)
    actual = competition_presentation_sections(rows, preserve_input_order=True)
    assert [s['kind'] for s in actual] == ['country', 'international', 'unknown']
    assert [r['key'] for r in actual[0]['competitions']] == ['major', 'second', 'minor']
    old_contract = competition_presentation_sections(rows)
    assert [r['key'] for r in old_contract[0]['competitions']] == ['minor', 'second', 'major']
    assert rows == original


@pytest.mark.parametrize('javascript', [True, False])
@pytest.mark.parametrize('width,height', [(390, 844), (1350, 538), (320, 844)])
def test_actual_elite_calendar_first_complete_fixture_above_fixed_navigation(
        browser, customer_cohort, javascript, width, height, tmp_path):
    p = customer_cohort
    ids = seed_calendar(p, large=True)
    before_calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    context, page, requests, errors = open_owned_page(browser, p, url='/calendario?lane=today',
        width=width, height=height, javascript=javascript, assets_from_app=True)
    try:
        cards = page.locator('.v940-calendar-league [data-v934-match-card]')
        assert cards.count() == 467
        assert page.locator('.v940-calendar-league').count() == 165
        first_group = page.locator('.v940-calendar-league').first
        assert first_group.get_attribute('open') is not None
        first = first_group.locator('[data-v934-match-card]').first
        box = first.bounding_box()
        nav = page.locator('[data-nav-zone=client-bottom]')
        bottom = nav.bounding_box()['y'] if nav.count() and nav.is_visible() else height
        observed = {'viewport':page.viewport_size, 'role':'ELITE', 'javascript':javascript,
                    'matches':467, 'competitions':165, 'first':box, 'usable_bottom':bottom,
                    'scroll':page.evaluate('scrollY'), 'regions':{}}
        for key, selector in {
                'heading':'.v940-calendar-experience > .v933-page-header',
                'views':'[data-results-calendar-tabs]', 'command':'[data-v940-calendar-command]',
                'search':'[data-v940-calendar-search]', 'sort':'#v940-calendar-sort',
                'filters':'.v940-calendar-advanced', 'date':'.v933-calendar-date-navigation',
                'more':'.ns-calendar-more-views', 'context':'[data-v940-calendar-context]',
                'country':'.v940-calendar-competition-heading',
                'league':'.v940-calendar-league > summary'}.items():
            observed['regions'][key] = page.locator(selector).first.bounding_box()
        (tmp_path/f'calendar-principal-{width}-{height}-{javascript}.json').write_text(
            json.dumps(observed), encoding='utf-8')
        page.screenshot(path=str(tmp_path/f'calendar-principal-{width}-{height}-{javascript}.png'))
        assert box and 0 <= box['y'] and box['y'] + box['height'] <= bottom, observed
        assert 'LaLiga EA Sports' in first_group.locator(':scope > summary').inner_text()
        actions = first.locator('.v933-match-card-actions a,.v933-match-card-actions button')
        assert actions.count() > 0
        for action in actions.all():
            assert action.evaluate('''node => {
              const rect = node.getBoundingClientRect();
              const hit = document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2);
              return Boolean(hit && node.contains(hit));
            }'''), 'A fixed overlay must not cover the first fixture action'
        assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert page.evaluate('scrollY') == 0
        assert page.locator('[data-v940-calendar-search]').is_visible()
        assert page.locator('.v933-calendar-date-navigation').is_visible()
        filters = page.locator('.v940-calendar-advanced')
        filters.locator(':scope > summary').focus(); page.keyboard.press('Enter')
        assert filters.get_attribute('open') is not None
        assert page.locator('select[name=league]').is_visible()
        assert page.locator('select[name=country]').is_visible()
        search = page.locator('[data-v940-calendar-search]')
        search.fill('Club propio local 0')
        search.press('Enter')
        page.wait_for_url('**/*q=Club*', wait_until='domcontentloaded')
        assert page.locator('[data-v940-calendar-search]').input_value() == 'Club propio local 0'
        assert page.locator('.v940-calendar-league [data-v934-match-card]').count() < 467
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == before_calls
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()

@pytest.mark.parametrize('width, js', [(320, False), (390, True), (1360, True)])
def test_rendered_league_context_survives_back(customer_cohort, browser, width, js):
    from playwright.sync_api import expect
    p = customer_cohort
    seed_calendar(p)
    before = len(p['odds_attempts']), len(p['prediction_attempts'])
    context, page, requests, errors = open_owned_page(
        browser, p, url='/calendario?lane=today', width=width, height=680,
        javascript=js, assets_from_app=True, native_clock=True)
    try:
        sections = page.locator('[data-v940-calendar-section=league]')
        assert sections.count() == 5
        labels = [node.get_attribute('data-v940-context-label') for node in sections.all()]
        assert len(set(labels)) == 5
        for node, label in zip(sections.all(), labels):
            assert label and label != 'None'
            assert label.split(' - ', 1)[-1] in node.locator('summary').first.inner_text()
        if not js:
            assert before == (len(p['odds_attempts']), len(p['prediction_attempts']))
            return
        position = page.locator('[data-v940-current-position]')
        for i in [1, 2]:
            target = sections.nth(i)
            link = target.locator('summary').first
            link.focus()
            page.keyboard.press('Enter')
            target.evaluate('e=>window.scrollBy({top:e.getBoundingClientRect().top-105,behavior:"instant"})')
            expect(position).to_have_text(labels[i])
        assert sections.nth(2).evaluate('n=>n.open')
        page.goto('http://jornada-owned.test/picks', wait_until='networkidle')
        page.go_back(wait_until='networkidle')
        expect(position).to_have_text(labels[2])
        assert sections.nth(2).evaluate('n=>n.open')
        # Missing context must clear the previous league, including legacy sentinels.
        sections.nth(1).evaluate("n=>n.setAttribute('data-v940-context-label','None')")
        sections.nth(1).locator('summary').first.focus()
        sections.nth(1).evaluate('e=>window.scrollBy({top:e.getBoundingClientRect().top-105,behavior:"instant"})')
        expect(position).to_have_text('')
        expect(page.locator('[data-v940-position]')).to_be_hidden()
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()
    assert before == (len(p['odds_attempts']), len(p['prediction_attempts']))


def test_context_does_not_move_a_pressed_match_link(customer_cohort, browser):
    from playwright.sync_api import expect
    p = customer_cohort
    seed_calendar(p)
    ctx, page, requests, errors = open_owned_page(
        browser, p, url='/calendario?lane=today', width=320, height=680,
        assets_from_app=True, native_clock=True)
    try:
        position = page.locator('[data-v940-position]')
        expect(position).to_be_hidden()
        link = page.locator('details[open] [data-v934-match-card] .v933-match-card-actions a[href^="/match/"]').first
        # Reproduce an automatic scroll and pointer focus within one frame.
        # Let both the intersection and the scroll callbacks run before release.
        movement = link.evaluate("""async a => {
            window.scrollTo({top: Math.max(180, scrollY+a.getBoundingClientRect().top-470), behavior:'instant'});
            const y = a.getBoundingClientRect().top;
            a.dispatchEvent(new PointerEvent('pointerdown', {pointerId:8, isPrimary:true, bubbles:true}));
            a.focus({preventScroll:true});
            const focused = a.getBoundingClientRect().top;
            await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
            const held = a.getBoundingClientRect().top;
            a.dispatchEvent(new PointerEvent('pointerup', {pointerId:8, bubbles:true}));
            return [y, focused, held];
        }""")
        assert max(movement) - min(movement) < 1, movement
        expect(position).to_be_visible()
        original = link.get_attribute('href')
        with page.expect_navigation(wait_until='domcontentloaded', timeout=10000) as navigation:
            link.click()
        assert navigation.value.status == 200 and page.url.endswith(original)
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        ctx.close()

@pytest.mark.parametrize('width,case', [(320,'moved'), (1360,'moved'), (390,'duplicate'),
                                         (390,'changed_day'), (390,'filters'), (390,'gone')])
def test_match_back_uses_identity_after_calendar_reorders(customer_cohort, browser, width, case):
    from flask import before_render_template
    p = customer_cohort
    ids = seed_calendar(p)
    before = len(p['odds_attempts']), len(p['prediction_attempts'])
    app = p['a']
    url = '/calendario?lane=today&sort=time'
    ctx, page, requests, errors = open_owned_page(
        browser, p, url=url, width=width, height=680, assets_from_app=True, native_clock=True)

    def ambiguous_reply(sender, template, context, **extra):
        if template.name == 'calendar.html':
            # Simulate an ambiguous server response. IDs in two groups disagree
            # with their unique display labels. Never guess from the position.
            rows = [league for day in context['data']['calendar']['day_groups']
                    for group in day['league_sections'] for league in group['leagues']]
            rows[-1]['competition_id'] = rows[1]['competition_id']

    try:
        sections = page.locator('details[data-v940-calendar-section=league]')
        assert sections.count() == 5
        target = sections.nth(2)
        old_id = target.get_attribute('id')
        original = target.get_attribute('data-v940-competition')
        target.locator('summary').first.focus()
        page.keyboard.press('Enter')
        link = target.locator('[data-v934-match-card] a[href^="/match/"]').first
        href = link.get_attribute('href')
        link.focus()
        with page.expect_navigation(wait_until='domcontentloaded', timeout=10000):
            page.keyboard.press('Enter')
        assert page.url.endswith(href)
        with closing(sqlite3.connect(p['db'])) as db, db:
            db.execute("DELETE FROM matches WHERE id=?", (ids[2 if case == 'gone' else 0],))
        app.invalidate_v934_realtime_cache('v934:sports:')
        if case == 'duplicate':
            before_render_template.connect(ambiguous_reply, app.app)
        if case in ('filters', 'changed_day'):
            page.evaluate("""scenario => {
                const key = Object.keys(sessionStorage).find(k => k.startsWith('nemesis:v940:calendar:'));
                const state = JSON.parse(sessionStorage.getItem(key));
                if (scenario === 'filters') state.url += '&q=other';
                else state.matchReturn.group = '2000-02-01' + state.matchReturn.group.slice(10);
                sessionStorage.setItem(key,JSON.stringify(state));
            }""", case)
        page.go_back(wait_until='networkidle')
        assert page.url.endswith(url) and sections.count() == 4
        if case == 'moved':
            returned = sections.nth(1)
            assert old_id != returned.get_attribute('id')
            assert returned.get_attribute('data-v940-competition') == original
            assert returned.evaluate("el=>el.open")
            assert returned.locator('[data-v934-match-card] a[href^="/match/"]').first.get_attribute('href') == href
            assert page.evaluate('document.activeElement.pathname') == href.split('?')[0]
        else:
            assert sections.evaluate_all('ns=>ns.map(n=>n.open)') == [True, False, False, False]
            assert not page.locator('[data-v934-match-card] a:focus').count()
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        before_render_template.disconnect(ambiguous_reply, app.app)
        ctx.close()
    assert before == (len(p['odds_attempts']), len(p['prediction_attempts']))
