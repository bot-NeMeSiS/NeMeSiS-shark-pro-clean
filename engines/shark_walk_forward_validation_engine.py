"""Read-only chronological diagnostics for SHARK football forecast research.

This evaluator is intentionally not a pick generator and never writes to the
application database. It evaluates a simple Elo reference against a
competition-frequency baseline. Results are diagnostic only and cannot certify
or publish a SHARK forecast.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

from engines.shark_prediction_engine import _score_pair
from engines.shark_temporal_calibration_engine import evaluate_temporal_calibration, scale_probabilities


CONTRACT = "SHARK_WALK_FORWARD_DIAGNOSTIC_V2"
RESULT_LABEL_CONTRACT = "SHARK_REGULATION_1X2_RESULTS_V1"
RESULT_SCOPE = "REGULATION_90_PLUS_STOPPAGE"
REGULATION_STATUSES = frozenset({"ft", "full time", "fulltime"})
TERMINAL_STATUSES = tuple(sorted(REGULATION_STATUSES | {
    "aet", "pen", "final", "finalizado", "terminado", "archived", "finished",
    "match finished", "completed", "complete", "after extra time", "after penalties",
    "finished after extra time", "finished after penalties", "match finished after extra time",
    "match finished after penalties", "finalizado tras prorroga", "finalizado tras penaltis",
    "terminado tras prorroga", "terminado tras penaltis", "finalizado tras prórroga", "terminado tras prórroga",
}))
TERMINAL_ONLY_POLICY = (
    "Only verified regulation-time outcomes (90 minutes plus stoppage) train or score the 1X2 reference. "
    "Extra-time/shootout totals and unknown periods are excluded before deduplication, Elo or calibration. "
    "All fixtures on a date are evaluated before that date's results update ratings."
)
NOT_FOR_CUSTOMER = (
    "This is an offline diagnostic, not a calibrated SHARK forecast or betting recommendation."
)


def _normalized_key(value: Any) -> str:
    text = str(value or "").strip().casefold()
    text = "".join(
        char for char in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(char)
    )
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _bounded_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, parsed)) if math.isfinite(parsed) else default


def _team_key(row: dict[str, Any], side: str) -> str:
    identifier = row.get(f"{side}_team_id")
    if identifier not in (None, ""):
        return f"id:{str(identifier).strip().casefold()}"
    label = _normalized_key(row.get(f"{side}_team"))
    return f"name:{label}" if label else ""


def _competition_key(row: dict[str, Any]) -> str:
    for field in ("competition_id", "competition_key", "competition_name", "league_name"):
        value = row.get(field)
        if value not in (None, ""):
            normalized = _normalized_key(value)
            if normalized:
                return f"competition:{normalized}"
    return ""


def _match_day(row: dict[str, Any]) -> date | None:
    raw = str(row.get("match_date") or row.get("kickoff_iso") or "").strip()
    if not raw:
        return None
    try:
        # Database match_date is the app's fixture-local calendar date. When it
        # is absent, the ISO kickoff prefix still gives a conservative day key.
        return date.fromisoformat(raw[:10])
    except (TypeError, ValueError):
        return None


def _terminal_candidates(conn, limit):
    """Bounded evaluator-only admission; the shared historical reader is unchanged.

    Do not replace ambiguous primary observations with a warehouse copy. Fallback
    is used only when the primary table has no recognized terminal candidates.
    """
    last_table = None
    for table in ("matches", "warehouse_match_facts"):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        last_table = table
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        order = [name for name in ("match_date", "kickoff_time" if table == "matches" else "kickoff_iso") if name in columns]
        ordering = ','.join(f"COALESCE({name},'') DESC" for name in order) or 'rowid DESC'
        if table == "warehouse_match_facts" and {"match_date", "snapshot_at", "kickoff_iso"} <= columns:
            ordering = "COALESCE(match_date,snapshot_at,'') DESC,COALESCE(kickoff_iso,'') DESC"
        placeholders = ','.join('?' for _ in TERMINAL_STATUSES)
        records = [dict(r) for r in conn.execute(
            f"SELECT * FROM {table} WHERE COALESCE(home_team,'')<>'' AND COALESCE(away_team,'')<>'' "
            f"AND lower(trim(COALESCE(status,''))) IN ({placeholders}) ORDER BY {ordering} LIMIT ?",
            (*TERMINAL_STATUSES, limit))]
        if records:
            return records, table
    return [], last_table


def _unique_result_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate result field")
        result[key] = value
    return result


def _result_payload(row):
    raw = row.get("raw_json")
    if raw in (None, ""):
        return {}
    if not isinstance(raw, str) or len(raw) > 256 * 1024:
        return None
    try:
        value = json.loads(raw, object_pairs_hook=_unique_result_object)
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError, RecursionError):
        return None


def _positive_id(value):
    if isinstance(value, bool):
        return ""
    text = str(value or "").strip()
    return text if re.fullmatch(r"[1-9][0-9]{0,17}", text) else ""


def _aware_kickoff(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _api_regulation_pair(row, raw):
    """Admit fulltime only from this row's original API-Football fixture.

    Unlike a generic `score` dictionary, this exact provider period has a known
    meaning. IDs, ordered teams, competition and kickoff bind it to the subject.
    No cross-provider alias, price, inferred probability or caller flag grants it.
    """
    from engines.competition_read_model import provider_family
    if provider_family(row.get("source")) != "api-football":
        return None
    fixture, league, teams = raw.get("fixture"), raw.get("league"), raw.get("teams")
    if not all(isinstance(value, dict) for value in (fixture, league, teams)):
        return None
    native = _positive_id(row.get("external_id"))
    local = re.fullmatch(r"af-([1-9][0-9]*)", str(row.get("id") or row.get("match_id") or ""))
    if not native or _positive_id(fixture.get("id")) != native or (local and local[1] != native):
        return None
    league_id = _positive_id(row.get("competition_id") or row.get("league_id"))
    if not league_id or _positive_id(league.get("id")) != league_id:
        return None
    if (not _aware_kickoff(row.get("kickoff_iso"))
            or _aware_kickoff(fixture.get("date")) != _aware_kickoff(row.get("kickoff_iso"))):
        return None
    from engines.spanish_localization_engine import spanish_team_name
    from engines.team_identity_engine import provider_team_identity_key
    ids = []
    for side in ("home", "away"):
        team = teams.get(side)
        own_id = _positive_id(row.get(side + "_team_id"))
        if not isinstance(team, dict) or not own_id or _positive_id(team.get("id")) != own_id:
            return None
        names = [provider_team_identity_key(spanish_team_name(value))
                 for value in (team.get("name"), row.get(side + "_team"))]
        if not names[0] or names[0] != names[1]:
            return None
        ids.append(own_id)
    if ids[0] == ids[1]:
        return None
    status = fixture.get("status")
    status = status.get("short") if isinstance(status, dict) else None
    if status not in {"FT", "AET", "PEN"}:
        return None
    scores = raw.get("score")
    period = scores.get("fulltime") if isinstance(scores, dict) else None
    pair = _score_pair({"home_score": period.get("home"), "away_score": period.get("away")}) if isinstance(period, dict) else (None, None)
    if pair[0] is None or pair[1] is None:
        return None
    if status == "FT":
        total = raw.get("goals")
        total_pair = _score_pair({"home_score": total.get("home"), "away_score": total.get("away")}) if isinstance(total, dict) else (None, None)
        if total_pair[0] is not None and total_pair != pair:
            return None
    return pair


def _regulation_pair(row):
    sport = _normalized_key(row.get("sport_key") or row.get("sport"))
    if sport and not (sport.startswith("soccer") or sport in {"football", "futbol"}):
        return None
    raw = _result_payload(row)
    if raw is None:
        return None
    if "fixture" in raw or "score" in raw and isinstance(raw.get("score"), dict):
        return _api_regulation_pair(row, raw)
    # FT is an explicit period. Generic finished/archived labels are not: the
    # same long label can describe regulation, extra time or a shootout.
    if _normalized_key(row.get("status")) not in REGULATION_STATUSES:
        return None
    raw_status = _normalized_key(raw.get("strStatus"))
    if raw_status and raw_status not in REGULATION_STATUSES:
        return None
    pair = _score_pair(row)
    return pair if pair[0] is not None and pair[1] is not None else None


def _label_metadata(raw_count, source_table, candidates, excluded):
    return {"result_label_contract": RESULT_LABEL_CONTRACT, "result_scope": RESULT_SCOPE,
            "terminal_candidates_read": raw_count, "source_table": source_table,
            "result_label_candidates": candidates,
            "regulation_result_unverified_rows": excluded,
            "exclusion_reasons": {"REGULATION_RESULT_UNVERIFIED": excluded} if excluded else {}}


def _canonical_fixtures(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """Deduplicate provider copies and discard conflicting same-fixture rows."""
    grouped: dict[tuple[str, date, str, str], list[dict[str, Any]]] = defaultdict(list)
    excluded_rows = 0
    for row in rows:
        day = _match_day(row)
        competition = _competition_key(row)
        home = _team_key(row, "home")
        away = _team_key(row, "away")
        if day is None or not competition or not home or not away or home == away:
            excluded_rows += 1
            continue
        pair = tuple(sorted((home, away)))
        grouped[(competition, day, pair[0], pair[1])].append(row)

    fixtures: list[dict[str, Any]] = []
    duplicate_count = 0
    for (competition, day, _first, _second), copies in grouped.items():
        outcomes_by_orientation = set()
        for row in copies:
            home = _team_key(row, "home")
            away = _team_key(row, "away")
            home_score = int(row["_home_score"])
            away_score = int(row["_away_score"])
            outcomes_by_orientation.add((home, away, home_score, away_score))
        canonical_scores = {
            tuple(sorted(((home, home_score), (away, away_score))))
            for home, away, home_score, away_score in outcomes_by_orientation
        }
        if len(canonical_scores) != 1:
            excluded_rows += len(copies)
            continue
        selected = min(copies, key=lambda item: str(item.get("id") or item.get("external_id") or ""))
        selected = dict(selected)
        selected["_validation_day"] = day
        selected["_validation_competition"] = competition
        selected["_validation_home_key"] = _team_key(selected, "home")
        selected["_validation_away_key"] = _team_key(selected, "away")
        fixtures.append(selected)
        duplicate_count += max(0, len(copies) - 1)

    fixtures.sort(key=lambda item: (
        item["_validation_day"], item["_validation_competition"],
        item["_validation_home_key"], item["_validation_away_key"],
        str(item.get("id") or ""),
    ))
    return fixtures, duplicate_count, excluded_rows


def _elo_home_probability(home_elo: float, away_elo: float, home_advantage: float) -> float:
    exponent = max(-12.0, min(12.0, -(home_elo + home_advantage - away_elo) / 400.0))
    return 1.0 / (1.0 + 10.0 ** exponent)


def _probabilities(
    home_elo: float,
    away_elo: float,
    home_advantage: float,
    draw_count: int,
    competition_matches: int,
) -> tuple[float, float, float]:
    # A conservative 25% prior is shrunk by historical draws from prior days.
    draw_probability = (draw_count + 2.5) / (competition_matches + 10.0)
    draw_probability = max(0.05, min(0.55, draw_probability))
    home_given_decision = _elo_home_probability(home_elo, away_elo, home_advantage)
    return (
        (1.0 - draw_probability) * home_given_decision,
        draw_probability,
        (1.0 - draw_probability) * (1.0 - home_given_decision),
    )


def _metrics(rows: list[tuple[tuple[float, float, float], int]]) -> dict[str, Any] | None:
    if not rows:
        return None
    brier_total = 0.0
    log_loss_total = 0.0
    correct = 0
    for probabilities, actual in rows:
        target = tuple(1.0 if index == actual else 0.0 for index in range(3))
        brier_total += sum((probability - value) ** 2 for probability, value in zip(probabilities, target))
        log_loss_total -= math.log(max(1e-12, min(1.0, probabilities[actual])))
        correct += int(max(range(3), key=lambda index: probabilities[index]) == actual)
    count = len(rows)
    return {
        "sample_size": count,
        "brier_score": round(brier_total / count, 6),
        "log_loss": round(log_loss_total / count, 6),
        "top_outcome_accuracy_pct": round(correct * 100.0 / count, 3),
    }


def evaluate_shark_walk_forward(
    db_path: str,
    *,
    min_history_matches_per_team: int = 5,
    min_review_sample: int = 100,
    max_matches: int = 10000,
    elo_k_factor: float = 20.0,
    home_advantage: float = 55.0,
    forecast_match_id: str | None = None,
    as_of_day: date | None = None,
    receipt_cutoff: str | None = None,
) -> dict[str, Any]:
    """Evaluate an Elo reference on past fixtures without modifying SQLite.

    Each test day is scored using only data from earlier days. Same-day results
    are applied after every prediction for that day has been calculated. The
    returned metrics are for diagnostics only, regardless of sample size.
    """
    if receipt_cutoff is not None:
        if as_of_day is not None:
            from engines.shark_receipt_diagnostic_engine import _base
            return {**_base(), "reason": "INCOMPATIBLE_DAY_AND_RECEIPT_CUTOFF"}
        from engines.shark_receipt_diagnostic_engine import evaluate_receipt_cutoff
        return evaluate_receipt_cutoff(
            db_path, cutoff=receipt_cutoff, forecast_match_id=forecast_match_id,
            max_observations=max_matches,
            min_history=_bounded_int(min_history_matches_per_team, 5, 1, 1000),
            k_factor=_bounded_float(elo_k_factor, 20.0, 0.0, 100.0),
            home_edge=_bounded_float(home_advantage, 55.0, -300.0, 300.0),
        )

    try:
        path = Path(db_path).resolve()
        if not path.is_file():
            return _empty("DATABASE_NOT_FOUND")
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
    except (OSError, sqlite3.Error, ValueError):
        return _empty("DATABASE_UNAVAILABLE")

    target = None
    cutoff = None
    try:
        conn.execute("BEGIN")
        if forecast_match_id is not None:
            if (type(forecast_match_id) is not str or not forecast_match_id.strip()
                    or len(forecast_match_id) > 256
                    or (as_of_day is not None and type(as_of_day) is not date)):
                return _empty("FORECAST_REQUEST_NOT_ADMITTED")
            targets = conn.execute("SELECT * FROM matches WHERE id=? LIMIT 2", (forecast_match_id,)).fetchall()
            if len(targets) != 1:
                return _empty("FORECAST_FIXTURE_NOT_FOUND")
            target = dict(targets[0])
            target_day = _match_day(target)
            current_day = as_of_day or datetime.now(ZoneInfo("Europe/Madrid")).date()
            if target_day is None or target_day < current_day:
                return _empty("FORECAST_OUTSIDE_PREDICTION_WINDOW")
            if str(target.get("status") or "").strip().upper() not in {
                "NS", "SCHEDULED", "TIMED", "UPCOMING", "NOT STARTED", "NOT_STARTED"
            }:
                return _empty("FORECAST_TARGET_NOT_PREMATCH")
            # All training/adjustment/holdout rows predate the forecast's day AND
            # the current day. Same-day or future results cannot train this fit.
            cutoff = min(target_day, current_day)
        source_rows, source_table = _terminal_candidates(conn, _bounded_int(max_matches, 10000, 1, 100000))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return _empty("DATABASE_UNAVAILABLE")
    finally:
        conn.close()
    if source_table is None:
        return _empty("HISTORY_SOURCE_NOT_FOUND")
    raw_count = len(source_rows)
    excluded_at_cutoff = 0
    if cutoff is not None:
        usable = [row for row in source_rows if _match_day(row) is not None and _match_day(row) < cutoff]
        excluded_at_cutoff = len(source_rows) - len(usable)
        source_rows = usable

    candidate_count = len(source_rows)
    admitted = []
    for original in source_rows:
        pair = _regulation_pair(original)
        if pair is not None:
            admitted.append({**original, "_home_score": pair[0], "_away_score": pair[1]})
    metadata = _label_metadata(raw_count, source_table, candidate_count, candidate_count - len(admitted))
    source_rows = admitted
    if not source_rows:
        return {**_empty("NO_REGULATION_RESULTS" if candidate_count else "NO_FINISHED_MATCHES"), **metadata}
    fixtures, duplicates, excluded = _canonical_fixtures(source_rows)
    if not fixtures:
        result = {**_empty("NO_VALID_DATED_MATCHES"), **metadata}
        result["matches_read"] = len(source_rows)
        result["duplicate_rows_collapsed"] = duplicates
        result["incomplete_or_conflicting_rows_excluded"] = excluded
        return result

    min_history = _bounded_int(min_history_matches_per_team, 5, 1, 1000)
    review_sample = _bounded_int(min_review_sample, 100, 1, 100000)
    k_factor = _bounded_float(elo_k_factor, 20.0, 0.0, 100.0)
    home_edge = _bounded_float(home_advantage, 55.0, -300.0, 300.0)
    elo: dict[tuple[str, str], float] = defaultdict(lambda: 1500.0)
    team_counts: dict[tuple[str, str], int] = defaultdict(int)
    competition_outcomes: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    model_rows: list[tuple[tuple[float, float, float], int]] = []
    baseline_rows: list[tuple[tuple[float, float, float], int]] = []
    temporal_predictions = []
    eligible_fixtures = 0
    days = defaultdict(list)
    for fixture in fixtures:
        days[fixture["_validation_day"]].append(fixture)

    for day in sorted(days):
        day_updates: list[tuple[str, str, str, str, int, float]] = []
        for fixture in days[day]:
            competition = fixture["_validation_competition"]
            home = fixture["_validation_home_key"]
            away = fixture["_validation_away_key"]
            home_state = (competition, home)
            away_state = (competition, away)
            home_score = int(fixture["_home_score"])
            away_score = int(fixture["_away_score"])
            actual = 0 if home_score > away_score else 1 if home_score == away_score else 2
            home_elo = elo[home_state]
            away_elo = elo[away_state]
            previous = competition_outcomes[competition]
            previous_count = sum(previous)
            baseline = tuple((count + 1.0) / (previous_count + 3.0) for count in previous)
            if team_counts[home_state] >= min_history and team_counts[away_state] >= min_history:
                # Compare both methods only on the same eligible matches.
                # Warmup outcomes still update the history after each full day.
                baseline_rows.append((baseline, actual))
                model_rows.append((
                    _probabilities(home_elo, away_elo, home_edge, previous[1], previous_count),
                    actual,
                ))
                temporal_predictions.append((day, str(fixture.get("id") or fixture.get("external_id") or ""), model_rows[-1][0], baseline, actual))
                eligible_fixtures += 1
            expected_home = _elo_home_probability(home_elo, away_elo, home_edge)
            actual_home = 1.0 if home_score > away_score else 0.5 if home_score == away_score else 0.0
            day_updates.append((competition, home, away, actual, expected_home, actual_home))

        for competition, home, away, actual, expected_home, actual_home in day_updates:
            home_state = (competition, home)
            away_state = (competition, away)
            delta = k_factor * (actual_home - expected_home)
            elo[home_state] += delta
            elo[away_state] -= delta
            team_counts[home_state] += 1
            team_counts[away_state] += 1
            competition_outcomes[competition][actual] += 1

    model_metrics = _metrics(model_rows)
    baseline_metrics = _metrics(baseline_rows)
    calibration = evaluate_temporal_calibration(temporal_predictions)
    forecast = None
    if target is not None:
        forecast = {"match_id": forecast_match_id, "state": "INSUFFICIENT_TARGET_HISTORY",
                    "research_candidate_available": False, "validated_for_customer": False,
                    "can_publish": False, "probability_pct": None, "stake": None, "ev": None,
                    "training_before_day": cutoff.isoformat(),
                    "excluded_same_day_or_future_rows": excluded_at_cutoff,
                    "publication_blocker": "CUSTOMER_MODEL_RELEASE_NOT_VALIDATED"}
        competition = _competition_key(target)
        home = _team_key(target, "home")
        away = _team_key(target, "away")
        if (competition and home and away and home != away
                and team_counts[(competition, home)] >= min_history
                and team_counts[(competition, away)] >= min_history):
            forecast["state"] = calibration["state"]
            if calibration["state"] == "TEMPORAL_CANDIDATE_EVALUATED":
                counts = competition_outcomes[competition]
                raw = _probabilities(elo[(competition, home)], elo[(competition, away)],
                                     home_edge, counts[1], sum(counts))
                calibrated = scale_probabilities(raw, calibration["temperature"])
                forecast.update(state="RESEARCH_FORECAST_CANDIDATE",
                                research_candidate_available=True,
                                probability_pct={key: value * 100.0
                                                 for key, value in zip(("home", "draw", "away"), calibrated)},
                                calibration_prediction_set_sha256=calibration["prediction_set_sha256"],
                                improves_holdout_baseline=calibration["improves_holdout_baseline"])
    state = "REVIEWABLE_DIAGNOSTIC" if eligible_fixtures >= review_sample else "INSUFFICIENT_EVALUATION_SAMPLE"
    return {
        "contract": CONTRACT,
        "state": state,
        "diagnostic_only": True,
        "validated_for_customer": False,
        "read_only": True,
        "matches_read": len(source_rows),
        "dated_unique_matches": len(fixtures),
        "duplicate_rows_collapsed": duplicates,
        "incomplete_or_conflicting_rows_excluded": excluded,
        "eligible_model_evaluations": eligible_fixtures,
        "competition_baseline_evaluations": len(baseline_rows),
        "comparison_basis": "SAME_ELIGIBLE_FIXTURES",
        **metadata,
        "minimum_history_matches_per_team": min_history,
        "minimum_review_sample": review_sample,
        "method": "Elo reference with prior-day-only updates; smoothed draw prior; baseline scored only on the same eligible fixtures.",
        "temporal_policy": TERMINAL_ONLY_POLICY,
        "temporal_calibration": calibration,
        "forecast_candidate": forecast,
        "model_reference": model_metrics,
        "competition_frequency_baseline": baseline_metrics,
        "limitations": [NOT_FOR_CUSTOMER, "No pick, confidence label, or profitability claim is generated."],
    }


def _empty(state: str) -> dict[str, Any]:
    return {
        "result_label_contract": RESULT_LABEL_CONTRACT,
        "result_scope": RESULT_SCOPE,
        "terminal_candidates_read": None,
        "source_table": None,
        "result_label_candidates": None,
        "regulation_result_unverified_rows": None,
        "exclusion_reasons": None,
        "contract": CONTRACT,
        "state": state,
        "diagnostic_only": True,
        "validated_for_customer": False,
        "read_only": True,
        "matches_read": 0,
        "dated_unique_matches": 0,
        "duplicate_rows_collapsed": 0,
        "incomplete_or_conflicting_rows_excluded": 0,
        "eligible_model_evaluations": 0,
        "competition_baseline_evaluations": 0,
        "comparison_basis": "SAME_ELIGIBLE_FIXTURES",
        "temporal_calibration": evaluate_temporal_calibration([]),
        "model_reference": None,
        "competition_frequency_baseline": None,
        "limitations": [NOT_FOR_CUSTOMER],
    }
