"""Existing runner receipts distinguish outcomes; owned SQLite and synthetic HTTP only."""
import copy
import sqlite3

import pytest

from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import store, ENV, NOW, payload, query, _master_odds_result


def response_case(case):
    data = payload()
    if case == "empty":
        data["response"] = []
    elif case == "different_fixture":
        data["response"][0]["fixture"]["id"] = 999
    elif case == "no_bookmakers":
        data["response"][0]["bookmakers"] = []
    elif case == "unsupported":
        data["response"][0]["bookmakers"][0]["bets"][0]["name"] = "Over/Under"
    elif case == "bad_clock":
        data["response"][0]["update"] = "not-a-clock"
    return data


@pytest.mark.parametrize("case,reason,status,count", [
    ("empty", "EMPTY_PROVIDER_RESPONSE", "NO_DATA", 0),
    ("different_fixture", "FIXTURE_NOT_RETURNED", "NO_DATA", 0),
    ("no_bookmakers", "BOOKMAKERS_UNAVAILABLE", "NO_DATA", 0),
    ("unsupported", "NO_VERIFIED_1X2", "NO_DATA", 0),
    ("bad_clock", "INVALID_PROVIDER_QUOTE_CLOCK", "PROVIDER_FAILURE", 0),
    ("valid", "SNAPSHOT_INSERTED", "OK", 1),
])
def test_runner_explains_capture_without_altering_admission(store, case, reason, status, count):
    calls = []
    def transport(*args, **kwargs):
        calls.append((args, kwargs))
        return response_case(case)
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert result["status"] == status
    assert result["external_calls"] == len(calls) == 1
    assert result["selected_fixture_ids"] == ["501"]
    assert result["items"][0]["capture_reason"] == reason
    assert result["items"][0]["fixture_id"] == "501"
    assert result["snapshots_inserted"] == count
    assert query(store, "SELECT COUNT(*) FROM odds_snapshots") == [(count,)]
    assert query(store, "SELECT estimated_calls,actual_calls FROM " + odds.DAILY_TABLE) == [(1, 1)]


def test_repeated_original_quote_is_duplicate_not_missing_data(store):
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        item = dict(conn.execute("SELECT * FROM matches").fetchone())
        item["fixture_id"] = "501"
        first = odds._persist_fixture(conn, item, payload()["response"][0], NOW)
        assert first["inserted"] == 1
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=lambda *a, **k: payload())
    item = result["items"][0]
    assert item["status"] == "AVAILABLE"
    assert item["capture_reason"] == "EXACT_SNAPSHOT_ALREADY_STORED"
    assert result["snapshots_inserted"] == 0
    assert item["quote_provider_updated_at"] == "2026-10-19T11:55:00Z"


@pytest.mark.parametrize("case,reason", [
    ("empty", "EMPTY_PROVIDER_RESPONSE"),
    ("unsupported", "NO_VERIFIED_1X2"),
    ("valid", "SNAPSHOT_INSERTED"),
])
def test_existing_app_master_handoff_keeps_same_fixture_and_reason(store, app_module, monkeypatch, case, reason):
    calls = []
    raw = odds.refresh_api_football_odds_if_due(
        store, env=ENV, transport=lambda *a, **k: calls.append(1) or response_case(case))
    wrapped = {"ok": True, "provider_results": {
        "api_football": raw, "the_odds_api": {"status": "UNFUNDED_NOT_CONFIGURED"}}}
    before = copy.deepcopy(raw)
    compact, master = _master_odds_result(app_module, wrapped, monkeypatch)
    assert raw == before
    for result in (compact, master):
        item = result["api_football_capture_outcomes"][0]
        assert item["fixture_id"] == "501"
        assert item["capture_reason"] == reason
        assert item["snapshots_inserted"] == raw["snapshots_inserted"]
        assert result["api_football_external_calls"] == 1
    assert len(calls) == 1


