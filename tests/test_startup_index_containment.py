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
    if sys.platform=="linux" and os.getenv("NEMESIS_INDEX_CHILD_QA")=="1":
        import tools.startup_cleanup_index_worker as worker
        c.close()
        c=worker._open_source_caller(path)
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
    # Transport-only fault model; real opened-identity authorization is tested separately.
    monkeypatch.setattr(worker,"_caller_target_status",lambda caller,target:None)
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
    # Transport-only fault model; real opened-identity authorization is tested separately.
    monkeypatch.setattr(worker,"_caller_target_status",lambda caller,target:None)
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
    # Transport-only fault model; real opened-identity authorization is tested separately.
    monkeypatch.setattr(worker,"_caller_target_status",lambda caller,target:None)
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
    # Transport-only fault model; real opened-identity authorization is tested separately.
    monkeypatch.setattr(worker,"_caller_target_status",lambda caller,target:None)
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
    # Transport-only fault model; real opened-identity authorization is tested separately.
    monkeypatch.setattr(worker,"_caller_target_status",lambda caller,target:None)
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


@pytest.mark.parametrize("before,after,expected",[
    ({5:(1,10)},{5:(1,10),8:(1,20)},False),
    ({5:(1,10)},{5:(1,10),8:(1,10)},True),
    ({5:(1,10)},{5:(1,10),8:(1,10),9:(1,20)},False),
    ({5:(1,10)},{5:(1,10)},False),
])
def test_bound_target_requires_its_new_sqlite_descriptor(before,after,expected):
    from tools.startup_cleanup_index_worker import _new_target_descriptor
    # The inherited/existing pin alone is never evidence of SQLite's new target.
    assert _new_target_descriptor(before,after,(1,10)) is expected


@native
def test_replacement_before_child_open_never_indexes_new_database(tmp_path,monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    original_popen=worker.subprocess.Popen
    replacement=tmp_path/"closed-before-child.db"
    new_database=sqlite3.connect(replacement)
    new_database.execute("CREATE TABLE matches(id,home_team,away_team,source)")
    new_database.execute("INSERT INTO matches VALUES(99,'Other','Fixture','owned')")
    new_database.commit();new_database.close()
    def substitute(*args,**kwargs):
        path.rename(tmp_path/"original-open-database.db")
        replacement.rename(path)
        return original_popen(*args,**kwargs)
    monkeypatch.setattr(worker.subprocess,"Popen",substitute)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"FALLBACK"}
        assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==5000
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
        # End A's WAL lifecycle before opening replacement B under that name.
        c.close()
        with sqlite3.connect(path) as new_database:
            assert new_database.execute("SELECT id FROM matches").fetchone()[0]==99
            assert not new_database.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
    finally:
        c.close()


@native
@pytest.mark.parametrize("mode",["replace","remove"])
def test_clean_child_detects_change_after_pin_before_sqlite_open(tmp_path,mode):
    import json
    import subprocess
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    c.close()
    script="""
import importlib.util,json,sqlite3,sys
from pathlib import Path
r=json.loads(sys.stdin.read())
spec=importlib.util.spec_from_file_location('owned_worker',r['worker'])
w=importlib.util.module_from_spec(spec);spec.loader.exec_module(w)
p=Path(r['path']);original=p.stat();expected=[original.st_dev,original.st_ino]
connect=sqlite3.connect
old=p.with_name('before-open-original.db')
def substitute(*args,**kwargs):
    p.rename(old)
    if r['mode']=='replace':
        with connect(p) as other:
            other.execute('CREATE TABLE matches(id,home_team,away_team,source)')
            other.execute("INSERT INTO matches VALUES(99,'Other','Fixture','owned')")
    return connect(*args,**kwargs)
w.sqlite3.connect=substitute
try:
    conn,pin=w._open_bound_target(p,expected)
except (OSError,sqlite3.Error):
    result={'status':'REJECTED','new_exists':p.exists()}
else:
    conn.close();w.os.close(pin)
    result={'status':'WRONGLY_ACCEPTED'}
with connect(old) as original_db:
    result['original_rows']=original_db.execute('SELECT COUNT(*) FROM matches').fetchone()[0]
    result['original_index']=bool(original_db.execute('SELECT 1 FROM sqlite_master WHERE name=?',(w.INDEX,)).fetchone())
if p.exists():
    with connect(p) as other:
        result['new_id']=other.execute('SELECT id FROM matches').fetchone()[0]
        result['new_index']=bool(other.execute('SELECT 1 FROM sqlite_master WHERE name=?',(w.INDEX,)).fetchone())
print(json.dumps(result))
"""
    result=subprocess.run([sys.executable,"-I","-S","-c",script],
        input=json.dumps({"worker":worker.__file__,"path":str(path),"mode":mode}),
        text=True,capture_output=True,env={},close_fds=True,timeout=2,check=True)
    observed=json.loads(result.stdout)
    expected={"status":"REJECTED","new_exists":mode=="replace","original_rows":5000,"original_index":False}
    if mode=="replace": expected.update(new_id=99,new_index=False)
    assert observed==expected


