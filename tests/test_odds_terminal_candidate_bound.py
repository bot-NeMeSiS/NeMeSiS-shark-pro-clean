"""Bounded candidate selection: owned data only, no runner/provider admission."""
import sqlite3
from datetime import timedelta

import pytest

from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import store, NOW


@pytest.mark.parametrize("terminal", [
    "FT", "AET", "PEN", "finished", "finalizado", "postponed",
    "suspended", "cancelled", "canceled", "abandoned", " FINISHED ",
])
def test_three_thousand_explicit_terminal_rows_do_not_hide_future_fixture(store, terminal):
    yesterday = NOW - timedelta(days=1)
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        conn.executemany("""INSERT INTO matches
            (id,external_id,source,match_date,kickoff_iso,status,home_team,away_team)
            VALUES (?,?,?,?,?,?,?,?)""", [
                ("af-" + str(10000+i), str(10000+i), "API-Football",
                 yesterday.date().isoformat(), yesterday.isoformat(), terminal, "Old", "Opponent")
                for i in range(3000)])
        before = conn.total_changes
        candidates = odds._candidates(conn, NOW, 14)
        assert [x["fixture_id"] for x in candidates] == ["501"]
        assert conn.total_changes == before


@pytest.mark.parametrize("only_clock", ["match_date", "kickoff_iso"])
def test_supported_minimal_schema_uses_one_clock_without_invalid_coalesce(only_clock):
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        extra = ",kickoff_time TEXT" if only_clock == "match_date" else ""
        conn.execute("CREATE TABLE matches(id TEXT,source TEXT," + only_clock + " TEXT" + extra + ")")
        future = NOW + timedelta(days=1)
        if only_clock == "match_date":
            conn.execute("INSERT INTO matches VALUES(?,?,?,?)",
                         ("af-501", "api_football_live", future.date().isoformat(), "18:00"))
        else:
            conn.execute("INSERT INTO matches VALUES(?,?,?)",
                         ("af-501", "api_football_live", future.isoformat()))
        assert [x["fixture_id"] for x in odds._candidates(conn, NOW, 14)] == ["501"]


def test_nonterminal_unicode_fixture_and_legacy_identity_still_admitted(store):
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE matches SET id='legacy-owned',home_team='Łódź',away_team='Málaga',status=NULL")
        rows = odds._candidates(conn, NOW, 14)
        assert len(rows) == 1
        assert rows[0]["id"] == "legacy-owned" and rows[0]["fixture_id"] == "501"
        assert rows[0]["home_team"] == "Łódź" and rows[0]["away_team"] == "Málaga"


def test_output_cap_is_still_three_thousand_future_rows(store):
    future = NOW + timedelta(days=1)
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        conn.executemany("""INSERT INTO matches
            (id,external_id,source,match_date,kickoff_iso,status)
            VALUES (?,?,?,?,?,?)""", [
                ("af-"+str(10000+i),str(10000+i),"api_football",future.date().isoformat(),
                 future.isoformat(),"NS") for i in range(3100)])
        rows = odds._candidates(conn, NOW, 14)
        assert len(rows) == 3000


def test_full_runner_targets_future_fixture_once_after_terminal_backlog(store):
    from test_api_football_odds_refresh import ENV, payload, query
    yesterday = NOW - timedelta(days=1)
    with sqlite3.connect(store) as conn:
        conn.executemany("""INSERT INTO matches
            (id,external_id,source,match_date,kickoff_iso,status)
            VALUES (?,?,?,?,?,?)""", [
                ("af-"+str(10000+i),str(10000+i),"api_football",yesterday.date().isoformat(),
                 yesterday.isoformat(),"FT") for i in range(3000)])
    calls = []
    def transport(endpoint, params, timeout):
        calls.append((endpoint,params,timeout))
        return payload()
    result = odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert result["status"] == "OK"
    assert result["selected_fixture_ids"] == ["501"]
    assert calls == [("odds", {"fixture": "501"}, 4)]
    assert query(store,"SELECT external_id FROM odds_snapshots") == [("501",)]
    assert query(store,"SELECT estimated_calls,actual_calls FROM "+odds.DAILY_TABLE) == [(1,1)]


def test_nontext_status_does_not_gain_a_new_sql_interpretation(store):
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE matches SET status=?", (sqlite3.Binary(b"FT"),))
        # Existing canonical normalization sees the explicit bytes representation,
        # not a text FT lifecycle. The SQL prefilter must not invent that conversion.
        assert [x["fixture_id"] for x in odds._candidates(conn,NOW,14)] == ["501"]
