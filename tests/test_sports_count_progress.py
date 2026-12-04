"""Actual SQLite progress opportunities on owned ordinary tables, not fake clocks."""
from contextlib import closing
import hashlib
import json
import sqlite3
import time

import pytest

from engines import api_exploitation_engine as engine
from engines.cron_request_budget import CronRequestBudget


@pytest.mark.parametrize("interrupt", [False, True, "deadline"])
def test_plain_table_history_count_obeys_original_sqlite_progress_control(tmp_path, monkeypatch, interrupt):
    path = tmp_path / "owned-count.sqlite"
    engine.ensure_api_exploitation_schema(str(path))
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("CREATE TABLE api_football_live_events(id TEXT)")
        c.execute("CREATE TABLE player_profiles(player_id TEXT)")
        c.execute("INSERT INTO api_football_fixture_index(id) VALUES('owned-fixture')")
        c.executemany("INSERT INTO player_profiles VALUES(?)", [(None,), ("",), (" ",), ("own",)])
        c.executemany("INSERT INTO api_football_match_stats_history(id) VALUES(?)",
                      ((f"owned-{i}",) for i in range(30000)))
        c.execute("INSERT INTO api_exploitation_runs(started_at,finished_at,status,payload_json) VALUES(?,?,?,?)",
                  ("2026-10-01T00:00:00+00:00", "2026-10-01T00:00:01+00:00", "OK",
                   json.dumps({"account": {"ok": True, "http_status": 200}, "capabilities": {}})))
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    native_connect = sqlite3.connect
    calls = []
    counter = {"stats_callbacks": 0}

    class ObservedConnection(sqlite3.Connection):
        counting_stats = False

        def execute(self, sql, *args, **kwargs):
            # Identify the supported store; do not assert a chosen SQL spelling
            # or replace the real query, its rows, transaction or VM execution.
            self.counting_stats = sql.startswith(
                "SELECT COUNT(*) AS total FROM api_football_match_stats_history")
            try:
                return super().execute(sql, *args, **kwargs)
            finally:
                self.counting_stats = False

        def set_progress_handler(self, callback, n):
            if callback is None:
                return super().set_progress_handler(None, n)
            def observe():
                if self.counting_stats:
                    counter["stats_callbacks"] += 1
                    # SQLite's native interruption is an injected fault, not a
                    # simulated clock, extra budget or production timing claim.
                    if interrupt == "deadline" and counter["stats_callbacks"] == 1:
                        # Real descheduling inside this owned SQLite callback.
                        # The unchanged caller clock must observe elapsed time.
                        time.sleep(.30)
                    if interrupt is True and counter["stats_callbacks"] >= 2:
                        return 1
                return callback()
            return super().set_progress_handler(observe, n)

    def connect(*args, **kwargs):
        calls.append((args, kwargs))
        return native_connect(*args, **kwargs, factory=ObservedConnection)

    monkeypatch.setattr(engine.sqlite3, "connect", connect)
    with CronRequestBudget(seconds=.5 if interrupt == "deadline" else 5) as budget:
        result = engine.api_exploitation_summary(str(path), budget)
    assert len(calls) == 1 and calls[0][1]["uri"] is True
    assert calls[0][0][0].endswith("?mode=ro")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert result["latest_account"] == {"ok": True, "http_status": 200}
    assert result["sports_read_state"]["account_is_current"] is False
    assert result["persisted_totals"]["fixtures"] == 1
    assert result["persisted_totals"]["players"] == 2
    assert budget.deferred is (interrupt == "deadline")
    if interrupt:
        assert counter["stats_callbacks"] == (1 if interrupt == "deadline" else 2)
        assert result["ok"] is False
        assert result["sports_read_state"]["query_interrupted"] is True
        assert "stats" not in result["persisted_totals"]
        assert "stats" not in {row["capability"] for row in result["continuity"]}
        assert "stats" in result["sports_read_state"]["unknown_capabilities"]
        assert result["sports_read_state"]["state"] != "COMPLETE"
    else:
        assert counter["stats_callbacks"] > 20
        assert result["ok"] is True
        assert result["persisted_totals"]["stats"] == 30000
        assert result["sports_read_state"]["state"] == "COMPLETE"
        assert result["sports_read_state"]["unknown_capabilities"] == []


