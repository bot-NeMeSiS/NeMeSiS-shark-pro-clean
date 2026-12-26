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


def _duplicate_observation(database, lane, alias):
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        item = dict(db.execute("SELECT * FROM matches WHERE id='af-980000021'").fetchone())
        if lane == 'break':
            raw = json.loads(item['raw_json'])
            raw['fixture']['status'] = {'short': 'HT', 'elapsed': 45}
            item.update(status='HT', minute=45, raw_json=json.dumps(raw))
            db.execute("UPDATE matches SET status='HT',minute=45,raw_json=? WHERE id=?",
                       (item['raw_json'], item['id']))
        item['id'] = alias
        _insert_observation(db, item)
    return item


def _insert_observation(db, item):
    db.execute('INSERT INTO matches(' + ','.join(item) + ') VALUES(' +
               ','.join('?' for _ in item) + ')', tuple(item.values()))


def _notice_frame(payload, shown, scenario):
    """Use the server's own fixture descriptor and vary one edge in the next frame."""
    payload.update(ok=True, poll_after_seconds=45)
    members = payload['fixture_identity']['view']['members']
    other = next(m for m in members if m['id'] != shown)
    states = {row['id']: row['realtime_state'] for row in payload['matches']}
    if scenario == 'missing_card':
        # The displayed ID no longer qualifies for this query. The other ID still does.
        members[:] = [other]
    elif scenario == 'invalid_group':
        other['basis'] = 'UNRESOLVED'
    elif scenario == 'identity_change':
        states[shown]['fixture_id'] = 'unexpected-fixture'
    elif scenario == 'expired':
        states[shown]['live_valid_until_madrid'] = states[shown]['provider_observed_at']
    elif scenario == 'other_score':
        state = states[other['id']]
        observation = datetime.fromisoformat(state['provider_observed_at']) + timedelta(seconds=1)
        state.update(provider_observed_at=observation.isoformat(), score_home=4)
    elif scenario in ('wrapped_first', 'wrapped_last'):
        payload['matches'].sort(key=lambda row: row['id'] == shown, reverse=scenario == 'wrapped_first')
    else:
        raise AssertionError(scenario)
    return payload


