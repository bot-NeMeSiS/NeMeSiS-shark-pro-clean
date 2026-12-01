"""Actual owned App initializer; no provider, jobs, DDL child or production data."""
import sqlite3
import sys
from pathlib import Path
import pytest

_loaded=sys.modules.get("app")
pytestmark=pytest.mark.skipif(not (_loaded and _loaded.local_safe_mode_enabled()),reason="Requires original isolated LOCAL SAFE supervisor")


@pytest.fixture
def initialization(app_module,tmp_path,monkeypatch):
    a=app_module
    assert a.local_safe_mode_enabled()
    assert tmp_path.resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    path=tmp_path/'owned-startup.sqlite'
    sqlite3.connect(path).close()
    monkeypatch.setattr(a,'DB_PATH',str(path))
    real_connect=a.sqlite_connect
    opened=[];trace=[]
    def connect(*args,**kwargs):
        c=real_connect(*args,**kwargs)
        c.set_trace_callback(lambda statement:trace.append(statement))
        opened.append(c)
        return c
    monkeypatch.setattr(a,'sqlite_connect',connect)
    yield {'a':a,'path':path,'opened':opened,'trace':trace}
    for c in opened:c.close()


def test_real_initializer_keeps_existing_commit_and_closes_actual_connection(initialization):
    p=initialization
    p['a'].init_db()
    assert len(p['opened'])==1
    # Actual untouched App baseline emits two commits, including helper work.
    assert [s for s in p['trace'] if s.strip().upper()=='COMMIT']==['COMMIT','COMMIT']
    with pytest.raises(sqlite3.ProgrammingError):p['opened'][0].execute('SELECT 1')
    with sqlite3.connect(p['path']) as c:
        assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='matches'").fetchone()


def test_actual_startup_failure_closes_its_connection_without_early_commit(initialization,monkeypatch):
    p=initialization;a=p['a'];actual=a._startup_step
    class OwnedFailure(RuntimeError):pass
    commits_at_failure=[]
    def fail(step,callback,*args,**kwargs):
        if step=='startup_memory_schema':
            commits_at_failure.append(sum(s.strip().upper()=='COMMIT' for s in p['trace']))
            raise OwnedFailure('OWNED_STARTUP_FAILURE')
        return actual(step,callback,*args,**kwargs)
    monkeypatch.setattr(a,'_startup_step',fail)
    with pytest.raises(OwnedFailure):a.init_db()
    assert len(p['opened'])==1
    assert commits_at_failure==[sum(s.strip().upper()=='COMMIT' for s in p['trace'])]
    with pytest.raises(sqlite3.ProgrammingError):p['opened'][0].execute('SELECT 1')


def test_non_startup_connection_keeps_original_hardening(tmp_path):
    from database_manager import connect
    c=connect(str(tmp_path/'ordinary.sqlite'))
    try:
        assert c.row_factory is sqlite3.Row
        assert c.execute('PRAGMA synchronous').fetchone()[0]==1
        assert c.execute('PRAGMA temp_store').fetchone()[0]==2
        assert c.execute('PRAGMA foreign_keys').fetchone()[0]==1
        assert c.execute('PRAGMA journal_mode').fetchone()[0]=='wal'
    finally:c.close()
