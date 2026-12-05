"""Actual owned Gunicorn queue vs App health work; never production probes."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import http.client
import importlib.util
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from test_server_queue_isolation import _get, ROOT
from test_startup_normalizer_owner_native import _stop
from test_startup_request_admission_native import wait_file

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Actual Gunicorn worker queue requires original Linux CI")

CHILD = r'''
import json,os,socket,sqlite3,threading,time
from pathlib import Path
from urllib.parse import parse_qs
def deny_network(*a,**k):
    Path(os.environ['QA_NETWORK']).touch()
    raise RuntimeError('No outbound network in owned queue test')
socket.socket.connect=deny_network
socket.create_connection=deny_network
import app as real
with sqlite3.connect(real.DB_PATH) as c:
    c.execute('CREATE TABLE owned_confirmed(v)')
    c.execute('INSERT INTO owned_confirmed VALUES(7)')
def deny_database(*a,**k):
    Path(os.environ['QA_DATABASE']).touch()
    raise AssertionError('Bodyless health must not reach SQLite or initialization')
sqlite3.connect=deny_database
real.initialize_once=real.seed_core=deny_database
trace_lock=threading.Lock()
def record(stage,ident):
    value={'stage':stage,'id':ident,'ns':time.clock_gettime_ns(time.CLOCK_MONOTONIC)}
    with trace_lock,open(os.environ['QA_TRACE'],'a',encoding='utf-8') as out:
        out.write(json.dumps(value)+'\n')
original_health=real.app.view_functions['health']
def health():
    ident=real.request.args.get('qa_trace')
    if ident:record('handler_entry',ident)
    return original_health()
real.app.view_functions['health']=health
original_wsgi=real.app.wsgi_app
def observed_wsgi(environ,start_response):
    path=environ.get('PATH_INFO','')
    if path.startswith('/qa/occupy-'):
        index=path.rsplit('-',1)[-1]
        Path(os.environ['QA_ENTERED']+index).touch()
        deadline=time.monotonic()+12
        while not Path(os.environ['QA_RELEASE']).exists():
            if time.monotonic()>deadline:raise RuntimeError('Owned barrier release timeout')
            time.sleep(.005)
        start_response('200 OK',[('Content-Type','text/plain'),('Content-Length','4')])
        return [b'held']
    ident=parse_qs(environ.get('QUERY_STRING','')).get('qa_trace',[None])[0]
    if path=='/api/health' and ident:
        record('wsgi_entry',ident)
        def response(status,headers,exc_info=None):
            record('start_response',ident)
            return start_response(status,headers,exc_info)
        return original_wsgi(environ,response)
    return original_wsgi(environ,start_response)
real.app.wsgi_app=observed_wsgi
application=real.app
'''

CACHE_CHILD = r'''
import json,os,socket,sqlite3,threading,time
from pathlib import Path
from urllib.parse import parse_qs
def deny_network(*a,**k):
    Path(os.environ['QA_NETWORK']).touch()
    raise RuntimeError('No outbound network in owned cache test')
socket.socket.connect=deny_network
socket.create_connection=deny_network
import app as real
with sqlite3.connect(real.DB_PATH) as c:
    c.execute('CREATE TABLE owned_confirmed(v)')
    c.execute('INSERT INTO owned_confirmed VALUES(7)')
# Warm only this tiny owned database with the existing lifecycle. This is not a
# production startup hook/policy. It separates cache contention from seed work.
real.initialize_once()
assert real.APP_INITIALIZED and real._SEEDED_DB_PATH==real.DB_PATH
trace_lock=threading.Lock()
def record(stage,ident):
    with trace_lock,open(os.environ['QA_TRACE'],'a',encoding='utf-8') as out:
        out.write(json.dumps({'stage':stage,'id':ident,'ns':time.clock_gettime_ns(time.CLOCK_MONOTONIC)})+'\n')
original_builder=real._v991_validated_base_summary
def build():
    record('cache_builder_entry','owned-builder')
    Path(os.environ['QA_ENTERED']).touch()
    deadline=time.monotonic()+12
    while not Path(os.environ['QA_RELEASE']).exists():
        if time.monotonic()>deadline:raise RuntimeError('Owned cache barrier release timeout')
        time.sleep(.005)
    return original_builder()
real._v991_validated_base_summary=build
original_connect=sqlite3.connect
def connection(*a,**k):
    if real.has_request_context() and real.request.path=='/api/health':
        Path(os.environ['QA_DATABASE']).touch()
        raise AssertionError('Health reached SQLite')
    return original_connect(*a,**k)
sqlite3.connect=connection
original_health=real.app.view_functions['health']
def health():
    ident=real.request.args.get('qa_trace')
    if ident:record('handler_entry',ident)
    return original_health()
real.app.view_functions['health']=health
original_wsgi=real.app.wsgi_app
def observed_wsgi(environ,start_response):
    ident=parse_qs(environ.get('QUERY_STRING','')).get('qa_trace',[None])[0]
    if environ.get('PATH_INFO')=='/api/health' and ident:
        record('wsgi_entry',ident)
        def response(status,headers,exc_info=None):
            record('start_response',ident)
            return start_response(status,headers,exc_info)
        return original_wsgi(environ,response)
    return original_wsgi(environ,start_response)
real.app.wsgi_app=observed_wsgi
application=real.app
'''


def _timed_health(port, sent):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.connect()
        conn.putrequest("GET", "/api/health?qa_trace=owned-health")
        start = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        conn.endheaders()
        # Actual request bytes have been sent, not just a queued Python future.
        sent["complete_ns"] = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        sent["event"].set()
        response = conn.getresponse()
        return {"status": response.status, "payload": json.loads(response.read()), "sent_ns": start,
                "send_complete_ns": sent["complete_ns"]}
    finally:
        conn.close()


@pytest.mark.parametrize("occupied", [1, 2])
def test_bodyless_health_queue_is_separate_from_app_time(tmp_path, occupied):
    assert importlib.util.find_spec("gunicorn") is not None, "Original Linux lane must install Gunicorn"
    script = tmp_path/"owned_health_app.py"; script.write_text(CHILD, encoding="utf-8")
    trace, release, network, database_attempt = [tmp_path/n for n in ("trace.jsonl", "release", "network", "database_attempt")]
    database = tmp_path/"own.sqlite"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
    env = {k:v for k,v in os.environ.items() if k in {"PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "SYSTEMROOT"}}
    env.update(PYTHONPATH=os.pathsep.join([str(tmp_path), str(ROOT)]+[p for p in sys.path if p]),
               DB_PATH=str(database), SECRET_KEY=secrets.token_urlsafe(32), ADMIN_EMAIL="qa@example.test", ADMIN_PASSWORD=secrets.token_urlsafe(32),
               BACKGROUND_JOBS_ENABLED="false", AUTO_GENERATE_PICKS="false", AUTO_SEND_TELEGRAM_PICKS="false", ENABLE_TELEGRAM_AUTO="false",
               QA_TRACE=str(trace), QA_RELEASE=str(release), QA_ENTERED=str(tmp_path/"entered"), QA_NETWORK=str(network), QA_DATABASE=str(database_attempt))
    command = [sys.executable, "-m", "gunicorn", "--bind=127.0.0.1:"+str(port), "--config="+str(ROOT/"gunicorn.conf.py"),
               "--workers=1", "--threads=2", "owned_health_app:application"]
    with (tmp_path/"server.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic()+18
            while True:
                assert process.poll() is None, (tmp_path/"server.log").read_text(errors="replace")[-1500:]
                try:
                    if _get(port, "/api/health")["status"] == 200: break
                except (OSError, ConnectionError): pass
                assert time.monotonic() < deadline, "Owned server did not start"
                time.sleep(.05)
            with ThreadPoolExecutor(max_workers=4) as pool:
                held = []
                sent = {"event": threading.Event()}
                try:
                    for index in range(occupied):
                        held.append(pool.submit(_get, port, "/qa/occupy-"+str(index)))
                        wait_file(tmp_path/("entered"+str(index)), process)
                    future = pool.submit(_timed_health, port, sent)
                    assert sent["event"].wait(timeout=5), "Owned GET was not sent"
                    if occupied == 1:
                        result = future.result(timeout=5)
                        assert result["status"] == 200 and not release.exists()
                    else:
                        with pytest.raises(FutureTimeout): future.result(timeout=.35)
                        before = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
                        assert not any(row["id"] == "owned-health" for row in before), "Health entered App instead of waiting in the worker queue"
                finally:
                    release.touch()
                result = future.result(timeout=5)
                assert result["status"] == 200
                assert all(item.result(timeout=5)["status"] == 200 for item in held)
            rows = {row["stage"]: row for row in map(json.loads, trace.read_text().splitlines()) if row["id"] == "owned-health"}
            assert set(rows) == {"wsgi_entry", "handler_entry", "start_response"}
            queue_ns = rows["wsgi_entry"]["ns"]-result["sent_ns"]
            app_ns = rows["start_response"]["ns"]-rows["handler_entry"]["ns"]
            assert queue_ns >= 0 and 0 <= app_ns < 5_000_000_000
            if occupied == 2: assert rows["wsgi_entry"]["ns"]-result["send_complete_ns"] >= 350_000_000
            assert not network.exists() and not database_attempt.exists()
            assert result["payload"]["initialized"] is False, "Liveness must not invent READY"
            print("OWNED_HEALTH_QUEUE_EVIDENCE "+json.dumps({"occupied": occupied, "workers": 1, "threads": 2,
                  "client_sent_ns": result["sent_ns"], "wsgi_entry_ns": rows["wsgi_entry"]["ns"],
                  "client_send_complete_ns": result["send_complete_ns"],
                  "handler_entry_ns": rows["handler_entry"]["ns"], "start_response_ns": rows["start_response"]["ns"],
                  "queue_ns": queue_ns, "app_handler_ns": app_ns, "health_status": result["status"], "external_calls": 0}))
        finally:
            release.touch(); _stop(process, group=True)
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT v FROM owned_confirmed").fetchall() == [(7,)]


def test_real_home_calendar_cache_contention_leaves_health_thread_available(tmp_path):
    assert importlib.util.find_spec("gunicorn") is not None, "Original Linux lane must install Gunicorn"
    script = tmp_path/"owned_cache_app.py"; script.write_text(CACHE_CHILD, encoding="utf-8")
    trace, release, network, database_attempt, entered = [tmp_path/n for n in ("trace.jsonl", "release", "network", "database_attempt", "entered")]
    database = tmp_path/"own.sqlite"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
    env = {k:v for k,v in os.environ.items() if k in {"PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "SYSTEMROOT"}}
    env.update(PYTHONPATH=os.pathsep.join([str(tmp_path), str(ROOT)]+[p for p in sys.path if p]),
               DB_PATH=str(database), SECRET_KEY=secrets.token_urlsafe(32), ADMIN_EMAIL="qa@example.test", ADMIN_PASSWORD=secrets.token_urlsafe(32),
               BACKGROUND_JOBS_ENABLED="false", AUTO_GENERATE_PICKS="false", AUTO_SEND_TELEGRAM_PICKS="false", ENABLE_TELEGRAM_AUTO="false",
               QA_TRACE=str(trace), QA_RELEASE=str(release), QA_ENTERED=str(entered), QA_NETWORK=str(network), QA_DATABASE=str(database_attempt))
    command = [sys.executable, "-m", "gunicorn", "--bind=127.0.0.1:"+str(port), "--config="+str(ROOT/"gunicorn.conf.py"),
               "--workers=1", "--threads=2", "owned_cache_app:application"]
    with (tmp_path/"server.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic()+18
            while True:
                assert process.poll() is None, (tmp_path/"server.log").read_text(errors="replace")[-1500:]
                try:
                    if _get(port, "/api/health")["status"] == 200: break
                except (OSError, ConnectionError): pass
                assert time.monotonic() < deadline, "Owned server did not start"
                time.sleep(.05)
            with ThreadPoolExecutor(max_workers=3) as pool:
                owner = pool.submit(_get, port, "/")
                try:
                    wait_file(entered, process)
                    competitor = pool.submit(_get, port, "/calendar")
                    assert competitor.result(timeout=5)["status"] == 503
                    sent = {"event": threading.Event()}
                    healthy = pool.submit(_timed_health, port, sent)
                    result = healthy.result(timeout=5)
                    assert result["status"] == 200 and result["payload"]["initialized"] is True
                    assert not owner.done() and not release.exists()
                finally:
                    release.touch()
                assert owner.result(timeout=10)["status"] == 200
            assert _get(port, "/calendar")["status"] == 200
            rows = [json.loads(line) for line in trace.read_text().splitlines()]
            assert sum(row["stage"] == "cache_builder_entry" for row in rows) == 1
            assert not network.exists() and not database_attempt.exists()
            print("OWNED_PUBLIC_CACHE_ADMISSION_EVIDENCE "+json.dumps({"workers": 1, "threads": 2, "owner": 200,
                  "competitor": 503, "health_while_owner_held": 200, "initialized": True, "builder_calls": 1,
                  "calendar_after_publication": 200, "external_calls": 0}))
        finally:
            release.touch(); _stop(process, group=True)
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT v FROM owned_confirmed").fetchall() == [(7,)]
