"""Owned SQLite only; Linux child checks require the dedicated offline CI step."""
import os
import sqlite3
import sys

import pytest
from tools.startup_cleanup_index_worker import admit, run_owned

@pytest.fixture(autouse=True)
def isolated_process_admission(tmp_path, monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    monkeypatch.setattr(worker, "_lease_path", lambda: tmp_path / "startup-admission.lock")
    if sys.platform != "linux":
        # Windows cannot validate flock/pass_fds. Transport tests below use only
        # simulated children; the actual lease is covered by the Linux CI step.
        class SimulatedLease:
            fd = 77
            closed = False
            def close(self): self.closed = True
        monkeypatch.setattr(worker, "_acquire_process_lease", SimulatedLease)


FACTS=dict(memory_limit=536870900,memory_current=415854600,free_bytes=5635600384,remaining=2.0)

@pytest.mark.parametrize("field",["memory_limit","memory_current","free_bytes"])
@pytest.mark.parametrize("value",[None,True,-1])
def test_unknown_capacity_never_spawns(field,value):
    facts=dict(FACTS);facts[field]=value
    assert admit(caller_in_transaction=False,**facts)=="UNKNOWN_CAPACITY"

def test_active_caller_transaction_is_not_touched(tmp_path):
    c=sqlite3.connect(tmp_path/"owned.db");c.execute("CREATE TABLE caller_work(v)")
    c.execute("INSERT INTO caller_work VALUES(1)")
    assert run_owned("not-opened",caller=c,**FACTS)=={"status":"DEFER_CALLER_TRANSACTION"}
    assert c.in_transaction and c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    c.rollback();c.close()

@pytest.mark.parametrize("override,expected",[
    ({"memory_current":500000000},"MEMORY_NOT_ADMITTED"),
    ({"remaining":3.0},"TIME_NOT_ADMITTED"),
    ({"free_bytes":0},"DISK_NOT_ADMITTED"),
])
def test_limits_reject_without_child(override,expected):
    assert admit(caller_in_transaction=False,**dict(FACTS,**override))==expected

native=pytest.mark.skipif(sys.platform!="linux" or os.getenv("NEMESIS_INDEX_CHILD_QA")!="1",
                          reason="Requires dedicated clean Linux child containment CI")

def owned(tmp_path):
    path=tmp_path/"owned.db";c=sqlite3.connect(path)
    c.execute("CREATE TABLE matches(id,home_team,away_team,source)")
    c.execute("CREATE TABLE caller_work(v)")
    c.executemany("INSERT INTO matches VALUES(?,?,?,?)",[(i,"Local","Visitante","source") for i in range(5000)])
    c.execute("ALTER TABLE matches ADD COLUMN raw_json BLOB")
    c.execute("UPDATE matches SET raw_json=zeroblob(2048)")
    c.execute("INSERT INTO caller_work VALUES(1)");c.commit()
    return path,c

@native
def test_clean_child_creates_index_and_preserves_committed_work(tmp_path):
    path,c=owned(tmp_path)
    assert run_owned(path,caller=c,**FACTS)=={"status":"READY"}
    assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==5000
    assert any("COVERING INDEX idx_matches_startup_cleanup" in row[3] for row in c.execute(
        "EXPLAIN QUERY PLAN SELECT id,home_team,away_team,source FROM matches"))
    c.close()

@native
def test_other_writer_lock_falls_back_without_touching_its_work(tmp_path):
    path,c=owned(tmp_path);other=sqlite3.connect(path);other.execute("INSERT INTO caller_work VALUES(2)")
    assert run_owned(path,caller=c,**FACTS)=={"status":"FALLBACK"}
    assert other.in_transaction and other.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==2
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='idx_matches_startup_cleanup'").fetchone()
    other.rollback();other.close();c.close()

@native
def test_address_limit_failure_keeps_original_data_and_no_partial_index(tmp_path):
    path,c=owned(tmp_path)
    c.execute("DELETE FROM matches")
    value="q"*(8*1024*1024)
    c.executemany("INSERT INTO matches(id,home_team,away_team,source) VALUES(?,?,?,?)",[(i,value,"Visitante","source") for i in range(8)])
    c.commit()
    result=run_owned(path,caller=c,**FACTS)
    assert result["status"] in {"FALLBACK","OUTCOME_UNKNOWN"}
    assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==8
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='idx_matches_startup_cleanup'").fetchone()
    assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    c.close()


def test_post_commit_timeout_never_claims_absence_or_rollback(tmp_path, monkeypatch):
    import json
    import subprocess
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    class CommittedChild:
        returncode=0
        def __init__(self,*args,**kwargs): pass
        def communicate(self,data=None,timeout=None):
            if data:
                request=json.loads(data)
                with sqlite3.connect(request["path"]) as child:
                    child.execute(worker.DDL)
                raise subprocess.TimeoutExpired("owned-postcommit-pause", timeout)
            return b"",None
        def kill(self): pass
        def poll(self): return 0
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.subprocess,"Popen",CommittedChild)
    assert worker.run_owned(path,caller=c,**FACTS)=={"status":"OUTCOME_UNKNOWN"}
    assert c.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
    assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    c.close()


def test_resolution_uses_entry_budget_and_never_launches_after_expiry(tmp_path, monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    from pathlib import Path
    path,c=owned(tmp_path)
    clock=[100.0]
    original=Path.resolve
    def delayed(self,*args,**kwargs):
        clock[0]+=.15
        return original(self,*args,**kwargs)
    def forbidden(*args,**kwargs):
        raise AssertionError("No launch after resolution consumed budget")
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.time,"monotonic",lambda:clock[0])
    monkeypatch.setattr(Path,"resolve",delayed)
    monkeypatch.setattr(worker.subprocess,"Popen",forbidden)
    assert worker.run_owned(path,caller=c,**dict(FACTS,remaining=.1))=={"status":"DEFER_DEADLINE_BEFORE_LAUNCH"}
    assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    c.close()


