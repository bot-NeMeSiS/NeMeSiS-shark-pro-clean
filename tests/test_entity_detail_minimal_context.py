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
