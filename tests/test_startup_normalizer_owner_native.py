"""Dedicated clean Linux owner validation. No NeMeSiS App import or production entrypoint.

The existing native QA opt-in is required. Injected capacity facts below are
owned test inputs, not production admission authority or a disk-growth proof.
"""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import selectors
import signal
import sqlite3
import subprocess
import sys
import time
import pytest
from tools import startup_normalizer_index_worker as owner

pytestmark=pytest.mark.skipif(sys.platform!="linux" or os.getenv("NEMESIS_INDEX_CHILD_QA")!="1",
    reason="Requires the existing dedicated clean Linux native opt-in")
FACTS=dict(memory_limit=512*1024*1024,memory_current=96*1024*1024,
           free_bytes=512*1024*1024,remaining=owner.MAX_SECONDS)

@pytest.fixture(autouse=True)
def clean_native(tmp_path,monkeypatch):
    assert 'app' not in sys.modules, 'Native ownership validation must not import App'
    assert not owner._pending_children
    monkeypatch.setattr(owner,'_lease_path',lambda:tmp_path/'owner.lock')
    yield
    assert owner._reap_pending(), 'A live/unknown owned child is not a successful test'


def _database(tmp_path,*,wal=True,index=None):
    path=tmp_path/'own.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        if wal:assert conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]=='wal'
        conn.execute('CREATE TABLE matches(id TEXT PRIMARY KEY,kickoff_iso TEXT,updated_at TEXT,match_date TEXT,payload BLOB)')
        conn.executemany('INSERT INTO matches VALUES(?,?,?,?,?)',[
            (str(i),'2026-12-01T10:00:00Z','2026-12-01','2026-12-01',b'own'*64) for i in range(5000)])
        conn.execute('CREATE TABLE caller_work(v)');conn.execute('INSERT INTO caller_work VALUES(7)')
        if index=='correct':conn.execute(owner.DDL)
        elif index=='wrong':conn.execute('CREATE INDEX '+owner.INDEX+' ON matches(id)')
        conn.commit()
    return path


def _read_until(proc,needle,*,seconds=owner.MAX_SECONDS):
    data=bytearray();deadline=time.monotonic()+seconds
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout,selectors.EVENT_READ)
        while needle not in data and time.monotonic()<deadline:
            if not selector.select(max(0,deadline-time.monotonic())):break
            part=os.read(proc.stdout.fileno(),4096)
            if not part:break
            data.extend(part)
    assert needle in data, 'Native event missing: '+repr(bytes(data))
    return bytes(data)


def _stop(proc,*,group=False):
    if proc.poll() is None:
        if group:
            assert os.getpgid(proc.pid)==proc.pid
            os.killpg(proc.pid,signal.SIGTERM)
        else:proc.terminate()
        try:proc.wait(timeout=owner.MAX_SECONDS)
        except subprocess.TimeoutExpired:
            if group:os.killpg(proc.pid,signal.SIGKILL)
            else:proc.kill()
            proc.wait(timeout=owner.MAX_SECONDS)
    for name in ('stdin','stdout','stderr'):
        pipe=getattr(proc,name,None)
        if pipe is not None:pipe.close()


def _waiting_child(lease):
    script=r"""import os,resource,sys
for kind,cap in ((resource.RLIMIT_AS,48*1024*1024),(resource.RLIMIT_CPU,2),(resource.RLIMIT_CORE,0)):
 soft,hard=resource.getrlimit(kind)
 cap=min([cap]+[n for n in (soft,hard) if n!=resource.RLIM_INFINITY])
 resource.setrlimit(kind,(cap,cap))
os.fstat(int(sys.argv[1]))
os.write(1,b'WAITING\n')
sys.stdin.buffer.read(1)
"""
    return subprocess.Popen([sys.executable,'-I','-S','-c',script,str(lease.fd)],
        env={},close_fds=True,pass_fds=(lease.fd,),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)


def test_native_exact_index(tmp_path):
    path=_database(tmp_path)
    with closing(owner._open_source_caller(path)) as conn:
        conn.row_factory=sqlite3.Row
        assert owner._source_caller_identity(conn) is not None
        result=owner.run_owned_before_traffic(path,caller=conn,**FACTS)
        assert result=={'status':'READY'}
        assert conn.execute('SELECT COUNT(*) FROM matches').fetchone()[0]==5000
        assert conn.execute('SELECT v FROM caller_work').fetchone()[0]==7
        assert conn.execute('SELECT sql FROM sqlite_master WHERE name=?',(owner.INDEX,)).fetchone()[0]==owner.DDL.replace(' IF NOT EXISTS','',1)
        assert conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert not conn.in_transaction


def test_native_delete_preserved(tmp_path):
    path=_database(tmp_path,wal=False);before=hashlib.sha256(path.read_bytes()).hexdigest()
    with closing(owner._open_source_caller(path)) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0]=='delete'
        assert owner._source_caller_identity(conn) is None
        assert owner.run_owned_before_traffic(path,caller=conn,**FACTS)=={'status':'CALLER_ORIGIN_UNKNOWN'}
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


