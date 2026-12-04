"""Actual Gunicorn+App placement through the existing owned queue harness.

Only loopback HTTP and tmp_path SQLite; no credentials, provider/job endpoints,
production data, index activation or service setting changes.
"""
from concurrent.futures import ThreadPoolExecutor,TimeoutError as FutureTimeout
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import pytest
from test_server_queue_isolation import APP_SOURCE,ROOT
from test_startup_normalizer_owner_native import _stop

NATIVE=pytest.mark.skipif(sys.platform!="linux" or os.getenv("NEMESIS_INDEX_CHILD_QA")!="1",
    reason="Existing dedicated clean Linux native lane required")
INSTRUMENT = r'''
import json,sqlite3
qa_state={"seed_calls":0,"sync_calls":0,"init_calls":0,"commits":0,"injected":False}
qa_connections=[]
def qa_record(event,**extra):
    closed=0
    for connection in qa_connections:
        try:connection.execute("SELECT 1")
        except sqlite3.ProgrammingError:closed+=1
    item={"event":event,"initialized":bool(real.APP_INITIALIZED),
          "seeded_current":real._SEEDED_DB_PATH==real.DB_PATH,
          "seeding_current":real._SEEDING_DB_PATH==real.DB_PATH,
          "connections":len(qa_connections),"closed":closed,**qa_state,**extra}
    with open(os.environ["QA_BOOT_TRACE"],"a",encoding="utf-8") as handle:
        handle.write(json.dumps(item,sort_keys=True)+"\n")
with sqlite3.connect(real.DB_PATH) as c:
    c.execute("CREATE TABLE IF NOT EXISTS owned_confirmed(v)")
    c.execute("INSERT INTO owned_confirmed SELECT 7 WHERE NOT EXISTS(SELECT 1 FROM owned_confirmed)")
original_connect=real.sqlite_connect
def qa_connect(*args,**kwargs):
    if os.environ["QA_BOOT_MODE"]=="before_connection" and not qa_state["injected"]:
        qa_state["injected"]=True
        raise RuntimeError("OWNED_PRIVATE_BOOT_CANARY")
    c=original_connect(*args,**kwargs)
    def statement(value):
        if value.strip().upper()=="COMMIT":qa_state["commits"]+=1
    c.set_trace_callback(statement)
    qa_connections.append(c)
    return c
real.sqlite_connect=qa_connect
original_catalog=real._seed_catalog_on_connection
def qa_catalog(connection):
    if os.environ["QA_BOOT_MODE"]=="after_commit" and not qa_state["injected"]:
        qa_state["injected"]=True
        qa_state["commits_at_injection"]=qa_state["commits"]
        raise RuntimeError("OWNED_PRIVATE_BOOT_CANARY")
    return original_catalog(connection)
real._seed_catalog_on_connection=qa_catalog
original_seed=real._seed_core_unlocked
def qa_seed():
    qa_state["seed_calls"]+=1
    qa_record("SEED_ENTER")
    if os.environ["QA_BOOT_MODE"]=="slow_boot_timeout":time.sleep(4)
    if os.environ["QA_BOOT_MODE"]=="locked" and qa_state["seed_calls"]==1:
        Path(os.environ["QA_ENTERED"]).write_text("entered")
        until=time.monotonic()+12
        while not Path(os.environ["QA_LOCK_READY"]).exists():
            if time.monotonic()>until:raise RuntimeError("OWNED_LOCK_SETUP_TIMEOUT")
            time.sleep(.01)
    return original_seed()
real._seed_core_unlocked=qa_seed
original_sync=real._telegram_sync_env_on_startup
def qa_sync():
    qa_state["sync_calls"]+=1
    return original_sync()
real._telegram_sync_env_on_startup=qa_sync
original_initialize=real.initialize_once
def qa_initialize():
    qa_state["init_calls"]+=1
    try:return original_initialize()
    finally:qa_record("INITIALIZE_RETURN")
real.initialize_once=qa_initialize
real._SEEDED_DB_PATH=None
real._SEEDING_DB_PATH=None
real.APP_INITIALIZED=False
original_wsgi=real.app.wsgi_app
def qa_wsgi(environ,start_response):
    qa_record("WSGI_ENTER",path=environ.get("PATH_INFO"))
    response=original_wsgi(environ,start_response)
    def result():
        try:
            yield from response
        finally:
            close=getattr(response,"close",None)
            if close:close()
            qa_record("WSGI_EXIT",path=environ.get("PATH_INFO"))
    return result()
real.app.wsgi_app=qa_wsgi
qa_record("MODULE_LOADED")
'''