@pytest.mark.parametrize("mode", ["slow", "fast", "parent_near_end", "slow_entity"])
def test_actual_sports_caller_keeps_history_optional_and_preserves_receipts(tmp_path, monkeypatch, app_module, mode):
    from types import SimpleNamespace
    from engines import cron_request_budget as scopes

    path = tmp_path / "owned-optional-history.sqlite"
    engine.ensure_api_exploitation_schema(str(path))
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("CREATE TABLE api_football_live_events(id TEXT)")
        c.execute("CREATE TABLE player_profiles(player_id TEXT)")
        c.execute("INSERT INTO api_football_fixture_index(id) VALUES('owned-fixture')")
        c.executemany("INSERT INTO api_football_match_stats_history(id) VALUES(?)",
                      ((f"owned-{i}",) for i in range(60000 if mode == "slow_entity" else 30000 if mode == "slow" else 3)))
        c.execute("INSERT INTO api_exploitation_runs(started_at,finished_at,status,payload_json) VALUES(?,?,?,?)",
                  ("2026-10-01T00:00:00+00:00", "2026-10-01T00:00:01+00:00", "OK",
                   json.dumps({"account": {"ok": True, "http_status": 200}, "capabilities": {}})))
    if mode == "slow_entity":
        with closing(sqlite3.connect(path)) as c, c:
            c.create_collation("owned_date", lambda a, b: (a > b) - (a < b))
            c.execute("CREATE TABLE matches(id TEXT,home_team TEXT,away_team TEXT,competition_name TEXT,source TEXT,status TEXT,kickoff_iso TEXT,match_date TEXT COLLATE owned_date,kickoff_time TEXT)")
            c.executemany("INSERT INTO matches VALUES(?,?,?,?,?,?,?,?,?)",
                          ((f"owned-{i}",f"Local {i}",f"Visitante {i}","Liga propia","TheSportsDB API","NS","2026-12-04T12:00:00+00:00","2026-12-04","12:00") for i in range(600)))
    source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    native_connect = sqlite3.connect
    clock = [0.0]
    visited = []
    opened = []
    read_scopes = []
    entity_comparisons = []
    freshness_scopes = []

    class ObservedConnection(sqlite3.Connection):
        counting_stats = False

        def execute(self, sql, *args, **kwargs):
            self.counting_stats = sql.startswith(
                "SELECT COUNT(*) AS total FROM api_football_match_stats_history")
            try:
                return super().execute(sql, *args, **kwargs)
            finally:
                self.counting_stats = False

        def set_progress_handler(self, callback, n):
            if callback is None:
                return super().set_progress_handler(None, n)
            def observe():
                if self.counting_stats:
                    visited.append(True)
                    # Advance only an owned virtual work clock inside real SQL.
                    # This is not a production latency or hard OS-bound claim.
                    clock[0] += .2 if mode in {"slow", "slow_entity"} else 0
                return callback()
            return super().set_progress_handler(observe, n)

    def connect(*args, **kwargs):
        opened.append((args, kwargs))
        connection = native_connect(*args, **kwargs, factory=ObservedConnection)
        def compared(a, b):
            entity_comparisons.append(True)
            clock[0] += .01
            return (a > b) - (a < b)
        connection.create_collation("owned_date", compared)
        return connection

    def business(**kwargs):
        clock[0] = 15.1 if mode == "parent_near_end" else 0
        return {"ok": True, "status": "OK", "processed": 1, "external_calls": 0,
                "deep_enrichment": {"status": "SKIPPED_NOT_DUE"}}

    def read_history(db_path, sports_budget):
        read_scopes.append((sports_budget, scopes._CURRENT.get()))
        return engine.api_exploitation_summary(db_path, sports_budget)

    monkeypatch.setattr(scopes, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(engine.sqlite3, "connect", connect)
    monkeypatch.setattr(app_module, "DB_PATH", str(path))
    monkeypatch.setattr(app_module, "run_sports_sync_cycle", business)
    monkeypatch.setattr(app_module, "api_exploitation_summary", read_history)
    native_freshness = app_module._sports_entity_freshness_snapshot
    def read_freshness(**kwargs):
        freshness_scopes.append(scopes._CURRENT.get())
        return native_freshness(**kwargs) if mode == "slow_entity" else {}
    monkeypatch.setattr(app_module, "_sports_entity_freshness_snapshot", read_freshness)
    monkeypatch.setattr(engine, "_api_get", lambda *a, **k: pytest.fail("historical read called a provider"))
    before_scope = scopes._CURRENT.get()
    with app_module.app.test_request_context("/api/automation/sports/sync", method="POST"):
        result = app_module.bounded_sports_sync()
    assert scopes._CURRENT.get() is before_scope
    assert result["ok"] is True and result["processed"] == 1
    assert result["external_calls"] == 0 and result["technical_errors"] == []
    assert hashlib.sha256(path.read_bytes()).hexdigest() == source_hash
    if mode == "parent_near_end":
        assert opened == [] and read_scopes == [] and freshness_scopes == []
        assert "sports_pipeline" not in result
        return
    if mode == "slow_entity":
        assert not freshness_scopes, f"Deferred history started another optional SQL read: {len(entity_comparisons)} comparisons, {clock[0]} virtual seconds"
    assert len(opened) == 1 and opened[0][1]["uri"] is True
    assert opened[0][0][0].endswith("?mode=ro")
    assert len(read_scopes) == 1 and read_scopes[0][0] is read_scopes[0][1]
    pipeline = result["sports_pipeline"]
    assert pipeline["history_read"]["account_is_current"] is False
    assert pipeline["history_read"]["account_observed_at"] == "2026-10-01T00:00:01+00:00"
    if mode in {"slow", "slow_entity"}:
        assert clock[0] < 1, "Optional historical counts consumed the remaining sports deadline"
        assert visited and len(visited) < 5
        assert result["status"] == "PARTIAL" and "TIME_BUDGET" in result["controlled_deferrals"]
        assert pipeline["history_read"]["state"] == "DEFERRED"
        assert pipeline["history_read"]["query_interrupted"] is True
        assert "stats" in pipeline["history_read"]["unknown_capabilities"]
        assert "stats" not in pipeline["coverage"]["capabilities"]
    else:
        assert result["status"] == "OK" and result["controlled_deferrals"] == []
        assert pipeline["history_read"]["state"] == "COMPLETE"
        assert pipeline["coverage"]["capabilities"]["stats"]["persisted"] == 3
    assert len(freshness_scopes) == (0 if mode in {"slow", "slow_entity"} else 1)