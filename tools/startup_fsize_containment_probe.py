"""OWNED-only RLIMIT hypothesis probe; never imported by App or runtime jobs."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time

ADDRESS_BYTES = 48*1024*1024
MAX_SECONDS = 2.0


def _emit(value):
    print(json.dumps(value,sort_keys=True),flush=True)


def _close_target(conn,pin,result):
    if conn is not None:
        try:conn.close();result["close_returned"]=True
        except sqlite3.Error as exc:result["close_error_name"]=getattr(exc,"sqlite_errorname","SQLITE_ERROR")
    if pin is not None and (conn is None or result["close_returned"]):
        os.close(pin)
    elif pin is not None:
        # Preserve the pin through process exit when SQLite close is unknown.
        result["pin_retained_until_exit"]=True


def child_main():
    import fcntl
    import resource
    raw=sys.stdin.buffer.readline(8193)
    if len(raw)>8192:raise ValueError("request")
    request=json.loads(raw)
    deadline=request["deadline"]
    if not time.monotonic()<deadline<=time.monotonic()+MAX_SECONDS:raise ValueError("deadline")
    fsize=request["fsize"]
    if type(fsize) is not int or not 32768<=fsize<=1024*1024:raise ValueError("fsize")
    for kind,limit in ((resource.RLIMIT_AS,ADDRESS_BYTES),(resource.RLIMIT_CPU,2),
                       (resource.RLIMIT_CORE,0),(resource.RLIMIT_FSIZE,fsize),(resource.RLIMIT_NOFILE,16)):
        old=resource.getrlimit(kind)
        cap=min([limit]+[n for n in old if n!=resource.RLIM_INFINITY])
        resource.setrlimit(kind,(cap,cap))
    signal.signal(signal.SIGXFSZ,signal.SIG_DFL if request["signal_default"] else signal.SIG_IGN)
    spec=importlib.util.spec_from_file_location("owned_index_owner",Path(__file__).with_name("startup_normalizer_index_worker.py"))
    owner=importlib.util.module_from_spec(spec);spec.loader.exec_module(owner)
    fd=request["lease_fd"];a=os.fstat(fd);b=Path(request["lease_path"]).stat(follow_symlinks=False)
    if (a.st_dev,a.st_ino)!=(b.st_dev,b.st_ino):raise ValueError("lease")
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    path=Path(request["path"]).resolve(strict=True)
    identity=request["target_identity"]
    limits={"as":resource.getrlimit(resource.RLIMIT_AS)[0],"cpu":resource.getrlimit(resource.RLIMIT_CPU)[0],
            "fsize":resource.getrlimit(resource.RLIMIT_FSIZE)[0],"nofile":resource.getrlimit(resource.RLIMIT_NOFILE)[0]}
    result={"event":"result","stage":"OPEN","commit_returned":False,"error_name":None,
            "in_transaction_after_error":None,"close_returned":False,"checkpoint":None,
            "observed_max_regular_fds":0,"observed_anonymous_regular_max_bytes":0,
            "memory_scope":"PROCESS_RSS_ONLY_CGROUP_CACHE_UNKNOWN","maxrss_kib":None}
    _emit({"event":"limits",**limits,"lease_descriptor_above_nofile":fd>=limits["nofile"]})
    conn=pin=None
    def progress():
        if time.monotonic()>=deadline:return 1
        try:
            regular=0
            known={tuple(identity), (a.st_dev,a.st_ino)}
            for suffix in ("-wal","-shm"):
                try:
                    v=Path(str(path)+suffix).stat();known.add((v.st_dev,v.st_ino))
                except OSError:pass
            for name in os.listdir("/proc/self/fd"):
                try:
                    v=os.fstat(int(name))
                    if not __import__("stat").S_ISREG(v.st_mode):continue
                    regular+=1
                    if (v.st_dev,v.st_ino) not in known:
                        result["observed_anonymous_regular_max_bytes"]=max(
                            result["observed_anonymous_regular_max_bytes"],v.st_size)
                except (ValueError,OSError):pass
            result["observed_max_regular_fds"]=max(result["observed_max_regular_fds"],regular)
        except OSError:pass
        return 0
    try:
        conn,pin=owner._open_bound_target(path,identity)
        if time.monotonic()>=deadline:raise TimeoutError()
        conn.set_progress_handler(progress,100)
        conn.execute("PRAGMA temp_store="+("FILE" if request["temp_file"] else "MEMORY"))
        conn.execute("PRAGMA cache_size=-32")
        conn.execute("PRAGMA wal_autocheckpoint=1")
        result["stage"]="BEGIN";conn.execute("BEGIN IMMEDIATE")
        result["stage"]="CREATE_INDEX"
        if not owner._create_verified_index(conn):raise ValueError("index identity")
        result["stage"]="COMMIT";conn.execute("COMMIT");result["commit_returned"]=True
        result["stage"]="CHECKPOINT"
        result["checkpoint"]=list(conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
        result["stage"]="COMPLETE"
    except (sqlite3.Error,MemoryError,OSError,TimeoutError,ValueError) as exc:
        result["error_name"]=getattr(exc,"sqlite_errorname",type(exc).__name__)
        result["in_transaction_after_error"]=conn.in_transaction if conn is not None else None
        # Diagnostic rollback is explicit, never inferred from an exception.
        if conn is not None and conn.in_transaction:
            try:conn.rollback();result["rollback_returned"]=True
            except sqlite3.Error:result["rollback_returned"]=False
    finally:
        _close_target(conn,pin,result)
        result["maxrss_kib"]=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result["finished_before_deadline"]=time.monotonic()<deadline
    _emit(result)


if __name__=="__main__" and sys.argv[1:]==["--owned-child"]:
    try:child_main()
    except Exception as exc:_emit({"event":"unclassified","error_type":type(exc).__name__})