def test_native_inherited_lease(tmp_path):
    lease=owner._acquire_process_lease();assert lease is not None
    proc=_waiting_child(lease)
    try:
        _read_until(proc,b'WAITING')
        lease.close()
        with pytest.raises(SystemExit) as exc:owner.assert_bootstrap_quiescent()
        assert exc.value.code==1 and proc.poll() is None
        proc.stdin.write(b'x');proc.stdin.flush();assert proc.wait(timeout=owner.MAX_SECONDS)==0
        owner.assert_bootstrap_quiescent()
    finally:
        _stop(proc);lease.close()


def test_native_pending_child(tmp_path):
    lease=owner._acquire_process_lease();assert lease is not None
    proc=_waiting_child(lease);proc._startup_index_lease=lease
    owner._pending_children.append(proc)
    try:
        _read_until(proc,b'WAITING')
        with pytest.raises(SystemExit) as exc:owner.assert_bootstrap_quiescent()
        assert exc.value.code==1 and owner._pending_children==[proc] and lease.fd is not None
        proc.stdin.write(b'x');proc.stdin.flush();assert proc.wait(timeout=owner.MAX_SECONDS)==0
        owner.assert_bootstrap_quiescent()
        assert owner._pending_children==[] and lease.fd is None
    finally:
        _stop(proc);owner._reap_pending();lease.close()


def test_native_other_writer(tmp_path):
    path=_database(tmp_path)
    with closing(owner._open_source_caller(path)) as conn,closing(sqlite3.connect(path)) as other:
        other.execute('INSERT INTO caller_work VALUES(8)')
        assert owner.run_owned_before_traffic(path,caller=conn,**FACTS)=={'status':'FALLBACK'}
        assert other.in_transaction and other.execute('SELECT v FROM caller_work ORDER BY v').fetchall()==[(7,),(8,)]
        assert conn.execute('SELECT 1 FROM sqlite_master WHERE name=?',(owner.INDEX,)).fetchone() is None
        other.rollback()


@pytest.mark.parametrize('kind,expected',[('wrong','FALLBACK'),('correct','READY')])
def test_native_existing_index(tmp_path,kind,expected):
    path=_database(tmp_path,index=kind)
    with closing(owner._open_source_caller(path)) as conn:
        before=conn.execute('PRAGMA schema_version').fetchone()[0]
        ddl=conn.execute('SELECT sql FROM sqlite_master WHERE name=?',(owner.INDEX,)).fetchone()[0]
        assert owner.run_owned_before_traffic(path,caller=conn,**FACTS)=={'status':expected}
        assert conn.execute('PRAGMA schema_version').fetchone()[0]==before
        assert conn.execute('SELECT sql FROM sqlite_master WHERE name=?',(owner.INDEX,)).fetchone()[0]==ddl
        assert conn.execute('SELECT COUNT(*) FROM matches').fetchone()[0]==5000


def test_gunicorn_exit1(tmp_path):
    assert len(str(tmp_path/'s').encode())<100
    lease=owner._acquire_process_lease();assert lease is not None
    script=r"""import importlib.util,os,sys
from pathlib import Path
from gunicorn.app.base import BaseApplication
from gunicorn.workers.sync import SyncWorker
spec=importlib.util.spec_from_file_location('owned_native_owner',sys.argv[1])
owner=importlib.util.module_from_spec(spec);spec.loader.exec_module(owner)
owner._lease_path=lambda:Path(sys.argv[2])
def post_fork(server,worker):owner.assert_bootstrap_quiescent()
def worker_exit(server,worker):os.write(1,('EXIT:'+str(int(worker.booted))+'\n').encode())
class OwnedWorker(SyncWorker):
 def run(self):
  assert self.booted is True
  os.write(1,b'RUNNING:1\n')
  return super().run()
def application(environ,start_response):
 start_response('200 OK',[('Content-Type','text/plain')]);return [b'OWNED']
class Probe(BaseApplication):
 def load_config(self):
  for key,value in {'workers':1,'worker_class':'__main__.OwnedWorker','bind':'unix:'+sys.argv[3],'preload_app':False,'post_fork':post_fork,'worker_exit':worker_exit,'errorlog':sys.argv[4],'accesslog':None,'graceful_timeout':1}.items():self.cfg.set(key,value)
 def load(self):
  os.write(1,b'LOAD\n');return application
Probe().run()
"""
    proc=subprocess.Popen([sys.executable,'-I','-c',script,str(Path(owner.__file__).resolve()),
        str(owner._lease_path()),str(tmp_path/'s'),str(tmp_path/'g.log')],env={},close_fds=True,
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
    try:
        blocked=_read_until(proc,b'EXIT:0')
        assert b'LOAD' not in blocked and b'RUNNING' not in blocked and proc.poll() is None
        lease.close()
        running=_read_until(proc,b'RUNNING:1')
        assert b'LOAD' in running and proc.poll() is None
    finally:
        lease.close();_stop(proc,group=True)
