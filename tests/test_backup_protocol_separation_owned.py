"""Inactive proposal isolation, real App admission and disposable SQLite only.

No HTTP admission, physical copy, provider or natural cycle is simulated as
accepted here. The selected candidate's different retry policy is intentional
evidence, not authorization to adopt it in the active path.
"""
import ast
import hashlib
import inspect
from pathlib import Path
import secrets
import sqlite3
import time as real_time

import pytest
from tools import backup_automatic_deadline_candidate as candidate


# Immutable active main 7e785901b. These AST digests protect the existing
# sequence (including claim release/receipts), rather than declaring that
# baseline to be a complete total-deadline or recovery solution.
# Only the daily reader digest is revised for the reviewed strict-success /
# uncertain-publication guard. Its producer/claim sequence and the four other
# baseline digests stay fixed; the inactive 45-second protocol stays isolated.
BASELINE = {
    "v935_begin_route_budget_measurement": "4b63b5bf0f1b7eacb9747d032425c104783df2f4ab3a007e8d31140a2bae3b1e",
    "_automatic_backup_succeeded": "bf1db297165ba84a1cf0c2537e49fb3e295da3b6813effea292bed2de7fa4ef8",
    "_automatic_backup_deadline": "11bcb2663ed3a53537a86597f668f13a6021ca9c2e296cfff47d08a45ea97cb7",
    "api_automation_data_backup_run": "1f6874122e2f45a58c239d6b221603fd54849cf96c58150448be174f33ac5ebd",
    "v818_backup_maintenance": "8101096045a4a227a92e3f3e606ec79f20211e34d3022a474af6f220f2b98d5a",
}


class Clock:
    value = 100.0
    def __call__(self):
        return self.value


class AppTime:
    def __init__(self, clock):
        self.monotonic = clock
    def __getattr__(self, name):
        return getattr(real_time, name)


def prepare(a, monkeypatch, tmp_path):
    assert a.local_safe_mode_enabled()
    assert tmp_path.resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    monkeypatch.setattr(a, "DB_PATH", str(tmp_path / "owned.sqlite"))
    a.seed_core()
    assert a.APP_INITIALIZED and a._SEEDED_DB_PATH == a.DB_PATH
    monkeypatch.setattr(a, "project_root_path", lambda: str(tmp_path))
    monkeypatch.setenv("DATA_BACKUP_ENABLED", "1")
    key = secrets.token_urlsafe(24)
    monkeypatch.setenv("AUTOMATION_SECRET", key)
    return key


def claim_count(a):
    with sqlite3.connect(a.DB_PATH) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM automation_dedupe WHERE job_key=? AND dedupe_key=?",
            ("data_backup", "v941:data_backup_lock:" + a.today_iso()),
        ).fetchone()[0]


