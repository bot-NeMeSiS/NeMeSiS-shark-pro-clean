"""Original normal-CI HTTP acceptance; LOCAL_SAFE intentionally blocks this route."""
from pathlib import Path
import sqlite3
import pytest
from engines import data_vault_engine as vault

def clock(monkeypatch):
    value=[100.0]
    monkeypatch.setattr(vault.time,"monotonic",lambda:value[0])
    return value

def test_request_origin_precedes_initialization_and_reaches_the_auto_copy(app_module,monkeypatch):
    a=app_module;now=clock(monkeypatch);seen=[];recorded=[]
    monkeypatch.setenv("AUTOMATION_SECRET","owned-backup-secret")
    monkeypatch.setenv("DATA_BACKUP_ENABLED","1")
    monkeypatch.setattr(a,"automation_get",lambda *x,**k:{})
    monkeypatch.setattr(a,"automation_safe_set",lambda key,value:recorded.append(key))
    def initialize():now[0]+=8
    monkeypatch.setattr(a,"initialize_once",initialize)
    def copy(*args,**kwargs):
        seen.append((now[0],kwargs["absolute_deadline"]))
        return {"ok":False,"backup_created":False,"error":"OWNED_NO_COPY"}
    monkeypatch.setattr(a,"create_sqlite_backup",copy)
    result=a.app.test_client().post("/api/automation/data-backup/run",headers={"X-Automation-Secret":"owned-backup-secret"})
    assert result.status_code==200 and result.get_json()["backup_created"] is False
    assert seen==[(108.0,115.0)]
    assert "last_successful_data_backup_call" not in recorded

@pytest.mark.parametrize("published",[True,None])
def test_uncertain_or_published_failure_keeps_the_existing_day_claim(app_module,monkeypatch,published):
    a=app_module;recorded=[]
    monkeypatch.setenv("AUTOMATION_SECRET","owned-backup-secret")
    monkeypatch.setenv("DATA_BACKUP_ENABLED","1")
    monkeypatch.setattr(a,"automation_get",lambda *x,**k:{})
    monkeypatch.setattr(a,"automation_safe_set",lambda key,value:recorded.append(key))
    monkeypatch.setattr(a,"create_sqlite_backup",lambda *x,**k:{"ok":False,"backup_created":published,"error":"OWNED_UNCERTAIN"})
    # The existing claim is real SQLite in the harness-owned App DB, not a bypass.
    with sqlite3.connect(a.DB_PATH) as conn:
        a.ensure_automation_schema_conn(conn)
        conn.execute("DELETE FROM automation_dedupe WHERE job_key='data_backup'")
    response=a.app.test_client().post("/api/automation/data-backup/run",headers={"X-Automation-Secret":"owned-backup-secret"})
    assert response.status_code==200 and response.get_json()["backup_created"] is published
    with sqlite3.connect(a.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_dedupe WHERE job_key='data_backup'").fetchone()[0]==1
    assert "last_successful_data_backup_call" not in recorded
    assert "last_cron_data_backup_call" in recorded
