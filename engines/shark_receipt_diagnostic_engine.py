"""Internal receipt-cutoff diagnostics. No current caches or customer model release.

Receipt timestamps are archive evidence only. Neither historical commit visibility
nor availability at a past betting decision is proven by this report. No metrics
or calibration fitted on retrospectively available labels are presented as PIT.
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from engines.match_record_archive import (
    ArchivePayloadError, MAX_RAW_BYTES, PROVIDER, decode_observation, utc_stamp,
)

CONTRACT = "SHARK_RECEIPT_CUTOFF_DIAGNOSTIC_V1"


def _time(value):
    if type(value) is not str:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo and stamp.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _base(cutoff=None):
    return {
        "contract": CONTRACT, "state": "UNKNOWN", "receipt_cutoff": cutoff,
        "diagnostic_only": True, "read_only": True, "can_publish": False,
        "validated_for_customer": False, "historical_commit_availability_verified": False,
        "historical_decision_replay_verified": False, "coverage_complete": False,
        "temporal_calibration": None, "model_reference": None,
        "method": "Existing Elo reference, prior Madrid days only; no calibration or historical scoring.",
        "training_fixtures": 0, "admitted_fixture_ids": [], "reference_state_sha256": None,
        "forecast_candidate": None, "exclusion_reasons": {},
        "limitations": [
            "Reception evidence only; received_at is caller-supplied local processing time.",
            "No historical commit/visibility watermark or decision binding is recorded.",
            "No calibrated customer forecast, EV, stake, confidence label or publication.",
            "No current cache fallback; absence of recorded gaps does not prove coverage.",
        ],
    }


def _bound_record(decoded):
    """Bind ordered identities and clocks using this revision alone."""
    from engines import shark_walk_forward_validation_engine as model
    body, ctx = decoded["payload"], decoded["context"]
    if not isinstance(body, dict) or not isinstance(ctx, dict):
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    fixture, teams, league = body.get("fixture"), body.get("teams"), body.get("league")
    if not all(isinstance(x, dict) for x in (fixture, teams, league)):
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    fid = model._positive_id(decoded["fixture_id"])
    if not fid or model._positive_id(fixture.get("id")) != fid:
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    status = fixture.get("status")
    status = status.get("short") if isinstance(status, dict) else None
    if (not status or ctx.get("status_at_receipt") != status
            or _time(ctx.get("fixture_received_at")) != _time(decoded["received_at"])):
        raise ValueError("REVISION_CLOCK_OR_STATUS_UNVERIFIED")
    for field in ("match_id", "internal_match_id"):
        if ctx.get(field) not in (None, "", "af-" + fid):
            raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    kickoff = model._aware_kickoff(ctx.get("kickoff_iso"))
    if not kickoff or kickoff != model._aware_kickoff(fixture.get("date")):
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    if "timestamp" in fixture and (
            type(fixture["timestamp"]) is not int or fixture["timestamp"] != kickoff.timestamp()):
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    league_id = model._positive_id(ctx.get("league_id"))
    if not league_id or league_id != model._positive_id(league.get("id")):
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    row = {
        "id": "af-" + fid, "external_id": fid, "source": PROVIDER, "sport_key": "soccer",
        "competition_id": league_id, "kickoff_iso": kickoff.isoformat(),
        "match_date": kickoff.astimezone(ZoneInfo("Europe/Madrid")).date().isoformat(), "status": status,
        "raw_json": json.dumps(body, ensure_ascii=True, allow_nan=False),
    }
    from engines.spanish_localization_engine import spanish_team_name
    from engines.team_identity_engine import provider_team_identity_key
    for side in ("home", "away"):
        team = teams.get(side)
        own_id = model._positive_id(ctx.get(side + "_team_id"))
        name = ctx.get(side + "_team")
        if (not isinstance(team, dict) or not own_id
                or own_id != model._positive_id(team.get("id"))
                or not provider_team_identity_key(spanish_team_name(name))
                or provider_team_identity_key(spanish_team_name(name))
                != provider_team_identity_key(spanish_team_name(team.get("name")))):
            raise ValueError("REVISION_IDENTITY_UNVERIFIED")
        row[side + "_team_id"], row[side + "_team"] = own_id, name
    if row["home_team_id"] == row["away_team_id"]:
        raise ValueError("REVISION_IDENTITY_UNVERIFIED")
    return row


def evaluate_receipt_cutoff(db_path, *, cutoff, forecast_match_id=None,
                            max_observations=10000, min_history=5,
                            k_factor=20.0, home_edge=55.0):
    from engines import shark_walk_forward_validation_engine as model
    instant = _time(cutoff)
    out = _base(utc_stamp(instant) if instant else None)
    if instant is None:
        return {**out, "reason": "AWARE_RECEIPT_CUTOFF_REQUIRED"}
    if forecast_match_id is not None and (
            type(forecast_match_id) is not str
            or not re.fullmatch(r"af-[1-9][0-9]{0,17}", forecast_match_id)):
        return {**out, "reason": "NATIVE_FORECAST_ID_REQUIRED"}
    min_history = model._bounded_int(min_history, 5, 1, 1000)
    k_factor = model._bounded_float(k_factor, 20.0, 0.0, 100.0)
    home_edge = model._bounded_float(home_edge, 55.0, -300.0, 300.0)
    limit = model._bounded_int(max_observations, 10000, 1, 100000)
    selected, invalid, gaps = {}, set(), set()
    excluded = Counter()
    rows = []
    target = None
    conn = None
    try:
        path = Path(db_path).resolve()
        if not path.is_file():
            return {**out, "reason": "DATABASE_NOT_FOUND"}
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        # SQL work bound only; no claim this can interrupt an OS-stalled open.
        deadline = time.monotonic() + 5.0
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        conn.execute("BEGIN")
        # Stream one bounded envelope at a time; retain only latest metadata.
        metadata = conn.execute(
            "SELECT id,provider,fixture_id,section,received_at,payload_hash,raw_bytes,"
            "length(payload_z) AS compressed_bytes,length(CAST(context_json AS BLOB)) AS context_bytes,"
            "CASE WHEN length(payload_z)<=? THEN payload_z END AS payload_z,"
            "CASE WHEN length(CAST(context_json AS BLOB))<=8192 THEN context_json END AS context_json "
            "FROM match_record_observations WHERE section='fixture' LIMIT ?",
            (MAX_RAW_BYTES + 1024, limit + 1))
        seen = 0
        for record in metadata:
            if time.monotonic() >= deadline:
                return {**out, "reason": "ARCHIVE_READ_DEADLINE"}
            seen += 1
            if seen > limit:
                return {**out, "reason": "ARCHIVE_SCAN_LIMIT_UNKNOWN"}
            # Stream-check every envelope, including later receipts: moving a
            # corrupt header beyond the cutoff must not resurrect an older row.
            # CASE in SQL bounds a tampered oversized BLOB before Python gets it.
            if type(record["context_json"]) is not str:
                return {**out, "reason": "ARCHIVE_INTEGRITY_UNVERIFIED"}
            try:
                decode_observation(record)
            except (ArchivePayloadError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                return {**out, "reason": "ARCHIVE_INTEGRITY_UNVERIFIED"}
            fid, received = record["fixture_id"], _time(record["received_at"])
            if received is None:
                invalid.add(fid)
                continue
            if received >= instant:
                continue  # Strictly earlier, never equality or a later correction.
            if record["provider"] != PROVIDER:
                invalid.add(fid)
                continue
            stamp = selected.get(fid)
            if stamp is None or received > stamp[0]:
                selected[fid] = (received, {k: record[k] for k in record.keys()
                                             if k not in {"payload_z", "context_json"}}, False)
            elif received == stamp[0]:
                # No arbitrary tie breaker between distinct revisions at one instant.
                selected[fid] = (received, stamp[1], True)
        gap_rows = conn.execute(
            "SELECT provider,fixture_id,first_at,last_at FROM match_record_archive_gaps "
            "WHERE section='fixture' LIMIT 1026")
        for index, gap in enumerate(gap_rows):
            first, last = _time(gap["first_at"]), _time(gap["last_at"])
            if index >= 1025 or first is None or last is None or first > last:
                return {**out, "reason": "GAP_HISTORY_UNVERIFIABLE"}
            if first < instant:
                if gap["fixture_id"] == "*":
                    return {**out, "reason": "APPLICABLE_AGGREGATE_ARCHIVE_GAP"}
                gaps.add(gap["fixture_id"])
        for fid in sorted(set(selected) | invalid | gaps):
            if time.monotonic() >= deadline:
                return {**out, "reason": "ARCHIVE_READ_DEADLINE"}
            if fid in invalid or fid in gaps:
                excluded["AMBIGUOUS_RECEIPT_OR_APPLICABLE_GAP"] += 1
                continue
            received, metadata, ambiguous = selected[fid]
            if ambiguous:
                excluded["AMBIGUOUS_REVISION_AT_RECEIPT"] += 1
                continue
            if (type(metadata["raw_bytes"]) is not int or not 0 < metadata["raw_bytes"] <= MAX_RAW_BYTES
                    or type(metadata["compressed_bytes"]) is not int
                    or not 0 < metadata["compressed_bytes"] <= MAX_RAW_BYTES + 1024
                    or type(metadata["context_bytes"]) is not int
                    or not 0 < metadata["context_bytes"] <= 8192):
                excluded["REVISION_INTEGRITY_UNVERIFIED"] += 1
                continue
            record = conn.execute(
                "SELECT * FROM match_record_observations WHERE id=? AND payload_hash=? LIMIT 1",
                (metadata["id"], metadata["payload_hash"])).fetchone()
            try:
                decoded = decode_observation(record)
                row = _bound_record(decoded)
            except (ArchivePayloadError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                excluded["REVISION_INTEGRITY_OR_IDENTITY_UNVERIFIED"] += 1
                continue  # Never replace an invalid last revision with an older one.
            if row["id"] == forecast_match_id:
                if row["status"] == "NS" and model._aware_kickoff(row["kickoff_iso"]) > instant:
                    target = row
                else:
                    excluded["FORECAST_NOT_VERIFIED_PREMATCH"] += 1
                continue
            pair = model._api_regulation_pair(row, decoded["payload"])
            if (pair is None or model._match_day(row) >= instant.astimezone(ZoneInfo("Europe/Madrid")).date()
                    or received < model._aware_kickoff(row["kickoff_iso"])):
                excluded["REGULATION_RESULT_OR_PRIOR_DAY_UNVERIFIED"] += 1
                continue
            rows.append({**row, "_home_score": pair[0], "_away_score": pair[1]})
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return {**out, "reason": "ARCHIVE_UNAVAILABLE_OR_UNVERIFIABLE"}
    finally:
        if conn is not None:
            conn.close()
    fixtures, duplicates, conflicts = model._canonical_fixtures(rows)
    excluded["CONFLICTING_OR_INCOMPLETE_FIXTURES"] += conflicts
    elo, counts = defaultdict(lambda: 1500.0), defaultdict(int)
    outcomes = defaultdict(lambda: [0, 0, 0])
    days = defaultdict(list)
    for row in fixtures:
        days[row["_validation_day"]].append(row)
    # Same prior-day update policy and actual Elo primitives as the real evaluator.
    for day in sorted(days):
        if time.monotonic() >= deadline:
            return {**out, "reason": "ARCHIVE_READ_DEADLINE"}
        updates = []
        for row in days[day]:
            competition = row["_validation_competition"]
            home, away = row["_validation_home_key"], row["_validation_away_key"]
            pair = row["_home_score"], row["_away_score"]
            actual = 0 if pair[0] > pair[1] else 1 if pair[0] == pair[1] else 2
            expected = model._elo_home_probability(elo[competition, home], elo[competition, away], home_edge)
            updates.append((competition, home, away, actual, expected))
        for competition, home, away, actual, expected in updates:
            delta = k_factor * ((1.0, 0.5, 0.0)[actual] - expected)
            elo[competition, home] += delta
            elo[competition, away] -= delta
            counts[competition, home] += 1
            counts[competition, away] += 1
            outcomes[competition][actual] += 1
    # A state digest proves exclusion/correction effects without leaking payloads.
    state = {"elo": sorted((list(key), value) for key, value in elo.items()),
             "counts": sorted((list(key), value) for key, value in counts.items()),
             "outcomes": sorted(outcomes.items())}
    out.update(state="RECEIPT_CUTOFF_DIAGNOSTIC" if fixtures else "UNKNOWN", training_fixtures=len(fixtures),
               admitted_fixture_ids=sorted(row["external_id"] for row in fixtures),
               reference_state_sha256=hashlib.sha256(
                   json.dumps(state, sort_keys=True, allow_nan=False).encode()).hexdigest() if fixtures else None,
               duplicate_rows_collapsed=duplicates,
               exclusion_reasons={k: v for k, v in sorted(excluded.items()) if v},
               reception_clock_evidence="ARCHIVE_HASH_BOUND_LOCAL_RECEIVED_AT",
               source_table="match_record_observations")
    if not fixtures:
        out["reason"] = "NO_ADMITTED_RECEIPT_BOUND_RESULTS"
    if forecast_match_id is not None:
        forecast = {"match_id": forecast_match_id, "state": "UNKNOWN",
                    "validated_for_customer": False, "can_publish": False,
                    "raw_reference_probabilities": None, "calibrated": False}
        if target is not None:
            competition = model._competition_key(target)
            home, away = model._team_key(target, "home"), model._team_key(target, "away")
            if min(counts[competition, home], counts[competition, away]) >= min_history:
                previous = outcomes[competition]
                raw = model._probabilities(elo[competition, home], elo[competition, away],
                                           home_edge, previous[1], sum(previous))
                forecast.update(state="UNCALIBRATED_RESEARCH_REFERENCE",
                                raw_reference_probabilities=dict(zip(("home", "draw", "away"), raw)))
            else:
                forecast["state"] = "INSUFFICIENT_RECEIPT_BOUND_HISTORY"
        out["forecast_candidate"] = forecast
    return out
