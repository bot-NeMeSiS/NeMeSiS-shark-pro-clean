"""Owner-directed principal competitions: real App, native own SQLite, fake transport."""
from contextlib import closing
from datetime import timedelta
import json
import re
import sqlite3

from flask import template_rendered
import pytest

from test_tipster_customer_journey import customer_cohort, Forms, fields
from test_statistics_refresh_integration import statistics_db, fixture_payload
from test_api_football_odds_refresh import ENV
from engines import api_football_live_tracker_engine as live
from engines import api_football_prediction_engine as prediction
from engines import api_football_odds_engine as odds
from engines import client_combi_store as store
from engines import client_competition_order as ordering
from engines import combi_match_catalogue as catalogue


def add_native(path, at, fid, *, principal=False, kickoff=None, connection=None):
    value = fixture_payload(fid, status='NS')
    value['fixture'].update(date=(kickoff or at + timedelta(hours=4)).isoformat(),
                            status={'short': 'NS', 'elapsed': None})
    value['goals'] = {'home': None, 'away': None}
    value['league'].update(id=140 if principal else 900001,
        name='LaLiga' if principal else 'Premier League',
        country='Spain' if principal else 'Bangladesh', season=at.year)
    value['teams']['home'].update(id=fid * 2,
        name='Real Madrid' if principal else 'Owned Secondary ' + str(fid))
    value['teams']['away'].update(id=fid * 2 + 1, name='Owned Rival ' + str(fid))
    if connection is not None:
        assert live._upsert_fixture(connection, value) == 1
    else:
        with closing(sqlite3.connect(path)) as conn, conn:
            assert live._upsert_fixture(conn, value) == 1
    return value


def add_forecast(p, native):
    fid = str(native['fixture']['id'])
    def fake(endpoint, params, timeout):
        assert endpoint == 'predictions' and params == {'fixture': fid}
        value = {'teams': native['teams'], 'league': native['league'], 'predictions': {
            'winner': {'id': native['teams']['home']['id']}, 'win_or_draw': True,
            'percent': {'home': '45%', 'draw': '45%', 'away': '10%'}}}
        return {'ok': True, 'http_status': 200, 'response': [value],
                'raw': {'get': 'predictions', 'parameters': params, 'errors': []}}
    with closing(sqlite3.connect(p['db'])) as conn:
        conn.row_factory = sqlite3.Row
        prediction.ensure_schema(conn)
        row = dict(conn.execute('SELECT * FROM matches WHERE id=?', ('af-' + fid,)).fetchone())
        persisted, _, receipt = prediction.sync_prediction(conn, row, fake, p['current'][0])
        conn.commit()
        assert persisted == receipt['persisted'] == receipt['external_calls'] == 1
    return fid


@pytest.mark.parametrize('count,block', [(159, None), (160, None),
    (160, 'due'), (160, 'lease'), (160, 'identity'), (160, 'outside_window'),
    (160, 'read_unavailable')])
