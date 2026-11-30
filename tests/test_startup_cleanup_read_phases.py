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
    monkeypatch.setattr(app_module.time, "thread_time", lambda: 0.0)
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
        "event": "startup_cleanup_read_receipt", "contract": "STARTUP_CLEANUP_READ_PHASES_V2",
        "execute_ms": 13, "fetch_ms": 28, "rows_read": 513, "fetch_calls": 4,
        "execute_thread_cpu_ms": 0, "fetch_thread_cpu_ms": 0,
        "thread_cpu_clock": "time.thread_time", "thread_cpu_status": "AVAILABLE",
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


def test_thread_cpu_discriminator_uses_same_read_calls_not_process_cpu(app_module, monkeypatch, capsys):
    conn = _db()
    wall = [100.0]
    cpu = [20.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: wall[0])
    monkeypatch.setattr(app_module.time, "thread_time", lambda: cpu[0])
    def reject_process_clock():
        raise AssertionError("Process CPU cannot identify this thread's read")
    monkeypatch.setattr(app_module.time, "process_time", reject_process_clock)
    original = app_module.normalized_label
    def normalize(value):
        wall[0] += .003
        cpu[0] += .003
        return original(value)
    monkeypatch.setattr(app_module, "normalized_label", normalize)
    calls = []
    class MeasuredCursor(sqlite3.Cursor):
        def execute(self, statement, *args):
            calls.append(statement)
            wall[0] += .013
            cpu[0] += .002
            return super().execute(statement, *args)
        def fetchmany(self, size=None):
            calls.append(("fetch", size))
            wall[0] += .007
            cpu[0] += .001
            return super().fetchmany(size)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor(factory=MeasuredCursor)) == 0
    receipt, = [r for r in _records(capsys) if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["execute_ms"] == 13 and receipt["fetch_ms"] == 28
    assert receipt["execute_thread_cpu_ms"] == 2 and receipt["fetch_thread_cpu_ms"] == 4
    assert receipt["thread_cpu_status"] == "AVAILABLE"
    assert receipt["thread_cpu_clock"] == "time.thread_time"
    assert calls == ["SELECT id, home_team, away_team, source FROM matches"] + [("fetch", 256)]*4
    assert receipt["rows_read"] == 513 and receipt["complete"] is True
    assert not conn.in_transaction
    conn.close()


@pytest.mark.parametrize("value", [None, True, float("nan"), float("inf"), -1.0, "0"])
def test_unusable_thread_clock_remains_unknown_not_zero(app_module, monkeypatch, capsys, value):
    conn = _db()
    monkeypatch.setattr(app_module.time, "thread_time", lambda: value)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor()) == 0
    receipt, = [r for r in _records(capsys) if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["execute_thread_cpu_ms"] is None and receipt["fetch_thread_cpu_ms"] is None
    assert receipt["thread_cpu_status"] == "UNKNOWN" and receipt["complete"] is True
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 513
    assert not conn.in_transaction
    conn.close()


@pytest.mark.parametrize("mode", ["absent", "raises", "backwards"])
def test_thread_clock_failure_never_changes_cleanup_or_its_transaction(app_module, monkeypatch, capsys, mode):
    conn = _db()
    conn.execute("INSERT INTO matches VALUES('owned-seed','Real Madrid','Barcelona','seed estructural')")
    conn.commit()
    if mode == "absent":
        monkeypatch.delattr(app_module.time, "thread_time")
    elif mode == "raises":
        def fail():
            raise OSError("DO_NOT_LOG_CLOCK_PRIVATE_DETAIL")
        monkeypatch.setattr(app_module.time, "thread_time", fail)
    else:
        cpu = [20.0]
        def backwards():
            cpu[0] -= 1
            return cpu[0]
        monkeypatch.setattr(app_module.time, "thread_time", backwards)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor()) == 1
    records = _records(capsys)
    receipt, = [r for r in records if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["execute_thread_cpu_ms"] is None and receipt["fetch_thread_cpu_ms"] is None
    assert receipt["thread_cpu_status"] == "UNKNOWN" and receipt["complete"] is True
    assert "PRIVATE_DETAIL" not in json.dumps(records)
    assert conn.in_transaction
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 514
    conn.close()


def test_cpu_is_recorded_for_attempted_fetch_even_when_read_fails(app_module, monkeypatch, capsys):
    conn = _db()
    cpu = [10.0]
    monkeypatch.setattr(app_module.time, "thread_time", lambda: cpu[0])
    calls = []
    class FailedCursor(sqlite3.Cursor):
        fetches = 0
        def execute(self, statement, *args):
            calls.append(statement)
            cpu[0] += .002
            return super().execute(statement, *args)
        def fetchmany(self, size=None):
            self.fetches += 1
            cpu[0] += .003
            if self.fetches == 2:
                raise sqlite3.OperationalError("PRIVATE_FAILED_READ")
            return super().fetchmany(size)
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor(factory=FailedCursor)) == 0
    receipt, = [r for r in _records(capsys) if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["execute_thread_cpu_ms"] == 2 and receipt["fetch_thread_cpu_ms"] == 6
    assert receipt["thread_cpu_status"] == "AVAILABLE"
    assert receipt["complete"] is False and receipt["failure_phase"] == "fetch"
    assert receipt["rows_read"] == 256 and receipt["fetch_calls"] == 2
    assert calls == ["SELECT id, home_team, away_team, source FROM matches"]
    assert not conn.in_transaction
    conn.close()


def test_no_thread_clock_samples_outside_the_existing_receipt_scope(app_module, monkeypatch):
    def forbidden():
        raise AssertionError("Unexpected thread CPU sample")
    monkeypatch.setattr(app_module, "_startup_cleanup_thread_time", forbidden)
    conn = _db()
    for path in (None, "/app", "/api/automation/odds/sync"):
        if path is None:
            assert app_module.cleanup_fake_matches(conn.cursor()) == 0
        else:
            with app_module.app.test_request_context(path):
                assert app_module.cleanup_fake_matches(conn.cursor()) == 0
    conn.close()


def test_actual_thread_clock_receipt_is_finite_numeric_evidence(app_module, capsys):
    conn = _db()
    with app_module.app.test_request_context("/api/automation/sports/sync"):
        assert app_module.cleanup_fake_matches(conn.cursor()) == 0
    receipt, = [r for r in _records(capsys) if r["event"] == "startup_cleanup_read_receipt"]
    assert receipt["thread_cpu_clock"] == "time.thread_time"
    if receipt["thread_cpu_status"] == "AVAILABLE":
        assert type(receipt["execute_thread_cpu_ms"]) is int and receipt["execute_thread_cpu_ms"] >= 0
        assert type(receipt["fetch_thread_cpu_ms"]) is int and receipt["fetch_thread_cpu_ms"] >= 0
    else:
        assert receipt["thread_cpu_status"] == "UNKNOWN"
    conn.close()
