"""Canonical Match Center context for MATCH-CENTER-LIFECYCLE-STORY-V1.

The builder is deliberately pure: callers provide data already loaded from the
local store and this module performs no database, network, session or provider
work. That keeps every Match Center component on one factual snapshot.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import quote

from engines.match_intelligence_engine import (
    build_match_intelligence,
    build_shark_match_intelligence_state,
)
from engines.match_live_story_engine import build_match_live_story
from engines.sports_domain_model_engine import (
    build_telegram_readonly_contract,
    build_unified_domain_snapshot,
    legacy_event_from_entity,
    legacy_match_from_entity,
)
from engines.sports_knowledge_layer_engine import build_sports_knowledge_snapshot
from engines.spanish_localization_engine import (
    parse_datetime_to_madrid,
    spanish_market_name,
    spanish_pick_selection_name,
)
from engines.v935_launch_trust_engine import match_status_truth
from engines.match_odds_presentation import cached_match_odds
from engines.realtime_state_engine import observed_live_minute, observed_period_label
from engines.sports_entity_navigation_engine import entity_href as _entity_href


MATCH_CENTER_CONTRACT = "MATCH-CENTER-LIFECYCLE-STORY-V1"
MATCH_CENTER_FOUNDATION = "V944_MATCH_CENTER_FOUNDATION_PHASE_1_FINAL"
MATCH_CONTEXT_INTELLIGENCE_CONTRACT = "MATCH-CONTEXT-INTELLIGENCE-CONTINUATION-V1"

CANONICAL_COMPONENT_STATES = (
    "loading",
    "ready",
    "partial",
    "finished",
    "error",
    "offline",
    "unknown",
)

MATCH_CENTER_COMPONENTS = (
    "MatchHeader",
    "ScoreWidget",
    "MatchStory",
    "LineupsPanel",
    "Timeline",
    "StatsPanel",
    "HeadToHeadPanel",
    "StandingsPanel",
    "SharkPanel",
    "PickPanel",
    "TelegramPanel",
    "BankrollPanel",
    "CompetitionPanel",
    "QuickActions",
)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _text(value: Any) -> str:
    return str(value or "").strip()


def _present(value: Any) -> bool:
    return value not in (None, "")


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _first_text(*values: Any) -> str:
    for value in values:
        candidate = _text(value)
        if candidate:
            return candidate
    return ""



def _match_facts(match: Mapping[str, Any]) -> dict[str, Any]:
    payload = _json_mapping(match.get("raw_json") or match.get("payload_json"))
    fixture = _mapping(payload.get("fixture"))
    venue = _mapping(fixture.get("venue"))
    league = _mapping(payload.get("league"))
    stadium = _first_text(
        match.get("venue"),
        venue.get("name"),
        payload.get("strVenue"),
        payload.get("stadium"),
    )
    referee = _first_text(
        match.get("referee"),
        fixture.get("referee"),
        payload.get("strReferee"),
    )
    city = _first_text(venue.get("city"), payload.get("strCity"))
    season = _first_text(
        match.get("season"),
        league.get("season"),
        payload.get("strSeason"),
    )
    competition_flag = _first_text(
        league.get("flag"),
        payload.get("strCountryBadge"),
    )
    available_count = sum(bool(item) for item in (stadium, referee, city, season))
    return {
        "stadium": stadium or None,
        "referee": referee or None,
        "city": city or None,
        "season": season or None,
        "competition_flag": competition_flag or None,
        "available": bool(available_count),
        "available_count": available_count,
    }


def _stat_value(value: Any) -> str | None:
    # Zero is a measured result, not an absence of provider evidence.
    if value is None or isinstance(value, bool):
        return None
    candidate = str(value).strip()
    if candidate in {"", "-", "—", "None", "null"}:
        return None
    return candidate


def _stat_label(value: Any) -> str:
    raw = _text(value)
    normalized = re.sub(r"[\s_-]+", " ", raw.casefold()).strip()
    labels = {
        "ball possession": "Posesión",
        "total shots": "Tiros",
        "shots": "Tiros",
        "shots on target": "Tiros a puerta",
        "possession": "Posesión",
        "corners": "Córners",
        "shots on goal": "Tiros a puerta",
        "shots off goal": "Tiros fuera",
        "blocked shots": "Tiros bloqueados",
        "shots insidebox": "Tiros en área",
        "shots inside box": "Tiros en área",
        "shots outsidebox": "Tiros fuera del área",
        "shots outside box": "Tiros fuera del área",
        "corner kicks": "Córners",
        "fouls": "Faltas",
        "offsides": "Fueras de juego",
        "throw-ins": "Saques de banda",
        "throw ins": "Saques de banda",
        "throw-in": "Saques de banda",
        "throw in": "Saques de banda",
        "yellow cards": "Tarjetas amarillas",
        "red cards": "Tarjetas rojas",
        "goalkeeper saves": "Paradas",
        "total passes": "Pases",
        "passes accurate": "Pases precisos",
        "passes %": "Precisión de pase",
        "passes percentage": "Precisión de pase",
        "expected goals": "Goles esperados",
        "free kicks": "Tiros libres",
    }
    return labels.get(normalized, raw)


def _possession_meter(rows: list[dict[str, Any]]) -> dict[str, Any]:
    item = next((row for row in rows if row.get("key") == "possession" or _stat_label(row.get("label")) == "Posesión"), None)
    if not item:
        return {"available": False, "source": "API-Football"}

    def percentage(value: Any) -> float | None:
        if value in (None, "", "No disponible") or isinstance(value, bool):
            return None
        try:
            number = float(str(value).strip().replace("%", "").replace(",", "."))
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and 0 <= number <= 100 else None

    home_pct = percentage(item.get("home"))
    away_pct = percentage(item.get("away"))
    total = (home_pct or 0) + (away_pct or 0)
    if (
        home_pct is None or away_pct is None or total <= 0
        or abs(total - 100) > 1
    ):
        return {
            "available": False,
            "source": "API-Football",
            "spatial_map_available": False,
            "visualization": "aggregate_share",
        }
    return {
        "available": True,
        "home_pct": home_pct,
        "away_pct": away_pct,
        "home_bar_pct": home_pct / total * 100,
        "away_bar_pct": away_pct / total * 100,
        "home_display": str(item.get("home")),
        "away_display": str(item.get("away")),
        "label": "Posesión de balón",
        "source": "API-Football",
        "spatial_map_available": False,
        "visualization": "aggregate_share",
    }


def _real_statistics(
    live: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
    cached: Mapping[str, Any] | None = None,
    refresh: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    provider = _text(live.get("provider"))
    stale = bool(lifecycle.get("is_stale") or live.get("is_stale"))
    live_rows: list[dict[str, Any]] = []

    def stat_clock(value: Any) -> str | None:
        raw = _text(value)
        return raw if raw and parse_datetime_to_madrid(raw) is not None else None

    def latest_stat_clock(rows: list[dict[str, Any]]) -> str | None:
        dated = []
        for row in rows:
            for key in ("home_captured_at", "away_captured_at"):
                raw = stat_clock(row.get(key))
                parsed = parse_datetime_to_madrid(raw) if raw else None
                if parsed is not None:
                    dated.append((parsed, raw))
        return max(dated, key=lambda item: item[0])[1] if dated else None

    for raw in _items(live.get("stat_cards")):
        label = _stat_label(raw.get("label"))
        home = _stat_value(raw.get("home"))
        away = _stat_value(raw.get("away"))
        if not label or (home is None and away is None):
            continue
        live_rows.append({
            "key": _text(raw.get("key")) or label.lower().replace(" ", "_"),
            "label": label,
            "home": home or "No disponible",
            "away": away or "No disponible",
            "leader": _text(raw.get("leader")) or "even",
            "home_captured_at": stat_clock(raw.get("home_captured_at")),
            "away_captured_at": stat_clock(raw.get("away_captured_at")),
        })
    recovered_final = bool((cached or {}).get('postmatch_recovered') and lifecycle.get('is_finished'))
    # The dedicated collection has its own clock. A refreshed scoreboard must
    # not make an older statistics receipt look newly observed.
    dedicated_snapshot = bool((refresh or {}).get("last_success_at") and (cached or {}).get("available"))
    if provider and live_rows and not stale and not recovered_final and not dedicated_snapshot:
        return {
            "available": True,
            "item_count": len(live_rows),
            "items": live_rows,
            "possession": _possession_meter(live_rows),
            "status": "available",
            "source": provider,
            # Tracker.updated_at can be refreshed by a scoreboard/event receipt.
            # Statistics keep their own clocks; never borrow that unrelated time.
            "updated_at": latest_stat_clock(live_rows),
            "snapshot_kind": "live",
        }

    cached_data = _mapping(cached)
    cached_rows: list[dict[str, Any]] = []
    for raw in _items(cached_data.get("items")):
        label = _stat_label(raw.get("label"))
        home = _stat_value(raw.get("home"))
        away = _stat_value(raw.get("away"))
        if not label or (home is None and away is None):
            continue
        cached_rows.append({
            "key": _text(raw.get("key")) or label.lower().replace(" ", "_"),
            "label": label,
            "home": home or "No disponible",
            "away": away or "No disponible",
            "leader": _text(raw.get("leader")) or "even",
            "home_captured_at": stat_clock(raw.get("home_captured_at")),
            "away_captured_at": stat_clock(raw.get("away_captured_at")),
        })
    available = bool(cached_data.get("available") and cached_rows)
    return {
        "available": available,
        "item_count": len(cached_rows) if available else 0,
        "items": cached_rows if available else [],
        "possession": _possession_meter(cached_rows) if available else {"available": False, "source": "API-Football"},
        "status": (
            "available"
            if available
            else "stale"
            if stale and live_rows
            else "not_available"
        ),
        "source": cached_data.get("source") if available else None,
        "updated_at": stat_clock(cached_data.get("updated_at")) if available else None,
        "snapshot_kind": "persisted" if available else None,
    }


def _activity_index_context(live: Mapping[str, Any] | None) -> dict[str, Any]:
    """Expose the local derived index only when its explicit contract is present."""
    unavailable = {
        "contract": "NEMESIS-DERIVED-ACTIVITY-INDEX-V1",
        "available": False,
        "method": None,
        "home_pct": None,
        "away_pct": None,
        "observed_at": None,
        "input_freshness": "UNKNOWN",
    }
    tracker = _mapping(live)
    field = _mapping(tracker.get("field_state"))
    if (
        field.get("activity_index_available") is not True
        or field.get("activity_index_method") != "weighted_provider_statistics"
    ):
        return unavailable
    raw_home = field.get("home_activity_index_pct")
    raw_away = field.get("away_activity_index_pct")
    if isinstance(raw_home, bool) or isinstance(raw_away, bool):
        return unavailable
    try:
        home = float(raw_home)
        away = float(raw_away)
    except (TypeError, ValueError):
        return unavailable
    if not (0 <= home <= 100 and 0 <= away <= 100 and abs(home + away - 100) <= 0.01):
        return unavailable
    input_freshness = _text(field.get("activity_index_input_clock_state")).upper()
    raw_oldest_input_at = _text(field.get("activity_index_oldest_input_at"))
    observed_at = (
        raw_oldest_input_at
        if input_freshness in {"SAME", "MIXED"}
        and raw_oldest_input_at
        and parse_datetime_to_madrid(raw_oldest_input_at) is not None
        else None
    )
    reported_input_freshness = (
        "PARTIAL"
        if input_freshness == "PARTIAL"
        else input_freshness
        if observed_at and input_freshness in {"SAME", "MIXED"}
        else "UNKNOWN"
    )
    return {
        **unavailable,
        "available": True,
        "method": "weighted_provider_statistics",
        "home_pct": round(home),
        "away_pct": round(away),
        "observed_at": observed_at,
        "input_freshness": reported_input_freshness,
        "provider_metric": False,
        "spatial_map_available": False,
    }


def _statistics_refresh_context(statistics, lifecycle, raw):
    """Project safe collection evidence and actionable client copy, without I/O."""
    raw = _mapping(raw)
    status = _text(raw.get("status")).upper()
    known = {"AVAILABLE", "STALE", "NO_DATA", "FETCHING", "PENDING", "IDENTITY_UNAVAILABLE",
             "READ_UNAVAILABLE", "NOT_CONFIGURED", "DISABLED", "TIME_BUDGET", "DAILY_BUDGET",
             "SOURCE_COOLDOWN", "DEFERRED_PROVIDER_FAILURE"}
    provider_failure = status.startswith("PROVIDER_FAILURE_")
    refresh = {"status": status if status in known else "PROVIDER_FAILURE" if provider_failure else "UNKNOWN"}
    for key in ("last_attempt_at", "last_success_at", "next_due_at", "provider_observed_at"):
        value = _text(raw.get(key))
        refresh[key] = value if value and parse_datetime_to_madrid(value) is not None else None
    if statistics.get("available"):
        message = "Estadísticas del partido disponibles."
        if status == "STALE":
            message = "Se muestran las últimas estadísticas guardadas; la actualización está pendiente."
        elif provider_failure or status == "DEFERRED_PROVIDER_FAILURE":
            message = "Se muestran las últimas estadísticas guardadas; la actualización está temporalmente interrumpida."
        elif status == "DAILY_BUDGET":
            message = "Se muestran las últimas estadísticas guardadas; la actualización está aplazada por el límite diario de consultas."
        elif status == "SOURCE_COOLDOWN":
            message = "Se muestran las últimas estadísticas guardadas; el proveedor está en un periodo de espera antes de otra consulta."
        elif status == "TIME_BUDGET":
            message = "Se muestran las últimas estadísticas guardadas; la actualización se aplazó para respetar el tiempo disponible."
    elif lifecycle.get("is_upcoming") or lifecycle.get("key") == "UPCOMING":
        message = "Las estadísticas se consultan después del inicio, según la cobertura disponible."
    elif status == "NO_DATA":
        message = "El proveedor todavía no ha publicado estadísticas para este partido."
    elif provider_failure or status == "DEFERRED_PROVIDER_FAILURE":
        message = "La actualización de estadísticas está temporalmente interrumpida."
    elif status == "DAILY_BUDGET":
        message = "La actualización está aplazada por el límite diario de consultas; todavía no hay estadísticas guardadas para este partido."
    elif status == "SOURCE_COOLDOWN":
        message = "La próxima consulta de estadísticas está en el periodo de espera del proveedor."
    elif status == "TIME_BUDGET":
        message = "La actualización de estadísticas se aplazó para respetar el tiempo disponible."
    elif status == "FETCHING":
        message = "Actualizando las estadísticas de este partido."
    elif statistics.get("status") == "stale":
        message = "Las últimas estadísticas están pendientes de actualización."
    elif status in {"IDENTITY_UNAVAILABLE", "NOT_CONFIGURED", "DISABLED", "READ_UNAVAILABLE"}:
        message = "Las estadísticas de este partido todavía no están disponibles."
    else:
        message = "Las estadísticas están pendientes de actualización."
    return refresh, message


def _head_to_head_context(
    raw_value: Any,
    *,
    home_team: Any = "",
    away_team: Any = "",
    before_kickoff: Any = "",
) -> dict[str, Any]:
    raw = _mapping(raw_value)
    items = _items(raw.get("items") if raw else raw_value)
    expected_pair = {
        _text(home_team).casefold(),
        _text(away_team).casefold(),
    }
    expected_pair.discard("")
    cutoff_requested = bool(before_kickoff)
    context_kickoff = (
        parse_datetime_to_madrid(before_kickoff) if cutoff_requested else None
    )
    normalized = []
    for item in items:
        home = _text(item.get("home_team"))
        away = _text(item.get("away_team"))
        kickoff_iso = _text(item.get("kickoff_iso"))
        item_kickoff = parse_datetime_to_madrid(kickoff_iso) if kickoff_iso else None
        status = _text(item.get("status")).upper()
        source = _text(item.get("source")) or _text(raw.get("source"))
        if (
            not home
            or not away
            or not kickoff_iso
            or not source
            or status not in {"FT", "FINISHED", "FINAL", "AET", "PEN"}
        ):
            continue
        if cutoff_requested and (
            context_kickoff is None or not item_kickoff or item_kickoff >= context_kickoff
        ):
            continue
        if expected_pair and {home.casefold(), away.casefold()} != expected_pair:
            continue
        home_score = item.get("home_score")
        away_score = item.get("away_score")
        if home_score in (None, "") or away_score in (None, ""):
            continue
        score = (
            _text(item.get("score"))
            if item.get("score") not in (None, "")
            else (
                f"{home_score}-{away_score}"
                if home_score is not None and away_score is not None
                else None
            )
        )
        normalized.append({
            "match_id": _text(item.get("match_id")) or None,
            "fixture_id": _text(item.get("fixture_id")) or None,
            "home_team": home,
            "away_team": away,
            "score": score,
            "competition": _text(item.get("competition")) or None,
            "kickoff_iso": kickoff_iso,
            "date_label": _text(item.get("date_label")) or None,
            "status": "FT",
            "href": _text(item.get("href")) or None,
            "source": source,
        })
    return {
        "contract": "NEMESIS-MATCH-H2H-CACHE-V1",
        "available": bool(normalized),
        "count": len(normalized),
        "items": normalized,
        "source": _text(raw.get("source")) or (
            normalized[0].get("source") if normalized else None
        ),
        "updated_at": raw.get("updated_at"),
        "external_calls": 0,
        "fake_matches_created": 0,
    }


def _optional_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return number if number == number and number not in {float("inf"), float("-inf")} else None


def _public_pick_context(
    raw_pick: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
) -> dict[str, Any]:
    """Project one already-authorized related pick without inventing missing facts."""

    item = _mapping(raw_pick)
    home = _first_text(item.get("home_team"), item.get("home"))
    away = _first_text(item.get("away_team"), item.get("away"))
    market_raw = _first_text(item.get("market"), item.get("pick_type"))
    selection_raw = _first_text(
        item.get("selection"),
        item.get("pick"),
        item.get("recommendation"),
    )
    market = spanish_market_name(market_raw) or market_raw
    selection = (
        spanish_pick_selection_name(selection_raw, home, away, market_raw)
        or selection_raw
    )
    odds = _optional_float(item.get("odds"))
    if odds is not None and odds <= 1:
        odds = None

    status_raw = _text(item.get("result") or item.get("status")).casefold()
    result_labels = {
        "won": "Ganado",
        "win": "Ganado",
        "lost": "Perdido",
        "loss": "Perdido",
        "void": "Nulo",
        "push": "Nulo",
        "pending": "Pendiente",
    }
    result_label = result_labels.get(status_raw)
    if not result_label and lifecycle.get("is_finished") and status_raw in {
        "",
        "published",
        "publicado",
    }:
        result_label = "Pendiente de liquidación"

    confidence = _optional_int(
        item.get("confidence") or item.get("shark_score") or item.get("score")
    )
    risk = _first_text(item.get("risk_level"), item.get("risk"))
    reasoning = _first_text(item.get("reasoning"), item.get("reason"))
    warning = _first_text(item.get("warning_reason"), item.get("warning"))
    stake = _first_text(
        item.get("recommended_stake"),
        item.get("stake"),
        item.get("units"),
    )
    bookmaker = _first_text(
        item.get("bookmaker"),
        item.get("bookmaker_name"),
        item.get("sportsbook"),
    )
    source = _first_text(item.get("source"), item.get("provider"))

    decision_ready = bool(selection and market and odds is not None)
    return {
        "id": _first_text(item.get("id"), item.get("pick_id")) or None,
        "match_id": _first_text(item.get("match_id")) or None,
        "selection": selection or None,
        "market": market or None,
        "odds": odds,
        "bookmaker": bookmaker or None,
        "confidence": confidence,
        "risk": risk or None,
        "reasoning": reasoning or None,
        "warning": warning or None,
        "stake": stake or None,
        "membership_required": _first_text(item.get("membership_required")) or None,
        "result_label": result_label,
        "status": _text(item.get("status")) or None,
        "source": source or None,
        "decision_ready": decision_ready,
        "has_reasoning": bool(reasoning),
        "has_warning": bool(warning),
    }


def _picks_context(
    related_picks: Iterable[Mapping[str, Any]],
    lifecycle: Mapping[str, Any],
) -> dict[str, Any]:
    items = [_public_pick_context(item, lifecycle) for item in related_picks]
    items = [item for item in items if item.get("selection") or item.get("market") or item.get("odds") is not None]
    items.sort(
        key=lambda item: (
            bool(item.get("decision_ready")),
            item.get("confidence") if item.get("confidence") is not None else -1,
            item.get("odds") if item.get("odds") is not None else 0,
        ),
        reverse=True,
    )
    decision_ready_count = sum(bool(item.get("decision_ready")) for item in items)
    return {
        "contract": "MATCH-CENTER-PICK-CONTEXT-V1",
        "available": bool(items),
        "count": len(items),
        "decision_ready_count": decision_ready_count,
        "items": items,
        "primary": items[0] if items else {},
        "state": (
            "ready"
            if decision_ready_count
            else "partial"
            if items
            else "unknown"
        ),
        "external_calls": 0,
        "database_writes": 0,
        "invented_fields": 0,
    }


def _standings_context(
    raw_value: Any,
    *,
    expected_season: Any = "",
    expected_competition_id: Any = "",
    kickoff_iso: Any = "",
) -> dict[str, Any]:
    raw = _mapping(raw_value)
    rows = _items(raw.get("rows") if raw else raw_value)
    expected_season_key = _text(expected_season).casefold()
    expected_competition_key = _text(expected_competition_id).casefold()
    provided_season = _text(raw.get("season") or raw.get("requested_season"))
    provided_competition_id = _text(raw.get("competition_id"))
    season_mismatch = bool(
        expected_season_key
        and provided_season
        and provided_season.casefold() != expected_season_key
    )
    identity_mismatch = bool(
        expected_competition_key
        and provided_competition_id
        and provided_competition_id.casefold() != expected_competition_key
    )
    normalized = []
    for item in rows:
        item_season = _text(item.get("season") or provided_season)
        item_competition_id = _text(item.get("league_id") or provided_competition_id)
        if expected_season_key and item_season.casefold() != expected_season_key:
            continue
        if (
            expected_competition_key
            and item_competition_id
            and item_competition_id.casefold() != expected_competition_key
        ):
            continue
        team_name = _text(item.get("team_name") or item.get("name"))
        position = _optional_int(item.get("rank") or item.get("position"))
        if not team_name or position is None:
            continue
        normalized.append({
            "position": position,
            "team_id": _text(item.get("team_id")) or None,
            "team_name": team_name,
            "href": _entity_href("team", item.get("team_id"), team_name),
            "played": _optional_int(item.get("played")),
            "wins": _optional_int(item.get("wins")),
            "draws": _optional_int(item.get("draws")),
            "losses": _optional_int(item.get("losses")),
            "goals_for": _optional_int(item.get("goals_for")),
            "goals_against": _optional_int(item.get("goals_against")),
            "points": _optional_int(item.get("points")),
            "form": _text(item.get("form")) or None,
            "description": _text(item.get("description")) or None,
            "season": item_season or None,
            "competition_id": item_competition_id or None,
        })
    normalized.sort(key=lambda item: item["position"])
    if season_mismatch or identity_mismatch:
        normalized = []
    updated_at = raw.get("updated_at")
    snapshot_time = parse_datetime_to_madrid(updated_at) if updated_at else None
    cutoff_requested = bool(kickoff_iso)
    match_time = parse_datetime_to_madrid(kickoff_iso) if cutoff_requested else None
    if cutoff_requested and match_time is None:
        temporal_state = "unknown"
    elif snapshot_time and match_time and snapshot_time > match_time:
        temporal_state = "post_match_snapshot"
    elif snapshot_time:
        temporal_state = "observed_snapshot"
    else:
        temporal_state = "unknown"
    season_verified = bool(
        expected_season_key
        and normalized
        and all(
            _text(item.get("season")).casefold() == expected_season_key
            for item in normalized
        )
    )
    identity_verified = bool(
        expected_competition_key
        and normalized
        and all(
            _text(item.get("competition_id")).casefold()
            == expected_competition_key
            for item in normalized
        )
    )
    context_eligible = bool(
        normalized
        and not season_mismatch
        and not identity_mismatch
        and temporal_state == "observed_snapshot"
        and expected_season_key
        and season_verified
        and expected_competition_key
        and identity_verified
    )
    return {
        "contract": "NEMESIS-MATCH-STANDINGS-CACHE-V1",
        "available": bool(normalized),
        "count": len(normalized),
        "rows": normalized[:24],
        "source": _text(raw.get("source")) or None,
        "updated_at": updated_at,
        "season": provided_season or None,
        "requested_season": _text(expected_season) or None,
        "season_verified": season_verified,
        "competition_id": provided_competition_id or None,
        "identity_verified": identity_verified,
        "season_mismatch": season_mismatch,
        "identity_mismatch": identity_mismatch,
        "temporal_state": temporal_state,
        "context_eligible": context_eligible,
        "external_calls": 0,
        "fake_rows_created": 0,
    }


def _form_summary(items: list[dict[str, Any]]) -> str:
    wins = sum(item.get("result") == "W" for item in items)
    draws = sum(item.get("result") == "D" for item in items)
    losses = sum(item.get("result") == "L" for item in items)
    return (
        f"{wins} {'victoria' if wins == 1 else 'victorias'} · "
        f"{draws} {'empate' if draws == 1 else 'empates'} · "
        f"{losses} {'derrota' if losses == 1 else 'derrotas'}"
        if items
        else "Sin resultados finalizados confirmados."
    )


def _recent_form_side(
    raw_value: Any,
    *,
    expected_team: Any,
    expected_season: Any,
    expected_competition_id: Any,
    before_kickoff: Any,
) -> dict[str, Any]:
    raw = _mapping(raw_value)
    team = _text(expected_team)
    raw_team = _text(raw.get("team"))
    expected_season_key = _text(expected_season).casefold()
    expected_competition_key = _text(expected_competition_id).casefold()
    cutoff_requested = bool(before_kickoff)
    context_kickoff = (
        parse_datetime_to_madrid(before_kickoff) if cutoff_requested else None
    )
    normalized = []
    for item in _items(raw.get("matches")):
        home = _text(item.get("home_team"))
        away = _text(item.get("away_team"))
        if team and team.casefold() not in {home.casefold(), away.casefold()}:
            continue
        status = _text(item.get("status")).upper()
        if status not in {"FT", "FINISHED", "FINAL", "AET", "PEN"}:
            continue
        kickoff_iso = _text(item.get("kickoff_iso"))
        item_kickoff = parse_datetime_to_madrid(kickoff_iso) if kickoff_iso else None
        if cutoff_requested and (
            context_kickoff is None or not item_kickoff or item_kickoff >= context_kickoff
        ):
            continue
        home_score = _optional_int(item.get("home_score"))
        away_score = _optional_int(item.get("away_score"))
        if home_score is None or away_score is None:
            continue
        item_season = _text(item.get("season") or raw.get("season"))
        if expected_season_key and item_season.casefold() != expected_season_key:
            continue
        item_competition = _mapping(item.get("competition_identity"))
        item_competition_id = _text(
            item_competition.get("provider_id")
            or item.get("competition_id")
            or _mapping(raw.get("competition_identity")).get("provider_id")
        )
        if (
            expected_competition_key
            and item_competition_id.casefold() != expected_competition_key
        ):
            continue
        source = _text(item.get("source")) or _text(raw.get("source"))
        if not source:
            continue
        is_home = home.casefold() == team.casefold()
        team_goals = home_score if is_home else away_score
        rival_goals = away_score if is_home else home_score
        result = "W" if team_goals > rival_goals else "L" if team_goals < rival_goals else "D"
        normalized.append(
            {
                "match_id": _text(item.get("match_id")) or None,
                "home_team": home,
                "away_team": away,
                "score": f"{home_score}-{away_score}",
                "result": result,
                "kickoff_iso": kickoff_iso or None,
                "match_date": _text(item.get("match_date")) or None,
                "source": source,
            }
        )
    team_matches = not raw_team or not team or raw_team.casefold() == team.casefold()
    if not team_matches:
        normalized = []
    requested = _optional_int(raw.get("requested_sample_size")) or 5
    return {
        "contract": "NEMESIS-MATCH-RECENT-FORM-CACHE-V1",
        "available": bool(normalized),
        "team": team,
        "sample_size": len(normalized),
        "requested_sample_size": requested,
        "form": [item["result"] for item in normalized],
        "summary": _form_summary(normalized),
        "matches": normalized,
        "source": _text(raw.get("source")) or (
            normalized[0].get("source") if normalized else None
        ),
        "confirmed_results_only": True,
        "freshness_policy": "terminal_results_do_not_expire",
        "external_calls": 0,
        "fake_matches_created": 0,
    }


def _recent_form_context(
    raw_value: Any,
    *,
    home_team: Any,
    away_team: Any,
    expected_season: Any,
    expected_competition_id: Any,
    before_kickoff: Any,
) -> dict[str, Any]:
    raw = _mapping(raw_value)
    home = _recent_form_side(
        raw.get("home"),
        expected_team=home_team,
        expected_season=expected_season,
        expected_competition_id=expected_competition_id,
        before_kickoff=before_kickoff,
    )
    away = _recent_form_side(
        raw.get("away"),
        expected_team=away_team,
        expected_season=expected_season,
        expected_competition_id=expected_competition_id,
        before_kickoff=before_kickoff,
    )
    available_sides = sum(side.get("available") for side in (home, away))
    return {
        "contract": "NEMESIS-MATCH-RECENT-FORM-CACHE-V1",
        "available": bool(available_sides),
        "state": (
            "VERIFIED"
            if available_sides == 2
            else "PARTIALLY_VERIFIED"
            if available_sides
            else "INSUFFICIENT_DATA"
        ),
        "home": home,
        "away": away,
        "sample_size": home["sample_size"] + away["sample_size"],
        "external_calls": 0,
        "fake_matches_created": 0,
    }


def _team_standing(
    standings: Mapping[str, Any],
    team_name: Any,
) -> dict[str, Any]:
    expected = _text(team_name).casefold()
    for row in _items(_mapping(standings).get("rows")):
        if _text(row.get("team_name")).casefold() == expected:
            return row
    return {}


def _standing_sentence(team_name: str, row: Mapping[str, Any]) -> str:
    position = _optional_int(row.get("position"))
    points = _optional_int(row.get("points"))
    details = []
    if position is not None:
        details.append(f"{position}.º")
    if points is not None:
        details.append(f"{points} puntos")
    return f"{team_name}: {' · '.join(details)}" if details else ""


def _match_context_intelligence(
    match: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
    competition: Mapping[str, Any],
    madrid_time: Mapping[str, Any],
    facts: Mapping[str, Any],
    standings: Mapping[str, Any],
    recent_form: Mapping[str, Any],
    head_to_head: Mapping[str, Any],
) -> dict[str, Any]:
    home = _text(match.get("home_team")) or "Equipo local"
    away = _text(match.get("away_team")) or "Equipo visitante"
    competition_name = _text(competition.get("name"))
    season = _text(facts.get("season") or match.get("season"))
    round_name = _text(competition.get("round") or match.get("round"))
    madrid_label = _text(madrid_time.get("label"))
    source = _text(match.get("source")) or "Fuente no identificada"
    evidence: list[dict[str, Any]] = []
    limitations: list[str] = []

    identity_parts = []
    if competition_name:
        identity_parts.append(competition_name)
    if season:
        identity_parts.append(f"temporada {season}")
    if round_name:
        identity_parts.append(round_name)
    if madrid_label and madrid_label != "Hora Madrid pendiente":
        identity_parts.append(madrid_label)
    identity_text = " · ".join(identity_parts)

    home_standing = _team_standing(standings, home)
    away_standing = _team_standing(standings, away)
    if standings.get("available") and standings.get("context_eligible"):
        standing_parts = [
            sentence
            for sentence in (
                _standing_sentence(home, home_standing),
                _standing_sentence(away, away_standing),
            )
            if sentence
        ]
        if home_standing and away_standing and len(standing_parts) == 2:
            observed = _text(standings.get("updated_at"))
            suffix = f" (observada {observed})" if observed else ""
            evidence.append(
                {
                    "id": "standings-context",
                    "kind": "standings",
                    "text": "Clasificación disponible: " + "; ".join(standing_parts) + suffix + ".",
                    "source": _text(standings.get("source")) or None,
                    "observed_at": standings.get("updated_at"),
                }
            )
        else:
            limitations.append("La tabla disponible no identifica a ambos equipos del partido.")
    elif standings.get("temporal_state") == "post_match_snapshot":
        limitations.append(
            "La clasificación guardada es posterior al partido y no se usa para explicar su contexto previo."
        )
    elif standings.get("available"):
        limitations.append(
            "La clasificación no tiene una observación temporal suficiente para explicar este partido."
        )
    else:
        limitations.append("No hay clasificación confirmada para este partido.")

    for side_key, team_name in (("home", home), ("away", away)):
        form = _mapping(recent_form.get(side_key))
        if form.get("available"):
            evidence.append(
                {
                    "id": f"recent-form-{side_key}",
                    "kind": "recent_form",
                    "text": (
                        f"Forma de {team_name}: {form.get('summary')} "
                        f"(muestra real: {form.get('sample_size')} "
                        f"{'partido' if form.get('sample_size') == 1 else 'partidos'})."
                    ),
                    "source": form.get("source"),
                    "observed_at": None,
                }
            )
        else:
            limitations.append(
                f"No hay resultados finalizados confirmados de {team_name} para esta competición y temporada."
            )

    if head_to_head.get("available"):
        count = int(head_to_head.get("count") or 0)
        evidence.append(
            {
                "id": "head-to-head-context",
                "kind": "head_to_head",
                "text": (
                    f"Histórico disponible: {count} "
                    f"{'enfrentamiento directo finalizado' if count == 1 else 'enfrentamientos directos finalizados'} "
                    "con resultado confirmado."
                ),
                "source": head_to_head.get("source"),
                "observed_at": head_to_head.get("updated_at"),
            }
        )
    else:
        limitations.append("No hay enfrentamientos directos finalizados con resultado confirmado.")

    substantive_kinds = {item["kind"] for item in evidence}
    if (
        {"standings", "recent_form", "head_to_head"}.issubset(substantive_kinds)
        and recent_form.get("state") == "VERIFIED"
    ):
        state = "VERIFIED"
        label = "Contexto factual completo"
    elif substantive_kinds:
        state = "PARTIALLY_VERIFIED"
        label = "Contexto factual parcial"
    else:
        state = "INSUFFICIENT_DATA"
        label = "Contexto deportivo insuficiente"

    if evidence:
        headline = evidence[0]["text"]
    elif identity_text:
        missing = "clasificación, forma reciente y H2H confirmados"
        headline = f"{identity_text}. Faltan {missing} para explicar su relevancia deportiva."
    else:
        headline = (
            "Faltan identidad competitiva, horario, clasificación, forma reciente "
            "y H2H confirmados para explicar la relevancia deportiva."
        )

    lifecycle_key = _text(lifecycle.get("key")).upper()
    return {
        "contract": MATCH_CONTEXT_INTELLIGENCE_CONTRACT,
        "available": bool(evidence),
        "state": state,
        "label": label,
        "headline": headline,
        "identity": {
            "competition": competition_name or None,
            "season": season or None,
            "round": round_name or None,
            "madrid_datetime": madrid_label
            if madrid_label and madrid_label != "Hora Madrid pendiente"
            else None,
            "lifecycle": lifecycle_key or None,
        },
        "evidence": evidence,
        "limitations": limitations,
        "sources": sorted(
            {
                _text(item.get("source"))
                for item in evidence
                if _text(item.get("source"))
            }
        ),
        "unsupported_claims": 0,
        "predictive_claims": 0,
        "betting_claims": 0,
        "generative_ai_calls": 0,
        "external_calls": 0,
        "database_writes": 0,
        "no_fake_data": True,
        "status_is_canonical": bool(lifecycle.get("status_contract")),
        "source": source,
    }


def _lineup_position_band(value: Any) -> str:
    key = _text(value).upper().replace(" ", "_")
    if key in {"G", "GK", "GOALKEEPER", "PORTERO"}:
        return "GK"
    if key in {"D", "DEF", "CB", "LB", "RB", "LWB", "RWB", "DEFENDER", "DEFENSA"}:
        return "DEF"
    if key in {"M", "MID", "CM", "DM", "AM", "LM", "RM", "MIDFIELDER", "MEDIO"}:
        return "MID"
    if key in {"F", "FW", "FWD", "ST", "CF", "LW", "RW", "ATTACKER", "DELANTERO"}:
        return "FWD"
    return "UNKNOWN"


def _lineup_grid_coordinates(value: Any) -> tuple[int, int] | None:
    """Parse API-Football's documented lineup grid (row:column), never tracking XY."""
    parts = _text(value).split(":")
    if len(parts) != 2 or any(not part.isascii() or not part.isdigit() for part in parts):
        return None
    row, column = (int(part) for part in parts)
    # A football lineup has at most eleven players, so larger coordinates are
    # malformed for this presentation and must fall back to the factual list.
    if not (1 <= row <= 11 and 1 <= column <= 11):
        return None
    return row, column


