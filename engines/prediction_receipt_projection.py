"""Closed projection of an archived sports cycle; no I/O or current verdict."""
from datetime import datetime
import re

_STATUSES = frozenset({"OK", "PARTIAL", "ERROR", "SKIPPED_QUOTA_GUARD",
    "SKIPPED_NOT_DUE", "SKIPPED_NO_API_FOOTBALL_FIXTURE", "TIME_BUDGET",
    "REQUEST_BUDGET", "DAILY_BUDGET", "CONTROLLED_ERROR", "INVALID_RESPONSE",
    "LOCAL_ACCOUNT_DEFERRED", "SKIPPED_NO_BOUND_PRIMARY", "NOT_DUE_MINUTE_PROFILE"})
_FORECAST_STATES = frozenset({"AVAILABLE", "NO_DATA", "INVALID_RESPONSE",
    "PROVIDER_UNAVAILABLE", "INVALID_IDENTITY"})
_REASONS = frozenset({"missing_canonical_identity", "per_run_call_cap",
    "unverified_prematch_identity", "not_due_or_leased", "store_capacity",
    "shared_budget", "TIME_BUDGET", "REQUEST_BUDGET", "DAILY_BUDGET"})
FULL_DETAIL_KEY = "sports_sync_last_detail"
COMPACT_DETAIL_KEY = "sports_sync_last_detail_compact_v1"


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
    return value if type(value) is str and re.fullmatch(r"[1-9][0-9]{0,23}", value) else None


def _fixtures(value):
    if type(value) is not list or len(value) > 2:
        return []
    return list(dict.fromkeys(item for item in value if _fixture(item) is not None))


def sanitize_forecast_receipt_binding(value):
    """Keep a public native subject and its literal receipt clock, never a price."""
    value = _mapping(value)
    fixture, received = _fixture(value.get("fixture_id")), _stamp(value.get("received_at"))
    if fixture is None or received is None or value.get("clock_scope") != "RECEIPT_ONLY":
        return None
    return {"fixture_id": fixture, "received_at": received, "clock_scope": "RECEIPT_ONLY"}


def current_forecast_receipt_binding(trace, *, current_scope=False):
    """Bind only an actual current-run transport, including an unpersisted result."""
    trace = _mapping(trace)
    if (current_scope is not True or trace.get("requested") is not True
            or type(trace.get("external_calls")) is not int or trace["external_calls"] != 1):
        return None
    return sanitize_forecast_receipt_binding(trace)


def project_detail_pair_ack(payload):
    """Closed commit acknowledgement for the final Cron receipt, not acquisition."""
    raw = _mapping(payload)
    if not any(key in raw for key in ("detail_pair_saved", "detail_pair_state", "detail_pair_cycle_id")):
        return None
    saved = raw.get("detail_pair_saved")
    state = raw.get("detail_pair_state")
    cycle = raw.get("detail_pair_cycle_id")
    cycle_valid = type(cycle) is str and re.fullmatch(r"[a-f0-9]{32}", cycle) is not None
    valid = cycle_valid and ((state == "COMMITTED" and saved is True)
             or (state == "NOT_COMMITTED" and saved is False)
             or (state == "COMMIT_UNCERTAIN" and saved is None))
    return {"saved": saved if valid else None, "state": state if valid else "UNKNOWN",
        "cycle_id": cycle if cycle_valid else None}


def compact_sports_deep_detail(value):
    """Keep the bounded producer INPUT contract, never a projected response."""
    detail = _mapping(value)
    result = _mapping(detail.get("result"))
    deep = _mapping(result.get("deep_enrichment"))
    trace = _mapping(_mapping(deep.get("capabilities")).get("predictions"))
    cycle = detail.get("cycle_id")
    compact = {"schema_version": 1,
        "cycle_id": cycle if type(cycle) is str and re.fullmatch(r"[a-f0-9]{32}", cycle) else None,
        "called_at": _stamp(detail.get("called_at")),
        "finished_at": _stamp(detail.get("finished_at")), "result": {}}
    if deep:
        metrics = _mapping(deep.get("metrics"))
        compact["result"]["deep_enrichment"] = {
            "status": _enum(deep.get("status"), _STATUSES),
            "external_calls": _count(deep["external_calls"] if "external_calls" in deep
                                     else metrics.get("external_calls")),
            "selected_fixture_ids": _fixtures(deep.get("selected_fixture_ids")),
            "last_run_at": _stamp(deep.get("last_run_at")),
            "next_due_in_seconds": _count(deep.get("next_due_in_seconds")),
            "capabilities": {"predictions": {
                "state": _enum(trace.get("state"), _FORECAST_STATES),
                "reason": _enum(trace.get("reason"), _REASONS),
                "fixture_id": _fixture(trace.get("fixture_id")),
                "requested": trace.get("requested") if type(trace.get("requested")) is bool else None,
                "external_calls": _count(trace.get("external_calls")),
                "received_at": _stamp(trace.get("received_at")),
                "persisted": _count(trace.get("persisted")),
                "clock_scope": _enum(trace.get("clock_scope"), {"RECEIPT_ONLY"}),
            }},
        }
    return compact


def project_sports_deep_receipt(value, *, read_state=None, source=FULL_DETAIL_KEY):
    archive = _mapping(read_state)
    if source == COMPACT_DETAIL_KEY:
        envelope = _mapping(value)
        cycle = envelope.get("cycle_id")
        if (type(envelope.get("schema_version")) is not int or envelope["schema_version"] != 1
                or type(cycle) is not str or re.fullmatch(r"[a-f0-9]{32}", cycle) is None):
            value = None
    detail = compact_sports_deep_detail(value)
    deep = _mapping(detail["result"].get("deep_enrichment"))
    trace = _mapping(_mapping(deep.get("capabilities")).get("predictions"))
    status = _enum(deep.get("status"), _STATUSES)
    called = _stamp(detail.get("called_at"))
    finished = _stamp(detail.get("finished_at"))
    requested = trace.get("requested") if type(trace.get("requested")) is bool else None
    calls = _count(trace.get("external_calls"))
    fixture = _fixture(trace.get("fixture_id"))
    duration = _count(deep.get("next_due_in_seconds"))
    interval = None
    if (duration is not None and called is not None and finished is not None
            and datetime.fromisoformat(called.replace("Z", "+00:00"))
                <= datetime.fromisoformat(finished.replace("Z", "+00:00"))):
        interval = {"called_at": called, "finished_at": finished}
    metrics = _mapping(deep.get("metrics"))
    return {
        "source": source if source in (FULL_DETAIL_KEY, COMPACT_DETAIL_KEY) else "UNKNOWN",
        "full_detail_source": FULL_DETAIL_KEY,
        "cycle_id": detail["cycle_id"],
        "archive_read": {
            "state": _enum(archive.get("state"), {"DECODED", "MISSING", "OVERSIZED",
                "NULL_VALUE", "INVALID_JSON", "EMPTY_VALUE", "READ_UNAVAILABLE", "BUDGET_DEFERRED"}),
            "value_bytes": _count(archive.get("value_bytes")),
        },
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
            # The wrapper calculated this duration somewhere within the cycle.
            # Completion is NOT its exact observation time. No exact anchor was
            # persisted: retain the interval without deriving a current due.
            "next_due_in_seconds_observed": duration,
            "due_observed_at": None,
            "due_observation_scope": "CYCLE_INTERVAL" if interval is not None else "UNKNOWN",
            "due_observation_interval": interval,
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