def test_due_principal_forecast_is_not_hidden_by_160_newer_secondary_rows(
        statistics_db, app_module, count, block, monkeypatch):
    a = app_module
    from datetime import datetime, timezone
    at = datetime.now(timezone.utc)
    main = 9810001
    add_native(statistics_db, at, main, principal=True,
        kickoff=at + timedelta(days=5) if block == 'outside_window' else None)
    with closing(sqlite3.connect(statistics_db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute('UPDATE matches SET updated_at=? WHERE id=?',
                     ((at - timedelta(hours=1)).isoformat(), 'af-' + str(main)))
        if block in {'due', 'lease'}:
            prediction.ensure_schema(conn)
            field = 'next_due_at' if block == 'due' else 'lease_until'
            subject = prediction.native_match(dict(conn.execute('SELECT * FROM matches WHERE id=?',
                ('af-' + str(main),)).fetchone()), at)
            conn.execute('INSERT INTO ' + prediction.TABLE + '(fixture_id,match_id,identity_json,' + field + ') VALUES(?,?,?,?)',
                         (str(main), 'af-' + str(main), prediction.packed(subject), (at + timedelta(hours=1)).isoformat()))
        elif block == 'identity':
            row = conn.execute('SELECT raw_json FROM matches WHERE id=?', ('af-' + str(main),)).fetchone()
            raw = json.loads(row[0]); raw['teams']['home']['id'] = True
            conn.execute('UPDATE matches SET raw_json=? WHERE id=?', (json.dumps(raw), 'af-' + str(main)))
    with closing(sqlite3.connect(statistics_db)) as conn, conn:
        for index in range(count):
            add_native(statistics_db, at, 9820000 + index, connection=conn)
    primary = a._api_football_deep_enrichment_candidates(limit=1)
    if block == 'read_unavailable':
        from engines import forecast_prematch_cache
        monkeypatch.setattr(forecast_prematch_cache, 'prematch_candidates', lambda *args: [])
    roles = a._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)
    assert roles['primary']['fixture_id'] == primary[0]
    if block == 'read_unavailable':
        assert roles['forecast']['fixture_id'] == primary[0]
    if block:
        assert roles['forecast']['fixture_id'] != str(main)
    else:
        assert roles['forecast'] == {'match_id': 'af-' + str(main), 'fixture_id': str(main)}, roles
        if count == 160:
            with closing(sqlite3.connect(statistics_db)) as conn:
                raw = json.loads(conn.execute('SELECT raw_json FROM matches WHERE id=?',
                    ('af-' + str(main),)).fetchone()[0])
            add_forecast({'db': statistics_db, 'current': [at]}, raw)
            subsequent = a._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)
            assert subsequent['primary']['fixture_id'] == primary[0]
            assert subsequent['forecast']['fixture_id'] != str(main)
            assert 9820000 <= int(subsequent['forecast']['fixture_id']) < 9820160


@pytest.mark.parametrize('pool', ['secondary', 'equal', 'higher', 'higher_due',
    'higher_lease', 'higher_identity'])
