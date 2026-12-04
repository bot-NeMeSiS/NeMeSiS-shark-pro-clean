"""Real owned App initialization through the configured Gunicorn hook."""
from collections import Counter
import json
from pathlib import Path
import re
import runpy
import sqlite3
import sys
from types import SimpleNamespace
import pytest


@pytest.fixture
def boot(app_module,tmp_path,monkeypatch):
    a=app_module
    assert a.local_safe_mode_enabled()
    assert tmp_path.resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    hook=runpy.run_path(str(Path(__file__).resolve().parents[1]/"gunicorn.conf.py"))["post_worker_init"]
    actual_connect=a.sqlite_connect;actual_seed=a._seed_core_unlocked
    actual_sync=a._telegram_sync_env_on_startup
    state={"opened":[],"sql":[],"seed":0,"sync":0,"warnings":[]}
    def connect(*args,**kwargs):
        c=actual_connect(*args,**kwargs);c.set_trace_callback(state["sql"].append)
        state["opened"].append(c);return c
    def seed():
        state["seed"]+=1;return actual_seed()
    def sync():
        state["sync"]+=1;return actual_sync()
    monkeypatch.setattr(a,"sqlite_connect",connect)
    monkeypatch.setattr(a,"_seed_core_unlocked",seed)
    monkeypatch.setattr(a,"_telegram_sync_env_on_startup",sync)
    monkeypatch.setattr(a,"now_iso",lambda:"2026-12-04T20:00:00+00:00")
    def fresh(name):
        path=tmp_path/(name+".sqlite")
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE owned_confirmed(v)")
            c.execute("INSERT INTO owned_confirmed VALUES(7)")
        monkeypatch.setattr(a,"DB_PATH",str(path))
        monkeypatch.setattr(a,"_SEEDED_DB_PATH",None)
        monkeypatch.setattr(a,"_SEEDING_DB_PATH",None)
        monkeypatch.setattr(a,"APP_INITIALIZED",False)
        monkeypatch.setattr(a,"APP_INIT_ERROR","")
        for key in ("opened","sql","warnings"):state[key].clear()
        state.update(seed=0,sync=0)
        return path
    worker=SimpleNamespace(wsgi=a.app,log=SimpleNamespace(warning=state["warnings"].append))
    yield a,hook,worker,state,fresh
    for c in state["opened"]:c.close()


def closed(connections):
    for c in connections:
        with pytest.raises(sqlite3.ProgrammingError):c.execute("SELECT 1")


def sql_shape(statements):
    return [re.sub(r"\s+"," ",re.sub(r"'(?:''|[^'])*'","?",s)).strip()
            for s in statements]


def test_existing_initializer_same_sql_commits_and_closes_at_boot(boot):
    a,hook,worker,state,fresh=boot
    fresh("request-baseline")
    with a.app.test_request_context("/picks"):a.initialize_once()
    baseline=(sql_shape(state["sql"]),len(state["opened"]),state["seed"],state["sync"])
    closed(state["opened"])
    path=fresh("hook")
    hook(worker)
    actual=(sql_shape(state["sql"]),len(state["opened"]),state["seed"],state["sync"])
    assert actual==baseline
    assert a.APP_INITIALIZED and a._SEEDED_DB_PATH==str(path) and a._SEEDING_DB_PATH is None
    assert state["seed"]==state["sync"]==1 and not state["warnings"]
    closed(state["opened"])
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT v FROM owned_confirmed").fetchall()==[(7,)]
        assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"


def test_first_health_and_dynamic_get_do_not_repeat_seed_or_local_sync(boot):
    a,hook,worker,state,fresh=boot;fresh("http")
    hook(worker);seed=state["seed"];sync=state["sync"]
    client=a.app.test_client()
    health=client.get("/api/health");assert health.status_code==200
    assert health.get_json()["initialized"] is True
    assert client.get("/picks").status_code==200
    assert client.get("/admin/control-center").status_code in (200,302,403)
    assert state["seed"]==seed==1 and state["sync"]==sync==1


@pytest.mark.parametrize("stage",["before_connection","after_commit"])
def test_failed_boot_preserves_existing_request_retry_and_confirmed_work(boot,monkeypatch,stage):
    a,hook,worker,state,fresh=boot;path=fresh("failure")
    actual_connect=a.sqlite_connect;actual_catalog=a._seed_catalog_on_connection;failed=[]
    if stage=="before_connection":
        def connect(*args,**kwargs):
            if not failed:failed.append(True);raise RuntimeError("OWNED_PRIVATE_BOOT_CANARY")
            return actual_connect(*args,**kwargs)
        monkeypatch.setattr(a,"sqlite_connect",connect)
    else:
        def catalog(connection):
            if not failed:
                failed.append(True)
                assert any(statement.strip().upper()=="COMMIT" for statement in state["sql"])
                raise RuntimeError("OWNED_PRIVATE_BOOT_CANARY")
            return actual_catalog(connection)
        monkeypatch.setattr(a,"_seed_catalog_on_connection",catalog)
    hook(worker)
    assert failed and not a.APP_INITIALIZED and a._SEEDING_DB_PATH is None
    assert a._SEEDED_DB_PATH!=str(path)
    assert state["warnings"]==["Application initialization deferred to existing request fallback"]
    assert "CANARY" not in json.dumps(state["warnings"])
    closed(state["opened"])
    client=a.app.test_client()
    health=client.get("/api/health")
    assert health.status_code==200 and health.get_json()["initialized"] is False
    assert client.get("/picks").status_code==200
    assert a.APP_INITIALIZED and a._SEEDED_DB_PATH==str(path)
    assert state["seed"]==2 and state["sync"]==1
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT v FROM owned_confirmed").fetchall()==[(7,)]
        assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"


def test_different_wsgi_object_does_not_initialize_an_unrelated_module(boot,monkeypatch):
    a,hook,worker,state,fresh=boot;fresh("unrelated")
    calls=[]
    monkeypatch.setattr(a,"initialize_once",lambda:calls.append(1))
    other=SimpleNamespace(jinja_env=SimpleNamespace(get_template=lambda name:None))
    hook(SimpleNamespace(wsgi=other))
    assert calls==[]


def test_warning_failure_does_not_create_new_fatal_boot_policy(boot,monkeypatch):
    a,hook,worker,state,fresh=boot;fresh("logging")
    monkeypatch.setattr(a,"initialize_once",lambda:(_ for _ in ()).throw(RuntimeError("OWNED_PRIVATE_BOOT_CANARY")))
    worker.log.warning=lambda message:(_ for _ in ()).throw(OSError("OWNED_LOG_ERROR"))
    hook(worker)
    assert a.APP_INITIALIZED is False