def _lineups_context(raw_lineups: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    seen: set[tuple[str, str, bool]] = set()
    sources: list[str] = []
    captured: list[str] = []
    for raw in _items(raw_lineups):
        player_id = _text(raw.get("player_id"))
        player_name = _text(raw.get("player_name") or raw.get("name"))
        team_id = _text(raw.get("team_id"))
        team_name = _text(raw.get("team_name")) or "Equipo no identificado"
        if not player_id or not player_name:
            continue
        is_starting = str(raw.get("is_starting") or "").strip().lower() in {"1", "true", "yes", "si", "sí"}
        identity = (team_id or team_name.casefold(), player_id, is_starting)
        if identity in seen:
            continue
        seen.add(identity)
        source = _text(raw.get("source")) or "lineup_cache"
        observed_at = _text(raw.get("captured_at") or raw.get("updated_at"))
        if source not in sources:
            sources.append(source)
        if observed_at:
            captured.append(observed_at)
        team_key = team_id or team_name.casefold()
        group = groups.setdefault(team_key, {
            "team_id": team_id,
            "team_name": team_name,
            "href": _entity_href("team", team_id, team_name),
            "formation": _text(raw.get("formation")) or None,
            "coach": None,
            "starters": [],
            "substitutes": [],
        })
        if not group.get("formation") and _text(raw.get("formation")):
            group["formation"] = _text(raw.get("formation"))
        player = {
            "player_id": player_id,
            "name": player_name,
            "number": _text(raw.get("number") or raw.get("shirt_number")) or None,
            "position": _text(raw.get("position")) or None,
            "position_band": _lineup_position_band(raw.get("position")),
            "grid": _text(raw.get("grid")) or None,
            "href": _entity_href("player", player_id, player_name),
            "source": source,
        }
        group["starters" if is_starting else "substitutes"].append(player)
    teams = list(groups.values())
    for team in teams:
        cells: set[tuple[int, int]] = set()
        grid_positions: list[tuple[int, int]] = []
        # Draw a spatial starting-XI only when the provider returned all eleven
        # starters with a complete, unique grid. Partial data remains a list.
        valid_grid = len(team["starters"]) == 11
        for player in team["starters"]:
            coordinates = _lineup_grid_coordinates(player.get("grid"))
            if coordinates is None or coordinates in cells:
                valid_grid = False
                continue
            cells.add(coordinates)
            grid_positions.append(coordinates)
        team["grid_pitch_available"] = bool(valid_grid and len(grid_positions) == len(team["starters"]))
        team["grid_rows"] = max((row for row, _column in grid_positions), default=0) if team["grid_pitch_available"] else 0
        team["grid_columns"] = max((column for _row, column in grid_positions), default=0) if team["grid_pitch_available"] else 0
        if team["grid_pitch_available"]:
            for player in team["starters"]:
                coordinates = _lineup_grid_coordinates(player.get("grid"))
                if coordinates:
                    player["grid_row"], player["grid_column"] = coordinates
    starters = [player for team in teams for player in team["starters"]]
    substitutes = [player for team in teams for player in team["substitutes"]]
    pitch_available = bool(
        len(starters) >= 8
        and all(player.get("position_band") != "UNKNOWN" for player in starters)
        and len({player.get("position_band") for player in starters}) >= 3
    )
    confirmed = bool(teams and starters + substitutes)
    return {
        "contract": "SPORTS-KNOWLEDGE-LINEUPS-V1",
        "confirmed": confirmed,
        "state": "CONFIRMED" if confirmed else "NOT_CONFIRMED",
        "message": "Alineación confirmada." if confirmed else "Alineación todavía no confirmada.",
        "teams": teams,
        "team_count": len(teams),
        "player_count": len(starters) + len(substitutes),
        "starters_count": len(starters),
        "substitutes_count": len(substitutes),
        "pitch_available": pitch_available,
        "grid_pitch_available": any(team.get("grid_pitch_available") for team in teams),
        "grid_pitch_contract": "API_FOOTBALL_LINEUP_GRID_V1",
        "source": ", ".join(sources) if sources else None,
        "updated_at": _latest_lineup_observation(captured),
        "external_calls": 0,
        "fake_players_created": 0,
    }


def _latest_lineup_observation(values: Iterable[str]) -> str | None:
    """Return the latest valid observation by instant, preserving its source text."""
    parsed = [
        (observed, parse_datetime_to_madrid(observed))
        for observed in values
        if _text(observed)
    ]
    valid = [(observed, instant) for observed, instant in parsed if instant is not None]
    if not valid:
        return None
    return max(valid, key=lambda item: item[1])[0]


def _timeline_observation(canonical_events: Iterable[Mapping[str, Any]]) -> str | None:
    """Return the latest stored event-capture time, never the match clock."""
    values = []
    for event in canonical_events or []:
        item = _mapping(event)
        timestamp = _first_text(item.get("source_timestamp"), item.get("timestamp"))
        if timestamp:
            values.append(timestamp)
    return _latest_lineup_observation(values)


def _timeline_sources(events: Iterable[Mapping[str, Any]]) -> tuple[list[str], str]:
    """Summarize event provenance without leaking unknown internal source IDs."""
    raw_sources = sorted({
        _text(_mapping(event).get("source")).lower().replace("-", "_").replace(" ", "_")
        for event in events or []
        if _text(_mapping(event).get("source"))
    })
    labels = {
        "api_football": "API-Football",
        "api_sports": "API-Football",
        "api_sports_api_football": "API-Football",
        "thesportsdb": "TheSportsDB",
        "the_sports_db": "TheSportsDB",
    }
    if len(raw_sources) > 1:
        return ["multiple_sources"], "Varias fuentes deportivas"
    if raw_sources:
        source = raw_sources[0]
        if source in labels:
            return [source], labels[source]
        return [], "Fuente deportiva"
    return [], "Fuente pendiente"


def _factual_summaries(
    match: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
    score: Mapping[str, Any],
    event_summary: Mapping[str, Any],
    statistics: Mapping[str, Any],
    lineups: Mapping[str, Any],
    shark_context: Mapping[str, Any],
    media: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    home = _text(match.get("home_team")) or "Equipo local"
    away = _text(match.get("away_team")) or "Equipo visitante"
    key = _text(lifecycle.get("key")).upper()
    items: list[dict[str, Any]] = []
    evidence = ["match_status"]
    terminal_copy = {
        "CANCELLED": ("CANCELLED_SUMMARY", f"El partido entre {home} y {away} figura como cancelado."),
        "POSTPONED": ("POSTPONED_SUMMARY", f"El partido entre {home} y {away} figura como aplazado."),
        "SUSPENDED": ("SUSPENDED_SUMMARY", f"El partido entre {home} y {away} figura como suspendido."),
        "ABANDONED": ("ABANDONED_SUMMARY", f"El partido entre {home} y {away} figura como abandonado."),
        "RESULT_PENDING": ("RESULT_PENDING_SUMMARY", "El resultado definitivo está pendiente de confirmación."),
    }
    if key in terminal_copy:
        summary_type, text = terminal_copy[key]
    elif lifecycle.get("is_finished"):
        summary_type = "FULLTIME_SUMMARY"
        text = f"{home} y {away} finalizaron"
        if score.get("confirmed"):
            text += f" {score.get('label')}"
            evidence.append("score")
        text += "."
    elif lifecycle.get("is_stale"):
        summary_type = "STALE_SUMMARY"
        text = "La actualización del partido no está confirmada."
        if score.get("confirmed"):
            text += f" Último marcador conocido: {score.get('label')}; no confirma el estado actual."
            evidence.append("last_known_score")
    elif key in {"HT", "HALFTIME", "DESCANSO"}:
        summary_type = "HALFTIME_SUMMARY"
        text = f"{home} y {away} están al descanso"
        if score.get("confirmed"):
            text += f" con marcador {score.get('label')}"
            evidence.append("score")
        text += "."
    elif lifecycle.get("is_live"):
        summary_type = "LIVE_SUMMARY"
        text = f"{home} y {away} están disputando el partido"
        if score.get("confirmed"):
            text += f" con marcador {score.get('label')}"
            evidence.append("score")
        text += "."
    else:
        summary_type = "PREMATCH_SUMMARY"
        text = f"{home} y {away} tienen un partido programado."
    items.append({"type": summary_type, "text": text, "evidence": evidence})

    if lineups.get("confirmed"):
        items.append({
            "type": "LINEUP_SUMMARY",
            "text": f"Hay {lineups.get('player_count')} jugadores confirmados en las alineaciones disponibles.",
            "evidence": ["confirmed_lineup_cache"],
        })
    if event_summary.get("available"):
        items.append({
            "type": "EVENTS_SUMMARY",
            "text": f"La cronología contiene {event_summary.get('count')} eventos confirmados.",
            "evidence": ["canonical_timeline"],
        })
    if statistics.get("available"):
        items.append({
            "type": "STATS_SUMMARY",
            "text": f"Hay {statistics.get('item_count')} métricas comparables confirmadas.",
            "evidence": ["provider_stats_cache"],
        })
    if lifecycle.get("is_finished") and shark_context.get("available"):
        items.append({
            "type": "POSTMATCH_SHARK_REVIEW",
            "text": _text(shark_context.get("headline")) or "SHARK dispone de evidencia postpartido.",
            "evidence": list(shark_context.get("evidence") or []),
        })

    media_data = _mapping(media)
    postmatch: dict[str, Any] = {
        "contract": "NEMESIS-FACTUAL-POSTMATCH-SUMMARY-V1",
        "available": False,
        "headline": "",
        "key_events": [],
        "key_stats": [],
        "video_available": False,
        "video_count": 0,
        "evidence": [],
        "generative_ai_calls": 0,
        "unsupported_claims": 0,
    }
    if lifecycle.get("is_finished"):
        headline = f"El partido entre {home} y {away} ha finalizado."
        postmatch_evidence = ["match_status"]
        if score.get("confirmed"):
            try:
                home_score = int(score.get("home"))
                away_score = int(score.get("away"))
            except (TypeError, ValueError):
                home_score = away_score = None
            score_label = _text(score.get("label"))
            if home_score is not None and away_score is not None:
                if home_score > away_score:
                    headline = f"{home} ganó {score_label} a {away}."
                elif away_score > home_score:
                    headline = f"{away} ganó {score_label} a {home}."
                else:
                    headline = f"{home} y {away} empataron {score_label}."
            elif score_label:
                headline = f"{home} y {away} finalizaron {score_label}."
            postmatch_evidence.append("score")

        key_events = []
        notable_tokens = ("goal", "gol", "penal", "red card", "tarjeta roja", "yellow card", "tarjeta amarilla")
        for raw in _items(event_summary.get("items")):
            label = _first_text(raw.get("label"), raw.get("title"), raw.get("detail"), raw.get("type"))
            event_type = _first_text(raw.get("type"), raw.get("event_type"))
            searchable = f"{event_type} {label}".casefold()
            if not label or not any(token in searchable for token in notable_tokens):
                continue
            parts = []
            minute = _first_text(raw.get("minute_label"), raw.get("minute"))
            if minute:
                parts.append(minute)
            parts.append(label)
            team = _first_text(raw.get("team"), raw.get("team_name"))
            player = _first_text(raw.get("player"), raw.get("player_name"))
            if team:
                parts.append(team)
            if player:
                parts.append(player)
            key_events.append({
                "text": " · ".join(parts),
                "minute": minute or None,
                "label": label,
                "team": team or None,
                "player": player or None,
            })
            if len(key_events) >= 6:
                break
        if key_events:
            postmatch_evidence.append("canonical_timeline")

        preferred_stats = {
            "Goles esperados": 0,
            "Tiros a puerta": 1,
            "Tiros": 2,
            "Posesión": 3,
            "Córners": 4,
            "Paradas": 5,
            "Tarjetas rojas": 6,
            "Tarjetas amarillas": 7,
        }
        stat_rows = []
        for raw in _items(statistics.get("items")):
            label = _text(raw.get("label"))
            if label not in preferred_stats:
                continue
            home_value = _stat_value(raw.get("home"))
            away_value = _stat_value(raw.get("away"))
            if home_value is None and away_value is None:
                continue
            stat_rows.append({
                "label": label,
                "home": home_value,
                "away": away_value,
                "text": f"{label}: {home_value or '—'} · {away_value or '—'}",
                "_rank": preferred_stats[label],
            })
        stat_rows.sort(key=lambda item: item["_rank"])
        key_stats = [{key: value for key, value in item.items() if key != "_rank"} for item in stat_rows[:5]]
        if key_stats:
            postmatch_evidence.append("provider_stats_cache")

        video_count = 0
        try:
            video_count = max(0, int(media_data.get("visible_count") or len(media_data.get("visible_videos") or [])))
        except (TypeError, ValueError):
            video_count = len(media_data.get("visible_videos") or [])
        if video_count:
            postmatch_evidence.append("authorized_video_metadata")

        postmatch = {
            **postmatch,
            "available": True,
            "headline": headline,
            "key_events": key_events,
            "key_stats": key_stats,
            "video_available": bool(video_count),
            "video_count": video_count,
            "evidence": postmatch_evidence,
        }

    return {
        "contract": "NEMESIS-FACTUAL-MATCH-SUMMARIES-V1",
        "available": bool(items),
        "current_type": summary_type,
        "items": items,
        "postmatch": postmatch,
        "generative_ai_calls": 0,
        "unsupported_claims": 0,
    }



def _lifecycle_from_domain(
    canonical_match: Mapping[str, Any],
    *,
    raw_match: Mapping[str, Any] | None = None,
    live: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    match = _mapping(canonical_match)
    raw = _mapping(raw_match)
    tracker = _mapping(live)
    truth = _mapping(match.get("status_truth"))
    if not truth.get("contract"):
        truth_source = dict(raw)
        if tracker.get("available"):
            tracker_status = tracker.get("status") or tracker.get("status_short") or tracker.get("phase")
            if tracker_status:
                truth_source["provider_status"] = tracker_status
            tracker_updated = next(
                (
                    tracker.get(key)
                    for key in (
                        "live_updated_at",
                        "provider_updated_at",
                        "last_synced_at",
                        "source_timestamp",
                    )
                    if tracker.get(key) not in (None, "")
                ),
                None,
            )
            if tracker_updated:
                truth_source["live_updated_at"] = tracker_updated
        truth = match_status_truth(truth_source)
    lifecycle = _text(truth.get("lifecycle") or "INCOMPLETE").upper()
    labels = {
        "UPCOMING": "Programado",
        "LIVE": "En directo",
        "HALFTIME": "Descanso",
        "FINISHED": "Finalizado",
        "RESULT_PENDING": "Resultado pendiente",
        "POSTPONED": "Aplazado",
        "SUSPENDED": "Suspendido",
        "CANCELLED": "Cancelado",
        "ABANDONED": "Abandonado",
        "STALE": "Actualización pendiente",
        "ARCHIVED": "Finalizado",
        "INCOMPLETE": "Estado pendiente",
    }
    observed_minute = observed_live_minute(raw, is_live=bool(truth.get('is_live')))
    return {
        "key": lifecycle,
        "label": observed_period_label(raw, truth) or labels.get(lifecycle, "Estado pendiente"),
        "is_finished": bool(truth.get("is_finished")),
        "is_live": bool(truth.get("is_live")),
        "is_stale": bool(truth.get("is_stale")),
        "stale_reason": truth.get("stale_reason") or "",
        "minute": (observed_minute if observed_minute and '+' in observed_minute else match.get("minute")) if truth.get("is_live") else None,
        "phase": lifecycle.lower(),
        "source": match.get("source") or raw.get("source"),
        "evidence_state": match.get("data_quality") or "INSUFFICIENT_DATA",
        "status_contract": truth.get("contract"),
    }

def _score_from_domain(canonical_match: Mapping[str, Any], display: Mapping[str, Any]) -> dict[str, Any]:
    score = _mapping(_mapping(canonical_match).get("score"))
    if score.get("confirmed"):
        return {
            "home": score.get("home"),
            "away": score.get("away"),
            "label": score.get("label") or f"{score.get('home')}-{score.get('away')}",
            "confirmed": True,
        }
    return {"home": None, "away": None, "label": "VS", "confirmed": False}


def _team_view_from_domain(entity: Mapping[str, Any], *, side: str) -> dict[str, Any]:
    team = _mapping(entity)
    name = _text(team.get("display_name") or team.get("official_name")) or (
        "Equipo local pendiente" if side == "home" else "Equipo visitante pendiente"
    )
    return {
        "id": team.get("canonical_team_id"),
        "name": name,
        "logo": team.get("crest"),
        "flag": team.get("country_flag") or team.get("flag"),
        "href": _entity_href("team", team.get("canonical_team_id"), name),
        "source": team.get("source"),
        "data_quality": team.get("data_quality"),
        "limitations": list(team.get("limitations") or []),
    }


def _teams_from_domain(canonical_match: Mapping[str, Any]) -> dict[str, Any]:
    match = _mapping(canonical_match)
    return {
        "home": _team_view_from_domain(_mapping(match.get("home_team")), side="home"),
        "away": _team_view_from_domain(_mapping(match.get("away_team")), side="away"),
    }


def _competition_from_domain(canonical_match: Mapping[str, Any]) -> dict[str, Any]:
    competition = _mapping(_mapping(canonical_match).get("competition"))
    name = _text(competition.get("display_name") or competition.get("official_name"))
    identifier = competition.get("canonical_competition_id")
    available = bool(name and competition.get("data_quality") != "INSUFFICIENT_DATA")
    return {
        "id": identifier,
        "name": name or "Competición pendiente",
        "round": _text(_mapping(canonical_match).get("round") or competition.get("stage")),
        "country": _text(competition.get("country")),
        "flag": competition.get("logo"),
        "href": _entity_href("competition", identifier, name) if identifier else "",
        "available": available,
        "source": competition.get("source"),
        "data_quality": competition.get("data_quality"),
        "limitations": list(competition.get("limitations") or []),
    }


def _timeline_from_domain(canonical_events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    timeline: list[dict[str, Any]] = []
    for event in canonical_events or []:
        item = legacy_event_from_entity(event)
        if not item:
            continue
        entity = _mapping(event)
        if entity.get("provider_event_id"):
            item["id"] = entity.get("provider_event_id")
        item["canonical_event_id"] = entity.get("canonical_event_id")
        item["timeline_event_contract"] = entity.get("contract")
        item["canonical_event"] = dict(event)
        timeline.append(item)
    return timeline


def _freshness_label(freshness: Mapping[str, Any]) -> str:
    state = _text(_mapping(freshness).get("state")).lower()
    return {
        "fresh": "Fresco",
        "aging": "Válido con antigüedad",
        "stale": "Desactualizado",
        "historical_final": "Resultado final confirmado",
        "observed_snapshot": "Instantánea observada",
        "post_match_snapshot": "Instantánea posterior al partido",
        "unknown": "Frescura desconocida",
        "unavailable": "No disponible",
    }.get(state, "No disponible")


def _evidence_label(value: Any) -> str:
    key = _text(value).upper()
    return {
        "VERIFIED": "Confirmado",
        "PARTIALLY_VERIFIED": "Parcial",
        "NOT_CERTIFIED": "No certificado",
        "NOT_CONFIGURED": "No configurado",
        "STALE": "Desactualizado",
        "BLOCKED_BY_ACCESS": "Bloqueado por acceso",
        "HYPOTHESIS": "Hipótesis",
        "INSUFFICIENT_DATA": "Datos insuficientes",
        "REQUIRES_REVIEW": "Requiere revisión",
        "AVAILABLE": "Disponible",
        "PARTIAL": "Parcial",
    }.get(key, "No certificado")



def _public_limitation(value: Any) -> str:
    text = _text(value)[:180]
    lower = text.lower()
    if not text:
        return "Información pendiente."
    if "source timestamp" in lower or "marca temporal" in lower:
        return "No hay marca temporal confirmada."
    if "outside the freshness" in lower or "stale" in lower:
        return "La información está fuera de la ventana de frescura."
    if "team crest" in lower or "crest" in lower:
        return "Escudo no disponible."
    if "competition logo" in lower or "logo" in lower:
        return "Logo no disponible."
    if "team name" in lower:
        return "Nombre de equipo pendiente."
    if "competition name" in lower:
        return "Nombre de competición pendiente."
    if "player photo" in lower:
        return "Foto de jugador no disponible."
    if "player name" in lower:
        return "Nombre de jugador pendiente."
    if "fallback id" in lower or "stable visible facts" in lower:
        return "Identificador derivado de datos visibles, pendiente de confirmación oficial."
    if "multiple provider" in lower or "explicit mapping" in lower:
        return "Hay identificadores de proveedor que requieren revisión."
    if "no safe identifier" in lower:
        return "No existe identificador seguro confirmado."
    if "fresh_provider_statistics" in lower:
        return "Faltan estadísticas frescas del proveedor."
    if "canonical_match_status" in lower or "match_status" in lower:
        return "Estado del partido pendiente."
    return text

def _source_label(value: Any) -> str:
    source = _text(value).replace("_", " ")
    return source.title() if source else "Fuente no identificada"


def _transparency_block(
    *,
    source: Any,
    evidence_state: Any,
    freshness: Mapping[str, Any] | None,
    limitations: Iterable[Any] = (),
    confidence: Any = None,
) -> dict[str, Any]:
    fresh = _mapping(freshness)
    clean_limitations = [_public_limitation(item) for item in limitations if _text(item)]
    return {
        "source": _source_label(source),
        "evidence": _evidence_label(evidence_state),
        "freshness": _freshness_label(fresh),
        "confidence": confidence if confidence not in (None, "") else "No probabilística",
        "limitations": clean_limitations[:3],
    }

def _navigation(
    teams: Mapping[str, Any],
    competition: Mapping[str, Any],
    timeline: list[dict[str, Any]],
    lineups: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    players: list[dict[str, Any]] = []
    seen_players: set[str] = set()
    for event in timeline:
        for id_key, name_key, href_key in (
            ("player_id", "player", "player_href"),
            ("related_player_id", "related_player", "related_player_href"),
        ):
            player_id = _text(event.get(id_key))
            player_name = _text(event.get(name_key))
            href = _entity_href("player", player_id, player_name)
            event[href_key] = href
            if player_id and player_id not in seen_players:
                seen_players.add(player_id)
                players.append({
                    "id": player_id,
                    "name": player_name or "Jugador confirmado",
                    "href": href,
                })
    for team in _items(_mapping(lineups).get("teams")):
        for player in _items(team.get("starters")) + _items(team.get("substitutes")):
            player_id = _text(player.get("player_id"))
            if not player_id or player_id in seen_players:
                continue
            seen_players.add(player_id)
            players.append({
                "id": player_id,
                "name": _text(player.get("name")) or "Jugador confirmado",
                "href": _entity_href("player", player_id, player.get("name")),
            })
    return {
        "contract": "SPORTS-ENTITY-CENTER-CONTEXT-V1",
        "teams": [
            dict(teams.get("home") or {}),
            dict(teams.get("away") or {}),
        ],
        "competition": dict(competition),
        "players": players,
        "broken_links_allowed": False,
    }


def _shell_state(
    match: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
    *,
    offline: bool,
) -> str:
    if offline:
        return "offline"
    if lifecycle.get("is_finished"):
        return "finished"
    if lifecycle.get("is_stale"):
        return "partial"
    identity_complete = all(
        _text(value)
        for value in (
            match.get("id"),
            match.get("home_team"),
            match.get("away_team"),
        )
    )
    if identity_complete and lifecycle.get("key") != "UNKNOWN":
        return "ready"
    if identity_complete:
        return "partial"
    return "unknown"


def _component(state: str, message: str, *, available: bool) -> dict[str, Any]:
    canonical = state if state in CANONICAL_COMPONENT_STATES else "unknown"
    return {
        "state": canonical,
        "message": message,
        "available": bool(available),
    }


def _story(
    match: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
    score: Mapping[str, Any],
    event_summary: Mapping[str, Any],
) -> dict[str, str]:
    home = _text(match.get("home_team")) or "Equipo local"
    away = _text(match.get("away_team")) or "Equipo visitante"
    latest = _mapping(event_summary.get("latest"))
    latest_title = _text(latest.get("title") or latest.get("detail"))

    lifecycle_key = _text(lifecycle.get("key")).upper()
    terminal_copy = {
        "CANCELLED": ("Partido cancelado", f"El partido entre {home} y {away} figura como cancelado."),
        "POSTPONED": ("Partido aplazado", f"El partido entre {home} y {away} figura como aplazado."),
        "SUSPENDED": ("Partido suspendido", f"El partido entre {home} y {away} figura como suspendido."),
        "ABANDONED": ("Partido abandonado", f"El partido entre {home} y {away} figura como abandonado."),
        "RESULT_PENDING": ("Resultado pendiente", "El resultado definitivo está pendiente de confirmación."),
    }
    if lifecycle_key in terminal_copy:
        phase, summary = terminal_copy[lifecycle_key]
    elif lifecycle.get("is_finished"):
        if score.get("confirmed"):
            summary = f"{home} y {away} finalizaron con marcador {score.get('label')}."
        else:
            summary = (
                "El partido figura como finalizado, pero el resultado confirmado "
                "todavía no está disponible."
            )
        phase = "Cierre del partido"
    elif lifecycle.get("is_live"):
        summary = f"{home} y {away} están disputando el partido."
        if latest_title:
            summary += f" Ultimo hecho disponible: {latest_title}."
        phase = "Partido en curso"
    elif lifecycle.get("is_stale"):
        summary = (
            "La ultima lectura se conserva como contexto, pero no se presenta "
            "como informacion actual."
        )
        phase = "Actualizacion pendiente"
    elif lifecycle.get("key") != "UNKNOWN":
        summary = f"{home} y {away} tienen un encuentro programado."
        phase = "Antes del partido"
    else:
        summary = (
            "Se muestran unicamente los datos confirmados mientras se completa "
            "el estado del partido."
        )
        phase = "Cobertura parcial"
    return {"phase": phase, "summary": summary}


@dataclass(frozen=True)
class MatchContext:
    contract: str
    foundation: str
    state: str
    match: dict[str, Any]
    lifecycle: dict[str, Any]
    competition: dict[str, Any]
    teams: dict[str, Any]
    score: dict[str, Any]
    madrid_time: dict[str, Any]
    favorite: bool
    picks: dict[str, Any]
    event_summary: dict[str, Any]
    statistics: dict[str, Any]
    lineups: dict[str, Any]
    head_to_head: dict[str, Any]
    standings: dict[str, Any]
    recent_form: dict[str, Any]
    context_intelligence: dict[str, Any]
    summaries: dict[str, Any]
    media: dict[str, Any]
    odds: dict[str, Any]
    facts: dict[str, Any]
    intelligence: dict[str, Any]
    shark_context: dict[str, Any]
    navigation: dict[str, Any]
    story: dict[str, Any]
    live_story: dict[str, Any]
    domain_model: dict[str, Any]
    sports_graph: dict[str, Any]
    sports_knowledge: dict[str, Any]
    telegram_readonly_contract: dict[str, Any]
    transparency: dict[str, dict[str, Any]]
    experience_blocks: list[dict[str, Any]]
    absent_information: list[str]
    prepared_integrations: list[dict[str, Any]]
    components: dict[str, dict[str, Any]]
    evidence: dict[str, Any]
    limitations: list[str]
    diagnostics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_match_context(
    detail: Mapping[str, Any] | None,
    *,
    madrid_context: Mapping[str, Any] | None = None,
    live_context: Mapping[str, Any] | None = None,
    offline: bool = False,
    evaluation_time: Any = None,
) -> dict[str, Any]:
    """Build one immutable factual snapshot for every Match Center component."""

    detail_data = _mapping(detail)
    match = _mapping(detail_data.get("match"))
    display = _mapping(madrid_context)
    live = _mapping(live_context or detail_data.get("api_football_live_tracker"))
    lineups = _lineups_context(detail_data.get("lineups") or [])
    media = _mapping(detail_data.get("media"))
    live_events = _items(live.get("events"))
    raw_timeline_total = len(live_events)
    if live_events:
        provider = _text(live.get("provider"))
        raw_timeline = [
            {**event, "source": _text(event.get("source")) or provider}
            for event in live_events
        ]
    else:
        raw_timeline_source = _items(detail_data.get("timeline") or detail_data.get("events"))
        raw_timeline_total = len(raw_timeline_source)
        raw_timeline = [
            event
            for event in raw_timeline_source
            if _text(event.get("source") or event.get("provider"))
        ]

    # The legacy fallback emits a state snapshot, not a confirmed match event.
    raw_timeline = [
        event for event in raw_timeline
        if _text(event.get("event_type") or event.get("type")).casefold() != "state"
    ]

    saved_event_evidence = None
    if not raw_timeline:
        from engines.saved_match_field import saved_fixture_events
        saved = saved_fixture_events(match)
        saved_event_evidence = {key: value for key, value in saved.items() if key != "items"}
        raw_timeline = saved["items"]
        raw_timeline_total += saved.get("raw_count") or 0

    related_picks = _items(detail_data.get("related_picks"))
    domain_model = build_unified_domain_snapshot(
        match,
        live_context=live,
        timeline_events=raw_timeline,
        picks=related_picks,
        # Evidence time and kickoff labels are not the clock evaluating freshness.
        now_madrid=evaluation_time,
    )
    canonical_match = _mapping(domain_model.get("match"))
    canonical_timeline = _items(
        domain_model.get("timeline_events") or canonical_match.get("events")
    )
    timeline = _timeline_from_domain(canonical_timeline)
    live_story = build_match_live_story(match, raw_timeline)
    latest_event = timeline[-1] if timeline else {}
    # The canonical match provider may differ from the event-feed provider;
    # report the source attached to the actual timeline rows.
    timeline_sources, timeline_source_label = _timeline_sources(raw_timeline)
    event_summary = {
        "contract": "SPORTS-CORE-TIMELINE-EVENT-V1",
        "available": bool(timeline),
        "count": len(timeline),
        "latest": latest_event,
        "items": timeline,
        "raw_count": raw_timeline_total,
        "excluded_without_evidence": max(0, raw_timeline_total - len(canonical_timeline)),
        "source": timeline_sources[0] if len(timeline_sources) == 1 else "multiple_sources" if timeline_sources else None,
        "sources": timeline_sources,
        "source_label": timeline_source_label,
        "observed_at": _timeline_observation(canonical_timeline),
    }

    if saved_event_evidence is not None:
        event_summary["saved_fixture_snapshot"] = saved_event_evidence
    lifecycle = _lifecycle_from_domain(canonical_match, raw_match=match, live=live)
    score = _score_from_domain(canonical_match, display)
    shell_identity = {
        "id": canonical_match.get("canonical_match_id") or match.get("id"),
        "home_team": _mapping(canonical_match.get("home_team")).get("display_name") or match.get("home_team"),
        "away_team": _mapping(canonical_match.get("away_team")).get("display_name") or match.get("away_team"),
    }
    shell_state = _shell_state(shell_identity, lifecycle, offline=offline)
    statistics = _real_statistics(
        live,
        lifecycle,
        _mapping(detail_data.get("cached_statistics")),
        _mapping(detail_data.get("statistics_refresh")),
    )
    statistics["activity_index"] = _activity_index_context(live)
    statistics["refresh"], statistics["message"] = _statistics_refresh_context(
        statistics, lifecycle, detail_data.get("statistics_refresh"),
    )
    picks = _picks_context(related_picks, lifecycle)

    teams = _teams_from_domain(canonical_match)
    # A missing side can carry a localized label and inherit the match ID.
    # Neither is a team destination. Resolve only the inputs that belong to
    # this side, using the existing team navigation policy for name-only rows.
    for side, team in teams.items():
        raw_name = match.get(f"_raw_{side}_team", match.get(f"{side}_team"))
        has_name = _text(raw_name) or _text(match.get(f"{side}_team_name"))
        explicit = match.get(f"{side}_team_id") or match.get("canonical_team_id")
        if not explicit:
            team["href"] = _entity_href("team", None, team["name"]) if has_name else ""
        elif not has_name and team.get("href") != _entity_href("team", team.get("id")):
            team["href"] = ""
    facts = _match_facts(match)
    competition = _competition_from_domain(canonical_match)
    madrid_time = {
        "label": _text(
            display.get("client_full_datetime_label")
            or display.get("client_datetime_label")
            or display.get("client_time_label")
        )
        or "Hora Madrid pendiente",
        "date": _text(display.get("client_date_label") or match.get("match_date")),
        "time": _text(display.get("client_time_label") or match.get("kickoff_time")),
        "iso": match.get("kickoff_iso") or match.get("commence_time"),
    }
    expected_competition_id = _text(
        match.get("competition_id") or match.get("league_id")
    )
    expected_season = _text(facts.get("season") or match.get("season"))
    head_to_head = _head_to_head_context(
        detail_data.get("head_to_head"),
        home_team=match.get("home_team"),
        away_team=match.get("away_team"),
        before_kickoff=madrid_time.get("iso"),
    )
    standings = _standings_context(
        detail_data.get("standings"),
        expected_season=expected_season,
        expected_competition_id=expected_competition_id,
        kickoff_iso=madrid_time.get("iso"),
    )
    recent_form = _recent_form_context(
        detail_data.get("recent_form"),
        home_team=match.get("home_team"),
        away_team=match.get("away_team"),
        expected_season=expected_season,
        expected_competition_id=expected_competition_id,
        before_kickoff=madrid_time.get("iso"),
    )
    context_intelligence = _match_context_intelligence(
        match,
        lifecycle,
        competition,
        madrid_time,
        facts,
        standings,
        recent_form,
        head_to_head,
    )

    navigation = _navigation(teams, competition, timeline, lineups)
    event_summary["items"] = timeline
    source_observed_at = (
        canonical_match.get("source_timestamp")
        or live.get("live_updated_at")
        or live.get("provider_updated_at")
        or live.get("last_synced_at")
        or match.get("live_updated_at")
        or match.get("provider_updated_at")
        or match.get("last_synced_at")
    )
    intelligence = build_match_intelligence(
        match,
        related_picks,
        lifecycle=lifecycle,
        score=score,
        timeline=timeline,
        statistics=statistics,
        tracker=live,
        competition=competition,
        canonical_match=canonical_match,
        canonical_timeline=canonical_timeline,
        historical=head_to_head.get("items"),
        observed_at_madrid=source_observed_at,
    )
    shark_context = build_shark_match_intelligence_state(intelligence)
    summaries = _factual_summaries(
        match,
        lifecycle,
        score,
        event_summary,
        statistics,
        lineups,
        shark_context,
        media,
    )
    telegram_readonly_contract = build_telegram_readonly_contract(
        match_entity=canonical_match,
        match_intelligence=intelligence,
        timeline_events=canonical_timeline,
        evidence=intelligence.get("evidence"),
        freshness=canonical_match.get("freshness"),
    )
    sports_knowledge = build_sports_knowledge_snapshot(
        domain_model=domain_model,
        match_intelligence=intelligence,
        timeline_events=canonical_timeline,
        related_picks=related_picks,
        now_madrid=source_observed_at,
    )

    limitations: list[str] = []
    if not competition["available"]:
        limitations.append("Competición no confirmada.")
    if madrid_time["label"] == "Hora Madrid pendiente":
        limitations.append("Hora Madrid no confirmada.")
    if not event_summary["available"]:
        limitations.append("Sin eventos confirmados.")
    if not statistics["available"]:
        limitations.append("Sin estadísticas confirmadas.")
    if not lineups["confirmed"]:
        limitations.append("Alineación todavía no confirmada.")
    if not head_to_head["available"]:
        limitations.append("Sin enfrentamientos directos confirmados.")
    if not standings["available"]:
        limitations.append("Sin clasificación confirmada.")
    if not recent_form["available"]:
        limitations.append("Sin forma reciente confirmada para esta competición y temporada.")
    if lifecycle.get("is_stale"):
        limitations.append("La última lectura deportiva está desactualizada.")

    story = _story(match, lifecycle, score, event_summary)
    header_state = shell_state if shell_state in {"ready", "finished"} else "partial"
    score_state = (
        "finished"
        if lifecycle.get("is_finished")
        else "ready"
        if score.get("confirmed") or lifecycle.get("key") != "UNKNOWN"
        else "unknown"
    )
    timeline_state = "ready" if event_summary["available"] else "partial"
    stats_state = "ready" if statistics["available"] else "partial"

    components = {
        "MatchHeader": _component(
            header_state,
            "Identidad y contexto confirmados."
            if header_state in {"ready", "finished"}
            else "Se muestran los datos de identidad disponibles.",
            available=bool(match),
        ),
        "ScoreWidget": _component(
            score_state,
            "Marcador confirmado."
            if score.get("confirmed")
            else "El marcador no está disponible todavía.",
            available=True,
        ),
        "MatchStory": _component(
            shell_state,
            "Historia construida solo con el estado disponible.",
            available=True,
        ),
        "LineupsPanel": _component(
            "ready" if lineups["confirmed"] else "partial",
            lineups["message"],
            available=lineups["confirmed"],
        ),
        "Timeline": _component(
            timeline_state,
            "Cronología disponible."
            if event_summary["available"]
            else "No disponible todavía.",
            available=event_summary["available"],
        ),
        "StatsPanel": _component(
            stats_state,
            statistics["message"],
            available=statistics["available"],
        ),
        "HeadToHeadPanel": _component(
            "ready" if head_to_head["available"] else "partial",
            "Enfrentamientos directos confirmados."
            if head_to_head["available"]
            else "No hay enfrentamientos directos confirmados.",
            available=head_to_head["available"],
        ),
        "StandingsPanel": _component(
            "ready" if standings["available"] else "partial",
            "Clasificación confirmada."
            if standings["available"]
            else "No hay clasificación confirmada.",
            available=standings["available"],
        ),
        "SharkPanel": _component(
            "ready" if shark_context["available"] else "partial",
            shark_context["message"],
            available=shark_context["available"],
        ),
        "PickPanel": _component(
            "ready"
            if picks.get("decision_ready_count")
            else "partial"
            if picks.get("available")
            else "unknown",
            "Pick relacionado disponible con selección, mercado y cuota confirmados."
            if picks.get("decision_ready_count")
            else "Hay información de pick relacionada, pero faltan selección, mercado o cuota confirmados."
            if picks.get("available")
            else "No hay pick publicado para este partido.",
            available=picks.get("available"),
        ),
        "TelegramPanel": _component(
            "partial",
            "No disponible todavía.",
            available=False,
        ),
        "BankrollPanel": _component(
            "partial",
            "No disponible todavía.",
            available=False,
        ),
        "CompetitionPanel": _component(
            "ready" if competition["available"] else "partial",
            "Contexto de competición disponible."
            if competition["available"]
            else "Competición pendiente de confirmar.",
            available=competition["available"],
        ),
        "QuickActions": _component(
            "ready",
            "Acciones seguras de continuidad.",
            available=True,
        ),
    }

    freshness = _mapping(canonical_match.get("freshness"))
    intelligence_quality = _mapping(intelligence.get("quality"))
    intelligence_state = intelligence.get("certification_state") or canonical_match.get("data_quality")
    match_limitations = list(canonical_match.get("limitations") or [])
    missing_from_conclusions = sorted({
        _text(item)
        for conclusion in _mapping(intelligence.get("conclusions")).values()
        if isinstance(conclusion, Mapping)
        for item in (conclusion.get("missing_information") or [])
        if _text(item)
    })
    absent_information = sorted({
        item
        for item in (limitations + match_limitations + missing_from_conclusions)
        if _text(item)
    })
    risk_conclusion = _mapping(_mapping(intelligence.get("conclusions")).get("riesgo"))
    risk_value = _mapping(risk_conclusion.get("value"))
    risk_flags = _items(risk_value.get("flags"))
    risk_limitations = list(risk_conclusion.get("limitations") or [])
    if not risk_flags and not risk_limitations:
        risk_limitations = ["No hay riesgos deportivos confirmados con la evidencia actual."]

    transparency = {
        "summary": _transparency_block(
            source=canonical_match.get("source"),
            evidence_state=canonical_match.get("data_quality"),
            freshness=freshness,
            limitations=match_limitations,
        ),
        "status": _transparency_block(
            source=lifecycle.get("source") or canonical_match.get("source"),
            evidence_state=lifecycle.get("evidence_state"),
            freshness=freshness,
            limitations=match_limitations,
        ),
        "score": _transparency_block(
            source=canonical_match.get("source"),
            evidence_state="VERIFIED" if score.get("confirmed") else "INSUFFICIENT_DATA",
            freshness=freshness,
            limitations=[] if score.get("confirmed") else ["Marcador no confirmado."],
        ),
        "timeline": _transparency_block(
            source=event_summary.get("source"),
            evidence_state="VERIFIED" if event_summary.get("available") else "INSUFFICIENT_DATA",
            freshness={"state": "observed_snapshot" if event_summary.get("observed_at") else "unknown"},
            limitations=([] if event_summary.get("observed_at") else ["Hora de observaci\u00f3n no disponible."])
            if event_summary.get("available") else ["Sin eventos confirmados."],
        ),
        "intelligence": _transparency_block(
            source=canonical_match.get("source"),
            evidence_state=intelligence_state,
            freshness=freshness,
            confidence=intelligence_quality.get("quality_label") or intelligence_quality.get("numeric_confidence_score"),
            limitations=intelligence.get("limitations") or missing_from_conclusions,
        ),
        "picks": _transparency_block(
            source=",".join(
                sorted({
                    _text(item.get("source"))
                    for item in picks.get("items") or []
                    if _text(item.get("source"))
                })
            ),
            evidence_state=(
                "VERIFIED"
                if picks.get("decision_ready_count")
                else "PARTIALLY_VERIFIED"
                if picks.get("available")
                else "INSUFFICIENT_DATA"
            ),
            freshness={"state": "stored_pick"},
            limitations=(
                []
                if picks.get("decision_ready_count")
                else ["No hay selección, mercado y cuota confirmados en el mismo pick."]
                if picks.get("available")
                else ["No hay pick publicado para este partido."]
            ),
        ),
        "statistics": _transparency_block(
            source=statistics.get("source"),
            evidence_state="VERIFIED" if statistics.get("available") else "INSUFFICIENT_DATA",
            freshness=freshness,
            limitations=[] if statistics.get("available") else ["Sin estadísticas confirmadas."],
        ),
        "lineups": _transparency_block(
            source=lineups.get("source"),
            evidence_state="VERIFIED" if lineups.get("confirmed") else "INSUFFICIENT_DATA",
            freshness={"state": "fresh" if lineups.get("updated_at") else "unknown"},
            limitations=[] if lineups.get("confirmed") else ["Alineación todavía no confirmada."],
        ),
        "head_to_head": _transparency_block(
            source=head_to_head.get("source"),
            evidence_state="VERIFIED" if head_to_head.get("available") else "INSUFFICIENT_DATA",
            freshness={"state": "historical_final" if head_to_head.get("available") else "unknown"},
            limitations=[] if head_to_head.get("available") else ["Sin enfrentamientos directos confirmados."],
        ),
        "standings": _transparency_block(
            source=standings.get("source"),
            evidence_state=(
                "VERIFIED"
                if standings.get("context_eligible")
                else "PARTIALLY_VERIFIED"
                if standings.get("available")
                else "INSUFFICIENT_DATA"
            ),
            freshness={"state": standings.get("temporal_state") or "unknown"},
            limitations=(
                []
                if standings.get("context_eligible")
                else context_intelligence.get("limitations") or ["Sin clasificación confirmada."]
            ),
        ),
        "recent_form": _transparency_block(
            source=",".join(
                source
                for source in (
                    _mapping(recent_form.get("home")).get("source"),
                    _mapping(recent_form.get("away")).get("source"),
                )
                if source
            ),
            evidence_state=recent_form.get("state"),
            freshness={"state": "historical_final" if recent_form.get("available") else "unknown"},
            limitations=[
                item
                for item in context_intelligence.get("limitations") or []
                if "resultados finalizados" in item
            ],
        ),
        "context_intelligence": _transparency_block(
            source=",".join(context_intelligence.get("sources") or [])
            or context_intelligence.get("source"),
            evidence_state=context_intelligence.get("state"),
            freshness={"state": "observed_snapshot" if context_intelligence.get("available") else "unknown"},
            limitations=context_intelligence.get("limitations") or [],
        ),
        "data_quality": _transparency_block(
            source=canonical_match.get("source"),
            evidence_state=canonical_match.get("data_quality"),
            freshness=freshness,
            limitations=absent_information,
        ),
    }
    experience_blocks = [
        {"id": "summary", "label": "Resumen del partido", "available": True},
        {"id": "status", "label": "Estado actual", "available": lifecycle.get("key") != "UNKNOWN"},
        {"id": "score", "label": "Marcador", "available": score.get("confirmed")},
        {"id": "timeline", "label": "Cronología", "available": event_summary.get("available")},
        {"id": "intelligence", "label": "Inteligencia", "available": shark_context.get("available")},
        {"id": "picks", "label": "Pick relacionado", "available": picks.get("available")},
        {"id": "evidence", "label": "Evidencia", "available": bool(intelligence.get("evidence"))},
        {"id": "context", "label": "Contexto", "available": competition.get("available")},
        {"id": "teams", "label": "Equipos", "available": bool(teams.get("home") and teams.get("away"))},
        {"id": "competition", "label": "Competición", "available": competition.get("available")},
        {"id": "statistics", "label": "Estadísticas disponibles", "available": statistics.get("available")},
        {"id": "lineups", "label": "Alineaciones", "available": lineups.get("confirmed")},
        {"id": "head_to_head", "label": "Enfrentamientos directos", "available": head_to_head.get("available")},
        {"id": "standings", "label": "Clasificación", "available": standings.get("available")},
        {"id": "recent_form", "label": "Forma reciente", "available": recent_form.get("available")},
        {"id": "context_intelligence", "label": "Por qué importa", "available": context_intelligence.get("available")},
        {"id": "video", "label": "Vídeo autorizado", "available": bool(media.get("visible_count"))},
        {"id": "risks", "label": "Riesgos", "available": bool(risk_flags)},
        {"id": "data_quality", "label": "Calidad de datos", "available": True},
        {"id": "freshness", "label": "Frescura", "available": bool(freshness)},
        {"id": "missing", "label": "Información ausente", "available": bool(absent_information)},
    ]
    prepared_integrations = [
        {"name": "Team Center", "state": "Preparado", "contract": navigation.get("contract"), "write_authorized": False},
        {"name": "Competition Center", "state": "Preparado", "contract": navigation.get("contract"), "write_authorized": False},
        {"name": "Player Center", "state": "Conectado" if navigation.get("players") else "Preparado", "contract": navigation.get("contract"), "write_authorized": False},
        {"name": "Sports Graph", "state": "Preparado", "contract": _mapping(domain_model.get("sports_graph")).get("contract"), "write_authorized": False},
        {"name": "Sports Knowledge", "state": "Preparado", "contract": sports_knowledge.get("contract"), "write_authorized": False},
        {"name": "SHARK", "state": "Conectado", "contract": intelligence.get("contract"), "write_authorized": False},
        {"name": "Telegram", "state": "Solo lectura", "contract": telegram_readonly_contract.get("contract"), "write_authorized": False},
        {"name": "Video", "state": "Disponible" if media.get("visible_count") else "Bloqueado o no disponible", "contract": "NEMESIS-MEDIA-RIGHTS-GUARD-V1", "write_authorized": False},
    ]
    context = MatchContext(
        contract=MATCH_CENTER_CONTRACT,
        foundation=MATCH_CENTER_FOUNDATION,
        state=shell_state,
        match=match,
        lifecycle=lifecycle,
        competition=competition,
        teams=teams,
        score=score,
        madrid_time=madrid_time,
        favorite=bool(detail_data.get("favorite") or match.get("is_favorite")),
        picks=picks,
        event_summary=event_summary,
        statistics=statistics,
        lineups=lineups,
        head_to_head=head_to_head,
        standings=standings,
        recent_form=recent_form,
        context_intelligence=context_intelligence,
        summaries=summaries,
        media=media,
        odds=cached_match_odds(match, now=evaluation_time),
        facts=facts,
        intelligence=intelligence,
        shark_context=shark_context,
        navigation=navigation,
        story=story,
        live_story=live_story,
        domain_model=domain_model,
        sports_graph=_mapping(domain_model.get("sports_graph")),
        sports_knowledge=sports_knowledge,
        telegram_readonly_contract=telegram_readonly_contract,
        transparency=transparency,
        experience_blocks=experience_blocks,
        absent_information=absent_information,
        prepared_integrations=prepared_integrations,
        components=components,
        evidence={
            "source": _source_label(canonical_match.get("source") or match.get("source") or match.get("v935_source")),
            "updated_at": canonical_match.get("source_timestamp") or match.get("updated_at"),
            "certification_state": _evidence_label(canonical_match.get("data_quality") or ("PARTIAL" if limitations else "AVAILABLE")),
            "match_id": canonical_match.get("canonical_match_id") or match.get("id") or detail_data.get("id"),
        },
        limitations=limitations,
        diagnostics={
            "builder_database_queries": 0,
            "builder_database_writes": 0,
            "external_calls": 0,
            "single_snapshot": True,
            "match_intelligence_contract": intelligence.get("contract"),
            "match_intelligence_reused_by_shark": True,
            "pick_context_contract": picks.get("contract"),
            "pick_context_count": picks.get("count"),
            "pick_context_decision_ready_count": picks.get("decision_ready_count"),
            "pick_context_external_calls": picks.get("external_calls"),
            "pick_context_database_writes": picks.get("database_writes"),
            "pick_context_invented_fields": picks.get("invented_fields"),
            "sports_domain_model_contract": domain_model.get("contract"),
            "sports_graph_write_authorized": False,
            "sports_knowledge_contract": sports_knowledge.get("contract"),
            "sports_knowledge_single_domain_snapshot": _mapping(sports_knowledge.get("diagnostics")).get("single_domain_snapshot"),
            "sports_knowledge_database_writes": _mapping(sports_knowledge.get("diagnostics")).get("database_writes"),
            "sports_knowledge_external_calls": _mapping(sports_knowledge.get("diagnostics")).get("external_calls"),
            "head_to_head_external_calls": head_to_head.get("external_calls"),
            "standings_external_calls": standings.get("external_calls"),
            "recent_form_external_calls": recent_form.get("external_calls"),
            "match_context_intelligence_contract": context_intelligence.get("contract"),
            "match_context_intelligence_external_calls": context_intelligence.get("external_calls"),
            "match_context_intelligence_database_writes": context_intelligence.get("database_writes"),
            "match_context_intelligence_unsupported_claims": context_intelligence.get("unsupported_claims"),
            "statistics_snapshot_kind": statistics.get("snapshot_kind"),
            "telegram_readonly_contract": telegram_readonly_contract.get("contract"),
            "component_contracts": list(MATCH_CENTER_COMPONENTS),
            "canonical_states": list(CANONICAL_COMPONENT_STATES),
            "timeline_event_contract": event_summary.get("contract"),
            "lineups_contract": lineups.get("contract"),
            "lineup_players": lineups.get("player_count"),
            "factual_summary_contract": summaries.get("contract"),
            "media_visible": media.get("visible_count", 0),
            "match_center_2_transparency": True,
            "experience_blocks": [item["id"] for item in experience_blocks],
        },
    )
    from engines.match_field_availability import match_field_availability
    result = context.to_dict()
    result['field_availability'] = match_field_availability(result)
    return result
