"""Real owned entity pages must not rebuild an unrelated global dashboard."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest
from engines.player_intelligence_engine import ensure_player_intelligence_schema, _upsert_profile
from test_v1000_auth_layout_browser import auth_server
from test_prediction_receipt_admin import _login

TEAM_ID = "api_football:team:900321"
PLAYER_ID = "789012"
ROUTES = ["/team/" + TEAM_ID, "/equipo/" + TEAM_ID,
          "/player/" + PLAYER_ID, "/jugador/" + PLAYER_ID]


@pytest.fixture
def owned_entities(auth_server):
    a, database, _origin, users, password, _responses = auth_server
    ensure_player_intelligence_schema(str(database))
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO teams(key,name,country,league,external_id,source) VALUES(?,?,?,?,?,?)",
                     (TEAM_ID, "Unión del Río", "Spain", "Liga propia", "900321", "api_football"))
        _upsert_profile(conn, player_id=PLAYER_ID, player_name="Iván del Río", team_id="900321",
                        team_name="Unión del Río", position="Defender", source="api_football")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with sqlite3.connect(database) as conn:
        for number, days, state in ((1, 2, "NS"), (2, -2, "FT")):
            fixture_id = 980000000 + number
            at = now + timedelta(days=days)
            raw = {"fixture": {"id": fixture_id, "date": at.isoformat(), "status": {"short": state}},
                   "league": {"id": 1, "season": at.year, "name": "Liga propia", "country": "Spain"},
                   "teams": {"home": {"id": 900321, "name": "Unión del Río"},
                             "away": {"id": 900322, "name": "Atlético del Valle"}},
                   "goals": {"home": 2 if state == "FT" else None, "away": 0 if state == "FT" else None}}
            conn.execute("""INSERT INTO matches
                (id,external_id,sport_key,match_date,kickoff_iso,kickoff_time,home_team,away_team,
                 home_team_id,away_team_id,competition_name,league_name,competition_id,season,country,
                 status,home_score,away_score,source,raw_json,updated_at,last_synced_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("af-" + str(fixture_id), str(fixture_id), "soccer", at.date().isoformat(), at.isoformat(),
                 at.strftime("%H:%M"), "Unión del Río", "Atlético del Valle", "900321", "900322",
                 "Liga propia", "Liga propia", "1", str(at.year), "Spain", state,
                 2 if state == "FT" else None, 0 if state == "FT" else None, "api_football", json.dumps(raw),
                 now.isoformat(), now.isoformat()))
    return a, database, users, password


def entity_client(owned, role):
    a, database, users, password = owned
    if role == "anonymous":
        return a.app.test_client()
    if role == "ELITE":
        with sqlite3.connect(database) as conn:
            conn.execute("UPDATE users SET role='ELITE',membership='ELITE' WHERE id=?", (users["client"]["id"],))
    return _login(a, users, password, "admin" if role == "ADMIN" else "client")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("role", ["anonymous", "FREE", "ELITE", "ADMIN"])
def test_entity_pages_do_not_build_unrelated_global_dashboard(owned_entities, monkeypatch, route, role):
    a, database, *_ = owned_entities
    client = entity_client(owned_entities, role)
    observed = []
    def forbidden(*args, **kwargs):
        observed.append((args, kwargs))
        raise AssertionError("Entity page rebuilt the unused global dashboard")
    monkeypatch.setattr(a, "v932_safe_dashboard_data", forbidden)
    response = client.get(route)
    assert response.status_code == 200 and observed == []
    body = response.get_data(as_text=True)
    assert "Unión del Río" in body
    assert "af-980000001" in body
    assert ("data-team-center-contract" if route.startswith(("/team/", "/equipo/"))
            else "data-player-center-contract") in body
    if "/player/" in route or "/jugador/" in route:
        assert "Iván del Río" in body
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM teams WHERE key=?", (TEAM_ID,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM player_profiles WHERE player_id=?", (PLAYER_ID,)).fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["team", "player"])
@pytest.mark.parametrize("role", ["anonymous", "FREE", "ELITE", "ADMIN"])
def test_exact_template_facts_navigation_and_authorization_match_full_context(owned_entities, kind, role):
    a, _database, users, _password = owned_entities
    client = entity_client(owned_entities, role)
    route = ("/team/" + TEAM_ID) if kind == "team" else ("/player/" + PLAYER_ID)
    cookie_name = a.app.config.get("SESSION_COOKIE_NAME", "session")
    cookie = client.get_cookie(cookie_name)
    headers = {"Cookie": cookie_name + "=" + cookie.value} if cookie else {}
    with a.app.test_request_context(route, headers=headers):
        detail = a.team_page_data(TEAM_ID) if kind == "team" else a.player_page_data(PLAYER_ID)
        before = deepcopy(detail)
        full, _ = a.v932_safe_dashboard_data(route, compact=True)
        full[kind + "_detail"] = detail
        template = kind + "_detail.html"
        expected = a.render_template(template, data=full, detail=detail)
        actual = a.render_template(template, data={kind + "_detail": detail,
                                   "session_user": a.current_session_user()}, detail=detail)
        assert actual == expected
        assert detail == before
        current = a.current_session_user()
        if role == "anonymous":
            assert current is None
        else:
            assert current["id"] == users["admin" if role == "ADMIN" else "client"]["id"]