def test_disappeared_target_is_handled_without_launch(tmp_path, monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    monkeypatch.setattr(worker.sys,"platform","linux")
    assert worker.run_owned(tmp_path/"absent.db",caller=c,**FACTS)=={"status":"CHILD_NOT_STARTED"}
    assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    c.close()


def test_unreaped_child_retains_admission_without_unbounded_wait(tmp_path, monkeypatch):
    import subprocess
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    launches=[]
    class UnreapedChild:
        returncode=None
        kills=0
        def __init__(self,*args,**kwargs): launches.append(self)
        def communicate(self,data=None,timeout=None):
            assert data is not None and timeout is not None, "Unbounded cleanup wait"
            raise subprocess.TimeoutExpired("owned-delayed-reap",timeout)
        def kill(self): self.kills+=1
        def poll(self): return self.returncode
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.subprocess,"Popen",UnreapedChild)
    monkeypatch.setattr(worker,"_pending_children",[],raising=False)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"OUTCOME_UNKNOWN"}
        assert len(worker._pending_children)==1 and launches[0].kills==1
        held=launches[0]._startup_index_lease
        assert held.fd is not None
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"DEFER_UNREAPED_CHILD"}
        assert len(launches)==1 and launches[0].kills==1
        launches[0].returncode=-9
        assert worker._reap_pending() is True
        assert worker._pending_children==[]
        assert launches[0]._startup_index_lease is None
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    finally:
        c.close()


def test_failed_kill_keeps_unknown_and_retains_child(tmp_path, monkeypatch):
    import subprocess
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    class KillErrorChild:
        returncode=None
        def __init__(self,*args,**kwargs): pass
        def communicate(self,data=None,timeout=None):
            assert data is not None and timeout is not None, "Unbounded cleanup wait"
            raise subprocess.TimeoutExpired("owned-kill-error",timeout)
        def kill(self): raise OSError("controlled kill failure")
        def poll(self): return None
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.subprocess,"Popen",KillErrorChild)
    monkeypatch.setattr(worker,"_pending_children",[],raising=False)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"OUTCOME_UNKNOWN"}
        assert len(worker._pending_children)==1
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"DEFER_UNREAPED_CHILD"}
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    finally:
        c.close()


@native
def test_process_admission_serializes_independent_open_descriptions():
    import tools.startup_cleanup_index_worker as worker
    first=worker._acquire_process_lease()
    assert first is not None
    try:
        # Separate open-file descriptions have the same conflict semantics
        # whether they originate here or in different web processes.
        assert worker._acquire_process_lease() is None
    finally:
        first.close()
    again=worker._acquire_process_lease()
    assert again is not None
    again.close()


@native
def test_process_admission_rejects_replaced_inode(monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    from types import SimpleNamespace
    original=worker.Path.stat
    def replaced(self,*args,**kwargs):
        observed=original(self,*args,**kwargs)
        return SimpleNamespace(st_dev=observed.st_dev,st_ino=observed.st_ino+1)
    monkeypatch.setattr(worker.Path,"stat",replaced)
    with pytest.raises(OSError,match="replaced"):
        worker._acquire_process_lease()


def test_failed_launch_releases_its_owned_admission(tmp_path, monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    class Lease:
        fd=77
        closed=False
        def close(self): self.closed=True
    lease=Lease()
    def failed(*args,**kwargs):
        assert kwargs["pass_fds"]==(77,)
        raise OSError("controlled launch failure")
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker,"_acquire_process_lease",lambda:lease)
    monkeypatch.setattr(worker.subprocess,"Popen",failed)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"CHILD_NOT_STARTED"}
        assert lease.closed
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    finally:
        c.close()


@native
def test_inherited_lease_survives_parent_descriptor_close():
    import select
    import subprocess
    import tools.startup_cleanup_index_worker as worker
    lease=worker._acquire_process_lease()
    child=None
    try:
        child=subprocess.Popen([sys.executable,"-I","-S","-c",
            "import os,sys; os.write(1,b'held\\n'); sys.stdin.buffer.read(1)"],
            env={},close_fds=True,pass_fds=(lease.fd,),stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        assert select.select([child.stdout],[],[],2)[0]
        assert child.stdout.readline()==b"held\n"
        lease.close()
        assert child.poll() is None
        assert worker._acquire_process_lease() is None
    finally:
        lease.close()
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=2)
    again=worker._acquire_process_lease()
    assert again is not None
    again.close()


def test_other_caller_database_is_rejected_before_launch(tmp_path, monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    other=tmp_path/"other.db"
    with sqlite3.connect(other) as conn:
        conn.execute("CREATE TABLE untouched(v)")
    def forbidden(*args,**kwargs):
        raise AssertionError("Wrong caller database must never launch")
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.subprocess,"Popen",forbidden)
    try:
        assert worker.run_owned(other,caller=c,**FACTS)=={"status":"CALLER_TARGET_MISMATCH"}
        assert not c.in_transaction
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
        with sqlite3.connect(other) as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
    finally:
        c.close()


def test_memory_caller_does_not_authorize_file_target(tmp_path, monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path,owned_conn=owned(tmp_path)
    c=sqlite3.connect(":memory:")
    def forbidden(*args,**kwargs):
        raise AssertionError("In-memory caller has no file identity")
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.subprocess,"Popen",forbidden)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"CALLER_IDENTITY_UNKNOWN"}
        assert not c.in_transaction
    finally:
        c.close();owned_conn.close()