@pytest.mark.parametrize('scenario,lane,width,alias', [
    ('real', 'live', 390, '01-local-same-21'),
    ('real', 'live', 1366, 'zz-local-same-21'),
    ('real', 'break', 320, 'zz-local-same-21'),
] + [(case, 'live', 390, 'zz-local-same-21') for case in (
    'wrapped_first', 'wrapped_last', 'other_score', 'missing_card', 'invalid_group', 'identity_change', 'expired',
)])
def test_directo_notice_uses_visible_groups(owned_directo, auth_server, scenario, lane, width, alias):
    import os
    from playwright.sync_api import sync_playwright
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    from test_picks_read_path_efficiency import business_state

    database, origin = owned_directo[1], auth_server[2]
    target = '/directo?f=' + lane + '&q=Madrid'
    item = _duplicate_observation(database, lane, alias)
    invalidate_realtime_cache()
    before = business_state(database)
    blocked, errors, requests, frames = [], [], [], []

    def own_get(route):
        req = route.request
        if not req.url.startswith(origin + '/') or req.method != 'GET':
            blocked.append(req.resource_type)
            return route.abort()
        if req.url.startswith(origin + '/api/realtime/sports?'):
            requests.append(req.url)
            if frames:
                return route.fulfill(status=200, json=frames.pop())
        return route.continue_()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ['NEMESIS_QA_CHROMIUM'])
        try:
            ctx = browser.new_context(viewport={'width': width, 'height': 845}, locale='es-ES',
                                      timezone_id='Europe/Madrid', reduced_motion='reduce', service_workers='block')
            ctx.route('**/*', own_get)
            page = ctx.new_page()
            page.on('pageerror', lambda error: errors.append(type(error).__name__))
            page.set_default_timeout(6500)
            page.clock.install()
            assert page.goto(origin + target, wait_until='networkidle').status == 200
            scope = page.locator('[data-v934-directo="inplace-v1"]')
            frame = json.loads(scope.locator('[data-directo-fixture-identity]').text_content())
            view = frame['fixture_identity']['view']
            assert view['groups_before_limit'] == len({m['group'] for m in view['members']}) == 1
            assert {m['id'] for m in view['members']} == {'af-980000021', alias}
            assert {m['basis'] for m in view['members']} == {'PROVIDER_NATIVE_FIXTURE'}
            notice = scope.locator('[data-directo-notice]')
            refresh = scope.locator('[data-directo-refresh-list]')
            card = scope.locator('[data-v934-match-id]')
            assert card.count() == 1 and refresh.count() == notice.count() == 1
            shown = card.get_attribute('data-v934-match-id')
            score = card.locator('[data-v934-score]').inner_text()
            focus = card.locator('a[href^="/match/"]').first
            focus.focus()

            def observed(view_count, visible):
                assert scope.get_attribute('data-directo-live-count-state') == 'OBSERVED'
                assert scope.get_attribute('data-directo-view-live-count') == str(view_count)
                assert scope.get_attribute('data-directo-visible-live-count') == str(visible)

            def poll():
                # There is a synchronous expiry check before fetch and a second draw after it.
                scope.evaluate("""el => {
                    if (window.drawObserver) window.drawObserver.disconnect();
                    window.receivedDraws = 0;
                    window.drawObserver = new MutationObserver(list => { window.receivedDraws += list.length; });
                    window.drawObserver.observe(
                        el, {attributes:true, attributeFilter:['data-directo-live-count-state']});
                }""")
                with page.expect_response(lambda r: '/api/realtime/sports?' in r.url and 'directo-v2' in r.url) as poll:
                    page.clock.fast_forward(46000)
                assert poll.value.status in (200, 304)
                page.wait_for_function('window.receivedDraws >= 2')

            observed(1, 1)
            assert not refresh.is_visible() and not notice.is_visible()
            if scenario != 'real':
                frames.append(_notice_frame(frame, shown, scenario))
            poll()
            assert len(requests) == 1 and not frames
            if scenario in ('invalid_group', 'identity_change'):
                assert scope.get_attribute('data-directo-live-count-state') == 'NOT_ESTABLISHED'
                assert 'Recuento no disponible' in notice.inner_text()
                if scenario == 'identity_change':
                    assert card.get_attribute('data-canonical-live') == 'false'
            elif scenario == 'expired':
                observed(1, 0)
                assert card.get_attribute('data-canonical-live') == 'false'
                assert notice.is_visible() and refresh.is_visible()
                assert 'no confirman' in notice.inner_text()
            elif scenario == 'missing_card':
                observed(1, 0)
                assert refresh.is_visible() and 'fuera de esta vista' in notice.inner_text()
            else:
                observed(1, 1)
                assert not refresh.is_visible() and not notice.is_visible()
            assert business_state(database) == before
            if scenario == 'real':
                raw = json.loads(item['raw_json'])
                raw['fixture']['id'] = 989900042
                raw['teams']['away'].update(id=67021, name='Sevilla')
                item.update(id='af-989900042', external_id='989900042', away_team='Sevilla',
                            away_team_id='67021', raw_json=json.dumps(raw))
                with sqlite3.connect(database) as db:
                    _insert_observation(db, item)
                invalidate_realtime_cache()
                after = business_state(database)
                poll()
                observed(2, 1)
                assert refresh.is_visible() and refresh.get_attribute('href') == target
                assert 'fuera de esta vista' in notice.inner_text() and len(requests) == 2
                assert business_state(database) == after
            assert card.count() == 1 and card.get_attribute('data-v934-match-id') == shown
            assert card.locator('[data-v934-score]').inner_text() == score
            assert focus.evaluate('el => el === document.activeElement')
            assert page.url == origin + target and not errors and not blocked
        finally:
            browser.close()


def _retained_agenda(owned_directo, monkeypatch, count):
    from test_realtime_request_read_efficiency import _cohort, _freeze
    a, path, anchor = _cohort(owned_directo, count=count)
    _freeze(a, monkeypatch, anchor)
    kickoff = anchor - timedelta(minutes=60)
    observed = anchor - timedelta(minutes=5)
    with sqlite3.connect(path) as db:
        raw = json.loads(db.execute("SELECT raw_json FROM matches WHERE id='af-981000000'").fetchone()[0])
        raw['fixture'].update(date=kickoff.isoformat(), status={'short': '2H', 'elapsed': 62})
        raw['goals'] = {'home': 2, 'away': 1}
        db.execute("""UPDATE matches SET match_date=?, kickoff_iso=?, kickoff_time=?, raw_json=?, status='2H',
                      minute=62, home_score=2, away_score=1, updated_at=?, last_synced_at=?
                      WHERE id='af-981000000'""",
                   (kickoff.date().isoformat(), kickoff.isoformat(), kickoff.strftime('%H:%M'), json.dumps(raw),
                    observed.isoformat(), observed.isoformat()))
    return a, path, anchor