def records(path):
    if not path.exists():return []
    result=[]
    for line in path.read_text(encoding="utf-8").splitlines():
        try:result.append(json.loads(line))
        except ValueError:pass
    return result


def get(port,path):
    connection=http.client.HTTPConnection("127.0.0.1",port,timeout=15)
    try:
        connection.request("GET",path)
        response=connection.getresponse();body=response.read()
        result={"status":response.status}
        if path=="/api/health":
            value=json.loads(body);result["initialized"]=value.get("initialized")
        return result
    finally:connection.close()


@NATIVE
@pytest.mark.parametrize("mode",["success","before_connection","after_commit","locked","slow_boot_timeout"])
def test_real_bootstrap_precedes_wsgi_and_preserves_fallback(tmp_path,mode):
    assert "app" not in sys.modules
    database=tmp_path/"boot.sqlite"
    trace,entered,ready,network=(tmp_path/name for name in ("trace.jsonl","entered","lock-ready","network"))
    needle="real.init_db()\nreal.seed_core()"
    assert APP_SOURCE.count(needle)==1
    source=APP_SOURCE.replace(needle,INSTRUMENT)
    compile(source,"owned-bootstrap-app","exec")
    (tmp_path/"queue_boot_app.py").write_text(source,encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    env={k:v for k,v in os.environ.items() if k in {"PATH","HOME","LANG","LC_ALL","LD_LIBRARY_PATH","SYSTEMROOT"}}
    env.update(PYTHONPATH=os.pathsep.join([str(tmp_path),str(ROOT)]+[str(p) for p in sys.path if p]),
        DB_PATH=str(database),SECRET_KEY=secrets.token_urlsafe(32),
        ADMIN_PASSWORD=secrets.token_urlsafe(32),ADMIN_EMAIL="qa@example.test",
        BACKGROUND_JOBS_ENABLED="false",AUTO_GENERATE_PICKS="false",AUTO_SEND_TELEGRAM_PICKS="false",
        ENABLE_TELEGRAM_AUTO="false",NEMESIS_OFFLINE_MODE="1",
        QA_BOOT_MODE=mode,QA_BOOT_TRACE=str(trace),QA_ENTERED=str(entered),
        QA_LOCK_READY=str(ready),QA_NETWORK_ATTEMPT=str(network))
    cmd=[sys.executable,"-m","gunicorn","--bind=127.0.0.1:"+str(port),
         "--config="+str(ROOT/"gunicorn.conf.py"),"queue_boot_app:application"]
    if mode=="slow_boot_timeout":cmd[3:3]=["--timeout=1"]
    process=None;holder=None
    with (tmp_path/"server.log").open("w",encoding="utf-8") as log:
        process=subprocess.Popen(cmd,cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            deadline=time.monotonic()+18
            if mode=="slow_boot_timeout":
                # Shorter owned CLI timeout demonstrates the unchanged master's
                # boot-kill path; this does not change a service setting.
                while "WORKER TIMEOUT" not in (tmp_path/"server.log").read_text(encoding="utf-8"):
                    assert time.monotonic()<deadline
                    assert process.poll() is None
                    time.sleep(.02)
                while (tmp_path/"server.log").read_text(encoding="utf-8").count("Booting worker with pid:")<2:
                    assert time.monotonic()<deadline
                    assert process.poll() is None
                    time.sleep(.02)
                assert process.poll() is None
                assert "exited with code 1" in (tmp_path/"server.log").read_text(encoding="utf-8")
                rows=records(trace)
                assert not any(row["event"]=="WSGI_ENTER" for row in rows)
                assert not any(row.get("initialized") is True for row in rows)
                with sqlite3.connect(database) as c:
                    assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
                    assert c.execute("SELECT v FROM owned_confirmed").fetchall()==[(7,)]
                assert not network.exists()
                print('BOOTSTRAP_TIMEOUT '+json.dumps({"owned_cli_timeout_seconds":1,
                    "owned_seed_pause_seconds":4,"master_worker_timeout_observed":True,
                    "master_still_running":True,"timed_out_worker_exit_code":1,
                    "replacement_worker_observed":True,"first_wsgi_entered":False,
                    "exception_fallback_prevents_master_timeout":False,
                    "production_adoption_admitted":False},sort_keys=True),flush=True)
                return
            while not any(r["event"]=="INITIALIZE_RETURN" for r in records(trace)):
                assert process.poll() is None, "Owned Gunicorn exited before bootstrap observation"
                if mode=="locked" and entered.exists():break
                assert time.monotonic()<deadline, "Existing owned server startup window exhausted"
                time.sleep(.02)
            if mode=="locked":
                holder=sqlite3.connect(database)
                holder.execute("INSERT INTO owned_confirmed VALUES(8)")
                ready.write_text("ready")
                with ThreadPoolExecutor(max_workers=2) as pool:
                    health_future=pool.submit(get,port,"/api/health")
                    admin_future=pool.submit(get,port,"/admin/control-center")
                    for future in (health_future,admin_future):
                        with pytest.raises(FutureTimeout):future.result(timeout=.1)
                    holder.commit();holder.close();holder=None
                    health=health_future.result(timeout=15);admin=admin_future.result(timeout=15)
                assert health=={"status":200,"initialized":True}
                assert admin["status"] in (200,302,403)
            else:
                health=get(port,"/api/health")
                assert health=={"status":200,"initialized":mode=="success"}
            # This real dynamic GET is the unchanged retry path in failed modes.
            assert get(port,"/picks")["status"]==200
            if mode!="locked":
                assert get(port,"/admin/control-center")["status"] in (200,302,403)
            deadline=time.monotonic()+2
            while not any(r["event"]=="WSGI_EXIT" and r.get("path")=="/picks" for r in records(trace)):
                assert time.monotonic()<deadline
                time.sleep(.01)
            rows=records(trace)
            first_wsgi=next(i for i,r in enumerate(rows) if r["event"]=="WSGI_ENTER")
            before=rows[:first_wsgi]
            end=next(r for r in before if r["event"]=="INITIALIZE_RETURN")
            assert end["closed"]==end["connections"] and not end["seeding_current"]
            if mode in {"success","locked"}:
                assert end["initialized"] and end["seeded_current"]
                assert end["seed_calls"]==end["sync_calls"]==1
            else:
                assert not end["initialized"] and not end["seeded_current"]
                assert end["seed_calls"]==1 and end["sync_calls"]==0
                if mode=="after_commit":assert end["commits_at_injection"]>0
                else:assert end["commits"]==0
            final=next(r for r in reversed(rows) if r["event"]=="WSGI_EXIT" and r.get("path")=="/picks")
            assert final["initialized"] and final["seeded_current"]
            assert final["seed_calls"]==(1 if mode in {"success","locked"} else 2)
            assert final["sync_calls"]==1
            with sqlite3.connect(database) as c:
                assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
                assert c.execute("SELECT v FROM owned_confirmed ORDER BY v").fetchall()==([(7,),(8,)] if mode=="locked" else [(7,)])
            assert not network.exists()
            assert "OWNED_PRIVATE_BOOT_CANARY" not in (tmp_path/"server.log").read_text(encoding="utf-8")
            print("BOOTSTRAP_NATIVE "+json.dumps({"mode":mode,"bootstrap":end,"after_dynamic":final,
                "health":health,"provider_network_attempts":0,"integrity":"ok",
                "successful_boot_delays_light_routes":mode=="locked",
                "same_existing_timeout_and_queue_harness":True,
                "production_performance_claim":False},sort_keys=True),flush=True)
        finally:
            if holder is not None:holder.rollback();holder.close()
            if process is not None:_stop(process,group=True)
    assert "app" not in sys.modules