@native
def test_bound_child_keeps_legitimate_wal_database_usable(tmp_path):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    try:
        assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0]=="wal"
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"READY"}
        assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
        assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==5000
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
    finally:
        c.close()


@pytest.mark.parametrize("text,expected",[
    ("lock: 1: POSIX ADVISORY READ 42 00:13:11691 1073741826 1073742335",{(0,19,11691)}),
    ("lock: 1: POSIX ADVISORY READ 99 00:13:11691 1073741826 1073742335",set()),
    ("lock: 1: FLOCK ADVISORY WRITE 42 00:13:11691 0 EOF",set()),
    ("lock: 1: POSIX ADVISORY READ 42 00:13:11691 123 127",set()),
    ("lock: 1: OFDLCK ADVISORY READ -1 00:13:11691 1073741826 1073742335",None),
    ("lock: unexpected format",None),
])
def test_kernel_main_lock_primitive_does_not_infer_authority(text,expected):
    from tools.startup_cleanup_index_worker import _main_lock_candidates
    assert _main_lock_candidates(text,42)==expected


@native
def test_owned_wal_kernel_observation_keeps_distinct_open_objects_separate(tmp_path):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    other_path=tmp_path/"independent-owned.db"
    other=None
    try:
        assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0]=="wal"
        c.execute("SELECT COUNT(*) FROM matches").fetchone()
        assert not c.in_transaction
        first=path.stat()
        first_id=(os.major(first.st_dev),os.minor(first.st_dev),first.st_ino)
        observed=worker._observe_main_lock_candidates()
        assert observed=={first_id}
        other=sqlite3.connect(other_path)
        other.execute("CREATE TABLE fixture(v)");other.commit()
        assert other.execute("PRAGMA journal_mode=WAL").fetchone()[0]=="wal"
        other.execute("SELECT COUNT(*) FROM fixture").fetchone()
        second=other_path.stat()
        second_id=(os.major(second.st_dev),os.minor(second.st_dev),second.st_ino)
        assert worker._observe_main_lock_candidates()=={first_id,second_id}
        assert first_id!=second_id
        # No borrowed DB descriptor was closed: the real WAL writer still works.
        c.execute("INSERT INTO caller_work VALUES(2)")
        c.rollback()
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    finally:
        if other is not None: other.close()
        c.close()


@pytest.mark.parametrize("missing_real_fd",[False,True])
def test_kernel_reader_inspects_iterator_before_auto_close(monkeypatch,missing_real_fd):
    import builtins
    import io
    from types import SimpleNamespace
    import tools.startup_cleanup_index_worker as worker
    class AutoClosingIterator:
        closed=False
        index=0
        def __enter__(self): return self
        def __exit__(self,*args): self.closed=True
        def __iter__(self): return self
        def __next__(self):
            if self.index==3:
                self.closed=True
                raise StopIteration
            name=("0","1","5")[self.index];self.index+=1
            return SimpleNamespace(name=name)
    iterator=AutoClosingIterator()
    original_scandir=worker.os.scandir
    original_open=builtins.open
    def entries(path):
        return iterator if path=="/proc/self/fdinfo" else original_scandir(path)
    def opened(path,*args,**kwargs):
        if not str(path).startswith("/proc/self/fdinfo/"):
            return original_open(path,*args,**kwargs)
        name=str(path).rsplit("/",1)[-1]
        if (name=="5" and iterator.closed) or (name=="1" and missing_real_fd):
            raise FileNotFoundError("controlled fdinfo closure")
        text=("lock: 1: POSIX ADVISORY READ %d 00:13:11691 1073741826 1073742335" % os.getpid()) if name=="0" else "pos: 0"
        return io.StringIO(text)
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.os,"scandir",entries)
    monkeypatch.setattr(builtins,"open",opened)
    assert worker._observe_main_lock_candidates()==(None if missing_real_fd else {(0,19,11691)})
    assert iterator.closed



@pytest.mark.parametrize("kind",["plain","unregistered_subclass","forged_attributes","closed"])
def test_source_caller_origin_cannot_be_supplied_by_caller(tmp_path,monkeypatch,kind):
    import tools.startup_cleanup_index_worker as worker
    monkeypatch.setattr(worker.sys,"platform","linux")
    factory=worker._SourceCaller if kind in {"unregistered_subclass","forged_attributes"} else sqlite3.Connection
    conn=sqlite3.connect(tmp_path/"untrusted-origin.db",factory=factory)
    if kind=="forged_attributes":
        conn.startup_identity=(0,19,11691)
        conn.default_unix_wal=True
    if kind=="closed": conn.close()
    try:
        assert worker._source_caller_identity(conn) is None
    finally:
        conn.close()