def test_second_pool_cannot_downgrade_a_validated_principal(
        statistics_db, app_module, pool):
    from datetime import datetime, timezone
    at = datetime.now(timezone.utc)
    first, later = 9830001, 9830002
    original = add_native(statistics_db, at, first)
    original['league'].update(id=39, name='Premier League', country='England')
    # Legitimate native identity fits the first read. The existing bounded
    # projection omits this wide league object; that must not erase the role.
    original['league']['owned_extra'] = 'x' * 9000
    with closing(sqlite3.connect(statistics_db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        assert live._upsert_fixture(conn, original) == 1
        for index in range(159):
            add_native(statistics_db, at, 9840000 + index, connection=conn)
        conn.execute('UPDATE matches SET updated_at=? WHERE id=?',
                     ((at - timedelta(minutes=2)).isoformat(), 'af-' + str(first)))
        if pool != 'secondary':
            target = add_native(statistics_db, at, later, principal=pool != 'equal', connection=conn)
            if pool == 'equal':
                target['league'].update(id=39, name='Premier League', country='England')
            elif pool == 'higher_identity':
                target['teams']['home']['id'] = True
            assert live._upsert_fixture(conn, target) == 1
            conn.execute('UPDATE matches SET updated_at=? WHERE id=?',
                         ((at - timedelta(hours=1)).isoformat(), 'af-' + str(later)))
            if pool in {'higher_due', 'higher_lease'}:
                prediction.ensure_schema(conn)
                field = 'next_due_at' if pool == 'higher_due' else 'lease_until'
                row = dict(conn.execute('SELECT * FROM matches WHERE id=?', ('af-' + str(later),)).fetchone())
                subject = prediction.native_match(row, at)
                assert subject
                conn.execute('INSERT INTO ' + prediction.TABLE + '(fixture_id,match_id,identity_json,' + field + ') VALUES(?,?,?,?)',
                             (str(later), row['id'], prediction.packed(subject), (at + timedelta(hours=1)).isoformat()))
        before = dict(conn.execute('SELECT * FROM matches WHERE id=?', ('af-' + str(first),)).fetchone())
        assert prediction.native_match(before, at)
        assert ordering.competition_display_rank(before) == 6
    primary = app_module._api_football_deep_enrichment_candidates(limit=1)
    roles = app_module._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)
    assert roles['primary']['fixture_id'] == primary[0]
    expected = later if pool == 'higher' else first
    assert roles['forecast'] == {'match_id': 'af-' + str(expected), 'fixture_id': str(expected)}, roles
    with closing(sqlite3.connect(statistics_db)) as conn:
        conn.row_factory = sqlite3.Row
        assert dict(conn.execute('SELECT * FROM matches WHERE id=?', ('af-' + str(first),)).fetchone()) == before


@pytest.mark.parametrize('quote_state', ['fresh', 'stale', 'no_forecast'])
def test_current_principal_is_visible_and_usable_before_six_card_bound(customer_cohort, quote_state):
    p = customer_cohort
    main = p['fids'][0] + 200
    for index in range(7):
        p['current'][0] = p['final_at'] + timedelta(minutes=5 * (index + 1))
        native = add_native(p['db'], p['current'][0], main + index,
            principal=index == 0, kickoff=p['final_at'] + timedelta(hours=6 if index == 0 else 4))
        if index or quote_state != 'no_forecast':
            add_forecast(p, native)
        def transport(endpoint, params, timeout):
            value = p['simulated_odds'](endpoint, params, timeout)
            if quote_state == 'stale' and str(params['fixture']) == str(main):
                value['response'][0]['update'] = (p['current'][0] - timedelta(hours=4)).isoformat()
            return value
        result = odds.refresh_api_football_odds_if_due(
            str(p['db']), env=ENV, transport=transport)
        assert result['external_calls'] <= 2
        assert str(main + index) in result['selected_fixture_ids']
    seen = []
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    def capture(sender, template, context, **kwargs):
        seen.append((template.name, context))
    template_rendered.connect(capture, p['a'].app, weak=False)
    try:
        response = p['clients']['elite'].get('/picks')
        assert response.status_code == 200
        data = seen[-1][1]['data']
        opportunities = data['provider_opportunities']
        assert len(opportunities) == 6
        if quote_state != 'fresh':
            assert all(item['quotes'] and item['forecast']['match_id'] != 'af-' + str(main)
                       for item in opportunities)
            searched = p['clients']['elite'].get('/picks?q=Real+Madrid')
            assert searched.status_code == 200
            scoped = seen[-1][1]['data']['provider_opportunities']
            assert not scoped if quote_state == 'no_forecast' else len(scoped) == 1 and not scoped[0]['quotes']
            found = p['clients']['elite'].get('/combinadas?q=Real+Madrid')
            assert found.status_code == 200 and seen[-1][1]['center']['catalogue']['total'] == 1
            return
        assert opportunities[0]['forecast']['match_id'] == 'af-' + str(main), [
            (x['forecast']['match_id'], bool(x['quotes'])) for x in opportunities]
        assert opportunities[0]['competition'] == 'LaLiga'
        assert opportunities[0]['country'] == 'Spain'
        assert 'Real Madrid' in response.get_data(as_text=True)
        assert opportunities[0]['quotes'][0]['market'] == 'DOUBLE_CHANCE'
        assert opportunities[0]['quotes'][0]['selection'] == '1X'
        assert prediction.clock(opportunities[0]['quotes'][0]['observed_at']) == p['final_at'] + timedelta(minutes=5)
        filtered = p['clients']['elite'].get('/picks?league=LaLiga')
        assert filtered.status_code == 200 and seen[-1][1]['data']['provider_league'] == 'LaLiga'
        form = next(f for f in Forms(filtered.get_data(as_text=True)).forms if 'data-provider-service-form' in f['attrs'])
        assert next(i for i in form['inputs'] if i.get('name') == 'league')['type'] != 'hidden'
        clear_link = re.findall(r'<a\b[^>]*href="([^"]*)"[^>]*>\s*Limpiar filtros\s*</a>', filtered.get_data(as_text=True))
        assert len(clear_link) == 1
        cleared = p['clients']['elite'].get(clear_link[0])
        assert cleared.status_code == 200 and seen[-1][1]['data']['provider_league'] == ''
        proposal = next(x for x in data['provider_proposals'] if len(x['legs']) == 2)
        assert any(leg['match_id'] == 'af-' + str(main) for leg in proposal['legs'])
        handoff = p['clients']['elite'].get(proposal['handoff_url'])
        assert handoff.status_code == 200
        manual = Forms(handoff.get_data(as_text=True)).manual()
        selected = seen[-1][1]['form_state']['selected']
        review = p['clients']['elite'].post(manual['attrs']['action'],
            data={**fields(manual), 'pick_ids': selected})
        assert review.status_code == 200
        preview = seen[-1][1]['preview']
        assert any(leg['match_id'] == 'af-' + str(main) for leg in preview['legs'])
        save = Forms(review.get_data(as_text=True)).save()
        saved = p['clients']['elite'].post(save['attrs']['action'], data=fields(save))
        assert saved.status_code == 303
        draft = store.read_center(str(p['db']), p['identities']['elite']['id'], now=p['current'][0])['saved'][0]
        reopened = p['clients']['elite'].get('/combinadas?borrador=' + draft['id'])
        assert reopened.status_code == 200
        assert seen[-1][1]['review']['can_prepare'] is True
        assert seen[-1][1]['review']['changed_count'] == seen[-1][1]['review']['blocked_count'] == 0
        assert draft['payload'] == preview
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == calls
    finally:
        template_rendered.disconnect(capture, p['a'].app)


@pytest.mark.parametrize('country,name,expected', [
    ('Spain', 'LaLiga', 1), ('England', 'Premier League', 6),
    ('Bangladesh', 'Premier League', 95), ('', 'Premier League', 95),
])
def test_same_country_scoped_policy_runs_before_sql_bounds(country, name, expected):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE matches(country,competition_name,source,home_team)')
        conn.execute('INSERT INTO matches VALUES(?,?,?,?)', (country, name, 'API-Football', 'Real Madrid'))
        columns = {r[1] for r in conn.execute('PRAGMA table_info(matches)')}
        expression = ordering.competition_display_rank_sql(conn, columns, name='owned_audience_order')
        assert conn.execute('SELECT ' + expression + ' FROM matches').fetchone()[0] == expected


def test_principal_catalogue_precedes_homonymous_secondary_before_2000(customer_cohort):
    p = customer_cohort; at = p['current'][0]
    main = p['fids'][0] + 500
    add_native(p['db'], at, main, principal=True, kickoff=at + timedelta(hours=6))
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        for index in range(2001):
            add_native(p['db'], at, main + index + 1, kickoff=at + timedelta(hours=1), connection=conn)
    with closing(sqlite3.connect(p['db'])) as conn:
        conn.row_factory = sqlite3.Row
        user = store.actor(conn, p['identities']['elite']['id'], at)
        result = catalogue.read_catalogue(conn, user, now=at)
        assert result['truncated'] and result['scan_limit'] == 2000
        assert result['matches'][0]['id'] == 'af-' + str(main)
        searched = catalogue.read_catalogue(conn, user, filters={'q': 'Real Madrid'}, now=at)
        assert searched['total'] == 1 and searched['matches'][0]['id'] == 'af-' + str(main)


def test_next_principal_fixture_outside_forecast_window_is_still_findable(customer_cohort):
    p = customer_cohort; at = p['current'][0]; main = p['fids'][0] + 800
    kickoff = at + timedelta(days=5)
    add_native(p['db'], at, main, principal=True, kickoff=kickoff)
    roles = p['a']._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)
    assert roles.get('forecast', {}).get('fixture_id') != str(main)
    seen = []
    def capture(sender, template, context, **kwargs):
        seen.append((template.name, context))
    template_rendered.connect(capture, p['a'].app, weak=False)
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    try:
        client = p['clients']['elite']
        calendar = client.get('/calendario', query_string={'date': kickoff.date().isoformat(), 'q': 'Real Madrid'})
        assert calendar.status_code == 200 and 'Real Madrid' in calendar.get_data(as_text=True)
        assert str(main) in calendar.get_data(as_text=True)
        page = client.get('/combinadas?q=Real+Madrid')
        assert page.status_code == 200
        matches = seen[-1][1]['center']['catalogue']['matches']
        assert len(matches) == 1 and matches[0]['id'] == 'af-' + str(main)
        assert matches[0]['groups'] == []
        page = client.get('/picks?q=Real+Madrid')
        assert page.status_code == 200 and seen[-1][1]['data']['provider_opportunities'] == []
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == calls
    finally:
        template_rendered.disconnect(capture, p['a'].app)


