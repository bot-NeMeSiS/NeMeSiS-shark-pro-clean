"""Elapsed nonterminal fixtures must not hide a due future fixture before the cap."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest
from engines import api_football_odds_engine as odds
from test_api_football_odds_refresh import store, ENV

OWN_NOW=datetime(2026,12,3,7,35,tzinfo=timezone.utc)
FUTURE=OWN_NOW.replace(hour=20,minute=0)


@pytest.mark.parametrize(("backlog","status","age_hours"),[
    (2999,"NS",1),
    (3000,"NS",1),
    (3000,None,24),
])
def test_due_future_fixture_is_not_hidden_by_elapsed_nonterminal_rows(store,backlog,status,age_hours):
    with closing(odds._connect(store)) as conn:
        with conn:
            odds._ensure_schema(conn)
            conn.execute("UPDATE matches SET match_date=?,kickoff_iso=? WHERE id='af-501'",
                         (FUTURE.date().isoformat(),odds._stamp(FUTURE)))
            conn.execute("INSERT INTO "+odds.STATE_TABLE+"(fixture_id,status,last_attempt_at,next_due_at) VALUES (?,?,?,?)",
                         ("501","AVAILABLE",odds._stamp(OWN_NOW-timedelta(hours=20)),
                          odds._stamp(OWN_NOW-timedelta(hours=1))))
            elapsed=OWN_NOW-timedelta(hours=age_hours)
            conn.executemany("INSERT INTO matches(id,external_id,source,match_date,kickoff_iso,status) VALUES (?,?,?,?,?,?)",
                (("af-"+str(10000+i),str(10000+i),"api_football_live",
                  elapsed.date().isoformat(),odds._stamp(elapsed),status) for i in range(backlog)))
        due_state=dict(conn.execute("SELECT * FROM "+odds.STATE_TABLE+" WHERE fixture_id='501'").fetchone())
        assert odds._parse_stamp(due_state["next_due_at"])<OWN_NOW
        assert conn.execute("SELECT estimated_calls FROM "+odds.DAILY_TABLE).fetchall()==[]
        candidates=odds._candidates(conn,OWN_NOW,14)
        selected,reservation,blocked,due_count,reserved,day=odds._claim(
            conn,candidates,odds._settings(ENV,None),ENV,OWN_NOW)
        # Control2999 reaches the normal due/fairness/budget claim with one slot.
        # At3000, no past status is changed and no provider request is made.
        assert [item["fixture_id"] for item in selected]==["501"]
        assert due_count==reserved==1 and reservation is not None and blocked is None