@native
def test_source_origin_survives_name_replacement_without_rebinding(tmp_path):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path);c.close()
    replacement_path=tmp_path/"ready-replacement.db"
    setup=sqlite3.connect(replacement_path)
    setup.execute("CREATE TABLE caller_work(v)")
    setup.execute("INSERT INTO caller_work VALUES(99)");setup.commit();setup.close()
    c=worker._open_source_caller(path)
    try:
        initial=path.stat()
        identity=(os.major(initial.st_dev),os.minor(initial.st_dev),initial.st_ino)
        assert worker._source_caller_identity(c)==identity
        c.row_factory=sqlite3.Row
        assert worker._source_caller_identity(c)==identity
        path.rename(tmp_path/"still-open-original.db")
        # Move a fully closed replacement; never let two different databases
        # concurrently share the old caller's WAL/SHM sidecar names.
        replacement_path.rename(path)
        replaced=path.stat()
        replacement=(os.major(replaced.st_dev),os.minor(replaced.st_dev),replaced.st_ino)
        assert replacement!=identity
        assert worker._source_caller_identity(c)==identity
        assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==5000
        c.execute("INSERT INTO caller_work VALUES(2)")
        assert worker._source_caller_identity(c) is None
        c.rollback()
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
        assert worker._source_caller_identity(c)==identity
    finally:
        c.close()
    assert worker._source_caller_identity(c) is None


@native
def test_source_origin_rejects_other_open_wal_objects_and_preexisting_locks(tmp_path):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path);c.close()
    c=worker._open_source_caller(path)
    other_path=tmp_path/"other-wal.db"
    setup=sqlite3.connect(other_path)
    setup.execute("CREATE TABLE fixture(v)");setup.commit();setup.close()
    other=None
    try:
        assert worker._source_caller_identity(c) is not None
        other=worker._open_source_caller(other_path)
        # New caller cannot borrow the already existing object's provenance;
        # two different live kernel objects also invalidate current uniqueness.
        assert worker._source_caller_identity(other) is None
        assert worker._source_caller_identity(c) is None
        other.close();other=None
        assert worker._source_caller_identity(c) is not None
    finally:
        if other is not None: other.close()
        c.close()


@native
@pytest.mark.parametrize("observation",[None,set(),{(0,19,999),(0,19,1000)}])
def test_source_origin_requires_complete_unique_kernel_observation(tmp_path,monkeypatch,observation):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path);c.close()
    actual=worker._observe_main_lock_candidates
    calls=0
    def observed():
        nonlocal calls
        calls+=1
        return set() if calls==1 else observation
    monkeypatch.setattr(worker,"_observe_main_lock_candidates",observed)
    c=worker._open_source_caller(path)
    monkeypatch.setattr(worker,"_observe_main_lock_candidates",actual)
    try:
        assert worker._source_caller_identity(c) is None
        assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==5000
    finally:
        c.close()



def test_matching_path_without_source_origin_never_authorizes_launch(tmp_path,monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path=tmp_path/"ordinary-wal.db"
    c=sqlite3.connect(path)
    c.execute("CREATE TABLE caller_work(v)")
    c.execute("INSERT INTO caller_work VALUES(1)");c.commit()
    assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0]=="wal"
    def forbidden(*args,**kwargs):
        raise AssertionError("Matching pathname and WAL alone cannot authorize a child")
    monkeypatch.setattr(worker.sys,"platform","linux")
    monkeypatch.setattr(worker.subprocess,"Popen",forbidden)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"CALLER_ORIGIN_UNKNOWN"}
        assert not c.in_transaction
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    finally:
        c.close()


@native
def test_replacement_before_parent_stat_rejects_new_target_without_launch(tmp_path,monkeypatch):
    import tools.startup_cleanup_index_worker as worker
    path,c=owned(tmp_path)
    replacement=tmp_path/"closed-replacement.db"
    b=sqlite3.connect(replacement)
    b.execute("CREATE TABLE matches(id,home_team,away_team,source)")
    b.execute("INSERT INTO matches VALUES(99,'Other','Fixture','owned')")
    b.commit();b.close()
    path.rename(tmp_path/"original-before-stat.db")
    replacement.rename(path)
    def forbidden(*args,**kwargs):
        raise AssertionError("Original caller A cannot authorize replacement B")
    monkeypatch.setattr(worker.subprocess,"Popen",forbidden)
    try:
        assert worker.run_owned(path,caller=c,**FACTS)=={"status":"CALLER_TARGET_MISMATCH"}
        assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==5000
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
        c.execute("INSERT INTO caller_work VALUES(2)");c.rollback()
        assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    finally:
        c.close()
    b=sqlite3.connect(path)
    try:
        assert b.execute("SELECT id FROM matches").fetchone()[0]==99
        assert not b.execute("SELECT 1 FROM sqlite_master WHERE name=?",(worker.INDEX,)).fetchone()
    finally:
        b.close()
