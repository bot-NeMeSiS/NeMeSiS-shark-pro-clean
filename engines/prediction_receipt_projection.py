"""Closed projection of an archived sports cycle; no I/O or current verdict."""
from datetime import datetime
import re

_STATUSES = frozenset({"OK", "PARTIAL", "ERROR", "SKIPPED_QUOTA_GUARD",
    "SKIPPED_NOT_DUE", "SKIPPED_NO_API_FOOTBALL_FIXTURE", "TIME_BUDGET",
    "REQUEST_BUDGET", "DAILY_BUDGET", "CONTROLLED_ERROR", "INVALID_RESPONSE"})
_FORECAST_STATES = frozenset({"AVAILABLE", "NO_DATA", "INVALID_RESPONSE",
    "PROVIDER_FAILURE", "UNKNOWN"})
_REASONS = frozenset({"missing_canonical_identity", "per_run_call_cap",
    "unverified_prematch_identity", "not_due_or_leased", "store_capacity",
    "shared_budget", "TIME_BUDGET", "REQUEST_BUDGET", "DAILY_BUDGET"})


def _mapping(value):
    return value if type(value) is dict else {}


def _count(value):
    return value if type(value) is int and 0 <= value <= (1 << 63) - 1 else None


def _stamp(value):
    if type(value) is not str or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _enum(value, admitted):
    return value if type(value) is str and value in admitted else "UNKNOWN"


def _fixture(value):
    return value if type(value) is str and re.fullmatch(r"[0-9]{1,24}", value) else None


def _fixtures(value):
    if type(value) is not list or len(value) > 2:
        return []
    return list(dict.fromkeys(item for item in value if _fixture(item) is not None))


def project_sports_deep_receipt(value):
    detail = _mapping(value)
    result = _mapping(detail.get("result"))
    deep = _mapping(result.get("deep_enrichment"))
    trace = _mapping(_mapping(deep.get("capabilities")).get("predictions"))
    status = _enum(deep.get("status"), _STATUSES)
    called = _stamp(detail.get("called_at"))
    finished = _stamp(detail.get("finished_at"))
    requested = trace.get("requested") if type(trace.get("requested")) is bool else None
    calls = _count(trace.get("external_calls"))
    fixture = _fixture(trace.get("fixture_id"))
    duration = _count(deep.get("next_due_in_seconds"))
    metrics = _mapping(deep.get("metrics"))
    return {
        "source": "sports_sync_last_detail",
        "state": "OBSERVED" if deep and status != "UNKNOWN" else "UNKNOWN",
        "observation_scope": "ARCHIVED_CYCLE" if deep else "UNKNOWN",
        "current_observation": False,
        "called_at": called,
        "finished_at": finished,
        "deep": {
            "status": status,
            "external_calls": _count(deep["external_calls"] if "external_calls" in deep
                                     else metrics.get("external_calls")),
            # Runner selections are planned detail identities, not acquisition.
            "planned_detail_fixture_ids": _fixtures(deep.get("selected_fixture_ids")),
            "attempted_forecast_fixture_ids": ([fixture] if fixture is not None
                and requested is True and calls is not None and calls > 0 else []),
            "last_run_at": _stamp(deep.get("last_run_at")),
            # This duration was observed at cycle completion. Never rebase it on
            # last_run_at, subtract today's clock or claim an exact current due.
            "next_due_in_seconds_observed": duration,
            "due_observed_at": finished if duration is not None else None,
            "forecast": {
                "state": _enum(trace.get("state"), _FORECAST_STATES),
                "reason": _enum(trace.get("reason"), _REASONS),
                "fixture_id": fixture,
                "requested": requested,
                "external_calls": calls,
                "received_at": _stamp(trace.get("received_at")),
                "persisted": _count(trace.get("persisted")),
                "clock_scope": _enum(trace.get("clock_scope"), {"RECEIPT_ONLY"}),
            },
        },
    }
