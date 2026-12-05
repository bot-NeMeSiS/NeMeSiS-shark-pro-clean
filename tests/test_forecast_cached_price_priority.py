"""Cached scheduling hints, real App/native odds, no real provider or approval."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from engines import api_football_live_tracker_engine as live
from engines import api_football_odds_engine as odds
from engines import api_football_prediction_engine as prediction
from test_statistics_refresh_integration import statistics_db, fixture_payload, offline
from test_api_football_odds_refresh import ENV, payload


@pytest.mark.parametrize("received_quote", [False, True])
def test_due_forecast_uses_cached_current_market_opportunity_without_changing_primary(statistics_db, app_module, monkeypatch, received_quote):
    now = datetime.now(timezone.utc)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory = sqlite3.Row
        for fid, hours in [(99001, -1), (99002, 60), (99003, 3)]:
            raw = fixture_payload(fid, status="1H" if fid == 99001 else "NS")
            raw["fixture"]["date"] = (now + timedelta(hours=hours)).isoformat()
            if fid != 99001:
                raw["goals"] = {"home": None, "away": None}
                raw["fixture"]["status"] = {"short": "NS", "elapsed": None}
            assert live._upsert_fixture(conn, raw) == 1
        conn.execute("UPDATE matches SET updated_at=? WHERE id='af-99002'", (now.isoformat(),))
        conn.execute("UPDATE matches SET updated_at=? WHERE id='af-99003'", ((now-timedelta(minutes=1)).isoformat(),))
        for fid in (99002, 99003):
            assert prediction.native_match(dict(conn.execute("SELECT * FROM matches WHERE id=?", ("af-"+str(fid),)).fetchone()), now)
    if received_quote:
        monkeypatch.setattr(odds, "_now", lambda: now)
        calls = []
        def transport(endpoint, params, timeout):
            calls.append((endpoint, params))
            assert params == {"fixture": "99003"}
            return payload(fixture_id=99003, update=now.isoformat())
        result = odds.refresh_api_football_odds_if_due(statistics_db, env=ENV, transport=transport, limit=1)
        assert result["snapshots_inserted"] == 1 and len(calls) == 1
        with sqlite3.connect(statistics_db) as conn:
            book, raw, original = conn.execute("SELECT bookmaker,odds_h2h_json,odds_updated_at FROM matches WHERE id='af-99003'").fetchone()
            assert book and json.loads(raw)["source"] == "API-Football" and original
            assert conn.execute("SELECT COUNT(*) FROM odds_snapshots WHERE match_id='af-99003'").fetchone()[0] == 1
        # A quote refresh updates the fixture's updated_at. Preserve the exact
        # proposed ordering partition: A has a still newer unrelated fixture edit.
        with sqlite3.connect(statistics_db) as conn:
            conn.execute("UPDATE matches SET updated_at=? WHERE id='af-99002'", ((now+timedelta(seconds=1)).isoformat(),))
    legacy_primary = app_module._api_football_deep_enrichment_candidates(limit=1)
    roles = app_module._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)
    assert legacy_primary == ["99001"]
    assert roles["primary"] == {"match_id": "af-99001", "fixture_id": "99001"}
    expected = "99003" if received_quote else "99002"
    assert roles["forecast"] == {"match_id": "af-"+expected, "fixture_id": expected}
    if received_quote:
        # A successful legitimate forecast's existing24h due window lets the
        # unpriced subject take the next existing slot; no extra refresh is added.
        with sqlite3.connect(statistics_db) as conn:
            conn.row_factory = sqlite3.Row
            prediction.ensure_schema(conn)
            conn.commit()
            row = dict(conn.execute("SELECT * FROM matches WHERE id='af-99003'").fetchone())
            conn.execute("INSERT INTO "+prediction.TABLE+"(fixture_id,match_id,identity_json,lease_token,lease_until) VALUES(?,?,?,?,?)",
                         ("99003", "af-99003", "{}", "other-owned-lease", (now+timedelta(seconds=90)).isoformat()))
            conn.commit()
            denied, _, refusal = prediction.sync_prediction(conn, row, lambda *a, **k: pytest.fail("cached hint cannot borrow lease"), now)
            assert denied == 0 and refusal["external_calls"] == 0 and refusal["reason"] == "not_due_or_leased"
            assert app_module._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)["forecast"]["fixture_id"] == "99002"
            assert conn.execute("SELECT lease_token FROM "+prediction.TABLE+" WHERE fixture_id='99003'").fetchone()[0] == "other-owned-lease"
            conn.execute("DELETE FROM "+prediction.TABLE+" WHERE fixture_id='99003'")
            conn.commit()
            observed = []
            def forecast(endpoint, params, timeout):
                observed.append((endpoint, params, timeout))
                item = {
                    "league": {"id": 140, "season": now.year},
                    "teams": {"home": {"id": 10}, "away": {"id": 20}},
                    "predictions": {"winner": {"id": 10}, "win_or_draw": True,
                                    "percent": {"home": "45%", "draw": "45%", "away": "10%"},
                                    "advice": "Owned synthetic forecast"}}
                return {"ok": True, "http_status": 200, "response": [item],
                        "raw": {"get": "predictions", "parameters": params, "errors": [], "response": [item]}}
            written, _, receipt = prediction.sync_prediction(conn, row, forecast, now)
            conn.commit()
            assert written == 1 and receipt["persisted"] == 1
            assert observed == [("predictions", {"fixture": "99003"}, 4)]
        again = app_module._api_football_deep_enrichment_candidates(limit=1, with_prediction_roles=True)
        assert again["primary"] == roles["primary"]
        assert again["forecast"] == {"match_id": "af-99002", "fixture_id": "99002"}


def hint_row(now):
    stamp = now.isoformat()
    return {"bookmaker": "Owned house", "odds_updated_at": stamp, "kickoff_iso": (now+timedelta(hours=3)).isoformat(),
            "odds_h2h_json": json.dumps({"provider": "API-Football", "source": "API-Football", "bookmaker": "Owned house",
                "market": "1X2", "home": 2.1, "draw": 3.25, "away": 3.8, "odds_updated_at": stamp, "last_update": stamp})}


@pytest.mark.parametrize("bad", ["missing", "invalid", "nul", "oversized", "blob", "array", "book", "source", "provider",
                                  "dc", "closed", "suspended", "partial", "boolean", "nonfinite", "naive", "future", "old", "clock_conflict"])
def test_unknown_stale_closed_or_dc_hint_does_not_change_fallback(bad):
    from engines.prediction_opportunity_hint import cached_1x2_hint, order_due_forecasts
    now = datetime.now(timezone.utc)
    row = hint_row(now); value = json.loads(row["odds_h2h_json"])
    if bad == "missing": row["odds_h2h_json"] = None
    elif bad == "invalid": row["odds_h2h_json"] = "{invalid"
    elif bad == "nul": row["odds_h2h_json"] += "\0"
    elif bad == "oversized": row["odds_h2h_json"] = " "*5001
    elif bad == "blob": row["odds_h2h_json"] = row["odds_h2h_json"].encode()
    elif bad == "array": row["odds_h2h_json"] = "[]"
    elif bad == "book": value["bookmaker"] = "Other house"
    elif bad == "source": value["source"] = "The Odds API"
    elif bad == "provider": value["provider"] = "Unknown"
    elif bad == "dc": value["market"] = "DOUBLE_CHANCE"
    elif bad == "closed": value["market_closed"] = True
    elif bad == "suspended": value["suspended"] = True
    elif bad == "partial": value.pop("draw")
    elif bad == "boolean": value["home"] = True
    elif bad == "nonfinite": value["home"] = float("nan")
    elif bad == "naive": row["odds_updated_at"] = now.replace(tzinfo=None).isoformat()
    elif bad == "future": row["odds_updated_at"] = (now+timedelta(seconds=1)).isoformat()
    elif bad == "old": row["odds_updated_at"] = (now-timedelta(days=1)).isoformat()
    elif bad == "clock_conflict": value["last_update"] = (now-timedelta(seconds=1)).isoformat()
    if bad not in {"missing", "invalid", "nul", "oversized", "blob", "array"}:
        row["odds_h2h_json"] = json.dumps(value)
    assert cached_1x2_hint(row, now) is False
    original = [(0, 2, 1, {"id": "legacy-first"}), (0, 2, 1, row)]
    assert order_due_forecasts(original, now) == original


def test_same_relevance_priced_rows_use_kickoff_but_primary_classes_are_preserved():
    from engines.prediction_opportunity_hint import order_due_forecasts
    now = datetime.now(timezone.utc)
    nearer = hint_row(now); nearer["id"] = "nearer"
    farther = {**nearer, "id": "farther", "kickoff_iso": (now+timedelta(hours=60)).isoformat()}
    higher = (0, 2, 1, {"id": "higher-tier-without-price"})
    original = [(1, 2, 2, farther), (1, 2, 2, nearer), higher]
    before = json.dumps(original)
    assert [row[3]["id"] for row in order_due_forecasts(original, now)] == ["higher-tier-without-price", "nearer", "farther"]
    assert json.dumps(original) == before


def test_hint_uses_same_freshness_policy_boundary_without_accepting_future_clock(monkeypatch):
    from engines.prediction_opportunity_hint import cached_1x2_hint
    monkeypatch.setenv("API_FOOTBALL_ODDS_FRESH_SECONDS", "900")
    now = datetime.now(timezone.utc)
    row = hint_row(now)
    assert cached_1x2_hint(row, now+timedelta(seconds=900)) is True
    assert cached_1x2_hint(row, now+timedelta(seconds=900, microseconds=1)) is False
    assert cached_1x2_hint(row, now-timedelta(microseconds=1)) is False


def test_stale_match_hint_cannot_reopen_latest_closure_in_authoritative_consumer():
    from engines.prediction_opportunity_hint import cached_1x2_hint, order_due_forecasts
    from test_quote_revision_authority import _observation, _project, NOW
    original = NOW-timedelta(minutes=5)
    row = hint_row(original); row["id"] = "af-501"
    # Native matches projection can retain an earlier positive; the selector
    # uses it only as a hint and never reads or overwrites the closure history.
    assert cached_1x2_hint(row, NOW) is True
    first = (0, 2, 1, {"id": "no-hint"})
    hinted = (0, 2, 1, row)
    assert order_due_forecasts([first, hinted], NOW)[0] is hinted
    observations = [_observation("positive", NOW, original.isoformat(), "1x2"),
                    _observation("closed", NOW+timedelta(minutes=1), (original+timedelta(seconds=1)).isoformat(), "1x2", closed=True)]
    before = json.dumps(observations)
    quote = _project(observations, "1x2")
    assert quote["closed"] is True and quote["id"] == "closed"
    assert json.dumps(observations) == before


@pytest.mark.parametrize("field", ["row", "payload"])
def test_oversized_clock_is_rejected_before_datetime_parser(monkeypatch, field):
    from engines import prediction_opportunity_hint as hint
    now = datetime.now(timezone.utc); row = hint_row(now)
    too_long = now.isoformat()+" "*1000
    if field == "row": row["odds_updated_at"] = too_long
    else:
        value = json.loads(row["odds_h2h_json"]); value["last_update"] = too_long
        row["odds_h2h_json"] = json.dumps(value)
    original = hint.clock
    def bounded_clock(value):
        assert not isinstance(value, str) or len(value) <= 100, "Unbounded cache clock reached datetime parser"
        return original(value)
    monkeypatch.setattr(hint, "clock", bounded_clock)
    assert hint.cached_1x2_hint(row, now) is False
