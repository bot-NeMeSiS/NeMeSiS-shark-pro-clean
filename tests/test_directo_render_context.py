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
    dashboard = a.v931_safe_dashboard_data
    render = a.render_template
    captured = []
    def observed_dashboard(*args, **kwargs):
        data, summary = dashboard(*args, **kwargs)
        captured.append(summary)
        return data, summary
    comparisons = []
    def compare(template, *, data, **kwargs):
        if template != 'live.html':
            return render(template, data=data, **kwargs)
        summary = captured[0]
        assert summary['raw_matches_count'] >= 2
        full, owner = a.v932_safe_dashboard_data('/directo', 'today', data['date'],
            compact=True, sports_summary=summary, _directo_minimal=True)
        assert owner is summary
        full.update(live_experience=data['live_experience'], v934_realtime=data['v934_realtime'])
        # Each first rendering starts with the same real per-request anchor counts.
        counts = dict(g.get('match_return_counts', {}))
        expected = render(template, data=full, **kwargs)
        g.match_return_counts = dict(counts)
        actual = render(template, data=data, **kwargs)
        assert actual == expected
        assert data['sports_metrics'] is data['live_experience']['sports_metrics']
        assert data['v932_authenticated_scope'] == 'client'
        current = a.current_session_user()
        assert (current is None) if role == 'anonymous' else current['id'] == users['admin' if role == 'ADMIN' else 'client']['id']
        comparisons.append(True)
        return actual
    monkeypatch.setattr(a, 'v931_safe_dashboard_data', observed_dashboard)
    monkeypatch.setattr(a, 'render_template', compare)
    assert client.get('/directo').status_code == 200
    assert comparisons == [True]
