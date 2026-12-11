"""Automatic backup total budgets: only tiny owned SQLite/files and controlled clocks."""
from pathlib import Path
import sqlite3
import pytest
from engines import data_vault_engine as vault

@pytest.fixture
def own(tmp_path,monkeypatch):
    source=tmp_path/"owned.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,name TEXT)")
        conn.execute("INSERT INTO users VALUES(1,'Owned')")
    monkeypatch.setenv("DATA_BACKUP_DIR",str(tmp_path/"backups"))
    monkeypatch.setenv("DATA_BACKUP_MAX_FILES","30")
    return source,tmp_path

def clock(monkeypatch):
    value=[100.0]
    monkeypatch.setattr(vault.time,"monotonic",lambda:value[0])
    return value

def test_auto_preparation_consumes_the_original_fifteen_seconds(own,monkeypatch):
    source,root=own;now=clock(monkeypatch);original=vault.ensure_backup_capacity
    def slow(*args,**kwargs):
        result=original(*args,**kwargs);now[0]+=16.0;return result
    monkeypatch.setattr(vault,"ensure_backup_capacity",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is False
    assert result["failure_stage"]=="CAPACITY"
    assert vault.list_backups(root)==[]
    with sqlite3.connect(source) as conn:assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]==1

def test_retention_stops_before_deleting_after_its_validation_spends_the_budget(own,monkeypatch):
    source,root=own
    first=vault.create_sqlite_backup(source,root,"OWNED")
    assert first["ok"] is True
    now=clock(monkeypatch);original=vault.validate_backup;observed=[]
    def slow(*args,**kwargs):
        result=original(*args,**kwargs);observed.append(kwargs.get("deadline"));now[0]+=16.0;return result
    monkeypatch.setattr(vault,"validate_backup",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto",max_files=1)
    assert result["ok"] is False and result["backup_created"] is True
    assert Path(first["path"]).is_file()
    assert result["sha256"] and result["records_summary"]=={"users":1}
    assert result["retention"]["removed"]==[]
    assert result["retention"]["kept"] is None
    assert observed==[115.0]

def test_failure_after_publication_keeps_the_validated_receipt(own,monkeypatch):
    source,root=own
    def fail(*args,**kwargs):raise sqlite3.OperationalError("backup_snapshot_timeout")
    monkeypatch.setattr(vault,"apply_backup_retention",fail)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is True
    assert result["failure_stage"]=="RETENTION"
    assert result["sha256"]==vault.sha256_file(result["path"])
    assert result["records_summary"]=={"users":1}
    assert result["retention"]["status"]=="NOT_STARTED"
    assert Path(result["path"]).with_suffix(".json").is_file()

def test_legitimate_fast_auto_copy_preserves_complete_archive_and_source(own,monkeypatch):
    source,root=own;clock(monkeypatch)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is True and result["backup_created"] is True
    assert vault.validate_backup(root,result["backup_file"])["ok"] is True
    with sqlite3.connect(source) as conn:assert conn.execute("SELECT name FROM users").fetchone()[0]=="Owned"

def test_exhausted_entry_does_not_start_recovery_or_snapshot(own,monkeypatch):
    source,root=own;clock(monkeypatch)
    monkeypatch.setattr(vault,"recover_abandoned_workspaces",lambda *a,**k:pytest.fail("expired before work"))
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto",absolute_deadline=99.0)
    assert result["ok"] is False and result["backup_created"] is False
    assert result["failure_stage"]=="PREPARATION"

def test_earlier_caller_deadline_is_never_extended_by_auto_default(own,monkeypatch):
    source,root=own;now=clock(monkeypatch);original=vault.ensure_backup_capacity
    def slow(*args,**kwargs):
        result=original(*args,**kwargs);now[0]+=11;return result
    monkeypatch.setattr(vault,"ensure_backup_capacity",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto",absolute_deadline=110.0)
    assert result["backup_created"] is False and result["failure_stage"]=="CAPACITY"

def test_cleanup_overrun_preserves_published_archive_but_not_overall_success(own,monkeypatch):
    source,root=own;now=clock(monkeypatch);original=vault.remove_workspace
    def slow(*args,**kwargs):
        result=original(*args,**kwargs);now[0]+=16;return result
    monkeypatch.setattr(vault,"remove_workspace",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["backup_created"] is True and result["ok"] is False
    assert result["failure_stage"]=="CLEANUP"
    assert result["sha256"]==vault.sha256_file(result["path"])

def test_rename_completed_then_error_is_unknown_and_never_deleted(own,monkeypatch):
    source,root=own;original=vault.os.replace
    def uncertain(src,dst):
        original(src,dst)
        if Path(src).name=="snapshot.partial":raise OSError("owned post-rename failure")
    monkeypatch.setattr(vault.os,"replace",uncertain)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["backup_created"] is None and result["ok"] is False
    assert result["publication_state"]=="UNKNOWN" and result["failure_stage"]=="PUBLICATION"
    assert Path(result["path"]).is_file() and Path(result["path"]).with_suffix(".json").is_file()
    assert result["sha256"]==vault.sha256_file(result["path"])
    assert result["storage"]["temporary_cleanup_deferred"] is True

def test_retention_reports_prior_deletion_and_stops_before_next_pair(own,monkeypatch):
    source,root=own
    before=[vault.create_sqlite_backup(source,root,"OWNED",max_files=0) for _ in range(3)]
    assert all(item["ok"] for item in before)
    now=clock(monkeypatch);original=Path.unlink
    def slow(path,*args,**kwargs):
        result=original(path,*args,**kwargs)
        if path.name.startswith("database_") and path.suffix==".db":now[0]+=16
        return result
    monkeypatch.setattr(Path,"unlink",slow)
    result=vault.apply_backup_retention(root,max_files=1,deadline=115.0)
    assert result["ok"] is False and result["kept"] is None
    assert result["failure_stage"]=="RETENTION_DELETE" and len(result["removed"])==1
    assert sum(Path(item["path"]).is_file() for item in before)==2

def test_recovery_stops_between_owned_workspaces_and_retains_its_phase_counts(own,monkeypatch):
    from engines import backup_staging as staging
    source,root=own;folder=root/"backups";folder.mkdir()
    with staging.backup_directory_lock(folder):
        staging.new_workspace(folder);staging.new_workspace(folder)
    now=clock(monkeypatch);original=staging.remove_workspace;calls=[]
    def slow(*args,**kwargs):
        result=original(*args,**kwargs);calls.append(result);now[0]+=16;return result
    monkeypatch.setattr(staging,"remove_workspace",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["backup_created"] is False and result["failure_stage"]=="RECOVERY"
    assert result["storage"]["temporary_recovery"]["recovered_count"]==1
    assert result["storage"]["temporary_recovery"]["deadline_exceeded"] is True
    assert len(calls)==1 and len(list(folder.glob(".backup-work-*")))==1

@pytest.mark.parametrize("origin",[None,True,float("nan"),200.0])
def test_unknown_request_origin_cannot_start_a_new_fifteen_second_window(app_module,monkeypatch,origin):
    a=app_module;clock(monkeypatch)
    with a.app.test_request_context("/api/automation/data-backup/run",method="POST"):
        if origin is not None:a.g.backup_request_started=origin
        assert a._automatic_backup_deadline()==100.0

def test_original_request_origin_is_captured_before_the_real_initialization_hook(app_module,monkeypatch):
    a=app_module;now=clock(monkeypatch)
    hooks=a.app.before_request_funcs[None]
    assert hooks.index(a.v935_begin_route_budget_measurement)<hooks.index(a.ensure_runtime_ready_for_request)
    monkeypatch.setattr(a,"initialize_once",lambda:now.__setitem__(0,108.0))
    with a.app.test_request_context("/api/automation/data-backup/run",method="POST"):
        a.v935_begin_route_budget_measurement()
        a.ensure_runtime_ready_for_request()
        assert a.g.backup_request_started==100.0
        assert now[0]==108.0 and a._automatic_backup_deadline()==115.0

def test_maintenance_callback_carries_the_same_cap_after_its_cleanup(app_module,monkeypatch):
    a=app_module;now=clock(monkeypatch);seen=[]
    monkeypatch.setenv("DATA_BACKUP_ENABLED","1")
    def cleanup(*args):now[0]+=8;return {"ok":True}
    def copy(*args,**kwargs):seen.append(kwargs["absolute_deadline"]);return {"ok":False,"backup_created":False}
    monkeypatch.setattr(a,"cleanup_old_memory",cleanup)
    monkeypatch.setattr(a,"create_sqlite_backup",copy)
    with a.app.test_request_context("/api/automation/master-tick",method="POST"):
        a.v935_begin_route_budget_measurement()
        result=a.v818_backup_maintenance()
    assert seen==[115.0] and now[0]==108.0 and result["ok"] is False

def test_lock_release_overrun_cannot_report_success(own,monkeypatch):
    from contextlib import contextmanager
    source,root=own;now=clock(monkeypatch);original=vault.backup_directory_lock
    @contextmanager
    def slow(*args,**kwargs):
        with original(*args,**kwargs):yield
        now[0]+=16
    monkeypatch.setattr(vault,"backup_directory_lock",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is True
    assert result["failure_stage"]=="LOCK_RELEASE"
    assert result["sha256"]==vault.sha256_file(result["path"])

def test_capacity_timeout_preserves_completed_reclamation_facts(own,monkeypatch):
    from types import SimpleNamespace
    source,root=own
    before=[vault.create_sqlite_backup(source,root,"OWNED",max_files=0) for _ in range(2)]
    now=clock(monkeypatch);original=vault._delete_backup_item
    def slow(item):
        result=original(item);now[0]+=16;return result
    monkeypatch.setattr(vault,"_delete_backup_item",slow)
    monkeypatch.setattr(vault.shutil,"disk_usage",lambda *x:SimpleNamespace(free=0,total=2**31))
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is False
    assert result["failure_stage"]=="CAPACITY"
    assert len(result["storage"]["removed"])==1
    assert sum(Path(item["path"]).is_file() for item in before)==1

@pytest.mark.parametrize("invalid",[True,0,-1,"115",float("nan"),float("inf")])
def test_new_retention_cap_rejects_invalid_authority_before_inventory(own,monkeypatch,invalid):
    source,root=own
    monkeypatch.setattr(vault,"list_backups",lambda *a,**k:pytest.fail("invalid cap cannot inventory"))
    with pytest.raises(ValueError,match="invalid_absolute_backup_deadline"):
        vault.apply_backup_retention(root,deadline=invalid)

def test_budget_spent_publishing_manifest_does_not_start_database_publication(own,monkeypatch):
    source,root=own;now=clock(monkeypatch);original=vault.os.replace;destinations=[]
    def slow(src,dst):
        destinations.append(Path(dst).suffix)
        original(src,dst)
        if Path(dst).suffix==".json":now[0]+=16
    monkeypatch.setattr(vault.os,"replace",slow)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is False
    assert result["failure_stage"]=="PUBLICATION" and destinations==[".json"]
    assert vault.list_backups(root)==[]
    assert not list((root/"backups").glob("database_*.json"))

@pytest.mark.parametrize("receipt",[
    {"backup_created":True},
    {"ok":None,"backup_created":True},
    {"ok":1,"backup_created":True},
    {"ok":"true","backup_created":True},
])
def test_unproven_ok_cannot_authorize_the_daily_success_record(app_module,receipt):
    assert app_module._automatic_backup_succeeded(receipt) is False

@pytest.mark.parametrize("receipt",[
    {"backup_created":True},
    {"ok":None,"backup_created":True},
    {"ok":0,"backup_created":True},
    {"ok":1,"backup_created":True},
    {"ok":"true","backup_created":True},
    {"ok":False,"backup_created":True},
    {"ok":True,"backup_created":True},
    {"ok":False,"backup_created":False},
    {"ok":True,"backup_created":None},
    {},
    {"ok":True,"backup_created":1},
    {"ok":None,"backup_created":False},
])
@pytest.mark.parametrize("existing_claim",[False,True])
def test_stored_daily_success_distinguishes_uncertain_publication_from_retry(
    app_module,monkeypatch,receipt,existing_claim,
):
    # Handler-level acceptance, not HTTP middleware coverage. All SQL is in the
    # original supervisor-owned App DB; the physical backup boundary is replaced.
    a=app_module;calls=[];recorded=[]
    monkeypatch.setenv("AUTOMATION_SECRET","owned-backup-secret")
    monkeypatch.setenv("DATA_BACKUP_ENABLED","1")
    stored={"time":a.today_iso()+"T03:00:00+01:00","result":receipt}
    monkeypatch.setattr(a,"automation_get",lambda key,default=None:
        stored if key=="last_successful_data_backup_call" else default)
    monkeypatch.setattr(a,"automation_safe_set",lambda key,value:recorded.append(key))
    def uncertain(*args,**kwargs):
        calls.append(kwargs)
        return {"ok":False,"backup_created":None,"status":"OWNED_UNCERTAIN"}
    monkeypatch.setattr(a,"create_sqlite_backup",uncertain)
    with sqlite3.connect(a.DB_PATH) as conn:
        a.ensure_automation_schema_conn(conn)
        conn.execute("DELETE FROM automation_dedupe WHERE job_key='data_backup'")
        if existing_claim:
            assert a.v818_claim_dedupe(conn,"data_backup",
                "v941:data_backup_lock:"+a.today_iso(),ttl_hours=1)
        prior_claims=conn.execute("SELECT * FROM automation_dedupe WHERE job_key='data_backup'").fetchall()
    def invoke():
        with a.app.test_request_context("/api/automation/data-backup/run",method="POST",
                headers={"X-Automation-Secret":"owned-backup-secret"}):
            return a.api_automation_data_backup_run().get_json()
    first=invoke();second=invoke()
    proven=receipt.get("ok") is True and receipt.get("backup_created") is True
    uncertain=not proven and receipt.get("backup_created") is not False
    if proven:
        assert first["status"]==second["status"]=="SKIPPED_ALREADY_DONE"
    elif uncertain:
        assert first["status"]==second["status"]=="SKIPPED_PRIOR_BACKUP_UNCERTAIN"
        assert first["ok"] is False and first["backup_created"] is None
    else:
        assert first["status"]==("SKIPPED_ALREADY_RUNNING" if existing_claim else "OWNED_UNCERTAIN")
        assert second["status"]=="SKIPPED_ALREADY_RUNNING"
    attempted=not proven and not uncertain and not existing_claim
    assert len(calls)==int(attempted)
    with sqlite3.connect(a.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_dedupe WHERE job_key='data_backup'").fetchone()[0]==int(existing_claim or attempted)
        if not attempted:
            assert conn.execute("SELECT * FROM automation_dedupe WHERE job_key='data_backup'").fetchall()==prior_claims
    assert "last_successful_data_backup_call" not in recorded
    assert stored=={"time":a.today_iso()+"T03:00:00+01:00","result":receipt}

def test_real_owned_producer_receipts_feed_the_strict_success_rule(own,app_module,monkeypatch):
    source,root=own
    complete=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert complete["ok"] is True and complete["backup_created"] is True
    assert app_module._automatic_backup_succeeded(complete) is True
    monkeypatch.setattr(vault,"apply_backup_retention",lambda *a,**k:{"ok":False,"removed":[],"kept":None})
    partial=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert partial["ok"] is False and partial["backup_created"] is True
    assert partial["sha256"] and partial["records_summary"]=={"users":1}
    assert app_module._automatic_backup_succeeded(partial) is False

@pytest.mark.parametrize("publication",[True,None,False])
def test_outer_lock_finalization_keeps_the_inner_publication_receipt(own,app_module,monkeypatch,publication):
    from contextlib import contextmanager
    source,root=own
    original_lock=vault.backup_directory_lock
    original_inner=vault._create_sqlite_backup_locked
    def inner(*args,**kwargs):
        if publication is True:return original_inner(*args,**kwargs)
        return {"ok":False,"backup_created":publication,"failure_stage":"OWNED_PRIOR"}
    @contextmanager
    def failed_exit(*args,**kwargs):
        with original_lock(*args,**kwargs):yield
        raise OSError("owned close failure")
    monkeypatch.setattr(vault,"_create_sqlite_backup_locked",inner)
    monkeypatch.setattr(vault,"backup_directory_lock",failed_exit)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is publication
    assert result["failure_stage"]=="LOCK_RELEASE"
    assert app_module._automatic_backup_succeeded(result) is False
    if publication is True:
        assert result["sha256"]==vault.sha256_file(result["path"])
        assert result["records_summary"]=={"users":1}
        assert result["retention"]["ok"] is True
        assert vault.validate_backup(root,result["backup_file"])["ok"] is True
    else:
        assert result["prior_failure_stage"]=="OWNED_PRIOR"

def test_an_invoked_inner_without_a_receipt_does_not_prove_nonpublication(own,monkeypatch):
    source,root=own
    def missing(*args,**kwargs):raise OSError("owned missing receipt")
    monkeypatch.setattr(vault,"_create_sqlite_backup_locked",missing)
    result=vault.create_sqlite_backup(source,root,"OWNED",backup_type="auto")
    assert result["ok"] is False and result["backup_created"] is None
    assert result["failure_stage"]=="UNKNOWN"


def _force_compact_capacity(monkeypatch):
    monkeypatch.setattr(vault, "ensure_backup_capacity", lambda *a, **k: {
        "ok": False, "error": "backup_storage_insufficient", "snapshot_bytes": 2**30,
        "required_bytes": 2**30 + 64 * 1024**2, "free_after": 64 * 1024**2,
    })


def test_compact_capacity_stops_at_the_original_cap_between_sqlite_reads(own, monkeypatch):
    source, root = own
    now = clock(monkeypatch)
    original = vault.connect_readonly
    queries, closed, disk_calls = [], [], []
    class OwnedRead:
        def __init__(self): self.conn = original(source)
        def execute(self, sql, *args):
            cursor = self.conn.execute(sql, *args)
            if sql in ("PRAGMA page_count", "PRAGMA freelist_count", "PRAGMA page_size"):
                queries.append(sql)
            if sql == "PRAGMA page_count": now[0] += 16
            return cursor
        def set_progress_handler(self, *args): return self.conn.set_progress_handler(*args)
        def close(self): self.conn.close(); closed.append(True)
    monkeypatch.setattr(vault, "connect_readonly", lambda *a: OwnedRead())
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda *a: (disk_calls.append(True), type("OwnedDisk", (), {"free": 2**31})())[1])
    _force_compact_capacity(monkeypatch)
    result = vault.create_sqlite_backup(source, root, "OWNED", backup_type="auto")
    assert result["error"] == "backup_snapshot_timeout"
    assert result["failure_stage"] == "CAPACITY" and result["backup_created"] is False
    assert queries == ["PRAGMA page_count"] and closed == [True] and disk_calls == []
    assert not list((root / "backups").glob("database_*"))


def test_compact_capacity_carries_original_cap_through_disk_check(own, monkeypatch):
    from types import SimpleNamespace
    source, root = own
    now = clock(monkeypatch)
    original = vault._compact_snapshot_capacity
    seen = []
    def observe(*args, **kwargs):
        seen.append(kwargs.get("deadline"))
        return original(*args, **kwargs)
    def slow_disk(*args):
        now[0] += 16
        return SimpleNamespace(free=2**31, total=2**32)
    monkeypatch.setattr(vault, "_compact_snapshot_capacity", observe)
    monkeypatch.setattr(vault.shutil, "disk_usage", slow_disk)
    _force_compact_capacity(monkeypatch)
    result = vault.create_sqlite_backup(source, root, "OWNED", backup_type="auto")
    assert result["error"] == "backup_snapshot_timeout" and result["backup_created"] is False
    assert result["failure_stage"] == "CAPACITY" and seen == [115.0]
    assert not list((root / "backups").glob("database_*"))


@pytest.mark.parametrize("invalid", [True, 0, -1, "115", float("nan"), float("inf")])
def test_compact_capacity_rejects_invalid_cap_before_open(own, monkeypatch, invalid):
    source, root = own
    monkeypatch.setattr(vault, "connect_readonly", lambda *a: pytest.fail("invalid cap cannot open"))
    with pytest.raises(ValueError, match="invalid_absolute_backup_deadline"):
        vault._compact_snapshot_capacity(source, root, deadline=invalid)


def test_compact_capacity_expired_entry_cannot_open_sqlite(own, monkeypatch):
    source, root = own
    clock(monkeypatch)
    monkeypatch.setattr(vault, "connect_readonly", lambda *a: pytest.fail("expired cap cannot open"))
    with pytest.raises(sqlite3.OperationalError, match="backup_snapshot_timeout"):
        vault._compact_snapshot_capacity(source, root, deadline=99.0)


def test_compact_capacity_clamps_sqlite_wait_to_remaining_time_and_closes(own, monkeypatch):
    source, root = own
    clock(monkeypatch)
    original = vault.connect_readonly
    waits, progress, closed = [], [], []
    class OwnedRead:
        def __init__(self): self.conn = original(source)
        def execute(self, sql, *args):
            result = self.conn.execute(sql, *args)
            if sql.startswith("PRAGMA busy_timeout="):
                waits.append(self.conn.execute("PRAGMA busy_timeout").fetchone()[0])
            return result
        def set_progress_handler(self, callback, count):
            progress.append((callback(), count))
            return self.conn.set_progress_handler(callback, count)
        def close(self): self.conn.close(); closed.append(True)
    monkeypatch.setattr(vault, "connect_readonly", lambda *a: OwnedRead())
    result = vault._compact_snapshot_capacity(source, root, deadline=100.020)
    assert result["reason_code"] == "NO_REUSABLE_PAGES"
    assert len(waits) == 1 and 1 <= waits[0] <= 20
    assert progress == [(0, 1000)] and closed == [True]


def test_compact_capacity_sqlite_error_preserves_timeout_classification(own, monkeypatch):
    source, root = own
    now = clock(monkeypatch)
    original = vault.connect_readonly
    closed = []
    class OwnedRead:
        def __init__(self): self.conn = original(source)
        def execute(self, sql, *args):
            if sql == "PRAGMA page_count":
                now[0] = 116.0
                raise sqlite3.OperationalError("interrupted")
            return self.conn.execute(sql, *args)
        def set_progress_handler(self, *args): return self.conn.set_progress_handler(*args)
        def close(self): self.conn.close(); closed.append(True)
    monkeypatch.setattr(vault, "connect_readonly", lambda *a: OwnedRead())
    with pytest.raises(sqlite3.OperationalError, match="backup_snapshot_timeout"):
        vault._compact_snapshot_capacity(source, root, deadline=115.0)
    assert closed == [True]


def test_compact_capacity_real_error_before_cap_stays_a_failed_check(own, monkeypatch):
    source, root = own
    clock(monkeypatch)
    def fail(*args): raise sqlite3.OperationalError("owned unreadable")
    monkeypatch.setattr(vault, "connect_readonly", fail)
    result = vault._compact_snapshot_capacity(source, root, deadline=115.0)
    assert result == {"ok": False, "reason_code": "CAPACITY_CHECK_FAILED", "method": "vacuum_into"}


def test_legitimate_fast_compact_copy_and_legacy_no_cap_preserve_source(own, monkeypatch):
    from types import SimpleNamespace
    source, root = own
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE spare(payload)")
        conn.executemany("INSERT INTO spare VALUES(?)", [("x" * 4096,)] * 100)
        conn.execute("DROP TABLE spare")
    clock(monkeypatch)
    monkeypatch.setattr(vault.shutil, "disk_usage", lambda *a: SimpleNamespace(free=2**31, total=2**32))
    legacy = vault._compact_snapshot_capacity(source, root)
    bounded = vault._compact_snapshot_capacity(source, root, deadline=115.0)
    assert legacy == bounded and legacy["reason_code"] == "READY"
    _force_compact_capacity(monkeypatch)
    result = vault.create_sqlite_backup(source, root, "OWNED", backup_type="auto")
    assert result["ok"] is True and result["backup_created"] is True
    assert result["storage"]["method"] == "vacuum_into"
    assert vault.validate_backup(root, result["backup_file"])["ok"] is True
    with sqlite3.connect(source) as conn:
        assert conn.execute("SELECT name FROM users").fetchall() == [("Owned",)]