@pytest.mark.parametrize("route", ["/team/no-such-owned-team", "/equipo/no-such-owned-team"])
def test_unknown_team_stays_404_without_global_fallback(owned_entities, monkeypatch, route):
    a, *_ = owned_entities
    monkeypatch.setattr(a, "v932_safe_dashboard_data", lambda *a, **k: pytest.fail("No unrelated fallback"))
    response = a.app.test_client().get(route)
    assert response.status_code == 404
    assert "Este equipo no está disponible" in response.get_data(as_text=True)


_PLAYER_SOURCES = {
    'profiles': ('player_profiles', 5),
    'events': ('api_football_live_events', 80),
    'lineups': ('api_football_lineups_deep', 80),
    'injuries': ('api_football_injuries_history', 40),
}


def _player_history(owned, count=81, payload_size=0):
    from engines.api_exploitation_engine import ensure_api_exploitation_schema
    from engines.api_football_live_tracker_engine import ensure_live_tracker_schema

    a, path, *_ = owned
    ensure_api_exploitation_schema(str(path))
    ensure_live_tracker_schema(str(path))
    payload = json.dumps({'padding': 'x' * payload_size})
    with sqlite3.connect(path) as db:
        db.execute("UPDATE player_profiles SET last_seen_at='2024-01-01' WHERE player_id=?", (PLAYER_ID,))
        for i in range(count + 1):
            player_id = PLAYER_ID if i < count else '615789'
            name = 'Iván del Río' if i < count else 'Unrelated player record'
            stamp = (datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)).isoformat()
            fid = '980000002' if i == count - 1 else str(982000000 + i)
            common = (str(i), player_id, name, '900321', 'Unión del Río', payload)
            db.execute("""INSERT INTO player_profiles
                (id,player_id,player_name,team_id,team_name,payload_json,last_seen_at,position,source)
                VALUES (?,?,?,?,?,?,?,?,'api_football')""", (*common, stamp, 'Position ' + str(i)))
            db.execute("""INSERT INTO api_football_live_events
                (id,player_id,player_name,team_id,team_name,payload_json,captured_at,fixture_id,elapsed,event_type,detail)
                VALUES (?,?,?,?,?,?,?,?,?,'Goal',?)""",
                       (*common, stamp, fid, 0 if i == count - 1 else 12, 'Action ' + str(i)))
            db.execute("""INSERT INTO api_football_lineups_deep
                (id,player_id,player_name,team_id,team_name,payload_json,captured_at,fixture_id,position)
                VALUES (?,?,?,?,?,?,?,?,'Goalkeeper')""", (*common, stamp, fid))
            db.execute("""INSERT INTO api_football_injuries_history
                (id,player_id,player_name,team_id,team_name,payload_json,captured_at,fixture_id,date_reported,reason)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (*common, stamp, fid, stamp, 'Reason ' + str(i)))
    return a, path


@pytest.mark.parametrize('route,role', [('/player/', 'anonymous'), ('/jugador/', 'FREE'),
                                        ('/player/', 'ELITE'), ('/jugador/', 'ADMIN')])
def test_player_recent_records_reach_actual_page(owned_entities, monkeypatch, route, role):
    from html import unescape
    from flask import template_rendered

    a, path = _player_history(owned_entities)
    client = entity_client(owned_entities, role)
    read = a._player_local_rows
    sources, details = [], []
    def track(identifier):
        found = read(identifier)
        sources.append(found)
        return found
    def rendered(sender, template, context, **kw):
        details.append(context['detail'])
    monkeypatch.setattr(a, '_player_local_rows', track)
    with template_rendered.connected_to(rendered, a.app):
        response = client.get(route + PLAYER_ID)
    assert response.status_code == 200 and len(details) == len(sources) == 1
    assert {key: len(rows) for key, rows in sources[0].items()} == {
        key: limit for key, (_, limit) in _PLAYER_SOURCES.items()}
    for rows in sources[0].values():
        assert all(row['player_id'] == PLAYER_ID for row in rows)
    assert {k: v[0]['id'] for k, v in sources[0].items()} == dict.fromkeys(_PLAYER_SOURCES, '80')
    assert details[0]['player']['position'] == 'Position 80'
    assert details[0]['events'][0]['minute'] == 0
    assert details[0]['player_center']['timeline'][0]['minute'] == "0'"
    body = unescape(response.get_data(as_text=True))
    assert 'Action 80' in body and "<span>0'</span>" in body
    assert 'Unrelated player record' not in body and 'Action 81' not in body


@pytest.mark.parametrize('elapsed,minute,extra,expected', [
    (0, 9, None, "0'"), (0, None, None, "0'"), (None, None, None, 'No disponible'),
    ('', 0, None, "0'"), (None, 45, 3, "45+3'"), (90, 12, 4, "90+4'"),
])
def test_player_event_uses_recorded_zero(app_module, elapsed, minute, extra, expected):
    from engines.player_center_engine import _event_minute
    event = app_module._player_event_payload({'elapsed': elapsed, 'minute': minute, 'extra': extra})
    assert event['elapsed'] == event['minute']
    assert _event_minute(event) == expected


def _many_player_matches(owned, count=60):
    path = owned[1]
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        org = dict(db.execute("SELECT * FROM matches WHERE id='af-980000002'").fetchone())
        for n in range(count):
            fid = str(982000001 + n)
            time = datetime(2025, 6, 1, tzinfo=timezone.utc) + timedelta(days=n)
            raw = json.loads(org['raw_json'])
            raw['fixture'].update(id=int(fid), date=time.isoformat())
            row = dict(org, id='af-' + fid, external_id=fid, kickoff_iso=time.isoformat(),
                       match_date=time.date().isoformat(), kickoff_time=time.strftime('%H:%M'),
                       raw_json=json.dumps(raw))
            db.execute('INSERT INTO matches(' + ','.join(row) + ') VALUES(' +
                       ','.join('?' for _ in row) + ')', tuple(row.values()))


@pytest.mark.parametrize('provided,expected_reads', [('all', 0), ('mixed', 1), ('none', 1)])
def test_player_match_timeline_read_is_bounded(owned_entities, monkeypatch, provided, expected_reads):
    from test_realtime_request_read_efficiency import _freeze
    a, path = _player_history(owned_entities)
    _many_player_matches(owned_entities, count=6)
    _freeze(a, monkeypatch, datetime.now(timezone.utc).replace(microsecond=0))
    with sqlite3.connect(path) as db:
        if provided == 'none':
            db.execute('DELETE FROM api_football_live_events')
        elif provided == 'mixed':
            db.execute("DELETE FROM api_football_live_events WHERE id IN ('1','2','3')")
        for n in (1, 2, 4):
            fid = 'af-' + str(982000000 + n)
            db.executemany('INSERT INTO match_timeline(id,match_id,minute,detail,created_at) VALUES(?,?,?,?,?)',
                           [(fid+'-'+str(i), fid, str(i), 'General ' + str(i), f'2025-11-02T18:{i:02}:00')
                            for i in range(23)])
    calls = []
    real = a.rows
    def track(sql, params=()):
        if 'FROM match_timeline' in sql:
            calls.append(tuple(params))
        return real(sql, params)
    with a.app.test_request_context('/player/' + PLAYER_ID):
        sources = a._player_local_rows(PLAYER_ID)
        original = real("SELECT * FROM matches WHERE external_id IN ('980000002','982000001','982000002',"
                        "'982000003','982000004','982000005','982000006') ORDER BY match_date DESC,kickoff_time DESC")
        expected = []
        for row in original:
            item = a.annotate_match(row)
            events = [a._player_event_payload(event) for event in sources['events']
                      if event['fixture_id'] == item['external_id']]
            if events:
                item['timeline'] = events
            expected.append(item)
        monkeypatch.setattr(a, 'rows', track)
        result = a._player_related_matches(sources, {'team_name': 'Unión del Río'})
        assert result == expected and len(result) == 7
        assert len(calls) == expected_reads
        if provided == 'mixed':
            assert set(calls[0]) == {'af-982000001', 'af-982000002', 'af-982000003'}
            assert len(next(m['timeline'] for m in result if m['id'] == 'af-982000001')) == 20


def test_player_actual_timeline_orders_added_time_and_preserves_zero(owned_entities):
    from test_picks_read_path_efficiency import capture
    a, path = _player_history(owned_entities, count=5)
    with sqlite3.connect(path) as db:
        db.execute("""UPDATE api_football_live_events SET fixture_id='980000002', captured_at='2025-01-02T12:00:00Z'
                      WHERE player_id=?""", (PLAYER_ID,))
        db.executemany('UPDATE api_football_live_events SET elapsed=?,extra=? WHERE id=?',
                       [(9, None, '0'), (11, None, '1'), (45, 1, '2'), (45, 4, '3'), (0, None, '4')])
    with capture(a) as contexts:
        response = a.app.test_client().get('/player/' + PLAYER_ID)
    assert response.status_code == 200
    detail = contexts[-1]['player_detail']
    assert [r['minute'] for r in detail['player_center']['timeline']] == ["45+4'", "45+1'", "11'", "9'", "0'"]
    assert [r['id'] for r in detail['events']] == ['3', '2', '1', '0', '4']


def test_player_optional_columns_distinct_clocks_and_assists(app_module, monkeypatch, tmp_path):
    from engines.player_center_engine import _event_order
    a = app_module
    database = tmp_path / 'optional-player.sqlite'
    monkeypatch.setattr(a, 'DB_PATH', str(database))
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE player_profiles (id TEXT PRIMARY KEY, player_id TEXT, updated_at TEXT) WITHOUT ROWID;
            INSERT INTO player_profiles VALUES ('older', '12', '2026-02-01T10:00:00+02:00'),
                                               ('newer', '12', '2026-02-01T09:00:00Z'),
                                               ('missing', '12', NULL);
            CREATE TABLE api_football_live_events (id TEXT PRIMARY KEY, assist_id TEXT, minute TEXT, captured_at TEXT);
            INSERT INTO api_football_live_events VALUES ('a','12','9','2026-02-01T09:00:00Z'),
                                                       ('b','12','11','2026-02-01T09:00:00Z'),
                                                       ('c','12','11','2026-02-01T09:00:00Z'),
                                                       ('x','11','90','2026-02-03T09:00:00Z'),
                                                       ('d','12','77','bad');
            CREATE TABLE api_football_lineups_deep (player_name TEXT, captured_at TEXT);
            INSERT INTO api_football_lineups_deep VALUES ('Local Player','2025-01-01');
            CREATE TABLE api_football_injuries_history (player_id TEXT, captured_at TEXT);
            INSERT INTO api_football_injuries_history VALUES ('12','2026-02-01'),('12','2026-02-02');
        """)
    with a.app.test_request_context('/player/12'):
        actual = a._player_local_rows('12')
        assert [p['id'] for p in actual['profiles']] == ['newer', 'older', 'missing']
        assert [e['id'] for e in actual['events']] == ['c', 'b', 'a', 'd']
        assert actual['injuries'][0]['captured_at'] == '2026-02-02'
        assert actual['lineups'] == []
        assert a._player_local_rows('local-player')['lineups'][0]['player_name'] == 'Local Player'
        assert not any(a._player_local_rows("12' OR 1=1 --").values())
        assert a.request_read_db().execute('PRAGMA query_only').fetchone()[0] == 1
    assert _event_order({'captured_at': '2026-02-01T10:00:00+02:00', 'minute': 90}) < _event_order(
        {'captured_at': '2026-02-01T09:00:00Z', 'minute': 0})
    assert _event_order({'minute': 0}) > _event_order({'minute': None, 'captured_at': 'bad'})


def test_player_narrow_sort_fetches_bounded_bodies(owned_entities, monkeypatch):
    a, _ = _player_history(owned_entities, payload_size=4096)
    original = a.rows
    statements = []

    def track(sql, params=()):
        if any(f'FROM {table}' in sql for table, _ in _PLAYER_SOURCES.values()):
            statements.append((sql, params))
        return original(sql, params)

    with a.app.test_request_context('/player/' + PLAYER_ID):
        monkeypatch.setattr(a, 'rows', track)
        actual = a._player_local_rows(PLAYER_ID)
        assert len(statements) == 4
        for key, (table, limit) in _PLAYER_SOURCES.items():
            [(sql, params)] = [(q, p) for q, p in statements if f'FROM {table}' in q]
            assert f'WHERE _rowid_ IN (SELECT _rowid_ FROM {table}' in sql
            assert 'LIMIT ?) ORDER BY ' in sql and params[-1] == len(actual[key]) == limit
            assert PLAYER_ID not in sql
