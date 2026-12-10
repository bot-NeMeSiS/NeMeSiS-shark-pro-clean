#!/usr/bin/env python3
"""Stateless coordinator for the existing NeMeSiS Render Cron service.

The runner owns all production recurrence and keeps no local state:

1. Independent Sports, Odds and Telegram automation lanes.
2. Continuous Evolution tick on the persistent web service.
3. Data Vault backup only inside 04:30-06:30 Europe/Madrid each day.

The web service owns backup dedupe and persistent storage. The runner uses only
PUBLIC_BASE_URL, AUTOMATION_SECRET and the default-OFF cadence flag, emits one sanitized JSON
record, and never puts the secret in a URL or response payload.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# Direct script execution still resolves the same package as the web service.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from engines.automation_domains import production_endpoint
from engines.odds_provider_errors import KNOWN_ODDS_ERROR_CODES
from engines.provider_access_evidence import provider_stage_evidence
from engines.api_football_allocation_receipt import sanitize_allocation_receipt
from engines.api_football_odds_capture_receipt import sanitize_capture_outcomes
from engines.prediction_receipt_projection import sanitize_forecast_receipt_binding

RUNNER_NAME = "nemesis_master_tick"
SPORTS_ENDPOINT = production_endpoint('sports')
ODDS_ENDPOINT = production_endpoint('odds')
PROVIDER_LANE_TIMEOUT_SECONDS = 24
TELEGRAM_ENDPOINT = production_endpoint('delivery')
CONTINUOUS_EVOLUTION_ENDPOINT = production_endpoint('maintenance', 'evolution')
BACKUP_ENDPOINT = production_endpoint('maintenance')
HIGHLIGHTS_ENDPOINT = production_endpoint('media')
POSTMATCH_ENDPOINT = production_endpoint('postmatch')
READINESS_ENDPOINT = "/api/runtime-version?compact=1"
TELEGRAM_TIMEOUT_SECONDS = 45
CONTINUOUS_EVOLUTION_TIMEOUT_SECONDS = 90
BACKUP_TIMEOUT_SECONDS = 90
BACKUP_WINDOW_TIMEZONE = "Europe/Madrid"
BACKUP_WINDOW_START_MINUTE_MADRID = 4 * 60 + 30
BACKUP_WINDOW_END_MINUTE_MADRID = 6 * 60 + 30
POSTMATCH_TIMEOUT_SECONDS = 45
HIGHLIGHTS_TIMEOUT_SECONDS = 24
READINESS_TIMEOUT_SECONDS = 8
READINESS_ATTEMPTS = 6
READINESS_BACKOFF_SECONDS = 5
TRANSIENT_READINESS_HTTP = {502, 503, 504}
CONTINUOUS_VALID_RESULTS = {"RUN", "SKIPPED_NOT_DUE", "SKIPPED_ALREADY_RUNNING", "SKIPPED_PAUSED"}
BACKUP_VALID_RESULTS = {"PASS", "OK", "SKIPPED_ALREADY_DONE", "SKIPPED_ALREADY_RUNNING"}
ODDS_SKIP_REASONS = {"SUCCESS_CACHE", "PROVIDER_FAILURE_COOLDOWN"}
ODDS_CONTROLLED_DEFERRALS = {
    "TIME_BUDGET", "FREE_BUDGET", "FREE_FANOUT", "PROVIDER_FAILURE_COOLDOWN",
}
HIGHLIGHTS_SKIP_REASONS = {
    "already_synced_today",
    "scope_completed_with_gaps",
    "fresh_sync_window",
    "retry_cooldown",
    "provider_paused",
}
HIGHLIGHTS_ERROR_CODES = {
    "TIME_BUDGET", "REQUEST_BUDGET", "MEDIA_BUDGET", "ITEM_BUDGET", "PARTITION_BUDGET",
    "LEAGUE_RESPONSE_LIMIT", "SCOPED_COVERAGE_ONLY", "ENRICHMENT_PENDING", "NO_EVENT",
    "MALFORMED", "PROVIDER_ERROR", "RATE_LIMIT", "ACCESS_DENIED", "NETWORK", "STORAGE_UNAVAILABLE",
    "INTERNAL_ERROR", "IDENTITY_MISMATCH", "IDENTITY_CHANGED", "AMBIGUOUS_MATCH", "RETRY_COOLDOWN",
}


def now_labels() -> tuple[str, str]:
    utc_now = datetime.now(timezone.utc)
    madrid_now = utc_now.astimezone(ZoneInfo("Europe/Madrid"))
    return utc_now.isoformat(timespec="seconds"), madrid_now.isoformat(timespec="seconds")


def backup_due(utc_now: str) -> bool:
    """Allow attempts from 04:30 inclusive to 06:30 exclusive in Madrid.

    Production supplies aware UTC; naive inputs retain Python's host-local
    interpretation. The web service still dedupes the successful day.
    """
    try:
        current = datetime.fromisoformat(str(utc_now).replace("Z", "+00:00")).astimezone(ZoneInfo(BACKUP_WINDOW_TIMEZONE))
    except (TypeError, ValueError):
        return False
    minute = current.hour * 60 + current.minute
    return BACKUP_WINDOW_START_MINUTE_MADRID <= minute < BACKUP_WINDOW_END_MINUTE_MADRID


def print_event(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=True, sort_keys=True))


def validated_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value.strip())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("INVALID_PUBLIC_BASE_URL")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def safe_label(value: object, secret: str, fallback: str = "UNKNOWN") -> str:
    label = str(value or fallback).strip()[:120]
    if secret and secret in label:
        return "REDACTED"
    return label or fallback


def safe_count(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def safe_optional_count(value: object) -> int | None:
    """Keep missing measurements distinct from a measured zero."""
    if value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def safe_timestamp(value: object) -> str:
    """Accept only parseable operational timestamps; never log arbitrary text."""
    if not isinstance(value, str) or not value or len(value) > 48:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return ""
    return parsed.isoformat(timespec="seconds")


def safe_codes(values: object, allowed: set[str]) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value in allowed))[:8]


def backup_error_code(value: object, secret: str) -> str:
    """Reduce backup exceptions to a small non-sensitive operational code."""
    label = safe_label(value, secret, "").lower()
    if not label:
        return ""
    if "database or disk is full" in label or "backup_storage_insufficient" in label or "no space left" in label:
        return "STORAGE_CAPACITY"
    if "backup_snapshot_timeout" in label or "sqlite_interrupt" in label or "interrupted" in label:
        return "BACKUP_TIMEOUT"
    if "backup_temporary_" in label or "backup_manifest_cleanup_failed" in label:
        return "BACKUP_CLEANUP"
    if "locked" in label or "busy" in label:
        return "DATABASE_BUSY"
    if "permission" in label or "readonly" in label or "read-only" in label:
        return "STORAGE_PERMISSION"
    if "integrity" in label or "snapshot_unreadable" in label:
        return "BACKUP_VALIDATION"
    if "not found" in label or "no encontrada" in label or "database_missing" in label:
        return "DATABASE_MISSING"
    return "BACKUP_FAILED"


def _safe_forecast_receipt_binding(value, secret):
    binding = sanitize_forecast_receipt_binding(value)
    if binding is not None and secret and any(secret in field for field in binding.values()):
        return None
    return binding


def sanitized_sports_pipeline(payload: dict, secret: str) -> dict:
    raw = payload.get("sports_pipeline")
    if not isinstance(raw, dict):
        return {}
    history_read = None
    if "history_read" in raw:
        from engines.api_exploitation_engine import project_sports_history_read_state
        history_read = project_sports_history_read_state(raw["history_read"])
    raw_quota = raw.get("quota") if isinstance(raw.get("quota"), dict) else {}
    quota = {
        key: safe_count(raw_quota.get(key))
        for key in (
            "daily_limit",
            "daily_used",
            "daily_remaining",
            "minute_limit",
            "minute_remaining",
        )
        if raw_quota.get(key) is not None
    }
    capabilities = {}
    for raw_name, raw_value in list((raw.get("capabilities") or {}).items())[:20]:
        if not isinstance(raw_value, dict):
            continue
        name = safe_label(raw_name, secret, "unknown")
        if name == "REDACTED":
            continue
        capabilities[name] = {
            "requested": bool(raw_value.get("requested")),
            "received": safe_count(raw_value.get("received")),
            "persisted": safe_count(raw_value.get("persisted")),
        }
    raw_sample = raw.get("last_sample") if isinstance(raw.get("last_sample"), dict) else {}
    raw_job = raw.get("job_execution") if isinstance(raw.get("job_execution"), dict) else {}
    raw_deep = raw.get("deep_execution") if isinstance(raw.get("deep_execution"), dict) else {}
    raw_access = raw.get("provider_access") if isinstance(raw.get("provider_access"), dict) else {}
    raw_plan = raw.get("provider_plan_observation") if isinstance(raw.get("provider_plan_observation"), dict) else {}
    raw_quota_observation = raw.get("quota_observation") if isinstance(raw.get("quota_observation"), dict) else {}
    raw_quota_values = raw_quota_observation.get("values") if isinstance(raw_quota_observation.get("values"), dict) else {}
    raw_coverage = raw.get("coverage") if isinstance(raw.get("coverage"), dict) else {}
    raw_coverage_capabilities = raw_coverage.get("capabilities") if isinstance(raw_coverage.get("capabilities"), dict) else {}
    raw_freshness = raw.get("data_freshness") if isinstance(raw.get("data_freshness"), dict) else {}
    raw_current_sync = raw.get("current_sync") if isinstance(raw.get("current_sync"), dict) else {}
    raw_statistics = raw_current_sync.get("statistics_refresh") if isinstance(raw_current_sync.get("statistics_refresh"), dict) else {}
    raw_api_odds = raw_current_sync.get("api_football_odds_refresh")
    raw_api_odds = raw_api_odds if isinstance(raw_api_odds, dict) else {}
    fixture_ids = [
        safe_label(value, secret, "")
        for value in list(raw_sample.get("fixture_ids") or [])[:1]
    ]
    coverage = {}
    for raw_name, raw_value in list(raw_coverage_capabilities.items())[:20]:
        if not isinstance(raw_value, dict):
            continue
        name = safe_label(raw_name, secret, "unknown")
        if name == "REDACTED":
            continue
        coverage[name] = {
            "state": safe_label(raw_value.get("state"), secret),
            "requested": bool(raw_value.get("requested")),
            "received": safe_count(raw_value.get("received")),
            "persisted": safe_count(raw_value.get("persisted")),
            "received_scope": safe_label(raw_value.get("received_scope"), secret),
            "persisted_scope": safe_label(raw_value.get("persisted_scope"), secret),
            "observed_at": safe_label(raw_value.get("observed_at"), secret, ""),
            "reason": safe_label(raw_value.get("reason"), secret, ""),
            **({"receipt_binding": _safe_forecast_receipt_binding(raw_value.get("receipt_binding"), secret)
                if raw_coverage.get("source") == "CURRENT_DEEP_RUN"
                and raw_value.get("requested") is True
                and raw_value.get("received_scope") == "CURRENT_DEEP_RUN_RESPONSE" else None}
               if name == "predictions" else {}),
        }
    return {
        "status": safe_label(raw.get("status"), secret),
        **({"history_read": history_read} if "history_read" in raw else {}),
        "deep_status": safe_label(raw.get("deep_status"), secret),
        "deep_external_calls": safe_count(raw.get("deep_external_calls")),
        "provider_access_is_current": bool(raw.get("provider_access_is_current")),
        "provider_access_freshness": safe_label(raw.get("provider_access_freshness"), secret),
        "provider_authenticated": bool(raw.get("provider_authenticated")),
        "provider_plan": safe_label(raw.get("provider_plan"), secret, "INACCESSIBLE"),
        "quota": quota,
        "capabilities": capabilities,
        "last_sample": {
            "status": safe_label(raw_sample.get("status"), secret),
            "finished_at": safe_label(raw_sample.get("finished_at"), secret, ""),
            "external_calls": safe_count(raw_sample.get("external_calls")),
            "fixture_ids": [value for value in fixture_ids if value and value != "REDACTED"],
            "source": safe_label(raw_sample.get("source"), secret, "NONE"),
            "scope": safe_label(raw_sample.get("scope"), secret, "DEEP_ENRICHMENT"),
            "is_current_job": bool(raw_sample.get("is_current_job")),
            "freshness_state": safe_label(raw_sample.get("freshness_state"), secret),
        },
        "job_execution": {
            "state": safe_label(raw_job.get("state"), secret),
            "ok": raw_job.get("ok") if isinstance(raw_job.get("ok"), bool) else None,
            "started_at": safe_label(raw_job.get("started_at"), secret, ""),
            "finished_at": safe_label(raw_job.get("finished_at"), secret, ""),
            "trigger_type": safe_label(raw_job.get("trigger_type"), secret, ""),
            "external_calls": safe_count(raw_job.get("external_calls")),
            "processed": safe_count(raw_job.get("processed")),
            "scope": safe_label(raw_job.get("scope"), secret, "CURRENT_SPORTS_SYNC"),
        },
        "deep_execution": {
            "state": safe_label(raw_deep.get("state"), secret),
            "status": safe_label(raw_deep.get("status"), secret),
            "external_calls": safe_count(raw_deep.get("external_calls")),
            "scope": safe_label(raw_deep.get("scope"), secret, "CURRENT_SPORTS_SYNC"),
        },
        "provider_access": {
            "provider": safe_label(raw_access.get("provider"), secret, "API-Football"),
            "state": safe_label(raw_access.get("state"), secret, "NOT_CHECKED"),
            "configured": raw_access.get("configured") if isinstance(raw_access.get("configured"), bool) else None,
            "authenticated": raw_access.get("authenticated") if isinstance(raw_access.get("authenticated"), bool) else None,
            "checked_at": safe_label(raw_access.get("checked_at"), secret, ""),
            "source": safe_label(raw_access.get("source"), secret, "NONE"),
            "is_current": bool(raw_access.get("is_current")),
            "freshness": safe_label(raw_access.get("freshness"), secret),
        },
        "provider_plan_observation": {
            "state": safe_label(raw_plan.get("state"), secret),
            "value": (
                safe_label(raw_plan.get("value"), secret, "")
                if raw_plan.get("value") is not None
                else None
            ),
            "observed_at": safe_label(raw_plan.get("observed_at"), secret, ""),
            "source": safe_label(raw_plan.get("source"), secret, "NONE"),
        },
        "quota_observation": {
            "state": safe_label(raw_quota_observation.get("state"), secret),
            "values": {
                key: safe_count(raw_quota_values.get(key))
                for key in (
                    "daily_limit",
                    "daily_used",
                    "daily_remaining",
                    "minute_limit",
                    "minute_remaining",
                )
                if raw_quota_values.get(key) is not None
            },
            "observed_at": safe_label(raw_quota_observation.get("observed_at"), secret, ""),
            "source": safe_label(raw_quota_observation.get("source"), secret, "NONE"),
            "freshness": safe_label(raw_quota_observation.get("freshness"), secret),
        },
        "coverage": {
            "provider": safe_label(raw_coverage.get("provider"), secret, "API-Football"),
            "source": safe_label(raw_coverage.get("source"), secret, "NONE"),
            "observed_at": safe_label(raw_coverage.get("observed_at"), secret, ""),
            "capabilities": coverage,
        },
        "current_sync": {
            "source_scope": safe_label(raw_current_sync.get("source_scope"), secret, "MATCH_WINDOW_PRIMARY_FALLBACK"),
            "selected_source": safe_label(raw_current_sync.get("selected_source"), secret),
            "api_football_primary": {
                **provider_stage_evidence(raw_current_sync.get("api_football_primary")),
                "state": safe_label((raw_current_sync.get("api_football_primary") or {}).get("state"), secret),
                "used": bool((raw_current_sync.get("api_football_primary") or {}).get("used")),
                "data_contributed": bool((raw_current_sync.get("api_football_primary") or {}).get("data_contributed")),
                "cache_reused": bool((raw_current_sync.get("api_football_primary") or {}).get("cache_reused")),
                "reason_code": safe_label((raw_current_sync.get("api_football_primary") or {}).get("reason_code"), secret),
                "failure_class": safe_label((raw_current_sync.get("api_football_primary") or {}).get("failure_class"), secret, ""),
                "ok": (raw_current_sync.get("api_football_primary") or {}).get("ok") if isinstance((raw_current_sync.get("api_football_primary") or {}).get("ok"), bool) else None,
                "configured": (raw_current_sync.get("api_football_primary") or {}).get("configured") if isinstance((raw_current_sync.get("api_football_primary") or {}).get("configured"), bool) else None,
                "enabled": (raw_current_sync.get("api_football_primary") or {}).get("enabled") if isinstance((raw_current_sync.get("api_football_primary") or {}).get("enabled"), bool) else None,
                "external_calls": safe_count((raw_current_sync.get("api_football_primary") or {}).get("external_calls")),
                "fixtures_count": safe_count((raw_current_sync.get("api_football_primary") or {}).get("fixtures_count")),
                "error_present": bool((raw_current_sync.get("api_football_primary") or {}).get("error_present")),
            },
            "sportsdb_fallback": {
                "state": safe_label((raw_current_sync.get("sportsdb_fallback") or {}).get("state"), secret),
                "data_contributed": bool((raw_current_sync.get("sportsdb_fallback") or {}).get("data_contributed")),
                "reason_code": safe_label((raw_current_sync.get("sportsdb_fallback") or {}).get("reason_code"), secret),
                "ok": (raw_current_sync.get("sportsdb_fallback") or {}).get("ok") if isinstance((raw_current_sync.get("sportsdb_fallback") or {}).get("ok"), bool) else None,
                "used": bool((raw_current_sync.get("sportsdb_fallback") or {}).get("used")),
                "processed": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("processed")),
                "external_calls": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("external_calls")),
                "provider_identity_rows_reconciled": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("provider_identity_rows_reconciled")),
                "stale_reconciliation_candidates": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("stale_reconciliation_candidates")),
                "stale_reconciliation_observed": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("stale_reconciliation_observed")),
                "stale_reconciliation_resolved": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("stale_reconciliation_resolved")),
                "stale_reconciliation_remaining": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("stale_reconciliation_remaining")),
                "stale_reconciliation_missing": safe_count((raw_current_sync.get("sportsdb_fallback") or {}).get("stale_reconciliation_missing")),
                "error_present": bool((raw_current_sync.get("sportsdb_fallback") or {}).get("error_present")),
            },
            "live_refresh": {
                **provider_stage_evidence(raw_current_sync.get("live_refresh")),
                "state": safe_label((raw_current_sync.get("live_refresh") or {}).get("state"), secret),
                "reason_code": safe_label((raw_current_sync.get("live_refresh") or {}).get("reason_code"), secret),
                "ok": (raw_current_sync.get("live_refresh") or {}).get("ok") if isinstance((raw_current_sync.get("live_refresh") or {}).get("ok"), bool) else None,
                "external_calls": safe_count((raw_current_sync.get("live_refresh") or {}).get("external_calls")),
                "fixtures_count": safe_count((raw_current_sync.get("live_refresh") or {}).get("fixtures_count")),
                "error_present": bool((raw_current_sync.get("live_refresh") or {}).get("error_present")),
            },
            "api_football_odds_refresh": {
                "state": (raw_api_odds.get("state")
                          if type(raw_api_odds.get("state")) is str and raw_api_odds["state"] in {
                              "OK", "AVAILABLE", "NO_DATA", "NO_DUE_ODDS", "SKIPPED_NO_API_FOOTBALL_FIXTURE",
                              "TIME_BUDGET", "PROVIDER_FAILURE", "PROVIDER_FAILURE_BACKOFF", "PARTIAL",
                              "DAILY_BUDGET", "PACED", "DISABLED", "NOT_CONFIGURED", "OFFLINE_SAFE",
                              "LOCAL_STORAGE_UNAVAILABLE"} else "UNKNOWN"),
                "account_allocation": sanitize_allocation_receipt(
                    raw_api_odds.get("account_allocation")),
            },
            "statistics_refresh": {
                **provider_stage_evidence(raw_statistics),
                "account_allocation": sanitize_allocation_receipt(raw_statistics.get("account_allocation")),
                "state": safe_label(raw_statistics.get("state"), secret),
                "reason_code": safe_label(raw_statistics.get("reason_code"), secret),
                "budget_scope": safe_label(raw_statistics.get("budget_scope"), secret),
                "provider_quota_consulted": (
                    raw_statistics.get("provider_quota_consulted")
                    if isinstance(raw_statistics.get("provider_quota_consulted"), bool)
                    else None
                ),
                "transport": raw_statistics.get("transport") if raw_statistics.get("transport") in {"batch", "individual"} else "UNKNOWN",
                "data_contributed": bool(raw_statistics.get("data_contributed")),
                "error_present": bool(raw_statistics.get("error_present")),
                **{
                    key: raw_statistics.get(key) if isinstance(raw_statistics.get(key), bool) else None
                    for key in ("ok", "configured", "enabled")
                },
                **({"candidate_scan_performed": raw_statistics["candidate_scan_performed"]}
                   if isinstance(raw_statistics.get("candidate_scan_performed"), bool) else {}),
                **{
                    key: safe_count(raw_statistics.get(key))
                    for key in ("external_calls", "refreshed_fixtures", "fixtures_count", "stats_inserted",
                                "no_data_count", "failed_count")
                },
                **{
                    key: None if raw_statistics.get("candidate_scan_performed") is False
                         else safe_count(raw_statistics.get(key))
                    for key in ("eligible_count", "due_count")
                },
                **{
                    key: safe_count(raw_statistics.get(key))
                    for key in ("budget_limit", "budget_used", "budget_remaining", "required_calls")
                    if raw_statistics.get(key) is not None
                },
            },
            "odds_refresh": {
                "state": safe_label((raw_current_sync.get("odds_refresh") or {}).get("state"), secret),
                "reason_code": safe_label((raw_current_sync.get("odds_refresh") or {}).get("reason_code"), secret),
                "reason": ((raw_current_sync.get("odds_refresh") or {}).get("reason")
                           if (raw_current_sync.get("odds_refresh") or {}).get("reason") in ODDS_SKIP_REASONS else ""),
                "skipped": bool((raw_current_sync.get("odds_refresh") or {}).get("skipped")),
                "ok": (raw_current_sync.get("odds_refresh") or {}).get("ok") if isinstance((raw_current_sync.get("odds_refresh") or {}).get("ok"), bool) else None,
                "processed": safe_count((raw_current_sync.get("odds_refresh") or {}).get("processed")),
                "external_calls": safe_count((raw_current_sync.get("odds_refresh") or {}).get("external_calls")),
                "provider_observation_current": safe_count((raw_current_sync.get("odds_refresh") or {}).get("external_calls")) > 0,
                "provider_failure_backoff": bool((raw_current_sync.get("odds_refresh") or {}).get("provider_failure_backoff")),
                "retry_after": safe_timestamp((raw_current_sync.get("odds_refresh") or {}).get("retry_after")),
                "error_present": bool((raw_current_sync.get("odds_refresh") or {}).get("error_present")),
            },
            "highlights_refresh": {
                "state": safe_label((raw_current_sync.get("highlights_refresh") or {}).get("state"), secret),
                "reason": ((raw_current_sync.get("highlights_refresh") or {}).get("reason")
                           if (raw_current_sync.get("highlights_refresh") or {}).get("reason") in HIGHLIGHTS_SKIP_REASONS else ""),
                "ok": (raw_current_sync.get("highlights_refresh") or {}).get("ok") if isinstance((raw_current_sync.get("highlights_refresh") or {}).get("ok"), bool) else None,
                "skipped": bool((raw_current_sync.get("highlights_refresh") or {}).get("skipped")),
                "next_check_seconds": min(86400, safe_count((raw_current_sync.get("highlights_refresh") or {}).get("next_check_seconds"))),
                "error_codes": safe_codes((raw_current_sync.get("highlights_refresh") or {}).get("error_codes"), HIGHLIGHTS_ERROR_CODES),
                "last_attempt_error_codes": safe_codes((raw_current_sync.get("highlights_refresh") or {}).get("last_attempt_error_codes"), HIGHLIGHTS_ERROR_CODES),
                "highlights_found": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("highlights_found")),
                "linked_matches": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("linked_matches")),
                "external_calls": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("external_calls")),
                "persistent_cache_hits": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("persistent_cache_hits")),
                "profile_links_reused": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("profile_links_reused")),
                "v2_event_lookups": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("v2_event_lookups")),
                "v2_cache_hits": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("v2_cache_hits")),
                "v2_highlights_found": safe_count((raw_current_sync.get("highlights_refresh") or {}).get("v2_highlights_found")),
                "error_present": bool((raw_current_sync.get("highlights_refresh") or {}).get("error_present")),
            },
        },
        "data_freshness": {
            "state": safe_label(raw_freshness.get("state"), secret, "NOT_ESTABLISHED"),
            "entity_timestamps_evaluated": bool(raw_freshness.get("entity_timestamps_evaluated")),
            "scope": safe_label(raw_freshness.get("scope"), secret, "MATCH_ROWS_CANONICAL_PROVIDER_CLOCKS"),
            "total": safe_count(raw_freshness.get("total")),
            "fresh": safe_count(raw_freshness.get("fresh")),
            "observed": safe_count(raw_freshness.get("observed")),
            "stale": safe_count(raw_freshness.get("stale")),
            "not_established": safe_count(raw_freshness.get("not_established")),
            "reason": safe_label(raw_freshness.get("reason"), secret, ""),
            "stale_samples": [
                {
                    "fixture_id": safe_label(item.get("fixture_id"), secret, ""),
                    "home_team": safe_label(item.get("home_team"), secret, ""),
                    "away_team": safe_label(item.get("away_team"), secret, ""),
                    "competition": safe_label(item.get("competition"), secret, ""),
                    "provider": safe_label(item.get("provider"), secret, ""),
                    "provider_observed_at": safe_label(item.get("provider_observed_at"), secret, ""),
                    "freshness_seconds": safe_count(item.get("freshness_seconds")),
                    "stale_reason": safe_label(item.get("stale_reason"), secret, ""),
                    "status_canonical": safe_label(item.get("status_canonical"), secret, ""),
                }
                for item in list(raw_freshness.get("stale_samples") or [])[:5]
                if isinstance(item, dict)
            ],
        },
    }


def decode_json(body: bytes) -> dict | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace") or "{}")
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def request_error_result(prefix: str, started: float, error: str, http_status: int | None = None, http_error=None) -> dict:
    result = {
        f"{prefix}_http": http_status,
        f"{prefix}_status": "FAIL",
        f"{prefix}_result": error,
        f"{prefix}_duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
    }
    if http_error is not None:
        headers = getattr(http_error, "headers", None) or {}
        server = str(headers.get("Server", "")).lower()
        result["response_server"] = server if server in {"cloudflare", "gunicorn", "render"} else "OTHER"
        # Correlation metadata only; never print a response body or arbitrary headers.
        for header, field in (("CF-Ray", "edge_request_id"), ("Rndr-Id", "render_request_id")):
            value = str(headers.get(header, ""))
            if re.fullmatch(r"[A-Za-z0-9-]{8,80}", value):
                result[field] = value
    return result


def wait_for_web_ready(base_url: str) -> dict:
    """Wait briefly for the web service during an atomic Render deploy.

    This probe is read-only and carries no automation secret. Side-effecting
    ticks only start after the web service answers successfully, which avoids
    turning a normal deploy overlap into a failed cron run.
    """
    started = time.perf_counter()
    last_http = None
    last_result = "WEB_NOT_READY"
    for attempt in range(1, READINESS_ATTEMPTS + 1):
        request = urllib.request.Request(
            f"{base_url}{READINESS_ENDPOINT}",
            headers={
                "User-Agent": "NeMeSiS-SHARK-PRO-Master-Cron-Readiness/V1",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=READINESS_TIMEOUT_SECONDS) as response:
                http_status = int(response.status)
                if 200 <= http_status < 300:
                    return {
                        "readiness_status": "PASS",
                        "readiness_http": http_status,
                        "readiness_result": "WEB_READY",
                        "readiness_attempts": attempt,
                        "readiness_duration_ms": max(
                            0, round((time.perf_counter() - started) * 1000)
                        ),
                    }
                last_http = http_status
                last_result = f"HTTP_{http_status}"
                if http_status not in TRANSIENT_READINESS_HTTP:
                    break
        except urllib.error.HTTPError as exc:
            last_http = int(exc.code)
            last_result = f"HTTP_{last_http}"
            if last_http not in TRANSIENT_READINESS_HTTP:
                break
        except Exception as exc:
            reason = getattr(exc, "reason", None)
            is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
                reason, (TimeoutError, socket.timeout)
            )
            last_result = "TIMEOUT" if is_timeout else type(exc).__name__

        if attempt < READINESS_ATTEMPTS:
            time.sleep(READINESS_BACKOFF_SECONDS)

    return {
        "readiness_status": "FAIL",
        "readiness_http": last_http,
        "readiness_result": last_result,
        "readiness_attempts": READINESS_ATTEMPTS,
        "readiness_duration_ms": max(
            0, round((time.perf_counter() - started) * 1000)
        ),
    }


def telegram_tick(base_url: str, secret: str) -> dict:
    started = time.perf_counter()
    request = urllib.request.Request(
        f"{base_url}{TELEGRAM_ENDPOINT}",
        data=b"{}",
        headers={
            "User-Agent": "NeMeSiS-SHARK-PRO-Master-Cron/V1",
            "X-NeMeSiS-Cron-Runner": "render-cron",
            "X-Automation-Secret": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TELEGRAM_TIMEOUT_SECONDS) as response:
            http_status = int(response.status)
            payload = decode_json(response.read(30000))
            if payload is None:
                return request_error_result("telegram", started, "INVALID_JSON_RESPONSE", http_status)
            ok = (http_status == 200 and payload.get("ok") is True
                  and not payload.get("error") and not payload.get("errors")
                  and not payload.get("errors_count") and not safe_count(payload.get("failed")))
            result = safe_label(payload.get("status") or payload.get("result"), secret, "PASS" if ok else "FAIL")
            response = {
                "telegram_http": http_status,
                "telegram_status": "PASS" if ok else "FAIL",
                "telegram_result": result,
                "telegram_duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
            }
            pipeline = sanitized_sports_pipeline(payload, secret)
            if pipeline:
                response["sports_pipeline"] = pipeline
            return response
    except urllib.error.HTTPError as exc:
        return request_error_result("telegram", started, f"HTTP_{int(exc.code)}", int(exc.code), exc)
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout))
        return request_error_result("telegram", started, "TIMEOUT" if is_timeout else type(exc).__name__)


def provider_tick(base_url: str, secret: str, prefix: str, endpoint: str, *, cadence_profile=None) -> dict:
    """One POST only; provider deferrals are distinct from technical failure."""
    started = time.perf_counter()
    request = urllib.request.Request(
        f"{base_url}{endpoint}",
        data=(json.dumps({"cadence_profile": cadence_profile}).encode("utf-8")
              if cadence_profile is not None else b"{}"), method="POST",
        headers={"X-Automation-Secret": secret, "X-NeMeSiS-Cron-Runner": "render-cron",
                 "Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=PROVIDER_LANE_TIMEOUT_SECONDS) as response:
            http_status = int(response.status)
            payload = decode_json(response.read(30000))
        if payload is None:
            return request_error_result(prefix, started, "INVALID_JSON_RESPONSE", http_status)
        reason = safe_label(payload.get("status"), secret)
        technical = bool(payload.get("error") or payload.get("errors_count") or payload.get("technical_errors"))
        if http_status != 200 or technical or payload.get("ok") is not True:
            status = "FAIL"
        elif reason in {"PARTIAL", "TIME_BUDGET", "PARTIAL_PROVIDER_ERRORS"} or payload.get("controlled_deferrals"):
            status = "PARTIAL"
        else:
            status = "PASS"
        result = {f"{prefix}_http": http_status, f"{prefix}_status": status,
                f"{prefix}_result": reason, "processed": safe_count(payload.get("processed")),
                "external_calls": safe_count(payload.get("external_calls")),
                f"{prefix}_duration_ms": max(0, round((time.perf_counter()-started)*1000))}
        if prefix == "odds":
            skip_reason = payload.get("reason")
            result["odds_skip_reason"] = skip_reason if skip_reason in ODDS_SKIP_REASONS else ""
            result["odds_controlled_deferrals"] = [
                value for value in (payload.get("controlled_deferrals") or [])[:8]
                if isinstance(value, str) and value in ODDS_CONTROLLED_DEFERRALS
            ]
            result["odds_skipped"] = bool(payload.get("skipped"))
            result["odds_provider_failure_backoff"] = bool(payload.get("provider_failure_backoff"))
            result["odds_retry_after"] = safe_timestamp(payload.get("retry_after"))
            observation_current = payload.get("provider_observation_current") is True
            result["provider_observation_current"] = observation_current
            observation_provider = payload.get("provider_observation_provider")
            result["provider_observation_provider"] = (
                observation_provider
                if observation_provider in {"API_FOOTBALL", "THE_ODDS_API", "MULTIPLE"}
                else ""
            )
            current_code = payload.get("provider_error_code")
            current_type = payload.get("provider_error_type")
            previous_code = payload.get("last_provider_error_code")
            previous_type = payload.get("last_provider_error_type")
            # Older web deployments may still return a stored error in the
            # current fields while Odds is in cooldown. Keep it historical.
            if not observation_current:
                previous_code = previous_code or current_code
                previous_type = previous_type or current_type
            result["provider_error_is_current"] = observation_current and bool(current_code or current_type)
            result["provider_error_code"] = current_code if observation_current and current_code in KNOWN_ODDS_ERROR_CODES else ""
            result["provider_error_type"] = current_type if observation_current and current_type in {
                "HTTPError", "TimeoutError", "URLError", "CronTimeBudget", "JSONDecodeError", "UNKNOWN",
            } else "UNKNOWN" if observation_current and current_type else ""
            result["last_provider_error_code"] = previous_code if not observation_current and previous_code in KNOWN_ODDS_ERROR_CODES else ""
            result["last_provider_error_type"] = previous_type if not observation_current and previous_type in {
                "HTTPError", "TimeoutError", "URLError", "CronTimeBudget", "JSONDecodeError", "UNKNOWN",
            } else "UNKNOWN" if not observation_current and previous_type else ""
            tier = payload.get("credential_tier_selected")
            result["credential_tier_selected"] = tier if observation_current and tier in {"PAID", "FREE", "LEGACY"} else ""
            result["fallback_used"] = observation_current and payload.get("fallback_used") is True
            provider_http = payload.get("provider_http")
            result["provider_http"] = (
                safe_count(provider_http) if observation_current and provider_http is not None else None
            )
            # Keep provider-specific observations distinct. API-Football calls
            # must never make The Odds API quota or market counters look fresh.
            api_football_statuses = {
                "OK", "AVAILABLE", "NO_DATA", "NO_DUE_ODDS", "SKIPPED_NO_API_FOOTBALL_FIXTURE", "TIME_BUDGET",
                "PROVIDER_FAILURE", "PROVIDER_FAILURE_BACKOFF", "PARTIAL", "DAILY_BUDGET", "PACED", "DISABLED", "NOT_CONFIGURED", "UNKNOWN",
            }
            api_football_categories = {
                "AUTH_OR_ACCESS", "ACCESS_RESTRICTED", "ACCOUNT_SUSPENDED", "RATE_OR_QUOTA",
                "FREE_PLAN_RESTRICTED", "ENDPOINT_RESTRICTED", "SUBSCRIPTION_RESTRICTED",
                "NETWORK_OR_TIMEOUT", "PROVIDER_RESPONSE",
            }
            odds_api_statuses = {
                "OK", "PARTIAL", "UNFUNDED_NOT_CONFIGURED", "NO_DUE_JOBS", "PROVIDER_FAILURE",
                "PROVIDER_FAILURE_STOPPED_EARLY", "PARTIAL_PROVIDER_ERRORS", "CACHE_REUSED",
                "DAILY_BUDGET", "TIME_BUDGET", "DISABLED", "UNKNOWN",
            }
            api_status = payload.get("api_football_status")
            result["api_football_status"] = api_status if api_status in api_football_statuses else "UNKNOWN"
            local_scope = payload.get("api_football_budget_scope")
            if (result["api_football_status"], local_scope) not in {
                ("DAILY_BUDGET", "LOCAL_FEATURE_GUARD"),
                ("DAILY_BUDGET", "LOCAL_APPLICATION_GUARD"),
                ("PACED", "LOCAL_FEATURE_PACING"),
            }:
                local_scope = ""
            result["api_football_account_allocation"] = sanitize_allocation_receipt(payload.get("api_football_account_allocation"))
            result["api_football_budget_scope"] = local_scope
            for key in ("budget_limit", "budget_used", "budget_remaining"):
                value = payload.get("api_football_" + key)
                result["api_football_" + key] = (
                    value if local_scope and type(value) is int and value >= 0 else None
                )
            result["api_football_provider_quota_consulted"] = (
                False if local_scope and payload.get("api_football_provider_quota_consulted") is False else None
            )
            result["api_football_external_calls"] = safe_count(payload.get("api_football_external_calls"))
            api_http = payload.get("api_football_provider_http")
            result["api_football_provider_http"] = (
                safe_count(api_http) if type(api_http) is int and 100 <= api_http <= 599 else None
            )
            result["api_football_http_statuses"] = [
                safe_count(value) for value in (payload.get("api_football_http_statuses") or [])[:5]
                if type(value) is int and 100 <= value <= 599
            ]
            result["api_football_provider_observation_current"] = (
                payload.get("api_football_provider_observation_current") is True
            )
            scope = payload.get("api_football_observation_scope")
            result["api_football_observation_scope"] = scope if scope in {
                "CURRENT_CYCLE", "REUSED", "NOT_ESTABLISHED"} else "NOT_ESTABLISHED"
            result["api_football_provider_observed_at"] = safe_timestamp(payload.get("api_football_provider_observed_at"))
            for field in ("api_football_processed", "api_football_fixtures_count", "api_football_snapshots_inserted"):
                value = payload.get(field)
                result[field] = safe_count(value) if value is not None else None
            result["api_football_capture_outcomes"] = sanitize_capture_outcomes(payload.get("api_football_capture_outcomes"))
            result["api_football_failure_categories"] = [
                value for value in (payload.get("api_football_failure_categories") or [])[:5]
                if value in api_football_categories
            ]
            odds_api_status = payload.get("the_odds_api_status")
            result["the_odds_api_status"] = odds_api_status if odds_api_status in odds_api_statuses else "UNKNOWN"
            result["the_odds_api_external_calls"] = safe_count(payload.get("the_odds_api_external_calls"))
            odds_api_http = payload.get("the_odds_api_provider_http")
            result["the_odds_api_provider_http"] = (
                safe_count(odds_api_http) if type(odds_api_http) is int and 100 <= odds_api_http <= 599 else None
            )
            result["the_odds_api_funded"] = payload.get("the_odds_api_funded") is True
            remaining = payload.get("provider_requests_remaining")
            result["provider_requests_remaining"] = (
                safe_count(remaining) if observation_current and remaining is not None else None
            )
            # Surface the complete safe handoff from provider events to local
            # 1X2 snapshots. Missing values remain unknown (not zero), which is
            # especially important for CACHE_REUSED ticks.
            for field in (
                "odds_events_received",
                "odds_events_with_bookmakers",
                "odds_bookmakers_received",
                "odds_markets_received",
                "odds_events_with_h2h",
                "odds_snapshots_inserted",
                "odds_snapshots_updated",
                "odds_snapshots_skipped",
                "odds_snapshots_linked",
            ):
                value = payload.get(field)
                result[field] = safe_count(value) if value is not None else None
        if prefix == "sports":
            from engines.prediction_receipt_projection import project_detail_pair_ack
            archive_ack = project_detail_pair_ack(payload)
            if archive_ack is not None:
                cycle_id = archive_ack["cycle_id"]
                if cycle_id is not None and secret and secret in cycle_id:
                    archive_ack = {"saved": None, "state": "UNKNOWN", "cycle_id": None}
                result["sports_detail_archive"] = archive_ack
            from engines.live_minute_cadence import sanitize_cadence
            cadence = sanitize_cadence(payload.get("sports_cadence"))
            if cadence is not None:
                result["sports_cadence"] = cadence
            # Fixed operational codes only: never emit provider URLs or messages.
            stages = {"fixtures", "fallback", "live", "deep_enrichment", "grading"}
            reasons = {"ERROR", "TIME_BUDGET", "REQUEST_BUDGET", "DAILY_BUDGET",
                       "TICK_BUDGET", "SOURCE_COOLDOWN", "PROVIDER_UNAVAILABLE",
                       "PARTIAL_PROVIDER_ERRORS", "INVALID_RESPONSE", "AUTH_OR_ACCESS",
                       "RATE_OR_QUOTA", "NETWORK_OR_TIMEOUT", "LOCAL_DB_OR_SCHEMA",
                       "LOCAL_PRECALL_ERROR", "PROVIDER_ERROR", "CACHED_PROVIDER_ERROR",
                       "NOT_CONFIGURED", "DISABLED", "NOT_CONFIGURED_OR_DISABLED", "PROVIDER_PLAN_LIMIT"}
            diagnostics = []
            for value in (payload.get("technical_errors") or [])[:8]:
                label = str(value)
                stage, _, reason = label.partition("_")
                # deep_enrichment has an underscore in its canonical name.
                if label.startswith("deep_enrichment_"):
                    stage, reason = "deep_enrichment", label[len("deep_enrichment_"):]
                diagnostics.append({"stage": stage if stage in stages else "UNKNOWN",
                                    "reason": reason if reason in reasons else "UNCLASSIFIED"})
            result["sports_technical_errors"] = diagnostics
            result["sports_errors_count"] = safe_count(payload.get("errors_count"))
            result["sports_controlled_deferrals"] = [
                value for value in (payload.get("controlled_deferrals") or [])[:8]
                if isinstance(value, str) and value in reasons]
            pipeline = sanitized_sports_pipeline(payload, secret)
            if pipeline:
                result["sports_pipeline"] = pipeline
        return result
    except urllib.error.HTTPError as exc:
        return request_error_result(prefix, started, f"HTTP_{exc.code}", int(exc.code), exc)
    except Exception as exc:
        return request_error_result(prefix, started, type(exc).__name__)


def live_minute_ticks_enabled() -> bool:
    # Default OFF; no schedule or environment is changed by this code.
    return os.environ.get("LIVE_MINUTE_TICKS_ENABLED") == "1"


def sports_tick(base_url: str, secret: str) -> dict:
    if live_minute_ticks_enabled():
        return provider_tick(base_url, secret, "sports", SPORTS_ENDPOINT,
                             cadence_profile="minute_v1")
    return provider_tick(base_url, secret, "sports", SPORTS_ENDPOINT)


def odds_tick(base_url: str, secret: str) -> dict:
    return provider_tick(base_url, secret, "odds", ODDS_ENDPOINT)


def highlights_tick(base_url: str, secret: str) -> dict:
    """Run media enrichment independently so a slow provider cannot kill sports/Telegram."""
    from engines.sportsdb_pause_engine import sportsdb_paused
    if sportsdb_paused():
        return {"highlights_http": None, "highlights_status": "PASS",
                "highlights_result": "provider_paused", "skipped": True,
                "external_calls": 0, "highlights_found": 0, "linked_matches": 0,
                "highlights_duration_ms": 0}
    started = time.perf_counter()
    query = urllib.parse.urlencode({
        "days_back": 7,
        "limit": 250,
        "runner": "render_cron_master",
    })
    request = urllib.request.Request(
        f"{base_url}{HIGHLIGHTS_ENDPOINT}?{query}",
        data=b"{}",
        headers={
            "User-Agent": "NeMeSiS-SHARK-PRO-Master-Highlights/V1",
            "X-NeMeSiS-Cron-Runner": "render-cron",
            "X-Automation-Secret": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HIGHLIGHTS_TIMEOUT_SECONDS) as response:
            http_status = int(response.status)
            payload = decode_json(response.read(30000))
            if payload is None:
                return request_error_result("highlights", started, "INVALID_JSON_RESPONSE", http_status)
            result = payload.get("highlights_sync") if isinstance(payload, dict) else None
            if not isinstance(result, dict):
                return request_error_result("highlights", started, "INVALID_RESPONSE", http_status)
            reason = safe_label(result.get("reason") or result.get("status"), secret, "UNKNOWN")
            skipped = bool(result.get("skipped"))
            errors_present = bool(result.get("error") or result.get("errors"))
            last = result.get("last") if isinstance(result.get("last"), dict) else {}
            if skipped:
                status = "PASS" if reason in {"fresh_sync_window", "already_synced_today", "provider_paused"} else "PARTIAL"
            elif result.get("ok") is True and not errors_present:
                status = "PASS"
            elif str(result.get("status") or "").upper() == "PARTIAL":
                status = "PARTIAL"
            else:
                status = "FAIL"
            return {
                "highlights_http": http_status,
                "highlights_status": status,
                "highlights_result": reason,
                "skipped": skipped,
                "retry_after_seconds": (
                    safe_count(result.get("next_check_seconds"))
                    if type(result.get("next_check_seconds")) is int
                    and 0 <= result.get("next_check_seconds") <= 86400
                    else 0
                ),
                "error_codes": safe_codes(result.get("errors"), HIGHLIGHTS_ERROR_CODES),
                "last_attempt_error_codes": safe_codes(last.get("errors"), HIGHLIGHTS_ERROR_CODES),
                "external_calls": safe_count(result.get("external_calls")),
                "persistent_cache_hits": safe_count(result.get("persistent_cache_hits")),
                "profile_links_reused": safe_count(result.get("profile_links_reused")),
                "associations_reconciled": safe_count(result.get("associations_reconciled")),
                "v2_event_lookups": safe_count(result.get("v2_event_lookups")),
                "v2_cache_hits": safe_count(result.get("v2_cache_hits")),
                "v2_highlights_found": safe_count(result.get("v2_highlights_found")),
                "highlights_found": safe_count(result.get("highlights_found")),
                "linked_matches": safe_count(result.get("linked_matches")),
                "highlights_duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
            }
    except urllib.error.HTTPError as exc:
        return request_error_result("highlights", started, f"HTTP_{int(exc.code)}", int(exc.code))
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout))
        return request_error_result("highlights", started, "TIMEOUT" if is_timeout else type(exc).__name__)


def compact_native_workforce(value: object, secret: str) -> dict | None:
    """Only bounded execution facts may leave the private review store."""
    if not isinstance(value, dict):
        return None
    results = {"PASS", "PARTIAL", "SKIPPED_NOT_DUE", "SKIPPED_ALREADY_RUNNING",
               "SKIPPED_PAUSED", "STALE_LOCK", "LOCK_UNVERIFIED"}
    outcomes = {"PASS", "FAIL", "UNKNOWN"}

    def identifier(raw):
        if not isinstance(raw, str) or (secret and secret in raw):
            return None
        return raw if re.fullmatch(r"NWR-[a-f0-9]{16}", raw) else None

    def bounded_count(raw, maximum):
        return raw if type(raw) is int and 0 <= raw <= maximum else None

    result = value.get("result")
    outcome = value.get("outcome")
    return {
        "result": result if isinstance(result, str) and result in results else "UNKNOWN",
        "receipt_id": identifier(value.get("receipt_id")),
        "run_id": identifier(value.get("run_id")),
        "review_kind": "STATIC_PARTIAL" if value.get("review_kind") == "STATIC_PARTIAL" else "UNVERIFIED",
        "outcome": outcome if isinstance(outcome, str) and outcome in outcomes else "UNKNOWN",
        "executed_count": bounded_count(value.get("executed_count"), 22),
        "expected_count": bounded_count(value.get("expected_count"), 22),
        "duration_ms": bounded_count(value.get("duration_ms"), 90000),
        "next_expected_run": safe_timestamp(value.get("next_expected_run")) or None,
        "business_execution_certified": False,
        "production_certified": False,
    }


def continuous_evolution_tick(base_url: str, secret: str) -> dict:
    started = time.perf_counter()
    request = urllib.request.Request(
        f"{base_url}{CONTINUOUS_EVOLUTION_ENDPOINT}",
        data=b"{}",
        headers={
            "User-Agent": "NeMeSiS-SHARK-PRO-Master-Cron/V1",
            "X-NeMeSiS-Cron-Runner": "render-cron",
            "X-Automation-Secret": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=CONTINUOUS_EVOLUTION_TIMEOUT_SECONDS) as response:
            http_status = int(response.status)
            payload = decode_json(response.read(30000))
            if payload is None:
                return request_error_result("continuous", started, "INVALID_JSON_RESPONSE", http_status)
            upstream_result = safe_label(payload.get("result") or payload.get("status"), secret)
            result = "RUN" if upstream_result == "PASS" else upstream_result
            ok = http_status == 200 and payload.get("ok") is not False and result in CONTINUOUS_VALID_RESULTS
            native = compact_native_workforce(payload.get("native_workforce"), secret)
            return {
                "continuous_http": http_status,
                "continuous_status": "PASS" if ok else "FAIL",
                "continuous_result": result,
                "continuous_duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
                **({"native_workforce": native} if native is not None else {}),
            }
    except urllib.error.HTTPError as exc:
        return request_error_result("continuous", started, f"HTTP_{int(exc.code)}", int(exc.code))
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout))
        return request_error_result("continuous", started, "TIMEOUT" if is_timeout else type(exc).__name__)


def backup_snapshot_diagnostics(payload: dict, secret: str) -> dict:
    """Project only terminal SNAPSHOT timing/counters from the engine response."""
    stages = payload.get("diagnostic_stages")
    if not isinstance(stages, list):
        return {}
    result = {}
    number_fields = ("callbacks", "sqlite_ok", "sqlite_done", "sqlite_busy", "sqlite_locked",
                     "sqlite_other", "remaining_increases", "first_remaining_pages",
                     "last_remaining_pages", "total_pages")
    for item in stages[-32:]:
        if not isinstance(item, dict) or item.get("stage") != "SNAPSHOT":
            continue
        terminal = item.get("status")
        if type(terminal) is not str or terminal not in {"finished", "failed"}:
            continue
        # Replace the complete prior candidate, rather than mixing two events.
        result = {}
        duration = item.get("duration_ms")
        if type(duration) is int and 0 <= duration <= (1 << 63) - 1:
            result["backup_snapshot_duration_ms"] = duration
        status = safe_label(item.get("status"), secret, "")
        if status in {"finished", "failed"}:
            result["backup_snapshot_stage_status"] = status
        raw = item.get("snapshot_progress")
        if not isinstance(raw, dict):
            continue
        progress = {}
        for key in number_fields:
            value = raw.get(key)
            if type(value) is int and 0 <= value <= (1 << 63) - 1:
                progress[key] = value
        for key in ("source_wal", "wal_snapshot_pinned_for_copy"):
            if type(raw.get(key)) is bool:
                progress[key] = raw[key]
        for key, allowed in (
            ("last_status", {"UNOBSERVED", "SQLITE_OK", "SQLITE_DONE", "SQLITE_BUSY", "SQLITE_LOCKED", "OTHER"}),
            ("pin_fallback", {"NONE", "BUSY", "LOCKED", "JOURNAL_CHANGED"}),
        ):
            value = safe_label(raw.get(key), secret, "")
            if value in allowed:
                progress[key] = value
        if progress:
            result["backup_snapshot_progress"] = progress
    return result


def backup_tick(base_url: str, secret: str) -> dict:
    started = time.perf_counter()
    request = urllib.request.Request(
        f"{base_url}{BACKUP_ENDPOINT}",
        data=b"{}",
        headers={
            "User-Agent": "NeMeSiS-SHARK-PRO-Master-Cron/V1",
            "X-NeMeSiS-Cron-Runner": "render-cron",
            "X-Automation-Secret": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=BACKUP_TIMEOUT_SECONDS) as response:
            http_status = int(response.status)
            payload = decode_json(response.read(30000))
            if payload is None:
                return request_error_result("backup", started, "INVALID_JSON_RESPONSE", http_status)
            # The current Web writer omits status on a newly published copy.
            # That legacy shape is accepted only with explicit boolean receipts.
            candidate = payload.get("status", payload.get("result"))
            result = safe_label(candidate, secret, "PASS" if payload.get("ok") is True else "FAIL")
            label_valid = ("status" not in payload and "result" not in payload) or (
                isinstance(candidate, str) and bool(candidate.strip()))
            created = payload.get("backup_created")
            ok = (http_status == 200 and payload.get("ok") is True
                  and type(created) is bool and label_valid and result in BACKUP_VALID_RESULTS
                  and (created is True if result in {"PASS", "OK"} else created is False))
            receipt_status = ("PARTIAL" if ok and result == "SKIPPED_ALREADY_RUNNING"
                              else "PASS" if ok else "FAIL")
            storage = payload.get("storage") if isinstance(payload.get("storage"), dict) else {}
            recovery = storage.get("temporary_recovery") if isinstance(storage.get("temporary_recovery"), dict) else {}
            compact = storage.get("compact_candidate") if isinstance(storage.get("compact_candidate"), dict) else {}
            stage = safe_label(payload.get("failure_stage"), secret, "")
            allowed_stages = {"PREPARATION", "RECOVERY", "CAPACITY", "SNAPSHOT", "INTEGRITY",
                              "METADATA", "HASH", "MANIFEST", "PUBLICATION", "RETENTION", "CLEANUP", "LOCK_RELEASE"}
            result_payload = {
                "backup_http": http_status,
                "backup_status": receipt_status,
                "backup_result": result,
                "backup_created": created if type(created) is bool else None,
                "backup_error_code": backup_error_code(payload.get("error"), secret),
                "backup_failure_stage": stage if stage in allowed_stages else "",
                "backup_temporary_recovered_count": safe_count(recovery.get("recovered_count")),
                "backup_temporary_recovered_bytes": safe_count(recovery.get("recovered_bytes")),
                "backup_temporary_skipped_count": safe_count(recovery.get("skipped_count")),
                "backup_temporary_failed_count": safe_count(recovery.get("failed_count")),
                "backup_temporary_cleanup_ok": storage.get("temporary_cleanup_ok") if isinstance(storage.get("temporary_cleanup_ok"), bool) else None,
                "backup_storage_required_bytes": safe_count(storage.get("required_bytes")),
                "backup_storage_free_before": safe_count(storage.get("free_before")),
                "backup_storage_free_after": safe_count(storage.get("free_after")),
                "backup_storage_removed_count": len(storage.get("removed") or []) if isinstance(storage.get("removed"), list) else 0,
                "backup_duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
            }
            result_payload.update(backup_snapshot_diagnostics(payload, secret))
            # Preserve the compact-copy preflight decision in safe operational
            # telemetry. It explains CAPACITY failures without exposing paths,
            # database contents, or provider credentials.
            compact_reason = compact.get("reason_code")
            if not isinstance(compact_reason, str):
                compact_reason = ""
            compact_states = {"READY", "NO_REUSABLE_PAGES", "INSUFFICIENT_SPACE", "CAPACITY_CHECK_FAILED"}
            result_payload["backup_compact_candidate_state"] = (
                compact_reason if compact_reason in compact_states
                else "READY" if compact.get("ok") is True
                else "REJECTED" if compact
                else "NOT_NEEDED"
            )
            if compact:
                result_payload.update({
                    "backup_compact_snapshot_bytes": safe_optional_count(compact.get("compact_snapshot_bytes")),
                    "backup_compact_reusable_page_bytes": safe_optional_count(compact.get("reusable_page_bytes")),
                    "backup_compact_required_bytes": safe_optional_count(compact.get("required_bytes")),
                    "backup_compact_free_bytes": safe_optional_count(compact.get("free_bytes")),
                })
            return result_payload
    except urllib.error.HTTPError as exc:
        return request_error_result("backup", started, f"HTTP_{int(exc.code)}", int(exc.code))
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout))
        return request_error_result("backup", started, "TIMEOUT" if is_timeout else type(exc).__name__)


def postmatch_tick(base_url: str, secret: str) -> dict:
    """A 200 only confirms transport; inspect the domain result independently."""
    started = time.perf_counter()
    try:
        req = urllib.request.Request(base_url + POSTMATCH_ENDPOINT, data=b'{}',
            headers={'X-Automation-Secret': secret, 'Accept': 'application/json',
                     'User-Agent': 'NeMeSiS-Master-Postmatch/1.0'}, method='POST')
        with urllib.request.urlopen(req, timeout=POSTMATCH_TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise ValueError('INVALID_RESPONSE')
            raw = response.read(64001)
            if len(raw) > 64000:
                raise ValueError('INVALID_RESPONSE')
            data = json.loads(raw.decode('utf-8'))
        label = data.get('result') if isinstance(data, dict) else None
        valid = {'SKIPPED_DISABLED','IDLE','COMPLETE','PARTIAL','FAIL','STORAGE_UNAVAILABLE'}
        label = label if label in valid else 'INVALID_RESPONSE'
        if label == 'PARTIAL':
            jobs = data.get('jobs')
            controlled = isinstance(jobs, list) and bool(jobs) and all(
                isinstance(job, dict)
                and job.get('state') in {'COMPLETE', 'RETRY', 'PARTIAL'}
                and job.get('reason') in {'COMPLETE', 'DAILY_BUDGET', 'TICK_BUDGET', 'SOURCE_COOLDOWN'}
                for job in jobs
            )
        status = 'PASS' if data.get('ok') is True and label in {'SKIPPED_DISABLED','IDLE','COMPLETE'} else 'PARTIAL' if data.get('ok') is True and label == 'PARTIAL' and controlled else 'FAIL'
        # Recompute from closed reasons. A successful empty response or rights
        # review is not a provider/execution failure; queued retries stay visible.
        if label == 'PARTIAL' and isinstance(data.get('jobs'), list) and data['jobs']:
            from engines.automation_outcome import postmatch_outcome
            status = postmatch_outcome(data['jobs']) if data.get('ok') is True else 'FAIL'
        result = {'postmatch_status': status, 'postmatch_result': label,
                  'processed': safe_count(data.get('processed')), 'external_calls': safe_count(data.get('external_calls')),
                  'duration_ms': max(0, round((time.perf_counter() - started) * 1000))}
        result.update(postmatch_payload_details(data))
        return result
    except urllib.error.HTTPError as exc:
        result = request_error_result('postmatch', started, f'HTTP_{int(exc.code)}', int(exc.code), exc)
        result.update(postmatch_http_error_details(exc))
        result['duration_ms'] = result.pop('postmatch_duration_ms')
        return result
    except Exception as exc:
        reason = getattr(exc, 'reason', None)
        is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
            reason, (TimeoutError, socket.timeout)
        )
        return {
            'postmatch_http': None,
            'postmatch_status': 'FAIL',
            'postmatch_result': 'TIMEOUT' if is_timeout else type(exc).__name__,
            'duration_ms': max(0, round((time.perf_counter() - started) * 1000)),
        }


def postmatch_http_error_details(http_error) -> dict:
    """Extract only closed Postmatch diagnostics from a bounded HTTP error body."""
    limit = 8192
    try:
        body = http_error.read(limit + 1)
    except Exception:
        return {}
    if not isinstance(body, bytes) or len(body) > limit:
        return {}
    payload = decode_json(body)
    if not isinstance(payload, dict):
        return {}

    return postmatch_payload_details(payload)


def postmatch_payload_details(payload: dict) -> dict:
    """Project safe, closed Postmatch diagnostics from a response payload."""
    result = {}
    domain_result = payload.get('result')
    if isinstance(domain_result, str) and domain_result in {'IDLE', 'COMPLETE', 'PARTIAL', 'FAIL', 'STORAGE_UNAVAILABLE', 'SKIPPED_DISABLED'}:
        result['postmatch_domain_result'] = domain_result
    stage = payload.get('failure_stage')
    if isinstance(stage, str) and stage in {'INITIALIZE', 'DISCOVER', 'RECONCILE', 'PROCESS'}:
        result['postmatch_failure_stage'] = stage
    storage_code = payload.get('storage_code')
    if isinstance(storage_code, str) and re.fullmatch(r'SQLITE_[A-Z0-9_]{1,48}', storage_code):
        result['postmatch_storage_code'] = storage_code
    for source_key, target_key in (
        ('processed', 'postmatch_processed'),
        ('external_calls', 'postmatch_external_calls'),
        ('pending_jobs', 'postmatch_pending_jobs'),
    ):
        value = payload.get(source_key)
        if type(value) is int and 0 <= value <= 1000000:
            result[target_key] = value

    allowed_reasons = {
        'ACCESS_DENIED', 'RATE_LIMIT', 'NETWORK', 'MALFORMED', 'REDIRECT_BLOCKED',
        'MISSING_KEY', 'INVALID_STATISTIC', 'CONFLICTING_STATISTICS',
        'INCONSISTENT_STATISTICS', 'INVALID_VIDEO_URL', 'INTERNAL_ERROR',
        'STORAGE_UNAVAILABLE', 'DAILY_BUDGET', 'TICK_BUDGET', 'SOURCE_COOLDOWN',
        'SOURCE_DISABLED', 'SOURCE_NOT_ALLOWED', 'MISSING_PROVIDER_ID',
        'AMBIGUOUS_MATCH', 'IDENTITY_MISMATCH', 'SOURCE_NOT_FINAL', 'NOT_FINAL',
        'NO_APPROVED_SOURCE', 'NO_EVENT', 'NO_VIDEO', 'NO_STATISTICS',
        'NO_POSTMATCH_DETAILS', 'PARTIAL_COVERAGE', 'CONFLICT',
        'UNSUPPORTED_STATISTICS', 'EMPTY_STATISTIC_VALUES', 'VIDEO_LOOKUP_UNAVAILABLE',
        'HIGHLIGHT_RESPONSE_LIMIT', 'AMBIGUOUS_VIDEO', 'RIGHTS_REVIEW',
        'PAUSED_OR_RECLAIMED', 'IDENTITY_CHANGED', 'ARCHIVE_BUDGET', 'MEDIA_PENDING',
    }
    allowed_providers = {'api_football', 'thesportsdb', 'unknown'}
    allowed_endpoints = {
        'fixtures', 'fixtures/statistics', 'fixtures/events', 'fixtures/lineups',
        'lookupevent.php', 'eventsday.php', 'lookupeventstats.php', 'eventshighlights.php',
        'lookuplineup.php', 'lookuptimeline.php', 'unknown',
    }
    allowed_stages = {
        'TRANSPORT', 'JSON_DECODE', 'RESPONSE_ROOT_SHAPE', 'PROVIDER_ERROR',
        'RESPONSE_FIELD_MISSING', 'RESPONSE_FIELD_SHAPE', 'STATISTICS_RESPONSE_SHAPE',
        'STATISTICS_ROW_SHAPE',
    }
    reasons = set()
    source_failures = []
    jobs = payload.get('jobs')
    if isinstance(jobs, list):
        for job in jobs[:2]:
            if not isinstance(job, dict):
                continue
            reason = job.get('reason')
            if isinstance(reason, str) and reason in allowed_reasons:
                reasons.add(reason)
            errors = job.get('technical_errors')
            if isinstance(errors, list):
                reasons.update(error for error in errors[:12]
                               if isinstance(error, str) and error in allowed_reasons)
            diagnostics = job.get('diagnostics')
            failures = diagnostics.get('source_failures') if isinstance(diagnostics, dict) else None
            if isinstance(failures, list):
                for failure in failures[:6 - len(source_failures)]:
                    if not isinstance(failure, dict):
                        continue
                    provider = failure.get('provider')
                    endpoint = failure.get('endpoint')
                    stage = failure.get('stage')
                    reason = failure.get('reason')
                    if (isinstance(provider, str) and provider in allowed_providers
                            and isinstance(endpoint, str) and endpoint in allowed_endpoints
                            and isinstance(stage, str) and stage in allowed_stages
                            and isinstance(reason, str) and reason in allowed_reasons):
                        source_failures.append({
                            'provider': provider,
                            'endpoint': endpoint,
                            'stage': stage,
                            'reason': reason,
                        })
    if reasons:
        result['postmatch_failure_reasons'] = sorted(reasons)
    if source_failures:
        result['postmatch_source_failures'] = source_failures
    return result


def skipped_backup() -> dict:
    return {
        "backup_http": None,
        "backup_status": "PASS",
        "backup_result": "SKIPPED_NOT_DUE",
        "backup_created": False,
        "backup_duration_ms": 0,
    }


def overall_status(telegram: dict, continuous: dict, backup: dict) -> str:
    successful = sum(
        item.get(key) == "PASS"
        for item, key in ((telegram, "telegram_status"), (continuous, "continuous_status"))
    )
    base = "PASS" if successful == 2 else "PARTIAL" if successful == 1 else "FAIL"
    if backup.get("backup_status") in {"FAIL", "PARTIAL"} and base == "PASS":
        return "PARTIAL"
    return base


def exit_code_for_overall(status: str) -> int:
    """Render should fail the process only for a technical FAIL, not controlled PARTIAL work."""
    return 2 if str(status or "").upper() == "FAIL" else 0


def isolated_tick(call, prefix: str, base_url: str, secret: str) -> dict:
    started = time.perf_counter()
    try:
        result = call(base_url, secret)
        if not isinstance(result, dict):
            return request_error_result(prefix, started, "INVALID_RESPONSE")
        if result.get(f"{prefix}_http") in TRANSIENT_READINESS_HTTP:
            # POST effects are uncertain. Recover readiness for the next lane;
            # never replay a delivery or provider mutation after a gateway error.
            result["web_recovery"] = wait_for_web_ready(base_url)
        return result
    except Exception as exc:
        return request_error_result(prefix, started, type(exc).__name__)


def readiness_guarded_tick(call, prefix: str, base_url: str, secret: str) -> dict:
    """Probe the public gateway before a new side-effecting lane.

    A slow preceding lane can leave Render's public gateway transiently unavailable
    even while the instance health probe is green. Wait on a read-only readiness GET
    before starting the next POST. Never replay a POST after an uncertain response.
    """
    started = time.perf_counter()
    readiness = wait_for_web_ready(base_url)
    if readiness.get("readiness_status") != "PASS":
        result = request_error_result(
            prefix,
            started,
            safe_label(readiness.get("readiness_result"), secret, "WEB_NOT_READY"),
            readiness.get("readiness_http"),
        )
        result["preflight_readiness"] = readiness
        return result
    result = isolated_tick(call, prefix, base_url, secret)
    result["preflight_readiness"] = readiness
    return result


def readiness_failure(readiness: dict, utc_now: str, madrid_now: str) -> dict:
    reason = safe_label(readiness.get("readiness_result"), "", "WEB_NOT_READY")
    return {
        "runner": RUNNER_NAME,
        "web_readiness": readiness,
        "sports_status": "NOT_EXECUTED",
        "odds_status": "NOT_EXECUTED",
        "telegram_status": "NOT_EXECUTED",
        "continuous_evolution_status": "NOT_EXECUTED",
        "highlights_status": "NOT_EXECUTED",
        "backup_status": "NOT_EXECUTED",
        "telegram": {
            "telegram_http": None,
            "telegram_status": "NOT_EXECUTED",
            "telegram_result": reason,
            "telegram_duration_ms": 0,
        },
        "continuous_evolution": {
            "continuous_http": None,
            "continuous_status": "NOT_EXECUTED",
            "continuous_result": reason,
            "continuous_duration_ms": 0,
        },
        "highlights": {
            "highlights_http": None,
            "highlights_status": "NOT_EXECUTED",
            "highlights_result": reason,
            "highlights_duration_ms": 0,
        },
        "backup": {
            "backup_http": None,
            "backup_status": "NOT_EXECUTED",
            "backup_result": reason,
            "backup_created": False,
            "backup_duration_ms": 0,
        },
        "overall": "FAIL",
        "timestamp_madrid": madrid_now,
        "timestamp_utc": utc_now,
        "duration_ms": safe_count(readiness.get("readiness_duration_ms")),
    }


def config_failure(error: str, utc_now: str, madrid_now: str) -> dict:
    return {
        "runner": RUNNER_NAME,
        "telegram_status": "NOT_EXECUTED",
        "continuous_evolution_status": "NOT_EXECUTED",
        "highlights_status": "NOT_EXECUTED",
        "telegram": {
            "telegram_http": None,
            "telegram_status": "NOT_EXECUTED",
            "telegram_result": error,
            "telegram_duration_ms": 0,
        },
        "continuous_evolution": {
            "continuous_http": None,
            "continuous_status": "NOT_EXECUTED",
            "continuous_result": error,
            "continuous_duration_ms": 0,
        },
        "highlights": {
            "highlights_http": None,
            "highlights_status": "NOT_EXECUTED",
            "highlights_result": error,
            "highlights_duration_ms": 0,
        },
        "backup": {
            "backup_http": None,
            "backup_status": "NOT_EXECUTED",
            "backup_result": error,
            "backup_created": False,
            "backup_duration_ms": 0,
        },
        "overall": "FAIL",
        "timestamp_madrid": madrid_now,
        "timestamp_utc": utc_now,
        "duration_ms": 0,
    }


def minute_only_result(sports, readiness, utc_now, madrid_now, started):
    """No receipt/uncertain POST cannot authorize another side-effecting lane."""
    from engines.live_minute_cadence import sanitize_cadence
    cadence = sanitize_cadence(sports.get("sports_cadence"))
    unknown = cadence is None
    deferred = "CADENCE_RECEIPT_UNKNOWN" if unknown else "NOT_DUE_MINUTE_PROFILE"
    payload = {"runner":RUNNER_NAME, "cadence_profile":"MINUTE_V1",
               "global_execution_verified":False, "web_readiness":readiness,
               "sports":sports, "sports_status":sports.get("sports_status"),
               "timestamp_madrid":madrid_now, "timestamp_utc":utc_now,
               "overall":"FAIL" if sports.get("sports_status") == "FAIL" or
                         unknown and sports.get("sports_status") != "PARTIAL" else "PARTIAL",
               "duration_ms":max(0,round((time.perf_counter()-started)*1000))}
    for output, prefix in (("odds","odds"), ("telegram","telegram"),
                           ("highlights","highlights"), ("continuous_evolution","continuous"),
                           ("backup","backup"), ("postmatch","postmatch")):
        payload[output] = {prefix+"_http":None, prefix+"_status":"NOT_EXECUTED",
                           prefix+"_result":deferred, prefix+"_duration_ms":0}
        payload[output+"_status"] = "NOT_EXECUTED"
    print_event(payload)
    return exit_code_for_overall(payload["overall"])


def main() -> int:
    started = time.perf_counter()
    utc_now, madrid_now = now_labels()
    public_base_url = (os.environ.get("PUBLIC_BASE_URL") or "").strip()
    automation_secret = (os.environ.get("AUTOMATION_SECRET") or "").strip()

    if not public_base_url:
        payload = config_failure("MISSING_PUBLIC_BASE_URL", utc_now, madrid_now)
        payload["duration_ms"] = max(0, round((time.perf_counter() - started) * 1000))
        print_event(payload)
        return 2
    if not automation_secret:
        payload = config_failure("MISSING_AUTOMATION_SECRET", utc_now, madrid_now)
        payload["duration_ms"] = max(0, round((time.perf_counter() - started) * 1000))
        print_event(payload)
        return 2
    try:
        base_url = validated_base_url(public_base_url)
    except ValueError:
        payload = config_failure("INVALID_PUBLIC_BASE_URL", utc_now, madrid_now)
        payload["duration_ms"] = max(0, round((time.perf_counter() - started) * 1000))
        print_event(payload)
        return 2

    readiness = wait_for_web_ready(base_url)
    if readiness.get("readiness_status") != "PASS":
        payload = readiness_failure(readiness, utc_now, madrid_now)
        payload["duration_ms"] = max(0, round((time.perf_counter() - started) * 1000))
        print_event(payload)
        return 2

    sports = readiness_guarded_tick(sports_tick, "sports", base_url, automation_secret)
    if live_minute_ticks_enabled():
        from engines.live_minute_cadence import sanitize_cadence
        cadence = sanitize_cadence(sports.get("sports_cadence"))
        if sports.get("sports_http") != 200 or cadence is None or cadence["full_round_claimed"] is not True:
            return minute_only_result(sports, readiness, utc_now, madrid_now, started)
    odds = readiness_guarded_tick(odds_tick, "odds", base_url, automation_secret)
    telegram = readiness_guarded_tick(telegram_tick, "telegram", base_url, automation_secret)
    highlights = readiness_guarded_tick(highlights_tick, "highlights", base_url, automation_secret)
    continuous = isolated_tick(continuous_evolution_tick, "continuous", base_url, automation_secret)
    backup = isolated_tick(backup_tick, "backup", base_url, automation_secret) if backup_due(utc_now) else skipped_backup()
    postmatch = readiness_guarded_tick(postmatch_tick, "postmatch", base_url, automation_secret)
    overall = overall_status(telegram, continuous, backup)
    # Controlled deferrals remain visible without failing an otherwise healthy run.
    statuses = [overall, sports.get('sports_status'), odds.get('odds_status'), telegram.get('telegram_status'), continuous.get('continuous_status'),
                backup.get('backup_status'), postmatch.get('postmatch_status'), highlights.get('highlights_status')]
    overall = 'FAIL' if 'FAIL' in statuses else 'PARTIAL' if 'PARTIAL' in statuses else 'PASS'
    print_event({
        "runner": RUNNER_NAME,
        "web_readiness": readiness,
        "sports": sports,
        "odds": odds,
        "sports_status": sports.get("sports_status"),
        "odds_status": odds.get("odds_status"),
        "telegram_status": telegram.get("telegram_status"),
        "continuous_evolution_status": continuous.get("continuous_status"),
        "highlights_status": highlights.get("highlights_status"),
        "backup_status": backup.get("backup_status"),
        "telegram": telegram,
        "highlights": highlights,
        "continuous_evolution": continuous,
        "backup": backup,
        "postmatch": postmatch,
        "overall": overall,
        "timestamp_madrid": madrid_now,
        "timestamp_utc": utc_now,
        "duration_ms": max(0, round((time.perf_counter() - started) * 1000)),
    })
    return exit_code_for_overall(overall)


if __name__ == "__main__":
    raise SystemExit(main())