@pytest.mark.parametrize('route,role,retained', [
    ('/live', 'anonymous', True),
    ('/directo?f=break', 'ELITE', False),
    ('/directo?q=owned', 'FREE', True),
    ('/live-center?f=with_pick', 'PRO', False),
])
def test_directo_retention_does_not_rebuild_future_agenda(owned_directo, monkeypatch, route, role, retained):
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    from test_picks_read_path_efficiency import business_state, capture

    a, path, anchor = _retained_agenda(owned_directo, monkeypatch, 16)
    client = client_for(owned_directo, role)
    full = a._v1002_retained_directo_observations
    normalize = a._v991_normalize_frame
    calls = []
    def track(row, evaluated):
        calls.append(row['id'])
        return normalize(row, evaluated)
    def observe(*args, **kwargs):
        with monkeypatch.context() as span:
            span.setattr(a, '_v991_normalize_frame', track)
            return full(*args, **kwargs)
    monkeypatch.setattr(a, '_v1002_retained_directo_observations', observe)
    invalidate_realtime_cache()
    original = business_state(path)
    with monkeypatch.context() as baseline:
        baseline.setattr(a, '_v1002_outside_retention_window', lambda row, now: False, raising=False)
        with capture(a) as previous:
            before = client.get(route)
    assert len(calls) == 18
    calls.clear()
    with capture(a) as current:
        after = client.get(route)
    assert before.status_code == after.status_code == 200
    assert before.data == after.data
    then = previous[-1]['live_experience']
    view = current[-1]['live_experience']
    assert then['fixture_bootstrap'] == view['fixture_bootstrap']
    assert then['matches'] == view['matches']
    assert then['retained_observations'] == view['retained_observations']
    rows = view['retained_observations']
    assert [row['id'] for row in rows] == (['af-981000000'] if retained else [])
    if retained:
        state = rows[0]['realtime_state']
        assert state['is_stale'] and not state['is_live'] and not state['live_valid_until_madrid']
        assert datetime.fromisoformat(state['provider_observed_at']) == anchor - timedelta(minutes=5)
    assert original == business_state(path)
    assert sorted(calls) == ['af-980000021', 'af-981000000']


@pytest.mark.parametrize('evaluation,kickoff,outside', [
    ('2026-03-29T18:00:00+02:00', '2026-03-28T17:00:00.001+01:00', False),
    ('2026-03-29T18:00:00+02:00', '2026-03-28T17:00:00+01:00', True),
    ('2026-10-25T18:00:00+01:00', '2026-10-24T18:30:00+02:00', True),
    ('2026-12-26T00:02:00+01:00', '2026-12-25T23:59:00+01:00', False),
    ('2026-12-26T00:02:00+01:00', '2026-12-25T23:02:00Z', False),
    ('2026-12-26T00:02:00+01:00', '2026-12-26T00:02:00.001', True),
    ('2026-12-26T00:02:00+01:00', 'invalid', False),
    ('2026-12-26T00:02:00+01:00', None, False),
])
def test_directo_retention_window_requires_definite_elapsed_time(app_module, evaluation, kickoff, outside):
    moment = datetime.fromisoformat(evaluation).astimezone(app_module.MADRID_TZ)
    item = {'kickoff_iso': kickoff, 'match_date': '2020-01-01', 'kickoff_time': '20:00'}
    assert app_module._v1002_outside_retention_window(item, moment) is outside


def test_directo_retention_reads_kickoff_after_ranking_and_keeps_fallback(owned_directo, monkeypatch):
    a, path, anchor = _retained_agenda(owned_directo, monkeypatch, 2)
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        stale = dict(db.execute("SELECT * FROM matches WHERE id='af-981000000'").fetchone())
    other = dict(stale, id='other-observation', kickoff_iso='invalid', commence_time=stale['kickoff_iso'])
    changed = dict(stale, kickoff_iso=(anchor + timedelta(hours=4)).isoformat())
    def rank(row):
        if row is changed:
            row['kickoff_iso'] = stale['kickoff_iso']
        return 0
    monkeypatch.setattr(a, 'match_quality_score', rank)
    owned = (None,) * 5 + ([(changed, None), (other, None)],)
    with a.app.test_request_context('/directo'):
        result = a._v1002_retained_directo_observations({}, owned, {'lane': 'live', 'query': ''})
    assert [item['id'] for item in result] == ['af-981000000', 'other-observation']
    assert all(item['realtime_state']['is_stale'] for item in result)
