"""Owned receipt history; no App, provider, customer picks or production data."""
import copy
import hashlib
import json
import sqlite3

import pytest

from engines import match_record_archive as archive
from engines.shark_walk_forward_validation_engine import evaluate_shark_walk_forward

CUT = "2026-01-03T12:00:00+00:00"


def payload(fid="1", day="01", goals=(1, 0), status="FT"):
    return {
        "fixture": {"id": int(fid), "date": f"2026-01-{day}T10:00:00+00:00",
                    "status": {"short": status}},
        "league": {"id": 39},
        "teams": {"home": {"id": 10, "name": "Alpha"},
                  "away": {"id": 20, "name": "Beta"}},
        "goals": {"home": goals[0], "away": goals[1]},
        "score": {"fulltime": {"home": goals[0], "away": goals[1]}},
    }


def record(conn, body, received):
    f, teams = body["fixture"], body["teams"]
    ctx = {"match_id": f"af-{f['id']}", "league_id": 39,
           "kickoff_iso": f["date"], "home_team_id": 10, "away_team_id": 20,
           "home_team": teams["home"]["name"], "away_team": teams["away"]["name"],
           "status_at_receipt": f["status"]["short"], "fixture_received_at": received}
    return archive.record_observation(conn, f["id"], "fixture", body,
                                      received_at=received, context=ctx)


@pytest.fixture
def owned(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, '_disk_free_bytes', lambda conn: 1024**3)
    path = tmp_path / "receipt-owned.sqlite"
    conn = sqlite3.connect(path)
    archive.ensure_match_record_schema(conn)
    # A mutable current cache must never be the fallback for this mode.
    conn.execute("CREATE TABLE matches(id TEXT PRIMARY KEY, status TEXT, raw_json TEXT)")
    conn.execute("INSERT INTO matches VALUES('af-999','FT','{}')")
    conn.commit()
    yield path, conn
    conn.close()


def report(path, cut=CUT, **kwargs):
    return evaluate_shark_walk_forward(str(path), receipt_cutoff=cut, **kwargs)


def test_receipt_mode_is_separate_read_only_and_not_customer(owned):
    path, conn = owned
    record(conn, payload(), "2026-01-01T13:00:00+00:00")
    conn.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    result = report(path)
    assert result["contract"] == "SHARK_RECEIPT_CUTOFF_DIAGNOSTIC_V1"
    assert result["admitted_fixture_ids"] == ["1"]
    assert result["training_fixtures"] == 1
    assert result["can_publish"] is result["validated_for_customer"] is False
    assert result["historical_commit_availability_verified"] is False
    assert result["historical_decision_replay_verified"] is False
    assert result["temporal_calibration"] is None
    assert result["read_only"] is True
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before

def test_late_result_and_correction_change_only_later_cuts(owned):
    path, conn = owned
    record(conn, payload(), "2026-01-03T13:00:00+00:00")
    conn.commit()
    before = report(path)
    first = report(path, "2026-01-04T12:00:00+00:00")
    assert before["training_fixtures"] == 0
    assert first["training_fixtures"] == 1
    record(conn, payload(goals=(0, 2)), "2026-01-05T13:00:00+00:00")
    conn.commit()
    assert report(path) == before
    assert report(path, "2026-01-04T12:00:00+00:00") == first
    corrected = report(path, "2026-01-06T12:00:00+00:00")
    assert corrected["training_fixtures"] == 1
    assert corrected["reference_state_sha256"] != first["reference_state_sha256"]


def test_strict_boundary_and_repeated_content_never_double_count(owned):
    path, conn = owned
    record(conn, payload(), CUT)
    conn.commit()
    assert report(path)["training_fixtures"] == 0
    record(conn, payload(), "2026-01-03T12:01:00+00:00")
    conn.commit()
    later = report(path, "2026-01-04T12:00:00+00:00")
    assert later["training_fixtures"] == 1
    assert later["admitted_fixture_ids"] == ["1"]


def test_distinct_revisions_same_instant_are_unknown(owned):
    path, conn = owned
    for goals in ((1, 0), (0, 1)):
        record(conn, payload(goals=goals), "2026-01-01T13:00:00+00:00")
    conn.commit()
    result = report(path)
    assert result["training_fixtures"] == 0
    assert result["exclusion_reasons"]["AMBIGUOUS_REVISION_AT_RECEIPT"] == 1


