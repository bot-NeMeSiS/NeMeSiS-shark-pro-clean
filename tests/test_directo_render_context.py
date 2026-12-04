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
def test_whole_live_html_matches_legacy_supplements_same_request_and_cohort(owned_directo, monkeypatch, role):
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


@pytest.mark.parametrize('path', PATHS)
def test_directo_does_not_build_discarded_home_sections(owned_directo, monkeypatch, path):
    a, *_ = owned_directo
    home = a.build_sports_home_sections
    calls = []
    def forbidden(*args, **kwargs):
        private = a._v991_cache_acceptance.get() is True
        calls.append(private)
        if not private:
            pytest.fail('Directo built unused per-request Home sections')
        return home(*args, **kwargs)
    monkeypatch.setattr(a, 'build_sports_home_sections', forbidden)
    response = a.app.test_client().get(path)
    assert response.status_code == 200
    assert calls and all(calls), 'Private cache acceptance must remain; request Home rebuild must not run'
    assert 'NEMESIS-DIRECTO-LIVE-ONLY-V1' in response.get_data(as_text=True)
