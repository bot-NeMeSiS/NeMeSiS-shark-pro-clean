"""The App automation writer owns its connection; only temporary SQLite is used."""
from contextlib import closing
import json
import sqlite3

import pytest
import app as app_module


@pytest.fixture
def owned_writer(tmp_path, monkeypatch):
    path = tmp_path / "owned-automation.sqlite3"
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("CREATE TABLE allowed_keys(key TEXT PRIMARY KEY)")
        setup.execute("CREATE TABLE automation_state(key TEXT PRIMARY KEY REFERENCES allowed_keys(key) "
                      "DEFERRABLE INITIALLY DEFERRED, value_json TEXT, updated_at TEXT)")
        setup.execute("INSERT INTO allowed_keys VALUES ('owned')")
        setup.execute("INSERT INTO allowed_keys VALUES ('preserved')")
        setup.execute("INSERT INTO automation_state VALUES ('preserved','0','original')")
        setup.commit()
    opened = []
    mode = {"readonly": False, "trace": []}
    def connect():
        target = path.resolve().as_uri() + "?mode=ro" if mode["readonly"] else str(path)
        conn = sqlite3.connect(target, uri=mode["readonly"])
        conn.execute("PRAGMA foreign_keys=ON")
        conn.set_trace_callback(mode["trace"].append)
        opened.append(conn)  # Keep references so garbage collection cannot hide a missing close.
        return conn
    monkeypatch.setattr(app_module, "db", connect)
    yield path, opened, mode
    for conn in opened:
        conn.close()


def assert_closed_once(opened):
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")


def test_owned_automation_write_preserves_one_commit_and_values(owned_writer):
    path, opened, mode = owned_writer
    value = {"zero": 0, "false": False, "text": "cuota legítima"}
    assert app_module.automation_set("owned", value) is None
    assert mode["trace"].count("COMMIT") == 1
    assert_closed_once(opened)
    with closing(sqlite3.connect(path)) as check:
        assert json.loads(check.execute("SELECT value_json FROM automation_state WHERE key='owned'").fetchone()[0]) == value
        assert check.execute("SELECT value_json,updated_at FROM automation_state WHERE key='preserved'").fetchone() == ("0", "original")


@pytest.mark.parametrize("failure", ["json", "readonly", "commit"])
def test_owned_automation_write_error_closes_without_retry(owned_writer, failure):
    path, opened, mode = owned_writer
    mode["readonly"] = failure == "readonly"
    key = "not_allowed" if failure == "commit" else "owned"
    value = {"not_json": object()} if failure == "json" else {"zero": 0}
    error = TypeError if failure == "json" else sqlite3.IntegrityError if failure == "commit" else sqlite3.OperationalError
    with pytest.raises(error):
        app_module.automation_set(key, value)
    assert_closed_once(opened)
    with closing(sqlite3.connect(path)) as check:
        assert check.execute("SELECT key,value_json,updated_at FROM automation_state").fetchall() == [("preserved", "0", "original")]


def test_safe_writer_preserves_failure_and_closes_its_connection(owned_writer, monkeypatch):
    _path, opened, _mode = owned_writer
    monkeypatch.setattr(app_module, "seed_core", lambda: None)
    result = app_module.automation_safe_set("owned", {"not_json": object()})
    assert result["ok"] is False and result["key"] == "owned"
    assert "not JSON serializable" in result["error"]
    assert_closed_once(opened)