def test_sql_display_rank_keeps_unknown_and_disabled_policy_restrictive(monkeypatch):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE matches(country,competition_name,source)')
        conn.execute('INSERT INTO matches VALUES(?,?,?)', ('Spain' * 10000, 'LaLiga', 'API-Football'))
        columns = {r[1] for r in conn.execute('PRAGMA table_info(matches)')}
        expression = ordering.competition_display_rank_sql(conn, columns, name='owned_bounded_rank')
        assert conn.execute('SELECT ' + expression + ' FROM matches').fetchone()[0] == 95
        conn.execute('UPDATE matches SET country=?', ('Spain',))
        monkeypatch.setattr(ordering, 'spanish_first_enabled', lambda: False)
        assert conn.execute('SELECT ' + expression + ' FROM matches').fetchone()[0] == 95


def test_sql_rank_reuses_only_identical_metadata_within_registration(monkeypatch):
    actual, calls = ordering.competition_display_rank, []
    def counted(row):
        calls.append(dict(row))
        return actual(row)
    monkeypatch.setattr(ordering, 'competition_display_rank', counted)
    for repetition in range(2):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('CREATE TABLE matches(country,competition_name)')
            conn.executemany('INSERT INTO matches VALUES(?,?)',
                [('England', 'Premier League'), ('Bangladesh', 'Premier League')] * 500)
            expression = ordering.competition_display_rank_sql(conn,
                {'country', 'competition_name'}, name='owned_exact_metadata_rank')
            ranks = [r[0] for r in conn.execute('SELECT ' + expression + ' FROM matches')]
            assert ranks == [6, 95] * 500
            assert len(calls) == (repetition + 1) * 2


