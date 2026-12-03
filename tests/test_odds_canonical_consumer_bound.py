"""Owned odds selector/canonical lifecycle/consumer contrasts; no network."""
from datetime import timedelta
import json
import sqlite3

import pytest

from test_api_football_odds_refresh import store, NOW, ENV, payload
from engines import api_football_odds_engine as odds
from engines.v935_launch_trust_engine import match_status_truth


@pytest.mark.parametrize("terminal", ["PST", "CANC", "SUSP", "ABD"])
def test_canonical_terminal_backlog_does_not_hide_the_upcoming_quote_target(store, terminal):
    earlier = NOW + timedelta(hours=1)
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        conn.executemany("""INSERT INTO matches
            (id,external_id,source,match_date,kickoff_iso,status,home_team,away_team)
            VALUES (?,?,?,?,?,?,?,?)""", [
                ("af-"+str(10000+i), str(10000+i), "API-Football",
                 earlier.date().isoformat(), earlier.isoformat(), terminal, "Old", "Opponent")
                for i in range(3000)])
        sample = dict(conn.execute("SELECT * FROM matches WHERE external_id='10000'").fetchone())
        assert match_status_truth(sample, now=NOW)["lifecycle"] != "UPCOMING"
        before = conn.total_changes
        candidates = odds._candidates(conn, NOW, 14)
        assert [row["fixture_id"] for row in candidates] == ["501"]
        assert conn.total_changes == before


@pytest.mark.parametrize("status", [
    "PST", "CANC", "SUSP", "ABD", "INT", "PPD", "aplazado",
    "suspendido", "cancelado", "abandonado", "final", "terminado",
    "full time", "match finished", "after penalties",
])
def test_canonical_terminal_label_is_not_an_odds_candidate(store, status):
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE matches SET status=?", (status,))
        row = dict(conn.execute("SELECT * FROM matches").fetchone())
        assert match_status_truth(row, now=NOW)["lifecycle"] != "UPCOMING"
        assert odds._candidates(conn, NOW, 14) == []


def test_complete_api_quote_reaches_match_snapshot_catalogue_and_admin_without_pick(store):
    from engines.client_combi_store import read_center
    from engines.editorial_quote_publication import read_choices
    from engines.match_odds_presentation import cached_match_odds
    from engines.market_forecast_engine import market_implied_forecast
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        for name in ("sport_key", "competition_id", "competition_key", "home_team_id",
                     "away_team_id", "raw_json", "country", "season"):
            conn.execute("ALTER TABLE matches ADD COLUMN "+name+" TEXT")
        row = dict(conn.execute("SELECT * FROM matches").fetchone())
        raw = {
            "fixture": {"id": 501, "date": row["kickoff_iso"], "status": {"short": "NS"}},
            "league": {"id": 99, "name": "LaLiga QA", "country": "Spain", "season": 2026},
            "teams": {"home": {"id": 101, "name": "Granada"}, "away": {"id": 102, "name": "Málaga"}},
        }
        conn.execute("""UPDATE matches SET sport_key='soccer',competition_id='99',
            competition_name='LaLiga QA',home_team_id='101',away_team_id='102',
            country='Spain',season='2026',raw_json=?""", (json.dumps(raw),))
        conn.execute("CREATE TABLE users(id TEXT PRIMARY KEY,membership TEXT,role TEXT,membership_expires_at TEXT)")
        conn.executemany("INSERT INTO users VALUES (?,?,?,?)", [
            ("editor", "ADMIN", "ADMIN", ""), ("client", "PRO", "PRO", "")])
    calls = []
    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return payload()
    receipt = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert receipt["status"] == "OK"
    assert calls == [("odds", {"fixture": "501"}, 4)]
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        match = dict(conn.execute("SELECT * FROM matches").fetchone())
        snapshots = [dict(row) for row in conn.execute("SELECT * FROM odds_snapshots")]
        assert len(snapshots) == 1
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='picks'").fetchone() is None
    view = cached_match_odds(match, now=NOW)
    assert view["current"] is True
    assert [(item["key"], item["price"]) for item in view["items"]] == [
        ("home", 2.1), ("draw", 3.25), ("away", 3.8)]
    market = market_implied_forecast(match, is_upcoming=True, now=NOW)
    assert market["available"] is True
    catalogue = read_center(store, "client", now=NOW, catalogue_filters={"q": "Granada"})["catalogue"]
    assert catalogue["total"] == 1
    choices = catalogue["matches"][0]["groups"][0]["choices"]
    assert len(choices) == 3 and all(item["eligible"] for item in choices)
    assert {item["quote_id"] for item in choices} == {snapshots[0]["id"]}
    reviewed = read_choices(store, "editor", "af-501", now=NOW)
    assert len(reviewed) == 3
    assert {item["quote_id"] for item in reviewed} == {snapshots[0]["id"]}
    assert all(item["quote_clock_scope"] == "PROVIDER_QUOTE_TIME" for item in reviewed)


def test_runner_claims_only_the_upcoming_fixture_after_canonical_terminal_saturation(store):
    earlier = NOW + timedelta(hours=1)
    with sqlite3.connect(store) as conn:
        conn.executemany("""INSERT INTO matches
            (id,external_id,source,match_date,kickoff_iso,status)
            VALUES (?,?,?,?,?,?)""", [
                ("af-"+str(10000+i), str(10000+i), "API-Football",
                 earlier.date().isoformat(), earlier.isoformat(), "PST")
                for i in range(3000)])
    calls = []
    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return payload()
    receipt = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert receipt["status"] == "OK"
    assert receipt["selected_fixture_ids"] == ["501"]
    assert calls == [("odds", {"fixture": "501"}, 4)]
    with sqlite3.connect(store) as conn:
        assert conn.execute("SELECT external_id FROM odds_snapshots").fetchall() == [("501",)]
        assert conn.execute("SELECT estimated_calls,actual_calls FROM "+odds.DAILY_TABLE).fetchall() == [(1, 1)]
        assert conn.execute("SELECT fixture_id FROM "+odds.STATE_TABLE).fetchall() == [("501",)]