@pytest.mark.parametrize("field,value", [
    ("payload_z", b"corrupt"),
    ("context_json", "{}"),
    ("context_json", b"{}"),
    ("fixture_id", "9"),
    ("provider", "another_provider"),
    ("received_at", "2026-01-02T13:00:00+00:00"),
    ("received_at", "2026-01-02T13:00:00"),
    ("received_at", "2026-02-02T13:00:00+00:00"),
    ("raw_bytes", 999999999),
    ("payload_hash", "0" * 64),
])
def test_corrupted_latest_revision_never_falls_back(owned, field, value):
    path, conn = owned
    record(conn, payload(), "2026-01-01T13:00:00+00:00")
    record(conn, payload(goals=(0, 3)), "2026-01-02T13:00:00+00:00")
    # A provider/fixture mutation changes identity; no earlier revision may
    # become valid by silently losing the corrupt last row.
    conn.execute("UPDATE match_record_observations SET " + field + "=? WHERE id=2", (value,))
    conn.commit()
    result = report(path)
    assert result["training_fixtures"] == 0
    assert result["can_publish"] is False


@pytest.mark.parametrize("change", ["team", "league", "kickoff", "receipt", "status", "local_id"])
def test_valid_hash_does_not_authorize_mismatching_context(owned, change):
    path, conn = owned
    body = payload()
    ctx = {"match_id": "af-1", "league_id": 39,
           "kickoff_iso": body["fixture"]["date"], "home_team_id": 10, "away_team_id": 20,
           "home_team": "Alpha", "away_team": "Beta",
           "status_at_receipt": "FT", "fixture_received_at": "2026-01-01T13:00:00+00:00"}
    updates = {
        "team": {"home_team_id": 20, "away_team_id": 10},
        "league": {"league_id": 40},
        "kickoff": {"kickoff_iso": "2026-01-01T11:00:00+00:00"},
        "receipt": {"fixture_received_at": "2026-01-02T13:00:00+00:00"},
        "status": {"status_at_receipt": "NS"},
        "local_id": {"match_id": "af-9"},
    }
    ctx.update(updates[change])
    archive.record_observation(conn, "1", "fixture", body,
                               received_at="2026-01-01T13:00:00+00:00", context=ctx)
    conn.commit()
    assert report(path)["training_fixtures"] == 0


def test_scoped_and_aggregate_gaps_and_later_gap_do_not_claim_coverage(owned):
    path, conn = owned
    for fid in ("1", "2"):
        record(conn, payload(fid), "2026-01-01T13:00:00+00:00")
    conn.commit()
    clean = report(path)
    assert clean["training_fixtures"] == 1  # Same sporting identity collapses.
    conn.execute("INSERT INTO match_record_archive_gaps VALUES(?,?,?,?,?,?,1)",
                 ("api_football", "1", "fixture", "LIMIT", CUT, CUT))
    conn.commit()
    assert report(path) == clean  # Equality is not earlier than the cutoff.
    scoped = report(path, "2026-01-04T12:00:00+00:00")
    assert scoped["admitted_fixture_ids"] == ["2"]
    conn.execute("INSERT INTO match_record_archive_gaps VALUES(?,?,?,?,?,?,1)",
                 ("api_football", "*", "fixture", "LIMIT", CUT, CUT))
    conn.commit()
    unknown = report(path, "2026-01-04T12:00:00+00:00")
    assert unknown["state"] == "UNKNOWN"
    assert unknown["reason"] == "APPLICABLE_AGGREGATE_ARCHIVE_GAP"
    assert unknown["coverage_complete"] is False


@pytest.mark.parametrize("period", ["zero", "AET", "PEN", "missing"])
def test_only_verified_regulation_period_trains_including_zero(owned, period):
    path, conn = owned
    body = payload(goals=(0, 0))
    if period in {"AET", "PEN"}:
        body["fixture"]["status"]["short"] = period
        body["goals"] = {"home": 2, "away": 1}
    if period == "missing":
        body["score"]["fulltime"] = {"home": None, "away": None}
    record(conn, body, "2026-01-01T13:00:00+00:00")
    conn.commit()
    assert report(path)["training_fixtures"] == (0 if period == "missing" else 1)


def test_scan_limit_and_missing_schema_do_not_fallback_to_current_matches(owned):
    path, conn = owned
    for fid in ("1", "2"):
        record(conn, payload(fid), "2026-01-01T13:00:00+00:00")
    conn.commit()
    assert report(path, max_matches=1)["reason"] == "ARCHIVE_SCAN_LIMIT_UNKNOWN"
    conn.execute("DROP TABLE match_record_observations")
    conn.commit()
    result = report(path)
    assert result["state"] == "UNKNOWN"
    assert result["reason"] == "ARCHIVE_UNAVAILABLE_OR_UNVERIFIABLE"
    assert result["forecast_candidate"] is None


