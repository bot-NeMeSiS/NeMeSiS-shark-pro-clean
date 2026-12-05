
"""Original Linux Gunicorn/SQLite contract; no production traffic or configuration."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import importlib.util,json,os,secrets,socket,sqlite3,subprocess,sys,time
from pathlib import Path
import pytest
from test_server_queue_isolation import _get,ROOT
from test_startup_normalizer_owner_native import _stop

pytestmark=pytest.mark.skipif(sys.platform!='linux',reason='Actual Gunicorn readiness cases require Linux CI')

CHILD = r"""LEGACY='def qa_legacy_readiness():\n    if request.endpoint == "admin_login_page" and request.method in {"GET", "HEAD"}:\n        # The private sign-in shell does not depend on catalogue initialization.\n        # POST still follows the existing initialization and security guards.\n        return None\n    if request.method == "HEAD" and request.path == "/":\n        return None\n    if request.method in {"GET", "HEAD", "OPTIONS"} and is_calendar_match_read_path(request.path):\n        # Even malformed calendar-download paths are non-mutating public reads.\n        return None\n    if request.path == "/team-crest.svg" or request.path.startswith("/asset/"):\n        return None\n    if request.endpoint in LIGHT_STARTUP_ENDPOINTS:\n        return None\n    authenticated_preflight = globals().get("v932_authenticated_request_preflight")\n    if callable(authenticated_preflight):\n        try:\n            if authenticated_preflight() == "database_locked":\n                return None\n        except Exception:\n            pass\n    started = time.monotonic()\n    try:\n        initialize_once()\n    except Exception as exc:\n        try:\n            print("[STARTUP] initialize_once failed:", str(exc)[:240])\n        except Exception:\n            pass\n    finally:\n        _log_sports_stage_duration("runtime_initialize", started)\n    return None'

import json,os,socket,sqlite3,time,threading
from pathlib import Path
def deny(*a,**k):
    Path(os.environ['QA_NETWORK_ATTEMPT']).write_text('blocked')
    raise RuntimeError('No outbound network in owned readiness test')
socket.socket.connect=deny
socket.create_connection=deny
import app as real
real.app.config.update(TESTING=True)
state={'seed_calls':0,'sync_calls':0,'commits':0,'handler_calls':0}
connections=[]
record_lock=threading.Lock()
def record(event):
    with record_lock:
        closed=0
        for conn in connections:
            try:conn.execute('SELECT 1')
            except sqlite3.ProgrammingError:closed+=1
        item=dict(state,event=event,connections=len(connections),closed=closed,
                  initialized=bool(real.APP_INITIALIZED),seeded=real._SEEDED_DB_PATH==real.DB_PATH,
                  seeding=real._SEEDING_DB_PATH==real.DB_PATH)
        with open(os.environ['QA_TRACE'],'a',encoding='utf-8') as out:
            out.write(json.dumps(item)+'\n')
with sqlite3.connect(real.DB_PATH) as c:
    c.execute('CREATE TABLE owned_confirmed(v)');c.execute('INSERT INTO owned_confirmed VALUES(7)')
original_connect=real.sqlite_connect
def connect(*a,**k):
    c=original_connect(*a,**k)
    def statement(value):
        if value.strip().upper()=='COMMIT':state['commits']+=1
    c.set_trace_callback(statement);connections.append(c);return c
real.sqlite_connect=connect
original_seed=real._seed_core_unlocked
def seed():
    state['seed_calls']+=1
    return original_seed()
real._seed_core_unlocked=seed
original_sync=real._telegram_sync_env_on_startup
def sync():
    state['sync_calls']+=1
    return original_sync()
real._telegram_sync_env_on_startup=sync
original_cleanup=real.cleanup_fake_matches
def cleanup(*a,**k):
    Path(os.environ['QA_ENTERED']).touch()
    deadline=time.monotonic()+12
    while not Path(os.environ['QA_RELEASE']).exists():
        if time.monotonic()>deadline:raise RuntimeError('Owned cleanup release timeout')
        time.sleep(.01)
    return original_cleanup(*a,**k)
real.cleanup_fake_matches=cleanup
original_catalogue=real._seed_catalog_on_connection
injected=False
def catalogue(*a,**k):
    global injected
    if os.environ['QA_MODE']=='after_commit' and not injected:
        injected=True;record('AFTER_COMMIT_FAILURE')
        raise RuntimeError('OWNED_PRIVATE_FAILURE')
    return original_catalogue(*a,**k)
real._seed_catalog_on_connection=catalogue
if os.environ['QA_ADMISSION']=='base':
    exec(LEGACY,real.__dict__)
    real.app.before_request_funcs[None]=[real.qa_legacy_readiness if fn is real.ensure_runtime_ready_for_request else fn for fn in real.app.before_request_funcs[None]]
# Observe entry BEFORE the actual readiness hook, never as an authorization flag.
def entry():
    if real.request.path=='/qa/startup-dependent' and real.request.args.get('request')=='competitor':
        Path(os.environ['QA_COMPETITOR']).touch()
hooks=real.app.before_request_funcs[None]
index=next(i for i,fn in enumerate(hooks) if fn.__name__ in {'ensure_runtime_ready_for_request','qa_legacy_readiness'})
hooks.insert(index,entry)
@real.app.after_request
def after(response):
    if real.request.path=='/qa/startup-dependent':record('RESPONSE')
    return response
