"""Small OWNED Linux RLIMIT experiment, never a production admission gate."""
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
import pytest
from tools import startup_normalizer_index_worker as owner

FSIZE=256*1024
NATIVE=pytest.mark.skipif(sys.platform!="linux" or os.getenv("NEMESIS_INDEX_CHILD_QA")!="1",
    reason="Original dedicated clean Linux native lane required")


def database(path, *, wide):
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]=="wal"
        conn.execute("CREATE TABLE matches(id TEXT PRIMARY KEY,kickoff_iso TEXT,updated_at TEXT,match_date TEXT)")
        conn.execute("CREATE TABLE committed_work(id INTEGER PRIMARY KEY,value TEXT)")
        conn.execute("INSERT INTO committed_work VALUES(7,'confirmed-before-child')")
        conn.execute("CREATE TABLE existing_padding(value BLOB)")
        conn.execute("INSERT INTO existing_padding VALUES(zeroblob(2097152))")
        count=2048 if wide else 64
        key=("k"*1024) if wide else "2026-12-04T20:00:00+00:00"
        conn.executemany("INSERT INTO matches VALUES(?,?,?,?)",
            ((str(i),"2026-12-04T20:00:00+00:00",key,"2026-12-04") for i in range(count)))
        conn.commit();assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]==0
    return count


def footprint(path):
    result={}
    for name,suffix in (("main",""),("wal","-wal"),("shm","-shm")):
        try:
            s=Path(str(path)+suffix).stat()
            result[name]={"size":s.st_size,"allocated":s.st_blocks*512}
        except FileNotFoundError:result[name]=None
        except AttributeError:
            result[name]={"size":Path(str(path)+suffix).stat().st_size,"allocated":None}
    return result


def test_owned_geometry_is_larger_than_child_ceiling_and_keys_need_more_writes(tmp_path):
    path=tmp_path/"owned.db";count=database(path,wide=True)
    with closing(sqlite3.connect(path)) as conn:
        assert path.stat().st_size>FSIZE
        assert conn.execute("SELECT SUM(length(CAST(updated_at AS BLOB))) FROM matches").fetchone()[0]>FSIZE
        assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==count
        assert conn.execute("SELECT * FROM committed_work").fetchall()==[(7,"confirmed-before-child")]


