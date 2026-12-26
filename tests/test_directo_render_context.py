"""Directo keeps its real projection, roles and HTML without unused dashboard work."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest
from flask import g
from test_v1000_auth_layout_browser import auth_server
from test_prediction_receipt_admin import _login

PATHS = ('/live', '/directo', '/live-center', '/en-directo')
ROLES = ('anonymous', 'FREE', 'PRO', 'ELITE', 'ADMIN')


@pytest.fixture
def owned_directo(auth_server):
    a, database, _origin, users, password, _responses = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with sqlite3.connect(database) as conn:
        for number, state, offset in ((1, '2H', -1), (2, 'FT', -48)):
            fixture = 980000020 + number
            kickoff = now + timedelta(hours=offset)
            raw = {'fixture': {'id': fixture, 'date': kickoff.isoformat(),
                              'status': {'short': state, 'elapsed': 62 if state == '2H' else 90}},
                   'league': {'id': 140, 'name': 'La Liga', 'country': 'Spain', 'season': now.year},
                   'teams': {'home': {'id': 541, 'name': 'Real Madrid'},
                             'away': {'id': 529, 'name': 'Barcelona'}},
                   'goals': {'home': 1, 'away': 0}}
            conn.execute('''INSERT INTO matches
                (id,external_id,sport_key,match_date,kickoff_iso,kickoff_time,home_team,away_team,
                 home_team_id,away_team_id,competition_name,league_name,competition_id,season,country,
                 status,minute,home_score,away_score,source,raw_json,updated_at,last_synced_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                ('af-' + str(fixture), str(fixture), 'soccer', kickoff.date().isoformat(), kickoff.isoformat(),
                 kickoff.strftime('%H:%M'), 'Real Madrid', 'Barcelona', '541', '529', 'La Liga', 'La Liga',
                 '140', str(now.year), 'Spain', state, 62 if state == '2H' else 90, 1, 0,
                 'api_football_live', json.dumps(raw), now.isoformat(), now.isoformat()))
    return a, database, users, password


def client_for(owned, role):
    a, database, users, password = owned
    if role == 'anonymous':
        return a.app.test_client()
    if role in ('PRO', 'ELITE'):
        with sqlite3.connect(database) as conn:
            conn.execute('UPDATE users SET role=?,membership=? WHERE id=?', (role, role, users['client']['id']))
    return _login(a, users, password, 'admin' if role == 'ADMIN' else 'client')


@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('role', ROLES)
def test_directo_does_not_build_unused_global_value(owned_directo, monkeypatch, path, role):
    a, database, users, _ = owned_directo
    client = client_for(owned_directo, role)
    calls = []
    metrics = a.get_sports_metrics_contract
    def observed_metrics(*args, **kwargs):
        value = metrics(*args, **kwargs)
        calls.append(value)
        return value
    def unused(*args, **kwargs):
        pytest.fail('Directo built unused global provider/value metadata')
    monkeypatch.setattr(a, 'get_v932_real_sports_value_context', unused)
    monkeypatch.setattr(a, 'get_sports_metrics_contract', observed_metrics)
    response = client.get(path)
    assert response.status_code == 200
    assert len(calls) == 1
    assert 'NEMESIS-DIRECTO-LIVE-ONLY-V1' in response.get_data(as_text=True)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM matches WHERE id IN (?,?)',
                            ('af-980000021', 'af-980000022')).fetchone()[0] == 2


@pytest.mark.parametrize('role', ROLES)
def test_whole_live_html_matches_legacy_supplements_same_principal_clock_and_cohort(owned_directo, monkeypatch, role):
    a, database, users, _ = owned_directo
    client = client_for(owned_directo, role)
    observed_at = datetime.now(timezone.utc)
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed_at.astimezone(tz) if tz else observed_at.replace(tzinfo=None)
    monkeypatch.setattr(a, 'datetime', FrozenClock)
    getter = a.get_public_home_sports_summary
    dashboard = a.v931_safe_dashboard_data
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    from flask import template_rendered
    contexts = []
    def capture(sender, template, context, **kwargs):
        if template.name == 'live.html':
            contexts.append(context['data'])
    template_rendered.connect(capture, a.app, weak=False)
    try:
        invalidate_realtime_cache()
        actual = client.get('/directo')
        assert actual.status_code == 200
        # Reproduce only the original request's Home derivation; the private
        # cache-acceptance producer remains real in both requests.
        def legacy_getter(*args, **kwargs):
            if kwargs.get('_prepare_only') is True:
                kwargs.pop('_prepare_only')
                kwargs['_home_only'] = True
            return getter(*args, **kwargs)
        monkeypatch.setattr(a, 'get_public_home_sports_summary', legacy_getter)
        def legacy_dashboard(*args, **kwargs):
            with monkeypatch.context() as previous:
                previous.setattr(a, 'v931_safe_dashboard_data', dashboard)
                return a.v932_safe_dashboard_data(*args, **kwargs)
        monkeypatch.setattr(a, 'v931_safe_dashboard_data', legacy_dashboard)
        invalidate_realtime_cache()
        expected = client.get('/directo')
        assert expected.status_code == 200
        assert actual.get_data() == expected.get_data()
    finally:
        template_rendered.disconnect(capture, a.app)
    assert len(contexts) == 2
    for data in contexts:
        assert data['sports_metrics'] is data['live_experience']['sports_metrics']
        assert data['v932_authenticated_scope'] == 'client'
        assert len(data['v934_realtime']['matches']) == 2
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM matches WHERE id IN (?,?)',
                            ('af-980000021', 'af-980000022')).fetchone()[0] == 2


@pytest.mark.parametrize('route, role, media, expected', [
    ('/directo?f=break', 'anonymous', 'missing', None),
    ('/directo', 'anonymous', 'licensed', True),
    ('/en-directo', 'ELITE', 'unlicensed', False),
    ('/live-center', 'FREE', 'missing', None),
    ('/live', 'PRO', 'disabled', False),
    ('/directo?f=finished', 'ADMIN', 'licensed', True),
    ('/directo?f=with_pick', 'ELITE', 'licensed', None),
    ('/directo?q=MissingTeam', 'FREE', 'licensed', None),
    ('/directo', 'ELITE', 'unreadable', False),
])
def test_directo_highlight_scope_in_actual_render(owned_directo, monkeypatch, route, role, media, expected):
    from flask import before_render_template, template_rendered
    from engines import highlight_surfaces as highlights
    from engines.sportsdb_highlights_engine import ensure_sportsdb_highlights_schema
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    from test_realtime_request_read_efficiency import _cohort, _freeze
    from test_picks_read_path_efficiency import business_state

    a, path, anchor = _cohort(owned_directo, count=18)
    _freeze(a, monkeypatch, anchor)
    client = client_for(owned_directo, role)
    if media != 'missing':
        ensure_sportsdb_highlights_schema(path)
        with sqlite3.connect(path) as db:
            for fixture in ('af-980000021', 'af-980000022', 'af-981000000'):
                db.execute("""INSERT INTO sportsdb_match_highlights
                    (id,match_id,video_url,rights_status,commercial_use_status,source,updated_at)
                    VALUES(?,?,?,?,?,?,?)""", ('qa-' + fixture, fixture,
                    'https://www.youtube.com/watch?v=SYNTHETIC_QA',
                    'UNKNOWN' if media == 'unlicensed' else 'LICENSED',
                    'ALLOWED', 'Synthetic QA', anchor.isoformat()))
    if media in ('disabled', 'unreadable'):
        settings = a.admin_operational_settings
        monkeypatch.setattr(a, 'admin_operational_settings', lambda: dict(
            settings(), settings_readable=media != 'unreadable', highlights_enabled=media != 'disabled'))

    before = business_state(path)
    invalidate_realtime_cache()
    batches, captured = [], []
    reader = highlights.read_highlights_map
    def track(db, ids, **kwargs):
        batches.append(tuple(ids))
        return reader(db, ids, **kwargs)
    monkeypatch.setattr(highlights, 'read_highlights_map', track)
    def capture(sender, template, context, **kwargs):
        if template.name == 'live.html':
            data = context['data']
            live = data['live_experience']
            assert data['sports_metrics'] is live['sports_metrics']
            assert live['matches'] is live['fixture_surface']['matches']
            captured.append([(item['id'], item['highlight_read_state'], item['has_highlights'],
                              item['client_highlight_label']) for item in live['matches']])
    def previous(sender, template, context, **kwargs):
        config = a.admin_operational_settings()
        context.update(highlights.copy_view(context))
        highlights.enrich_context(a.DB_PATH, context, enabled=(
            config.get('settings_readable') is True and config['highlights_enabled']))

    # Same actor, cached agenda and frozen evaluation. Replace only the
    # presentation signal for the reference request, never the reader.
    original = a.enrich_canonical_highlight_surfaces
    with template_rendered.connected_to(capture, a.app):
        assert client.get(route).status_code == 200
        captured.clear()
        batches.clear()
        before_render_template.disconnect(original, a.app)
        try:
            with before_render_template.connected_to(previous, a.app):
                reference = client.get(route)
        finally:
            before_render_template.connect(original, a.app)
        prior_ids = {k for batch in batches for k in batch}
        batches.clear()
        result = client.get(route)
    assert result.status_code == reference.status_code == 200
    assert result.data == reference.data
    assert len(captured) == 2 and captured[0] == captured[1]
    cards = captured[-1]
    if route in ('/directo?f=break', '/directo?f=with_pick', '/directo?q=MissingTeam'):
        assert cards == []
    else:
        assert len(cards) == 1 and cards[0][2] is expected
        assert bool(cards[0][3]) is bool(expected)
    if media in ('disabled', 'unreadable'):
        assert not batches and cards[0][1] == 'DISABLED_BY_ADMIN'
    else:
        assert 'af-981000000' in prior_ids
        assert batches == ([tuple(card[0] for card in cards)] if cards else [])
        if cards:
            assert cards[0][1] == ('CATALOGUE_NOT_INITIALIZED' if media == 'missing' else 'VERIFIED')
    assert business_state(path) == before


def _highlight_context(cards):
    surface = {'contract': 'NEMESIS-DIRECTO-LIVE-ONLY-V1', 'matches': cards}
    return {'data': {'live_experience': {'matches': cards, 'fixture_surface': surface}}}


@pytest.mark.parametrize('bad_read', [False, True])
def test_directo_card_batches_preserve_aliases_limits_and_unknown(monkeypatch, bad_read):
    from engines import highlight_surfaces as hs

    def card(index):
        return dict(id=str(index), home_team='A', away_team='B', source='synthetic')

    nested = card('tracker')
    cards = [card(i) for i in range(501)]
    cards[0].update(match_id='canonical', live_tracker=nested, api_football_live_tracker=nested)
    cards.extend((cards[0], dict(cards[0]), {'id': 'incomplete'}))
    context = _highlight_context(cards)
    data = context['data']
    data['sports_home'] = {'matches': [cards[0], card('outside')]}
    calls = []
    def read(db, ids, *, limit_per_match):
        calls.append(ids)
        assert limit_per_match == 1
        if bad_read and len(calls) == 2:
            return dict(read_state='READ_UNAVAILABLE', map={})
        return dict(read_state='VERIFIED', map={ids[0]: [object()]})
    monkeypatch.setattr(hs, 'read_highlights_map', read)
    assert hs.enrich_directo_cards('owned', context, enabled=True)
    assert calls == [['canonical'] + [str(i) for i in range(1, 500)], ['500']]
    display = context['data']['live_experience']
    shown = display['matches']
    assert shown is display['fixture_surface']['matches'] and shown is not cards
    assert context['data']['sports_home'] is data['sports_home']
    assert shown[0] is shown[501] and shown[0] is not shown[502] and shown[0] == shown[502]
    assert shown[0]['live_tracker'] is shown[0]['api_football_live_tracker']
    assert shown[0]['live_tracker'] is not nested
    assert 'has_highlights' not in shown[0]['live_tracker'] and shown[-1] == {'id': 'incomplete'}
    assert all('has_highlights' not in row for row in cards)
    assert shown[0]['has_highlights'] is (None if bad_read else True)
    assert shown[1]['has_highlights'] is (None if bad_read else False)
    assert shown[500]['has_highlights'] is (None if bad_read else True)
    if bad_read:
        assert all(row['highlight_read_state'] == 'READ_UNAVAILABLE'
                   and row['client_highlight_label'] == '' for row in shown[:-1])


@pytest.mark.parametrize('case', ['endpoint', 'template', 'contract', 'alias', 'collection', 'member'])
def test_directo_unproven_surface_uses_general_highlight_walk(app_module, monkeypatch, case):
    from types import SimpleNamespace
    from engines import highlight_surfaces as hs

    a = app_module
    cards = [dict(id='live', home_team='A', away_team='B', source='synthetic')]
    context = _highlight_context(cards)
    context['other'] = dict(cards[0], id='extra')
    surface = context['data']['live_experience']['fixture_surface']
    if case == 'contract':
        surface['contract'] = 'future'
    if case == 'alias':
        surface['matches'] = list(cards)
    if case == 'collection':
        surface['matches'] = context['data']['live_experience']['matches'] = tuple(cards)
    if case == 'member':
        cards.append(None)
    calls = []
    def read(db, ids, **kwargs):
        calls.extend(ids)
        return dict(read_state='VERIFIED', map={})
    monkeypatch.setattr(hs, 'read_highlights_map', read)
    monkeypatch.setattr(a, 'admin_operational_settings',
                        lambda: {'settings_readable': True, 'highlights_enabled': True})
    template = SimpleNamespace(name='other.html' if case == 'template' else 'live.html')
    with a.app.test_request_context('/picks' if case == 'endpoint' else '/directo'):
        a.enrich_canonical_highlight_surfaces(a.app, template, context)
    assert calls == ['live', 'extra']
    assert context['other']['has_highlights'] is False
    assert 'has_highlights' not in cards[0]


def _future_pick(owned_directo, monkeypatch, status='published'):
    from test_realtime_request_read_efficiency import _cohort, _freeze
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache

    a, path, anchor = _cohort(owned_directo, 1)
    _freeze(a, monkeypatch, anchor)
    stamp = anchor.isoformat()
    with sqlite3.connect(path) as db:
        db.execute("""INSERT INTO picks
            (id,match_id,home_team,away_team,market,selection,reasoning,status,
             membership_required,odds,bookmaker,source,match_date,created_at,updated_at,published_at,raw_json)
            SELECT 'only-future-pick',id,home_team,away_team,'1x2','1','Synthetic future pick QA',
                   ?,'ELITE',1.8,'Casa QA','SIMULATED_QA',match_date,?,?,?,'{}'
              FROM matches WHERE id='af-981000000'""",
            (status, stamp, stamp, stamp if status == 'published' else None))
    invalidate_realtime_cache()
    return a, path, anchor


@pytest.mark.parametrize('role,status', [(role, 'published') for role in ROLES] + [('ELITE', 'draft')])
def test_directo_future_pick_keeps_global_count_and_live_filter_separate(owned_directo, monkeypatch, role, status):
    import re
    from test_picks_read_path_efficiency import business_state, capture

    a, path, _ = _future_pick(owned_directo, monkeypatch, status)
    client = client_for(owned_directo, role)
    before = business_state(path)
    with capture(a) as contexts:
        live = client.get('/directo')
        experience = contexts[-1]['live_experience']
        assert len(experience['matches']) == 1
        assert experience['sports_metrics']['matches_with_picks'] == int(status == 'published')
        filtered = client.get('/directo?f=with_pick')
        assert contexts[-1]['live_experience']['matches'] == []
        assert 'No hay partidos para este estado' in filtered.get_data(as_text=True)
        picks = client.get('/picks')
        visible = 'only-future-pick' in [item['id'] for item in contexts[-1]['picks']]
    assert live.status_code == filtered.status_code == picks.status_code == 200
    assert visible == (status == 'published' and role in ('ELITE', 'ADMIN'))
    if not visible:
        assert b'Synthetic future pick QA' not in picks.data
    assert b'Synthetic future pick QA' not in live.data + filtered.data
    assert before == business_state(path)
    anchors = re.findall(r'<a\b[^>]+>.*?</a>', live.get_data(as_text=True), re.S)
    filters = [item for item in anchors if 'href="/directo?f=with_pick"' in item]
    actions = [item for item in anchors if 'href="/picks"' in item and 'v933-kpi' in item]
    assert len(filters) == 1 and 'Directo con pronóstico' in filters[0]
    assert len(actions) == 1 and 'Pronósticos' in actions[0] and '<strong>Ver</strong>' in actions[0]


@pytest.mark.parametrize('width,language,javascript', [
    (320, 'es', True), (390, 'es', False), (390, 'es', True), (768, 'fr', True), (1440, 'en', True),
])
def test_directo_future_pick_keyboard_and_accessible_counts(owned_directo, auth_server, monkeypatch,
                                                            width, language, javascript):
    import os
    import re
    from playwright.sync_api import sync_playwright
    from engines.ui_localization_engine import translate
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache

    from hashlib import sha256
    from pathlib import Path
    from urllib.parse import parse_qs, urlsplit

    a, path, anchor = _future_pick(owned_directo, monkeypatch)
    digest = sha256((Path(a.app.static_folder) / 'v934-realtime.js').read_bytes()).hexdigest()
    origin = auth_server[2]
    errors, blocked = [], []
    def own_get(route):
        if route.request.url.startswith(origin + '/') and route.request.method == 'GET':
            return route.continue_()
        blocked.append(route.request.resource_type)
        return route.abort()
    def label(value):
        return translate(value, language)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ['NEMESIS_QA_CHROMIUM'])
        try:
            context = browser.new_context(viewport={'width': width, 'height': 844},
                locale=language, timezone_id='Europe/Madrid', java_script_enabled=javascript,
                service_workers='block', reduced_motion='reduce')
            context.route('**/*', own_get)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(type(error).__name__))
            page.set_default_timeout(6500)
            if javascript:
                page.clock.install(time=anchor)
            assert page.goto(origin + '/directo', wait_until='networkidle').status == 200
            script = page.locator('script[src*="v934-realtime.js"]').get_attribute('src')
            assert parse_qs(urlsplit(script).query) == {'v': [digest]}
            assert page.locator('html').get_attribute('lang') == language
            assert (label('Pronósticos'), label('Ver')) == {
                'es': ('Pronósticos', 'Ver'), 'en': ('Predictions', 'View'), 'fr': ('Pronostics', 'Voir')
            }[language]
            panel = page.locator('.ns16-live-summary')
            panel.locator('summary').click()
            scope = page.locator('[data-v934-directo="inplace-v1"]')
            assert scope.get_attribute('data-sports-matches-with-picks') == '1'
            tiles = panel.locator('.v933-kpi')
            assert tiles.count() == 4
            link = tiles.nth(3)
            def check_links():
                for index, (name, value) in enumerate([('En directo', '1'), ('Descanso', '0'),
                                                       ('Finalizados', '0'), ('Pronósticos', label('Ver'))]):
                    tile = tiles.nth(index)
                    assert tile.is_visible()
                    pattern = re.compile(re.escape(label(name)) + '.*' + re.escape(value), re.I)
                    assert panel.get_by_role('link', name=pattern).count() == 1, tile.aria_snapshot()
                    if javascript and index < 3:
                        assert tile.get_attribute('aria-description') == label(
                            'Recuento de información disponible; cada marcador conserva su propia vigencia.')
                assert link.get_attribute('href') == '/picks'
                assert link.locator('strong').inner_text().strip().casefold() == label('Ver').casefold()
                tab = page.locator('a[href="/directo?f=with_pick"]')
                assert tab.count() == 1 and tab.text_content().strip() == label('Directo con pronóstico')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            check_links()
            link.focus()
            if javascript:
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE picks SET status='draft' WHERE id='only-future-pick'")
                invalidate_realtime_cache()
                with page.expect_response(lambda r: '/api/realtime/sports?' in r.url and 'directo-v2' in r.url) as poll:
                    page.clock.fast_forward(max(45000, int(scope.get_attribute('data-v934-poll')) * 1000) + 250)
                result = poll.value
                assert result.status == 200
                assert result.json()['fixture_identity']['general']['counts']['with_pick'] == 0
                page.locator('[data-v934-directo][data-sports-matches-with-picks="0"]').wait_for(state='attached')
                assert link.evaluate('el => document.activeElement === el')
                check_links()
            page.keyboard.press('Enter')
            page.wait_for_url(origin + '/picks')
            assert 'Synthetic future pick QA' not in page.locator('body').inner_text()
            assert not errors and not blocked
        finally:
            browser.close()
