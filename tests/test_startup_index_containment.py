"""Owned SQLite only; Linux child checks require the dedicated offline CI step."""
import os
import sqlite3
import sys

import pytest
from tools.startup_cleanup_index_worker import admit, run_owned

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
    assert result["status"] in {"FALLBACK","CHILD_FAILED","DEADLINE"}
    assert c.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0]==1
    assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]==8
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='idx_matches_startup_cleanup'").fetchone()
    assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    c.close()
