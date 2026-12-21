"""Keep the bounded six scheduling hints consistent with their real claim order."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3

import pytest
from flask import template_rendered
from engines import api_football_odds_engine as odds
from engines import api_football_prediction_engine as prediction
from engines import api_football_live_tracker_engine as live
from test_odds_principal_forecast_claim import NOW, seed, claim, ids
from test_tipster_customer_journey import customer_cohort
from test_api_football_odds_refresh import ENV as RUNNER_ENV


def window(*, total=7, used=1, renewal=False):
    conn, rows = seed(extra=total-2, used=used)
    for index, row in enumerate(rows):
        # The principal is oldest inside the unchanged twelve-receipt window.
        conn.execute("UPDATE "+prediction.TABLE+" SET received_at=? WHERE match_id=?",
                     ((NOW-timedelta(minutes=20-index)).isoformat(), row["id"]))
        if renewal:
            conn.execute("INSERT INTO "+odds.STATE_TABLE+
                         "(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,'NO_DATA',?,?)",
                         (row["external_id"],odds._stamp(NOW-timedelta(hours=1 if index==0 else 2,seconds=index)),
                          odds._stamp(NOW)))
    conn.commit()
    return conn, rows


def test_principal_seventh_inside_twelve_survives_six_hint_cut_and_real_claim():
    conn, rows = window()
    try:
        raw = prediction._read_predictions_from_connection(conn,now=NOW,limit=12,
            native_reader=lambda db,mid,at:prediction.canonical(db,mid,at),_composition_window=True)
        assert len(raw)==7 and raw[-1]["match_id"]==rows[0]["id"]
        targets = odds._forecast_quote_targets(conn,NOW)
        assert len(targets)==6 and rows[0]["external_id"] in targets
        chosen,denied,reserved,due,_ = claim(conn)
        assert ids(chosen)==[rows[0]["external_id"]] and denied is None and reserved==1 and due==7
    finally:
        conn.close()


def test_two_existing_slots_reserve_exactly_two_distinct_subjects():
    conn, rows = window()
    try:
        chosen,denied,reserved,due,_ = claim(conn,limit=2)
        assert denied is None and reserved==2 and len(set(ids(chosen)))==2 and due==7
        assert rows[0]["external_id"] in ids(chosen)
    finally:
        conn.close()


def test_older_secondary_renewals_keep_age_before_rank_at_hint_cap():
    conn, rows = window(renewal=True,used=0)
    try:
        targets = odds._forecast_quote_targets(conn,NOW)
        assert len(targets)==6 and rows[0]["external_id"] not in targets
        chosen,denied,reserved,_,_ = claim(conn)
        assert ids(chosen)==[rows[-1]["external_id"]] and reserved==1 and denied is None
    finally:
        conn.close()


def test_ordinary_discovery_turn_still_serves_subject_outside_six():
    conn, rows = window(used=3)
    try:
        ordinary = {row["external_id"] for row in rows}-set(odds._forecast_quote_targets(conn,NOW))
        chosen,denied,reserved,_,_ = claim(conn)
        assert len(ordinary)==1 and set(ids(chosen))==ordinary and denied is None and reserved==1
    finally:
        conn.close()


def test_thirteenth_stays_outside_window_without_rewriting_receipts():
    conn, rows = window(total=13)
    try:
        before = list(conn.execute("SELECT * FROM "+prediction.TABLE))
        changes = conn.total_changes
        targets = odds._forecast_quote_targets(conn,NOW)
        assert len(targets)==6 and rows[0]["external_id"] not in targets
        assert list(conn.execute("SELECT * FROM "+prediction.TABLE))==before and conn.total_changes==changes
    finally:
        conn.close()


def test_contradictory_native_identity_not_promoted_receipt_preserved():
    conn, rows = window()
    try:
        conn.execute("UPDATE matches SET external_id='999999' WHERE id=?",(rows[0]["id"],))
        conn.commit()
        assert rows[0]["external_id"] not in odds._forecast_quote_targets(conn,NOW)
        assert conn.execute("SELECT COUNT(*) FROM "+prediction.TABLE+" WHERE match_id=?",(rows[0]["id"],)).fetchone()[0]==1
    finally:
        conn.close()


@pytest.mark.parametrize("attempt",[None,"invalid","2026-12-13T11:00:00",
                                   b"2026-12-13T11:00:00Z","x"*129])
def test_malformed_attempt_does_not_remove_valid_principal_or_create_writes(attempt):
    conn, rows = window()
    try:
        conn.execute("INSERT INTO "+odds.STATE_TABLE+"(fixture_id,status,last_attempt_at) VALUES(?,'NO_DATA',?)",
                     (rows[0]["external_id"],attempt))
        conn.commit(); changes = conn.total_changes; statements = []
        conn.set_trace_callback(statements.append)
        targets = odds._forecast_quote_targets(conn,NOW)
        conn.set_trace_callback(None)
        assert len(targets)==6 and targets[rows[0]["external_id"]]["forecast_competition_rank"]==1
        assert conn.total_changes==changes and not conn.in_transaction
        assert len([s for s in statements if " FROM matches AS m" in s])==7
        assert sum("FROM "+prediction.TABLE in s for s in statements)==1
        assert not any(s.startswith(("INSERT","UPDATE","DELETE","COMMIT","BEGIN")) for s in statements)
    finally:
        conn.close()


@pytest.mark.parametrize("field",["next_due_at","lease_until"])
def test_claim_rechecks_new_future_state_after_principal_hint_discovery(field):
    conn, rows = window()
    try:
        candidates = odds._candidates(conn,NOW,14)
        assert rows[0]["external_id"] in odds._forecast_quote_targets(conn,NOW)
        conn.execute("INSERT INTO "+odds.STATE_TABLE+"(fixture_id,status,"+field+") VALUES(?,'NO_DATA',?)",
                     (rows[0]["external_id"],odds._stamp(NOW+timedelta(hours=1))))
        conn.commit()
        from test_odds_principal_forecast_claim import ENV
        selected,rid,denied,due,reserved,_ = odds._claim(conn,candidates,odds._settings(ENV,1),ENV,NOW)
        assert rows[0]["external_id"] not in ids(selected) and denied is None and reserved==1 and due==6
        assert conn.execute("SELECT "+field+" FROM "+odds.STATE_TABLE+" WHERE fixture_id=?",
                            (rows[0]["external_id"],)).fetchone()[0]==odds._stamp(NOW+timedelta(hours=1))
    finally:
        conn.close()


def prepare_seven_app_subjects(p):
    """Use actual native ingestion and prediction persistence on a new own day."""
    now = p["current"][0]+timedelta(days=1)
    fids = [p["fids"][0]+2000+index for index in range(7)]
    with closing(sqlite3.connect(p["db"])) as conn:
        raw = json.loads(conn.execute("SELECT raw_json FROM matches WHERE id=?",
                                    ("af-"+str(p["fids"][0]),)).fetchone()[0])
        conn.execute("DELETE FROM matches")
        conn.execute("DELETE FROM "+prediction.TABLE)
        conn.execute("DELETE FROM odds_snapshots")
        for index,fid in enumerate(fids):
            value = json.loads(json.dumps(raw)); main = index==0
            value["fixture"].update(id=fid,date=(now+timedelta(hours=3 if main else 1)).isoformat())
            value["league"].update(id=140 if main else 99000,name="La Liga" if main else "Owned Secondary Division",
                                   country="Spain" if main else "Owned Country",season=now.year)
            value["teams"]["home"].update(id=fid*2,name="Owned Window Home "+str(index))
            value["teams"]["away"].update(id=fid*2+1,name="Owned Window Away "+str(index))
            assert live._upsert_fixture(conn,value)==1
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM matches WHERE id=?",("af-"+str(fid),)).fetchone())
            event = p["simulated_odds"]("odds",{"fixture":str(fid)},4)["response"][0]
            event["update"] = (now-timedelta(hours=4)).isoformat()
            assert odds._persist_fixture(conn,{**row,"fixture_id":str(fid)},event,now-timedelta(seconds=30))["inserted"]==2
        conn.commit()
    for index,fid in enumerate(fids):
        p["current"][0] = now-timedelta(minutes=20-index)
        with closing(sqlite3.connect(p["db"])) as conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM matches WHERE id=?",("af-"+str(fid),)).fetchone())
            def simulated_prediction(endpoint,params,timeout):
                assert endpoint=="predictions" and params=={"fixture":str(fid)} and timeout==4
                entry = {"league":{"id":json.loads(row["raw_json"])["league"]["id"],"season":now.year},
                         "teams":{"home":{"id":int(row["home_team_id"])},"away":{"id":int(row["away_team_id"])}},
                         "predictions":{"winner":{"id":int(row["home_team_id"])},"win_or_draw":True,
                                        "percent":{"home":"45%","draw":"45%","away":"10%"},"advice":"Owned window"}}
                return {"ok":True,"http_status":200,"response":[entry],
                        "raw":{"get":"predictions","parameters":params,"errors":[],"response":[entry]}}
            persisted,_,trace = prediction.sync_prediction(conn,row,simulated_prediction,p["current"][0])
            conn.commit()
            assert persisted==1 and trace["external_calls"]==1
    p["current"][0] = now
    return fids, now


@pytest.mark.parametrize("response_kind",["current","stale","empty"])
def test_actual_app_runner_rescues_seventh_without_inventing_quote_authority(customer_cohort,response_kind):
    p = customer_cohort
    fids,now = prepare_seven_app_subjects(p)
    # The scenario moved to another own day. Renew each session through the
    # normal login/CSRF flow; do not extend session lifetime or inject an actor.
    from test_tipster_customer_journey import _login
    for role in ("elite","free"):
        p["clients"][role] = _login(p["a"],{"client":p["identities"][role]},p["password"],"client")
    attempts = []
    def simulated_transport(endpoint,params,timeout):
        attempts.append(str(params["fixture"]))
        result = p["simulated_odds"](endpoint,params,timeout)
        if response_kind=="stale":result["response"][0]["update"]=(now-timedelta(hours=4)).isoformat()
        elif response_kind=="empty":result["response"]=[]
        return result
    result = odds.refresh_api_football_odds_if_due(str(p["db"]),env=RUNNER_ENV,limit=1,transport=simulated_transport)
    assert attempts==[str(fids[0])] and result["selected_fixture_ids"]==attempts, result
    assert result["external_calls"]==1 and result["local_usage_settlement"]=="PERSISTED"
    with closing(sqlite3.connect(p["db"])) as conn:
        original = conn.execute("SELECT odds_updated_at FROM matches WHERE id=?",("af-"+str(fids[0]),)).fetchone()[0]
        assert odds._parse_stamp(original)==(now if response_kind=="current" else now-timedelta(hours=4))
        receipts = list(conn.execute("SELECT fixture_id,payload_hash,received_at FROM "+prediction.TABLE+" ORDER BY fixture_id"))
        if response_kind=="empty":
            state = conn.execute("SELECT status,next_due_at FROM "+odds.STATE_TABLE+" WHERE fixture_id=?",(str(fids[0]),)).fetchone()
            assert state[0]=="NO_DATA" and odds._parse_stamp(state[1])==now+timedelta(seconds=10800)
    before_calls = len(p["odds_attempts"]),len(p["prediction_attempts"])
    captured = []
    def observe(sender,template,context,**kwargs):captured.append(context)
    template_rendered.connect(observe,p["a"].app,weak=False)
    try:
        response = p["clients"]["elite"].get("/picks")
        assert response.status_code==200
        opportunities = captured[-1]["data"]["provider_opportunities"]
        assert len(opportunities)==6
        offers = [item for item in opportunities if item["quotes"]]
        assert {item["forecast"]["match_id"] for item in offers}==({"af-"+str(fids[0])} if response_kind=="current" else set())
        if offers:
            forecast = offers[0]["forecast"]
            assert forecast["market"]=="DOUBLE_CHANCE" and forecast["selection"]=="1X"
            assert forecast["calibrated_for_shark"] is False and forecast["can_publish"] is False
            assert all(q["match_id"]==forecast["match_id"] and q["market"]=="DOUBLE_CHANCE" for q in offers[0]["quotes"])
        from test_odds_principal_forecast_claim import Choices
        response = p["clients"]["elite"].get("/combinadas",query_string={"q":"Owned Window Home 0"})
        assert response.status_code==200
        assert bool(Choices(response.get_data(as_text=True)).available)==(response_kind=="current")
        response = p["clients"]["free"].get("/picks")
        assert response.status_code==200 and not captured[-1]["data"].get("provider_opportunities")
    finally:
        template_rendered.disconnect(observe,p["a"].app)
    assert (len(p["odds_attempts"]),len(p["prediction_attempts"]))==before_calls
    with closing(sqlite3.connect(p["db"])) as conn:
        assert list(conn.execute("SELECT fixture_id,payload_hash,received_at FROM "+prediction.TABLE+" ORDER BY fixture_id"))==receipts


def test_duplicate_discovery_cannot_take_a_second_turn():
    conn, rows = window(total=7)
    try:
        # Legacy table with two genuine copies of one valid cached receipt.
        table = prediction.TABLE
        conn.execute("ALTER TABLE "+table+" RENAME TO owned_receipts")
        conn.execute("CREATE TABLE "+table+" AS SELECT * FROM owned_receipts")
        for index,row in enumerate(rows[1:5]):
            conn.execute("INSERT INTO "+odds.STATE_TABLE+
                         "(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,'NO_DATA',?,?)",
                         (row['external_id'],odds._stamp(NOW-timedelta(hours=4-index)),odds._stamp(NOW)))
        conn.execute("INSERT INTO "+table+" SELECT * FROM owned_receipts WHERE match_id=?", (rows[0]['id'],))
        conn.commit()
        original = list(conn.execute('SELECT * FROM '+table))
        raw = prediction._read_predictions_from_connection(conn,now=NOW,limit=12,
            native_reader=prediction.canonical,_composition_window=True)
        assert len(raw)==8 and sum(r['fixture_id']==rows[0]['external_id'] for r in raw)==2
        changes=conn.total_changes
        targets=odds._forecast_quote_targets(conn,NOW)
        renewed={row['external_id'] for row in rows[1:5]}
        assert len(targets)==6 and len(set(targets)&renewed)==3
        assert len(set(targets)-renewed)==3
        assert original==list(conn.execute('SELECT * FROM '+table)) and conn.total_changes==changes
        chosen,denied,reserved,_,_=claim(conn,limit=2)
        assert denied is None and reserved==2 and len(set(ids(chosen)))==2
    finally:
        conn.close()
