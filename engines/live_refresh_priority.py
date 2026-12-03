"""Local kickoff proof for prioritizing the protected tracker, never LIVE authority."""
from datetime import datetime, timedelta, timezone
from engines.v935_launch_trust_engine import is_match_complete, match_status_truth

_WINDOW = timedelta(hours=3)

def _aware_iso(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None

def cached_live_window(row, *, now):
    """Reuse a complete local subject within the existing three-hour window.

    An absent/naive/invalid priority clock never falls back to another date.
    This changes request order only; the tracker keeps every original guard.
    """
    if not isinstance(row, dict) or not is_match_complete(row):
        return False
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        return False
    kickoff = _aware_iso(row.get("kickoff_iso"))
    if kickoff is None:
        return False
    elapsed = now.astimezone(timezone.utc) - kickoff.astimezone(timezone.utc)
    if not -_WINDOW <= elapsed <= _WINDOW:
        return False
    truth = match_status_truth(row, now)
    return (truth.get("status_conflict") is False
            and truth.get("raw_lifecycle") in {"LIVE", "HALFTIME", "UPCOMING"})
