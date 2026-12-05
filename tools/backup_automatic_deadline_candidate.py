"""INACTIVE automatic-backup proposal, exercised only with owned storage.

No App import, route, environment switch, scheduler or production caller uses
this module. Both the protocol and its duration require explicit internal
selection; neither is an active default. Even at 15 seconds this protocol can
retain an expired failed attempt's claim and defer the next attempt, unlike
the active App flow. Adoption of that retry policy remains undecided. All
bounds below are cooperative; this is not a production backup fix.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sqlite3
import time

from engines.daily_automation_engine import claim_dedupe

PREPARED_PROTOCOL = "TOTAL_DEADLINE_RETAIN_EXPIRED_CLAIM_V1"


class DeadlineExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class TotalBudget:
    started_at: float
    seconds: float

    def __post_init__(self):
        if (type(self.started_at) not in (int, float)
                or not math.isfinite(self.started_at)
                or self.started_at > time.monotonic()
                or type(self.seconds) not in (int, float)
                or self.seconds not in (15.0, 45.0)):
            raise ValueError("invalid_backup_total_budget")

    @property
    def deadline(self):
        return self.started_at + self.seconds

    def remaining(self):
        value = self.deadline - time.monotonic()
        if value <= 0:
            raise DeadlineExceeded("backup_total_deadline")
        return value

    def execute(self, conn, sql, params=()):
        # SQLite's busy handler is not interrupted by the progress callback.
        # Refresh its wait cap for every statement, not only at connection open.
        conn.execute("PRAGMA busy_timeout=" + str(max(0, int(min(2.0, self.remaining()) * 1000))))
        self.remaining()
        return conn.execute(sql, params)

    def commit(self, conn):
        conn.execute("PRAGMA busy_timeout=" + str(max(0, int(min(2.0, self.remaining()) * 1000))))
        self.remaining()
        conn.commit()
        self.remaining()

    @contextmanager
    def connection(self, path):
        # mode=rw never creates a missing source. This connection owns its own
        # transaction; there is no commit/rollback on an App caller connection.
        timeout = min(2.0, self.remaining())
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=timeout)
        try:
            conn.set_progress_handler(lambda: int(time.monotonic() >= self.deadline), 1000)
            conn.execute("PRAGMA busy_timeout=" + str(max(0, int(min(2.0, self.remaining()) * 1000))))
            self.remaining()
            yield conn
        finally:
            conn.close()


def _receipt(conn, key, value, stamp, budget):
    budget.remaining()
    budget.execute(conn,
        "INSERT OR REPLACE INTO automation_state(key,value_json,updated_at) VALUES (?,?,?)",
        (key, json.dumps(value, ensure_ascii=False), stamp),
    )


def _finish(path, budget, result, stamp, claim_id=None):
    """One atomic receipt/release transaction; an uncertain commit keeps claim.

    Preserve the producer's publication facts even when metadata cannot finish.
    Only explicit False permits removing our exact claim row. Neither True nor
    None can permit another copy merely because final bookkeeping fails.
    """
    original = dict(result)
    try:
        with budget.connection(path) as conn:
            budget.execute(conn, "BEGIN IMMEDIATE")
            if claim_id is not None and original.get("ok") is True and original.get("backup_created") is True:
                _receipt(conn, "last_successful_data_backup_call", {"time": stamp, "result": original}, stamp, budget)
            if claim_id is not None and original.get("backup_created") is False:
                budget.remaining()
                budget.execute(conn, "DELETE FROM automation_dedupe WHERE id=? AND job_key=?", (claim_id, "data_backup"))
            _receipt(conn, "last_cron_data_backup_call", {"time": stamp, "result": original}, stamp, budget)
            budget.remaining()
            budget.commit(conn)
            # A late commit is not rolled back by pretending the receipt failed
            # before publication. Report uncertainty, without issuing a retry.
            budget.remaining()
        return {**original, "state_finalization": "COMMITTED"}
    except (DeadlineExceeded, sqlite3.Error, OSError):
        return {**original, "ok": False, "state_finalization": "UNKNOWN",
                "state_error": "DEADLINE_EXCEEDED" if time.monotonic() >= budget.deadline else "STATE_UNAVAILABLE"}


def run_candidate(path, root, app_version, *, protocol, started_at, stamp,
                  madrid_day, enabled, seconds, producer):
    """Proposed existing automatic flow; deliberately NOT called by App.

    The source schema must already exist. Missing/oversized/unreadable state
    cannot authorize a copy. No ensure-schema, fallback seed or extra window.
    """
    # Selection is never derived from HTTP input or an environment variable.
    # An eventual App integration must be separately reviewed and must not
    # silently give the existing 15-second flow this different retry policy.
    if type(protocol) is not str or protocol != PREPARED_PROTOCOL:
        raise ValueError("unselected_backup_protocol")
    if not callable(producer):
        raise ValueError("explicit_backup_producer_required")
    budget = TotalBudget(started_at, seconds)
    if not enabled:
        return _finish(path, budget, {"ok": True, "backup_created": False, "status": "DISABLED"}, stamp)
    claim_id = None
    try:
        with budget.connection(path) as conn:
            budget.execute(conn, "BEGIN IMMEDIATE")
            row = budget.execute(conn,
                "SELECT CASE WHEN length(CAST(value_json AS BLOB))<=65536 THEN value_json END "
                "FROM automation_state WHERE key=?", ("last_successful_data_backup_call",),
            ).fetchone()
            if row is not None:
                if row[0] is None:
                    raise ValueError("unavailable_backup_success_state")
                previous = json.loads(row[0])
                if not isinstance(previous, dict):
                    raise ValueError("invalid_backup_success_state")
            else:
                previous = {}
            budget.remaining()
            result = previous.get("result")
            if (str(previous.get("time") or "")[:10] == madrid_day
                    and isinstance(result, dict) and result.get("ok") is True
                    and result.get("backup_created") is True):
                skipped = {"ok": True, "backup_created": False, "status": "SKIPPED_ALREADY_DONE"}
                conn.rollback()
            else:
                key = "v941:data_backup_lock:" + madrid_day
                # This existing helper performs cleanup and insertion. Each
                # statement must receive the current budget, including busy wait.
                class ClaimConnection:
                    def execute(self, sql, params=()):
                        return budget.execute(conn, sql, params)
                claimed = claim_dedupe(ClaimConnection(), "data_backup", key, ttl_hours=1)
                if not claimed:
                    skipped = {"ok": True, "backup_created": False, "status": "SKIPPED_ALREADY_RUNNING"}
                    conn.rollback()
                else:
                    claim_id = budget.execute(conn, "SELECT id FROM automation_dedupe WHERE dedupe_key=? AND job_key=?", (key, "data_backup")).fetchone()[0]
                    budget.remaining()
                    budget.commit(conn)
                    budget.remaining()
                    skipped = None
    except (DeadlineExceeded, sqlite3.Error, OSError, ValueError, TypeError):
        # No producer has run. The claim may have committed; never remove it
        # speculatively after a commit/close/deadline ambiguity.
        return {"ok": False, "backup_created": False, "status": "STATE_UNAVAILABLE",
                "producer_invoked": False, "claim_state": "UNKNOWN"}
    if skipped is not None:
        return _finish(path, budget, skipped, stamp)
    try:
        budget.remaining()
    except DeadlineExceeded:
        return {"ok": False, "backup_created": False, "status": "DEADLINE_EXCEEDED",
                "producer_invoked": False, "claim_state": "RETAINED"}
    try:
        result = producer(path, root, app_version, backup_type="auto", created_by="render_cron",
                          snapshot_timeout=budget.seconds, absolute_deadline=budget.deadline)
        if not isinstance(result, dict) or type(result.get("backup_created")) not in (bool, type(None)):
            raise ValueError("invalid_producer_receipt")
        result = {**result, "backup_created": result.get("backup_created")}
    except Exception:
        result = {"ok": False, "backup_created": None, "failure_stage": "PRODUCER_RECEIPT_UNKNOWN"}
    return _finish(path, budget, result, stamp, claim_id)