def attempt(tmp_path,monkeypatch,*,wide,default_signal=False,temp_file=False):
    assert "app" not in sys.modules
    path=tmp_path/"own.sqlite";count=database(path,wide=wide)
    monkeypatch.setattr(owner,"_lease_path",lambda:tmp_path/"owner.lock")
    parent_limits=None
    import resource
    parent_limits={str(k):resource.getrlimit(k) for k in (
        resource.RLIMIT_AS,resource.RLIMIT_CPU,resource.RLIMIT_FSIZE,resource.RLIMIT_NOFILE)}
    started=time.monotonic();deadline=started+owner.MAX_SECONDS
    lease=owner._acquire_process_lease();assert lease is not None
    proc=None;source=None
    try:
        source=owner._open_source_caller(path)
        assert owner._source_caller_identity(source) is not None
        before=footprint(path)
        assert before["main"]["size"]>FSIZE
        assert before["wal"] is None or before["wal"]["size"]<FSIZE
        identity=path.stat()
        request={"path":str(path),"deadline":deadline,"fsize":FSIZE,
                 "signal_default":default_signal,"temp_file":temp_file,
                 "lease_fd":lease.fd,"lease_path":str(owner._lease_path()),
                 "target_identity":[identity.st_dev,identity.st_ino]}
        assert time.monotonic()<deadline
        command=[sys.executable,"-I","-S",str(Path(owner.__file__).with_name("startup_fsize_containment_probe.py")),"--owned-child"]
        proc=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,env={},close_fds=True,pass_fds=(lease.fd,))
        proc._startup_index_lease=lease
        try:
            out,_=proc.communicate((json.dumps(request)+"\n").encode(),timeout=max(.001,deadline-time.monotonic()))
        finally:
            owner._stop_or_retain(proc)
        assert owner._reap_pending(), "Unknown reap is not experiment acceptance"
        reaped_at=time.monotonic()
        assert reaped_at<deadline, "Original two-second attempt includes preparation/open/close/reap"
        assert len(out)<=16384
        records=[json.loads(line) for line in out.decode().splitlines()]
        limits=next((x for x in records if x.get("event")=="limits"),None)
        outcome=next((x for x in records if x.get("event")=="result"),None)
        assert limits and limits["as"]<=48*1024**2 and limits["cpu"]<=2
        assert limits["fsize"]==FSIZE and limits["nofile"]<=16
        after_child=footprint(path)
        # New RO request after actual reap: exception/signal alone proves nothing.
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as reader:
            integrity=reader.execute("PRAGMA integrity_check").fetchone()[0]
            witness=reader.execute("SELECT * FROM committed_work").fetchall()
            actual_count=reader.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
            index=reader.execute("SELECT sql FROM sqlite_master WHERE name=?",(owner.INDEX,)).fetchone()
        checkpoint=None
        if not wide:
            # OWNED observer only, after the limited child's outcome is recorded.
            # Shows what the existing unbounded parent checkpoint can do later.
            checkpoint=list(source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
        after_parent=footprint(path)
        result={"case":"wide" if wide else "small",
            "signal_default":default_signal,"temp_store":"FILE" if temp_file else "MEMORY",
            "child_returncode":proc.returncode,"limits":limits,"child_result":outcome,
            "before":before,"after_child":after_child,"after_parent_checkpoint":after_parent,
            "parent_checkpoint":checkpoint,"index_present_after_child":index is not None,
            "index_sql_exact":index is not None and index[0]==owner.DDL.replace(" IF NOT EXISTS","",1),
            "integrity":integrity,"confirmed_work_preserved":witness==[(7,"confirmed-before-child")],
            "match_count_preserved":actual_count==count,
            "limited_attempt_seconds_to_reap":reaped_at-started,
            "original_deadline_seconds":owner.MAX_SECONDS,
            "cgroup_cache_upper_bound":None,
            "temporary_peak_scope":"Progress-callback samples only; no absence or hard peak inferred",
            "containment_admitted":False}
        assert parent_limits=={str(k):resource.getrlimit(k) for k in (
            resource.RLIMIT_AS,resource.RLIMIT_CPU,resource.RLIMIT_FSIZE,resource.RLIMIT_NOFILE)}
        print("FSIZE_EXPERIMENT "+json.dumps(result,sort_keys=True),flush=True)
        return result
    finally:
        if source is not None:source.close()
        if proc is None:lease.close()
        assert "app" not in sys.modules


@NATIVE
@pytest.mark.parametrize("default_signal",[False,True])
def test_wide_index_cannot_be_called_rolled_back_until_reopened(tmp_path,monkeypatch,default_signal):
    value=attempt(tmp_path,monkeypatch,wide=True,default_signal=default_signal)
    assert value["integrity"]=="ok" and value["confirmed_work_preserved"] and value["match_count_preserved"]
    assert value["index_present_after_child"] is False
    if default_signal:
        assert value["child_returncode"]==-signal.SIGXFSZ
    else:
        assert value["child_returncode"]==0 and value["child_result"]["error_name"] in {
            "SQLITE_IOERR_WRITE","SQLITE_FULL","SQLITE_IOERR"}
    assert value["after_child"]["wal"] is None or value["after_child"]["wal"]["size"]<=FSIZE


@NATIVE
def test_small_commit_checkpoint_is_independently_reopened(tmp_path,monkeypatch):
    value=attempt(tmp_path,monkeypatch,wide=False)
    assert value["integrity"]=="ok" and value["confirmed_work_preserved"] and value["match_count_preserved"]
    assert value["index_present_after_child"] and value["index_sql_exact"]
    assert value["parent_checkpoint"][0]==0
    # The per-file cap belongs to the child, not later normal parent checkpoints.
    assert value["after_parent_checkpoint"]["main"]["size"]>value["before"]["main"]["size"]
    assert value["containment_admitted"] is False


@NATIVE
def test_file_sorter_failure_does_not_certify_temporary_or_cache_peak(tmp_path,monkeypatch):
    value=attempt(tmp_path,monkeypatch,wide=True,temp_file=True)
    assert value["integrity"]=="ok" and value["confirmed_work_preserved"] and value["match_count_preserved"]
    assert value["index_present_after_child"] is False
    assert value["child_returncode"]==0 and value["child_result"]["error_name"] in {
        "SQLITE_IOERR_WRITE","SQLITE_FULL","SQLITE_IOERR"}
    assert value["cgroup_cache_upper_bound"] is None


@pytest.mark.parametrize("fails",[False,True])
def test_pin_is_not_released_before_confirmed_sqlite_close(monkeypatch,fails):
    from types import SimpleNamespace
    from tools import startup_fsize_containment_probe as probe
    closed=[]
    class OwnConnection:
        def close(self):
            if fails:raise sqlite3.OperationalError("OWNED_CLOSE_UNKNOWN")
    monkeypatch.setattr(probe,"os",SimpleNamespace(close=closed.append))
    result={"close_returned":False}
    probe._close_target(OwnConnection(),17,result)
    assert closed==([] if fails else [17])
    assert result["close_returned"] is (not fails)
