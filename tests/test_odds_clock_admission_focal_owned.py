"""Focused clock-admission contracts; own SQLite only, no transport/App."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest
from engines import api_football_odds_engine as odds

UTC = timezone.utc
NOW = datetime(2026, 12, 3, 7, 35, 0, 123456, tzinfo=UTC)
FUTURE = NOW.replace(hour=20, minute=0, microsecond=0)


def own_db(columns):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE matches(id TEXT PRIMARY KEY, source TEXT," + columns + ")")
    return conn


@pytest.mark.parametrize("clock_schema", ["kickoff_iso TEXT", "match_date TEXT,kickoff_time TEXT"])
def test_minimal_optional_clock_schema_admits_future_after_3000_elapsed(clock_schema):
    with closing(own_db(clock_schema)) as conn:
        if clock_schema == "kickoff_iso TEXT":
            conn.executemany("INSERT INTO matches VALUES(?,?,?)",
                ((f"af-{10000+i}", "API-Football", (NOW-timedelta(hours=1)).isoformat()) for i in range(3000)))
            conn.execute("INSERT INTO matches VALUES(?,?,?)", ("af-501", "API-Football", FUTURE.isoformat()))
        else:
            conn.executemany("INSERT INTO matches VALUES(?,?,?,?)",
                ((f"af-{10000+i}", "api_football_live", "2026-12-03", "07:00:00") for i in range(3000)))
            conn.execute("INSERT INTO matches VALUES(?,?,?,?)", ("af-501", "API-Football", "2026-12-03", "21:00:00"))
        assert [x["fixture_id"] for x in odds._candidates(conn, NOW, 14)] == ["501"]


@pytest.mark.parametrize(("iso","kickoff_time","match_time","expected"), [
    ("bad", "21:00:00", None, True),
    ("2026-12-03T20:00:00", "21:00:00", None, True),
    ("2026-12-03T20:00:00", "07:00:00", None, False),
    ("2026-12-03T06:00:00+00:00", "21:00:00", None, False),
    ("2026-12-03T21:00:00+01:00", "07:00:00", None, True),
    (None, "", "21:00:00", True),
    (None, None, "21:00:00", True),
    (None, "bad", "21:00:00", False),
])
def test_sql_admission_reuses_clock_precedence_and_aware_fallback(iso,kickoff_time,match_time,expected):
    with closing(own_db("kickoff_iso,match_date,kickoff_time,match_time")) as conn:
        conn.execute("INSERT INTO matches VALUES(?,?,?,?,?,?)",
            ("af-501", "API-Football", iso, "2026-12-03", kickoff_time, match_time))
        row={"kickoff_iso":iso,"match_date":"2026-12-03","kickoff_time":kickoff_time,"match_time":match_time}
        clock=odds._fixture_clock(row)
        assert bool(clock is not None and NOW < clock <= NOW+timedelta(days=14)) is expected
        assert bool(odds._candidates(conn,NOW,14)) is expected


@pytest.mark.parametrize(("iso","day","kickoff_time","match_time","expected"), [
    (sqlite3.Binary(b"2026-12-03T20:00:00+00:00"),"2026-12-03","07:00:00",None,False),
    (sqlite3.Binary(b"2026-12-03T06:00:00+00:00"),"2026-12-03","21:00:00",None,True),
    (None,"2026-12-03",sqlite3.Binary(b"21:00:00"),"21:00:00",False),
    ("2026-12-03bad",sqlite3.Binary(b"2026-12-03"),"21:00:00",None,False),
    ("2026-12-03T20:00:00+00:00"+"x"*100000,"2026-12-03","07:00:00",None,False),
    (" "*100000+"2026-12-03T20:00:00+00:00"+" "*100000,"2026-12-03","07:00:00",None,True),
    ("2026-12-03T06:00:00."+"0"*100000+"+00:00","2026-12-03","21:00:00",None,False),
])
def test_blob_and_large_clock_values_are_not_cast_truncated_or_rejuvenated(iso,day,kickoff_time,match_time,expected):
    with closing(own_db("kickoff_iso,match_date,kickoff_time,match_time")) as conn:
        conn.execute("INSERT INTO matches VALUES(?,?,?,?,?,?)",
            ("af-501","API-Football",iso,day,kickoff_time,match_time))
        row={"kickoff_iso":iso,"match_date":day,"kickoff_time":kickoff_time,"match_time":match_time}
        clock=odds._fixture_clock(row)
        assert bool(clock is not None and NOW < clock <= NOW+timedelta(days=14)) is expected
        assert bool(odds._candidates(conn,NOW,14)) is expected


@pytest.mark.parametrize(("offset","expected"),[
    (timedelta(),False),
    (timedelta(microseconds=1),True),
    (timedelta(days=14),True),
    (timedelta(days=14,microseconds=1),False),
])
def test_parameterized_utc_bounds_keep_subsecond_exclusive_lower_inclusive_upper(offset,expected,monkeypatch):
    with closing(own_db("kickoff_iso TEXT")) as conn:
        conn.execute("INSERT INTO matches VALUES(?,?,?)",("af-501","API-Football",(NOW+offset).isoformat()))
        monkeypatch.setattr(odds,"_now",lambda:pytest.fail("query must use the supplied fixed instant"))
        # Non-UTC input denotes exactly the same instant; both checks use UTC.
        supplied=NOW.astimezone(timezone(timedelta(hours=5,minutes=30)))
        assert bool(odds._candidates(conn,supplied,14)) is expected


def test_sql_gate_evaluates_scalars_but_materializes_at_most_existing_3000(monkeypatch):
    with closing(own_db("kickoff_iso TEXT,raw_payload BLOB")) as conn:
        conn.executemany("INSERT INTO matches VALUES(?,?,?,?)",
            ((f"af-{10000+i}","API-Football",FUTURE.isoformat(),b"not projected") for i in range(3100)))
        real=odds._candidate_clock_in_window
        calls=0
        def count(*args):
            nonlocal calls
            calls+=1
            assert len(args)==6
            assert args[1:4]==(None,None,None)
            return real(*args)
        monkeypatch.setattr(odds,"_candidate_clock_in_window",count)
        rows=odds._candidates(conn,NOW,14)
        assert len(rows)==3000
        assert calls==3100  # Filtering/sorting can visit more than the returned cap.
        assert all("raw_payload" not in row for row in rows)


def test_sql_interruption_is_not_misreported_as_an_empty_due_cohort():
    with closing(own_db("kickoff_iso TEXT")) as conn:
        conn.execute("INSERT INTO matches VALUES(?,?,?)",("af-501","API-Football",FUTURE.isoformat()))
        def traced(statement):
            if statement.startswith("SELECT ") and ("FROM matches WHERE" in statement or "FROM matches AS m" in statement):
                conn.set_progress_handler(lambda:1,1)
        conn.set_trace_callback(traced)
        try:
            with pytest.raises(sqlite3.OperationalError,match="interrupted"):
                odds._candidates(conn,NOW,14)
        finally:
            conn.set_progress_handler(None,0)
            conn.set_trace_callback(None)


def test_post_limit_identity_source_and_canonical_state_veto_remain():
    with closing(own_db("external_id TEXT,kickoff_iso TEXT,status TEXT")) as conn:
        conn.executemany("INSERT INTO matches VALUES(?,?,?,?,?)",[
            ("af-501","API-Football","501",FUTURE.isoformat(),"NS"),
            ("af-502","API-Football","999",FUTURE.isoformat(),"NS"),
            ("af-503","another_source","503",FUTURE.isoformat(),"NS"),
            ("af-504","API-Football","504",FUTURE.isoformat(),"ＦＴ"),
        ])
        assert [x["fixture_id"] for x in odds._candidates(conn,NOW,14)]==["501"]
