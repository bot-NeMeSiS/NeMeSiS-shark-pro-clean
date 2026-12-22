"""Faster LOCAL polling for stale members of a conservatively proven fixture cohort.

Only existing fixture selection/identity APIs decide ownership. This module has
no provider/SQL access, changes no clock, and grants neither LIVE nor delivery.
"""
from datetime import datetime, timedelta, timezone
from engines.v935_launch_trust_engine import is_match_complete, match_status_truth
from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
from engines.fixture_realtime_projection import verify_native_fixture_owner

def _aware(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        return None
    try:
        parsed=datetime.fromisoformat(value.strip().replace("Z","+00:00"))
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (ValueError,TypeError,OverflowError):
        return None

def _own_kickoff(row):
    return _aware(row.get("kickoff_iso")) if isinstance(row,dict) else None

def _within_recovery_window(row, now):
    kickoff = _own_kickoff(row)
    if kickoff is None:
        return False
    try:
        elapsed = now.astimezone(timezone.utc) - kickoff.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return False
    return timedelta(0) <= elapsed <= timedelta(hours=3)

def _pending_observation(row,now):
    if not isinstance(row,dict) or not is_match_complete(row):
        return False
    if not _within_recovery_window(row, now):
        return False
    current=now.astimezone(timezone.utc)
    observed=None
    for field in ("live_updated_at","provider_updated_at","last_synced_at"):
        value=row.get(field)
        if value not in (None,"","None","null","undefined"):
            observed=_aware(value)
            break
    if observed is None or observed.astimezone(timezone.utc)>current:
        return False
    truth=match_status_truth(row,now)
    return (truth.get("is_stale") is True
            and truth.get("status_conflict") is False
            and truth.get("raw_lifecycle") in {"LIVE","HALFTIME"})

def local_recovery_poll_rows(rows, *, now, fixture_snapshot=None):
    """Return selected native observations from an existing real preparation.

    This path never prepares a context or grants authority from a bool/plan.
    Legacy or missing proofs retain the existing STALE idle policy; fresh LIVE
    polling is independent and unchanged.
    """
    if not isinstance(now,datetime) or now.tzinfo is None or now.utcoffset() is None:
        return ()
    if type(fixture_snapshot) is not PreparedFixtureSnapshot:
        return ()
    anchored={id(row):row for values in fixture_snapshot.cohorts.values() for row in values}
    requested={id(row):row for row in rows if isinstance(row,dict) and anchored.get(id(row)) is row}
    # Selection authority belongs to the complete existing preparation. A
    # consumer's ID deduplication/subset must not erase a later FT/native veto.
    selection=fixture_snapshot.select_rows(tuple(anchored.values()))
    eligible=[]
    for row,basis in zip(selection.rows,selection.identity_basis):
        if requested.get(id(row)) is not row:
            continue
        if basis not in {"CANONICAL_COMPETITION","PROVIDER_NATIVE_FIXTURE"}:
            continue
        # Only reject here, after the complete selection and its final-state
        # veto. Recheck the window after ownership before authorizing a poll.
        if not _within_recovery_window(row, now):
            continue
        if verify_native_fixture_owner(row,kickoff_for=_own_kickoff) is None:
            continue
        if _pending_observation(row,now):
            eligible.append(row)
    return tuple(eligible)

def local_recovery_poll_required(row, *, now, fixture_snapshot=None):
    return bool(local_recovery_poll_rows((row,),now=now,fixture_snapshot=fixture_snapshot))