@pytest.mark.parametrize("bad", [None, True, -1, 1.5, "1", {}, ["payload"]])
def test_capture_projection_preserves_unknown_and_rejects_noncounts(bad):
    from engines.api_football_odds_capture_receipt import sanitize_capture_outcomes
    result = sanitize_capture_outcomes([{
        "fixture_id": "501", "capture_reason": "SNAPSHOT_INSERTED", "snapshots_inserted": bad,
        "quote_provider_updated_at": "private-value", "payload": "must-not-escape",
    }])
    assert result[0]["snapshots_inserted"] is None
    assert result[0]["quote_provider_updated_at"] is None
    assert "must-not-escape" not in repr(result)
    assert "private-value" not in repr(result)


def test_receipt_is_bounded_and_zero_and_original_clock_survive():
    from engines.api_football_odds_capture_receipt import sanitize_capture_outcomes
    row = {"fixture_id": "1651663", "capture_reason": "EXACT_SNAPSHOT_ALREADY_STORED",
           "snapshots_inserted": 0, "quote_provider_updated_at": "2026-12-01T14:09:00+01:00"}
    result = sanitize_capture_outcomes([row] * 8)
    assert len(result) == 5
    assert result[0]["snapshots_inserted"] == 0
    assert result[0]["quote_provider_updated_at"] == "2026-12-01T13:09:00Z"
    assert result[0]["quote_fresh_until"] is None
    assert sanitize_capture_outcomes(result) == result


@pytest.mark.parametrize("bad", [None, True, 501, "", "../private", "af-501", "５01", "1"*25])
def test_invalid_public_fixture_cannot_escape(bad):
    from engines.api_football_odds_capture_receipt import sanitize_capture_outcomes
    assert sanitize_capture_outcomes([{"fixture_id": bad, "capture_reason": "SNAPSHOT_INSERTED"}]) == []


def test_before_claim_receipt_remains_absent_not_invented(app_module, monkeypatch):
    raw = {"ok": True, "provider_results": {"api_football": {
        "status": "DAILY_BUDGET", "external_calls": 0, "selected_fixture_ids": ["501"]}}}
    compact, master = _master_odds_result(app_module, raw, monkeypatch)
    assert compact["api_football_capture_outcomes"] == master["api_football_capture_outcomes"] == []


def test_master_rejects_untrusted_extra_fields_and_unknown_reason(app_module, monkeypatch):
    raw = {"ok": True, "provider_results": {"api_football": {
        "status": "NO_DATA", "external_calls": 0, "items": [{
            "fixture_id": "501", "capture_reason": "private-provider-message",
            "snapshots_inserted": False, "quote_provider_updated_at": None,
            "payload": "private", "credential": "private",
        }]}}}
    compact, master = _master_odds_result(app_module, raw, monkeypatch)
    for result in (compact, master):
        row = result["api_football_capture_outcomes"][0]
        assert row["capture_reason"] == "UNKNOWN"
        assert row["snapshots_inserted"] is None
        assert "private" not in repr(row)


@pytest.mark.parametrize("fid", ["1"*13, "1"*24])
def test_full_native_identity_range_survives_runner_app_master(store, app_module, monkeypatch, fid):
    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE matches SET id=?,external_id=?", ("af-"+fid,fid))
    calls = []
    raw = odds.refresh_api_football_odds_if_due(
        store, env=ENV, transport=lambda *a, **k: calls.append(1) or payload(int(fid)))
    assert raw["selected_fixture_ids"] == [fid]
    assert query(store,"SELECT external_id FROM odds_snapshots") == [(fid,)]
    compact, master = _master_odds_result(app_module, {"ok":True,"provider_results":{
        "api_football":raw,"the_odds_api":{"status":"UNFUNDED_NOT_CONFIGURED"}}},monkeypatch)
    for result in (compact,master):
        row=result["api_football_capture_outcomes"][0]
        assert row["fixture_id"]==fid
        assert row["capture_reason"]=="SNAPSHOT_INSERTED"
        assert row["snapshots_inserted"]==1
    assert len(calls)==1
