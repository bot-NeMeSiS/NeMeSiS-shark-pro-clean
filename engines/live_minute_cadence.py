"""Opt-in cadence admission in the existing Web-owned dedupe table.

A scheduling claim is not a provider receipt. No schema creation, network,
background work or borrowed transaction is permitted here.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3

PROFILE = "MINUTE_V1"
REQUEST_PROFILE = "minute_v1"


def utc_now():
    return datetime.now(timezone.utc)


def sanitize_cadence(value):
    """Only explicit, internally coherent same-response scheduling evidence."""
    if not isinstance(value, dict) or value.get("profile") != PROFILE:
        return None
    minute, bucket = value.get("minute_slot"), value.get("full_bucket")
    if type(minute) is not int or not 0 <= minute <= 2**53 or type(bucket) is not int or bucket != minute // 5:
        return None
    claimed, full = value.get("minute_claimed"), value.get("full_round_claimed")
    state = value.get("state")
    if type(claimed) is not bool or type(full) is not bool:
        return None
    expected = "FULL_ROUND" if claimed and full else "LIVE_ONLY" if claimed else "DUPLICATE"
    if state != expected or full and not claimed:
        return None
    return {"profile":PROFILE, "state":state, "minute_slot":minute,
            "full_bucket":bucket, "minute_claimed":claimed, "full_round_claimed":full}


def unavailable(state="UNAVAILABLE"):
    return {"profile":PROFILE, "state":state, "minute_slot":None,
            "full_bucket":None, "minute_claimed":None, "full_round_claimed":None}


def native_start_opportunity(row, *, now):
    """A native scheduled kickoff can justify looking, never declaring LIVE.

    Reuse existing own-ISO parser/window, native verifier and status policy.
    No SQL, provider, prepared snapshot or fallback clock is introduced.
    """
    from engines.live_refresh_priority import _aware_iso, _WINDOW
    from engines.fixture_realtime_projection import verify_native_fixture_owner
    from engines.v935_launch_trust_engine import match_status_truth
    if not isinstance(row, dict) or not isinstance(now, datetime):
        return False
    if now.tzinfo is None or now.utcoffset() is None:
        return False
    kickoff = _aware_iso(row.get("kickoff_iso"))
    if kickoff is None:
        return False
    elapsed = now.astimezone(timezone.utc) - kickoff.astimezone(timezone.utc)
    if not 0 <= elapsed.total_seconds() <= _WINDOW.total_seconds():
        return False
    truth = match_status_truth(row, now)
    if (truth.get("status_conflict") is not False
            or truth.get("signal_kinds") != ["UPCOMING"]
            or truth.get("raw_lifecycle") not in {"UPCOMING", "RESULT_PENDING"}):
        return False
    return verify_native_fixture_owner(
        row, kickoff_for=lambda item: _aware_iso(item.get("kickoff_iso"))) is not None


def _unique_slot_key(conn):
    # Existing table/index only. A legacy/unknown schema cannot grant authority.
    indexes = conn.execute("PRAGMA index_list(automation_dedupe)").fetchmany(9)
    if len(indexes) > 8:
        return False
    for index in indexes:
        if len(index) < 5 or index[2] != 1 or index[4] != 0:
            continue
        name = str(index[1]).replace('"', '""')
        columns = conn.execute('PRAGMA index_info("' + name + '")').fetchmany(2)
        if len(columns) == 1 and columns[0][2] == "dedupe_key":
            return True
    return False


def claim_sports_minute(db_path, *, now=None):
    """One minute attempt and one full round/currentUTC5bucket across workers.

    The current admission clock (not a Cron-supplied slot) handles delayed
    scheduled starts. Both claims commit before any provider I/O; no retry or
    deletion of an uncertain claim. Existing helper/expiry policy is reused.
    """
    from engines.cron_request_budget import exhausted, sqlite_busy_timeout
    from engines.daily_automation_engine import claim_dedupe
    if exhausted():
        return unavailable("TIME_BUDGET")
    current = utc_now() if now is None else now
    if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
        return unavailable("INVALID_CLOCK")
    current = current.astimezone(timezone.utc)
    if current.year < 1970:
        return unavailable("INVALID_CLOCK")
    minute = int(current.timestamp()) // 60
    conn = None
    try:
        # mode=rw rejects a missing database instead of manufacturing one.
        uri = Path(db_path).absolute().as_uri() + "?mode=rw"
        timeout = sqlite_busy_timeout(500)
        conn = sqlite3.connect(uri, uri=True, timeout=timeout/1000)
        conn.execute("PRAGMA busy_timeout=" + str(timeout))
        conn.execute("BEGIN IMMEDIATE")
        if not _unique_slot_key(conn):
            conn.rollback()
            return unavailable()
        if exhausted():
            conn.rollback()
            return unavailable("TIME_BUDGET")
        claimed = claim_dedupe(conn, "directo_minute_v1",
                               "directo-minute-v1:live:" + str(minute), ttl_hours=2/60)
        full = claimed and claim_dedupe(conn, "directo_full_v1",
                                       "directo-minute-v1:full:" + str(minute//5), ttl_hours=10/60)
        conn.commit()
        return sanitize_cadence({"profile":PROFILE,
            "state":"FULL_ROUND" if full else "LIVE_ONLY" if claimed else "DUPLICATE",
            "minute_slot":minute, "full_bucket":minute//5,
            "minute_claimed":claimed, "full_round_claimed":full})
    except (OSError, sqlite3.Error):
        if conn is not None:
            conn.rollback()
        return unavailable()
    finally:
        if conn is not None:
            conn.close()
