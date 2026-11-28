"""Owned SQLite and synthetic transports: fixture identity and reserved-budget controls."""
import sqlite3
import pytest

from engines import api_football_odds_engine as odds
from engines.cron_request_budget import CronTimeBudget
from test_api_football_odds_refresh import store, ENV, NOW, payload, query


@pytest.mark.parametrize("internal,external", [("af-501", "502"), ("af-502", "501")])
def test_conflicting_encoded_identity_never_reserves_or_requests(store, internal, external):
    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE matches SET id=?,external_id=?", (internal, external))
    calls = []
    result = odds.refresh_api_football_odds_if_due(
        store, env=ENV, transport=lambda *a, **k: calls.append(a) or payload(int(external)))
    assert result["status"] == "SKIPPED_NO_API_FOOTBALL_FIXTURE"
    assert result["external_calls"] == 0 and calls == []
    assert query(store, "SELECT COUNT(*) FROM api_usage_guard") == [(0,)]
    assert query(store, "SELECT COUNT(*) FROM " + odds.DAILY_TABLE) == [(0,)]
    assert query(store, "SELECT COUNT(*) FROM odds_snapshots") == [(0,)]
    assert query(store, "SELECT odds_h2h_json FROM matches") == [(None,)]


@pytest.mark.parametrize("internal,external", [
    ("af-501", "501"), ("legacy-local-row", "501"), ("af-501", None), ("af-501", ""),
])
def test_consistent_or_legacy_fixture_keeps_existing_ingestion(store, internal, external):
    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE matches SET id=?,external_id=?", (internal, external))
    calls = []
    def transport(endpoint, params, timeout=0):
        calls.append((endpoint, params, timeout))
        return payload()
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert result["status"] == "OK" and result["external_calls"] == 1
    assert calls == [("odds", {"fixture": "501"}, 4)]
    assert query(store, "SELECT match_id,external_id FROM odds_snapshots") == [(internal, "501")]
    assert query(store, "SELECT estimated_calls,actual_calls FROM " + odds.DAILY_TABLE) == [(1, 1)]


def test_conflicting_alias_cannot_shadow_the_consistent_fixture(store):
    with sqlite3.connect(store) as conn:
        conn.execute("""INSERT INTO matches
            (id,external_id,source,match_date,kickoff_iso,status,home_team,away_team,league_name)
            SELECT 'af-999','501',source,match_date,
                   substr(kickoff_iso,1,11)||'11:59:00+00:00',status,'Wrong home','Wrong away','Other'
            FROM matches WHERE id='af-501'""")
    calls = []
    result = odds.refresh_api_football_odds_if_due(
        store, env=ENV, transport=lambda *a, **k: calls.append(a) or payload())
    assert result["status"] == "OK" and result["external_calls"] == 1 and len(calls) == 1
    assert result["selected_fixture_ids"] == ["501"]
    assert query(store, "SELECT match_id,home_team,away_team FROM odds_snapshots") == [
        ("af-501", "Granada", "Málaga")]
    assert query(store, "SELECT odds_h2h_json FROM matches WHERE id='af-999'") == [(None,)]


@pytest.mark.parametrize("attempted", [0, 1])
def test_deadline_reconciles_only_this_reservation_and_keeps_attempts_charged(store, attempted):
    # This ordinary deadline path already reconciles; do not invent a production
    # reservation leak or refund previously unknown attempts to explain a cap.
    def interrupted(*a, **k):
        raise CronTimeBudget(external_calls=attempted)
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=interrupted)
    assert result["status"] == "TIME_BUDGET" and result["external_calls"] == attempted
    assert result["provider_observation_current"] is False
    assert query(store, "SELECT estimated_calls,actual_calls FROM " + odds.DAILY_TABLE) == [(attempted, attempted)]
    assert query(store, "SELECT estimated_calls,actual_calls FROM api_usage_guard") == [(attempted, attempted)]
    assert query(store, "SELECT last_success_at,provider_observed_at FROM " + odds.STATE_TABLE) == [(None, None)]
    assert query(store, "SELECT COUNT(*) FROM odds_snapshots") == [(0,)]