def test_active_app_ast_and_imports_remain_the_published_baseline(app_module):
    source = Path(app_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    actual = {
        node.name: hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()
        for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in BASELINE
    }
    assert actual == BASELINE
    assert "backup_automatic_deadline_candidate" not in source
    root = Path(app_module.__file__).parent
    for path in [root / "gunicorn.conf.py", *sorted((root / "engines").rglob("*.py"))]:
        assert "backup_automatic_deadline_candidate" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("created,expected_calls,expected_claims", [
    (False, 2, 0), (None, 1, 1), (True, 1, 1),
])
def test_real_app_default_keeps_admission_without_entering_the_candidate(
        app_module, monkeypatch, tmp_path, created, expected_calls, expected_claims):
    a = app_module
    key = prepare(a, monkeypatch, tmp_path)
    clock = Clock()
    calls = []

    def forbidden(*args, **kwargs):
        pytest.fail("active App entered an unadopted protocol")

    monkeypatch.setattr(candidate, "run_candidate", forbidden)
    # Neither a similarly named environment value nor HTTP input selects it.
    monkeypatch.setenv("AUTOMATIC_BACKUP_PROTOCOL", candidate.PREPARED_PROTOCOL)
    monkeypatch.setenv("AUTOMATIC_BACKUP_TOTAL_SECONDS", "45")
    monkeypatch.setattr(a, "time", AppTime(clock))

    def producer(path, root, version, **kwargs):
        assert path == a.DB_PATH and root == str(tmp_path)
        assert kwargs == {"backup_type": "auto", "created_by": "render_cron",
                          "absolute_deadline": clock.value + 15.0}
        calls.append(kwargs)
        clock.value += 15.01
        return {"ok": False, "backup_created": created,
                "failure_stage": "SNAPSHOT", "error": "BACKUP_TIMEOUT"}

    monkeypatch.setattr(a, "create_sqlite_backup", producer)
    results = []
    for attempt in range(2):
        if attempt:
            clock.value += 300
        with a.app.test_request_context(
                "/api/automation/data-backup/run?seconds=45&protocol=" + candidate.PREPARED_PROTOCOL,
                method="POST", headers={"X-Automation-Secret": key},
                json={"seconds": 45, "protocol": candidate.PREPARED_PROTOCOL}):
            a.g.backup_request_started = clock.value
            assert a.automation_header_secret_status()["ok"] is True
            response = a.api_automation_data_backup_run()
            assert response.status_code == 200
            results.append(response.get_json())
    assert len(calls) == expected_calls and claim_count(a) == expected_claims
    assert results[0]["backup_created"] is created
    if expected_calls == 1:
        assert results[1]["status"] == "SKIPPED_ALREADY_RUNNING"
    assert not (tmp_path / "backups").exists()


def test_candidate_has_no_default_protocol_duration_or_producer():
    params = inspect.signature(candidate.run_candidate).parameters
    for name in ("protocol", "seconds", "producer"):
        assert params[name].default is inspect.Parameter.empty
    assert inspect.signature(candidate.TotalBudget).parameters["seconds"].default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        candidate.run_candidate("unused", "unused", "OWNED")


@pytest.mark.parametrize("protocol", [None, False, "ACTIVE_15"])
def test_invalid_selection_fails_before_sqlite_or_producer(monkeypatch, protocol):
    def forbidden(*args, **kwargs):
        pytest.fail("unselected protocol reached I/O")
    monkeypatch.setattr(candidate.sqlite3, "connect", forbidden)
    with pytest.raises(ValueError, match="unselected_backup_protocol"):
        candidate.run_candidate("unused", "unused", "OWNED", protocol=protocol,
            started_at=100.0, stamp="unused", madrid_day="unused", enabled=True,
            seconds=45.0, producer=forbidden)


def test_selected_candidate_still_requires_an_explicit_producer(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("missing producer reached I/O")
    monkeypatch.setattr(candidate.sqlite3, "connect", forbidden)
    with pytest.raises(ValueError, match="explicit_backup_producer_required"):
        candidate.run_candidate("unused", "unused", "OWNED", protocol=candidate.PREPARED_PROTOCOL,
            started_at=100.0, stamp="unused", madrid_day="unused", enabled=True,
            seconds=45.0, producer=None)


def test_explicit_owned_selection_exposes_its_different_retry_policy(
        app_module, monkeypatch, tmp_path):
    a = app_module
    prepare(a, monkeypatch, tmp_path)
    clock = Clock()
    monkeypatch.setattr(candidate, "time", AppTime(clock))
    calls = []

    def producer(path, root, version, **kwargs):
        assert path == a.DB_PATH and root == str(tmp_path)
        assert kwargs["snapshot_timeout"] == 45.0
        assert kwargs["absolute_deadline"] == 145.0
        calls.append(True)
        clock.value = 145.01
        return {"ok": False, "backup_created": False, "error": "OWNED_TIMEOUT"}

    def selected():
        return candidate.run_candidate(a.DB_PATH, str(tmp_path), "OWNED",
            protocol=candidate.PREPARED_PROTOCOL, started_at=clock.value,
            stamp=a.now_iso(), madrid_day=a.today_iso(), enabled=True,
            seconds=45.0, producer=producer)

    first = selected()
    assert first["backup_created"] is False and first["state_finalization"] == "UNKNOWN"
    assert claim_count(a) == 1
    clock.value += 300
    second = selected()
    assert second["status"] == "SKIPPED_ALREADY_RUNNING"
    assert calls == [True] and claim_count(a) == 1
    assert not (tmp_path / "backups").exists()