@pytest.mark.parametrize("cut", ["2026-01-03", "2026-01-03T12:00:00", "bad", True])
def test_ambiguous_cutoffs_are_rejected(owned, cut):
    result = report(owned[0], cut)
    assert result["state"] == "UNKNOWN"
    assert result["reason"] == "AWARE_RECEIPT_CUTOFF_REQUIRED"


def test_missing_database_is_not_created(tmp_path):
    path = tmp_path / "does-not-exist.sqlite"
    assert report(path)["reason"] == "DATABASE_NOT_FOUND"
    assert not path.exists()


def test_actual_reference_forecast_uses_only_archived_subject_and_prior_days(owned, monkeypatch):
    path, conn = owned
    record(conn, payload(), "2026-01-01T13:00:00+00:00")
    future = payload("3", day="04", status="NS", goals=(None, None))
    record(conn, future, "2026-01-02T13:00:00+00:00")
    conn.commit()
    from engines import shark_walk_forward_validation_engine as model
    original = model._probabilities
    calls = []
    def observed(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(model, "_probabilities", observed)
    result = report(path, forecast_match_id="af-3", min_history_matches_per_team=1)
    forecast = result["forecast_candidate"]
    assert calls and calls[0][0] != calls[0][1]
    assert forecast["state"] == "UNCALIBRATED_RESEARCH_REFERENCE"
    assert forecast["can_publish"] is forecast["validated_for_customer"] is False
    assert forecast["calibrated"] is False
    assert sum(forecast["raw_reference_probabilities"].values()) == pytest.approx(1)
    assert report(path, forecast_match_id="af-999")["forecast_candidate"]["state"] == "UNKNOWN"
    assert result["temporal_calibration"] is None
    assert result["model_reference"] is None


def test_invalid_latest_target_cannot_take_current_cache_or_older_revision(owned):
    path, conn = owned
    record(conn, payload("3", day="04", status="NS", goals=(None, None)),
           "2026-01-02T13:00:00+00:00")
    record(conn, payload("3", day="04", status="FT"), "2026-01-03T11:00:00+00:00")
    conn.commit()
    result = report(path, forecast_match_id="af-3")
    assert result["forecast_candidate"]["state"] == "UNKNOWN"
    assert result["forecast_candidate"]["raw_reference_probabilities"] is None

def test_offset_equivalent_cutoffs_and_prior_madrid_day(owned):
    path, conn = owned
    body = payload()
    body["fixture"]["date"] = "2026-01-01T23:30:00+00:00"
    record(conn, body, "2026-01-02T01:00:00+00:00")
    conn.commit()
    cut = "2026-01-02T12:00:00+00:00"
    assert report(path, cut)["training_fixtures"] == 0
    assert report(path, cut) == report(path, "2026-01-02T13:00:00+01:00")
    assert report(path)["training_fixtures"] == 1


def test_conflicting_payload_kickoff_clock_and_day_option_are_not_admitted(owned):
    from datetime import date
    path, conn = owned
    body = payload()
    body["fixture"]["timestamp"] = 1
    record(conn, body, "2026-01-01T13:00:00+00:00")
    conn.commit()
    assert report(path)["training_fixtures"] == 0
    assert report(path, as_of_day=date(2026, 1, 3))["reason"] == "INCOMPATIBLE_DAY_AND_RECEIPT_CUTOFF"

def test_oversized_compressed_envelope_and_missing_gap_schema_fail_unknown(owned):
    path, conn = owned
    record(conn, payload(), "2026-01-01T13:00:00+00:00")
    conn.commit()
    conn.execute("UPDATE match_record_observations SET payload_z=?", (b"x" * (archive.MAX_RAW_BYTES + 1025),))
    conn.commit()
    assert report(path)["reason"] == "ARCHIVE_INTEGRITY_UNVERIFIED"
    conn.execute("DELETE FROM match_record_observations")
    conn.execute("DROP TABLE match_record_archive_gaps")
    conn.commit()
    assert report(path)["reason"] == "ARCHIVE_UNAVAILABLE_OR_UNVERIFIABLE"


def test_processing_deadline_does_not_return_partial_reference(owned, monkeypatch):
    from types import SimpleNamespace
    from engines import shark_receipt_diagnostic_engine as receipt
    path, conn = owned
    record(conn, payload(), "2026-01-01T13:00:00+00:00")
    conn.commit()
    ticks = iter([0.0, 6.0])
    monkeypatch.setattr(receipt, "time", SimpleNamespace(monotonic=lambda: next(ticks, 6.0)))
    result = report(path)
    assert result["state"] == "UNKNOWN"
    assert result["reason"] == "ARCHIVE_READ_DEADLINE"
    assert result["reference_state_sha256"] is None
    assert result["forecast_candidate"] is None
