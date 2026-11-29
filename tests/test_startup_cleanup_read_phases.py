"""Observed startup read phases, without an extra scan or changed deletion semantics."""
import json
import sqlite3

import pytest


def _records(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE matches(id TEXT,home_team TEXT,away_team TEXT,source TEXT)")
    conn.executemany("INSERT INTO matches VALUES(?,?,?,?)",
                     [(str(i), "Real Madrid", "Barcelona", "sportsdb") for i in range(513)])
    conn.commit()
    return conn


def test_receipt_splits_execute_fetch_and_predicate_without_extra_scan(app_module, monkeypatch, capsys):
    conn = _db()
    clock = [100.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    original = app_module.normalized_label
    def normalize(value):
        clock[0] += .003
        return original(value)
    monkeypatch.setattr(app_module, "normalized_label", normalize)
    calls = []
    class TimedCursor(sqlite3.Cursor):
        def execute(self, sql, *args):
            calls.append(sql)
            clock[0] += .013
            return super().execute(sql, *args)
        def fetchmany(self, size=None):
            clock[0] += .007
            assert size == 256
            return super().fetchmany(size)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor(factory=TimedCursor)) == 0
    records = _records(capsys)
    receipt, = [r for r in records if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt == {
        "event": "startup_cleanup_read_receipt", "contract": "STARTUP_CLEANUP_READ_PHASES_V1",
        "execute_ms": 13, "fetch_ms": 28, "rows_read": 513, "fetch_calls": 4,
        "complete": True, "failure_phase": None, "sqlite_errorcode": None,
    }
    stages = {r["stage"]: r["duration_ms"] for r in records if r["event"] == "sports_stage"}
    assert stages["startup_cleanup_read"] == 41
    assert stages["startup_cleanup_predicate"] == 9
    assert calls == ["SELECT id, home_team, away_team, source FROM matches"]
    assert not conn.in_transaction
    conn.close()


@pytest.mark.parametrize("failure_phase,expected_rows,expected_fetches", [("execute", 0, 0), ("fetch", 256, 2)])
def test_failed_read_receipt_never_claims_complete_or_deletes(app_module, capsys, failure_phase, expected_rows, expected_fetches):
    conn = _db()
    sql = []
    conn.set_trace_callback(sql.append)
    class FailedCursor(sqlite3.Cursor):
        fetches = 0
        def execute(self, statement, *args):
            if failure_phase == "execute":
                exc = sqlite3.OperationalError("DO_NOT_LOG_PRIVATE_SQL_OR_PATH")
                exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise exc
            return super().execute(statement, *args)
        def fetchmany(self, size=None):
            self.fetches += 1
            if self.fetches == 2:
                exc = sqlite3.OperationalError("DO_NOT_LOG_PRIVATE_FIXTURE")
                exc.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
                raise exc
            return super().fetchmany(size)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor(factory=FailedCursor)) == 0
    records = _records(capsys)
    receipt, = [r for r in records if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["complete"] is False
    assert receipt["failure_phase"] == failure_phase
    assert receipt["rows_read"] == expected_rows
    assert receipt["fetch_calls"] == expected_fetches
    assert receipt["sqlite_errorcode"] == (sqlite3.SQLITE_BUSY if failure_phase == "execute" else sqlite3.SQLITE_INTERRUPT)
    assert "DO_NOT_LOG" not in json.dumps(records)
    assert not any(s.startswith("DELETE") for s in sql)
    assert conn.execute("SELECT count(*) FROM matches").fetchone()[0] == 513
    assert not conn.in_transaction
    conn.close()


def test_predicate_failure_propagates_and_receipt_stays_incomplete(app_module, monkeypatch, capsys):
    conn = _db()
    def fail(value):
        raise ValueError("PRIVATE_TEAM_VALUE")
    monkeypatch.setattr(app_module, "normalized_label", fail)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        with pytest.raises(ValueError, match="PRIVATE_TEAM_VALUE"):
            app_module.cleanup_fake_matches(conn.cursor())
    records = _records(capsys)
    receipt, = [r for r in records if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["complete"] is False
    assert receipt["failure_phase"] == "predicate"
    assert receipt["rows_read"] == 256
    assert receipt["sqlite_errorcode"] is None
    assert "PRIVATE_TEAM_VALUE" not in json.dumps(records)
    assert conn.execute("SELECT count(*) FROM matches").fetchone()[0] == 513
    conn.close()


@pytest.mark.parametrize("path", [None, "/app", "/api/automation/odds/sync"])
def test_read_receipt_is_not_emitted_on_other_requests(app_module, capsys, path):
    conn = _db()
    if path is None:
        assert app_module.cleanup_fake_matches(conn.cursor()) == 0
    else:
        with app_module.app.test_request_context(path):
            assert app_module.cleanup_fake_matches(conn.cursor()) == 0
    assert not [r for r in _records(capsys) if r["event"] == "startup_cleanup_read_receipt"]
    conn.close()


def test_diagnostic_sink_failure_does_not_change_cleanup_transaction(app_module, monkeypatch):
    conn = _db()
    conn.execute("INSERT INTO matches VALUES('owned-seed','Real Madrid','Barcelona','seed estructural')")
    conn.commit()
    monkeypatch.setattr(app_module, "_log_sports_stage_elapsed", lambda *a: None)
    def fail_print(*args, **kwargs):
        raise BrokenPipeError()
    monkeypatch.setattr("builtins.print", fail_print)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor()) == 1
    assert conn.in_transaction
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM matches").fetchone()[0] == 514
    conn.close()