@real.app.get('/qa/startup-dependent')
def dependent():
    with record_lock:state['handler_calls']+=1
    return {'ok':True,'initialized':bool(real.APP_INITIALIZED)}
application=real.app
"""

def wait_file(path, process):
    deadline=time.monotonic()+5
    while not path.exists():
        assert process.poll() is None, 'Owned server exited'
        assert time.monotonic()<deadline, 'Owned event did not occur'
        time.sleep(.01)


@pytest.mark.parametrize('admission,mode',[('base','success'),('candidate','success'),('candidate','after_commit')])
def test_two_thread_readiness_and_owner_failure(tmp_path,admission,mode):
    assert importlib.util.find_spec('gunicorn') is not None, 'Original CI must install Gunicorn'
    script=tmp_path/'startup_admission_app.py';script.write_text(CHILD,encoding='utf-8')
    entered,release,competitor,trace,network=[tmp_path/n for n in ('entered','release','competitor','trace.jsonl','network')]
    database=tmp_path/'own.sqlite'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    env={k:v for k,v in os.environ.items() if k in {'PATH','HOME','LANG','LC_ALL','LD_LIBRARY_PATH','SYSTEMROOT'}}
    env.update(PYTHONPATH=os.pathsep.join([str(tmp_path),str(ROOT)]+[p for p in sys.path if p]),
        DB_PATH=str(database),SECRET_KEY=secrets.token_urlsafe(32),ADMIN_EMAIL='qa@example.test',ADMIN_PASSWORD=secrets.token_urlsafe(32),
        BACKGROUND_JOBS_ENABLED='false',AUTO_GENERATE_PICKS='false',AUTO_SEND_TELEGRAM_PICKS='false',ENABLE_TELEGRAM_AUTO='false',
        QA_ENTERED=str(entered),QA_RELEASE=str(release),QA_COMPETITOR=str(competitor),QA_TRACE=str(trace),QA_NETWORK_ATTEMPT=str(network),
        QA_ADMISSION=admission,QA_MODE=mode)
    command=[sys.executable,'-m','gunicorn','--bind=127.0.0.1:'+str(port),'--config='+str(ROOT/'gunicorn.conf.py'),'startup_admission_app:application']
    with (tmp_path/'server.log').open('w',encoding='utf-8') as log:
        process=subprocess.Popen(command,cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            deadline=time.monotonic()+18
            while True:
                assert process.poll() is None, (tmp_path/'server.log').read_text(errors='replace')[-1500:]
                try:
                    if _get(port,'/api/health')['status']==200:break
                except (OSError,ConnectionError):pass
                assert time.monotonic()<deadline, 'Owned server did not start'
                time.sleep(.05)
            with ThreadPoolExecutor(max_workers=4) as pool:
                owner=pool.submit(_get,port,'/qa/startup-dependent?request=owner')
                try:
                    wait_file(entered,process)
                    if mode=='success':
                        other=pool.submit(_get,port,'/qa/startup-dependent?request=competitor')
                        wait_file(competitor,process)
                        health=pool.submit(_get,port,'/api/health')
                        admin=pool.submit(_get,port,'/admin-login')
                        if admission=='base':
                            with pytest.raises(FutureTimeout):health.result(timeout=.35)
                            with pytest.raises(FutureTimeout):admin.result(timeout=.35)
                            assert not other.done() and not owner.done()
                        else:
                            assert other.result(timeout=5)['status']==503
                            assert health.result(timeout=5)['status']==200
                            assert admin.result(timeout=5)['status']==200
                            assert not owner.done()
                    else:
                        assert _get(port,'/api/health')['status']==200
                        assert _get(port,'/admin-login')['status']==200
                finally:release.touch()
                first=owner.result(timeout=10)
                if mode=='success':
                    assert first['status']==200 and other.result(timeout=10)['status']==(200 if admission=='base' else 503)
                    assert health.result(timeout=5)['status']==admin.result(timeout=5)['status']==200
                else:
                    assert first['status']==503
                    failed=[json.loads(line) for line in trace.read_text().splitlines() if line][-1]
                    assert failed['commits']>0 and failed['initialized'] is False and failed['seeded'] is False
                    assert failed['closed']==failed['connections'] and failed['seeding'] is False and failed['handler_calls']==0
                    assert _get(port,'/qa/startup-dependent?request=retry')['status']==200
            evidence=[json.loads(line) for line in trace.read_text().splitlines() if line]
            end=evidence[-1]
            assert end['initialized'] and end['seeded'] and not end['seeding']
            assert end['connections']==end['closed']
            assert end['sync_calls']==1 and end['seed_calls']==(2 if mode=='after_commit' else 1)
            assert end['handler_calls']==(2 if admission=='base' else 1)
            if mode=='success':assert end['commits']==3 and end['connections']==2
            with sqlite3.connect(database) as conn:
                assert conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
                assert conn.execute('SELECT v FROM owned_confirmed').fetchall()==[(7,)]
            assert not network.exists()
            print('STARTUP_ADMISSION_EVIDENCE '+json.dumps(dict(end,admission=admission,mode=mode,external_calls=0)))
        finally:
            release.touch();_stop(process,group=True)