def test_sql_rank_metadata_reuse_is_bounded(monkeypatch):
    actual, calls = ordering.competition_display_rank, []
    def counted(row):
        calls.append(dict(row))
        return actual(row)
    monkeypatch.setattr(ordering, 'competition_display_rank', counted)
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE matches(country,competition_name)')
        conn.executemany('INSERT INTO matches VALUES(?,?)',
            [('England', 'Premier League')] + [('Owned ' + str(n), 'Premier League') for n in range(64)]
            + [('England', 'Premier League')])
        expression = ordering.competition_display_rank_sql(conn,
            {'country', 'competition_name'}, name='owned_bounded_metadata_rank')
        ranks = [r[0] for r in conn.execute('SELECT ' + expression + ' FROM matches')]
        assert ranks == [6] + [95] * 64 + [6]
        assert len(calls) == 66


def test_sql_rank_reuse_preserves_scalar_types():
    catalog = next(row for rank, row, _aliases, _countries in ordering._RULES if rank == 6)
    native_id = int(catalog['sportsdb_id'])
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE matches(country,source,competition_id)')
        conn.executemany('INSERT INTO matches VALUES(?,?,?)',
                         [('England', 'sportsdb', native_id), ('England', 'sportsdb', float(native_id))])
        expression = ordering.competition_display_rank_sql(conn,
            {'country', 'source', 'competition_id'}, name='owned_typed_metadata_rank')
        ranks = [r[0] for r in conn.execute('SELECT ' + expression + ' FROM matches')]
        assert ranks == [6, 95]
