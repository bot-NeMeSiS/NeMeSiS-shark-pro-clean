"""Closed projection of already computed odds capture outcomes; no I/O."""
from datetime import datetime, timezone

CAPTURE_REASONS = frozenset({
    "EMPTY_PROVIDER_RESPONSE", "FIXTURE_NOT_RETURNED", "BOOKMAKERS_UNAVAILABLE",
    "NO_VERIFIED_1X2", "INVALID_FIXTURE_RESPONSE", "INVALID_PROVIDER_QUOTE_CLOCK",
    "SNAPSHOT_INSERTED", "EXACT_SNAPSHOT_ALREADY_STORED",
})


def _clock(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


def sanitize_capture_outcomes(items):
    """Retain public native IDs and closed reasons only, bounded by runner cap."""
    if not isinstance(items, list):
        return []
    result = []
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        fixture_id = item.get("fixture_id")
        if not isinstance(fixture_id, str) or not fixture_id.isascii() or not fixture_id.isdigit() or len(fixture_id) > 24:
            continue
        reason = item.get("capture_reason")
        count = item.get("snapshots_inserted")
        result.append({
            "fixture_id": fixture_id,
            "capture_reason": reason if isinstance(reason, str) and reason in CAPTURE_REASONS else "UNKNOWN",
            "snapshots_inserted": count if type(count) is int and 0 <= count <= 60 else None,
            "quote_provider_updated_at": _clock(item.get("quote_provider_updated_at")),
            "quote_fresh_until": _clock(item.get("quote_fresh_until")),
        })
    return result
