"""Bounded native-reference priority: real claim/runner/App on owned SQLite only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import hashlib
import json
import sqlite3

import pytest
from flask import template_rendered
from engines import api_football_odds_engine as odds
from engines import api_football_prediction_engine as prediction
from engines import api_football_live_tracker_engine as live
from test_tipster_customer_journey import customer_cohort
from test_api_football_odds_refresh import ENV as RUNNER_ENV

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
ENV = {"API_FOOTBALL_DAILY_CALL_BUDGET":"120", "API_FOOTBALL_ODDS_DAILY_CALL_BUDGET":"60",
       "API_FOOTBALL_ODDS_FIXTURES_PER_TICK":"2", "API_FOOTBALL_KEY":"synthetic-owned-key",
       "ENABLE_API_FOOTBALL_PROVIDER":"true", "ENABLE_API_SPORTS_NETWORK_CALLS":"true",
       "NEMESIS_LOCAL_SAFE_MODE":"1", "NEMESIS_OFFLINE_MODE":"1",
       "NEMESIS_LOCAL_EXTERNAL_AUTHORIZED":"0"}

FIELDS = (
 "id","external_id","source","match_date","kickoff_iso","kickoff_time","match_time","status",
 "home_team","away_team","league_name","competition_name","country","competition_key",
 "competition_id","league_id","season","home_team_id","away_team_id","raw_json",
 "sport_key","bookmaker","odds_h2h_json","odds_updated_at",
)
def fixture(fid, main):
    kickoff = NOW+timedelta(hours=3 if main else 1)
    league, name, country, slug = (140,"La Liga","Spain","laliga") if main else (99000,"Owned Secondary Division","Owned Country","owned-secondary")
    raw = {"fixture":{"id":fid,"date":kickoff.isoformat(),"status":{"short":"NS"}},
           "teams":{"home":{"id":fid*2},"away":{"id":fid*2+1}},
           "league":{"id":league,"name":name,"country":country,"season":2026,"coverage":{"predictions":True}}}
    row = {field:"" for field in FIELDS}
    row.update(id="af-"+str(fid),external_id=str(fid),source="API-Football",
               match_date=kickoff.date().isoformat(),kickoff_iso=kickoff.isoformat(),
               kickoff_time=kickoff.strftime("%H:%M:%S"),match_time=kickoff.strftime("%H:%M:%S"),
               status="NS",home_team="OWNED "+("Principal" if main else "Secondary"),
               away_team="OWNED Opponent "+str(fid),league_name=name,competition_name=name,country=country,
               competition_key=slug,competition_id=str(league),league_id=str(league),season="2026",
               home_team_id=str(fid*2),away_team_id=str(fid*2+1),raw_json=json.dumps(raw),sport_key="soccer")
    return row

def make_row(fid,main,at):
    row=fixture(fid,main)
    kickoff=at+timedelta(hours=3 if main else 1)
    raw=json.loads(row["raw_json"]);raw["fixture"]["date"]=kickoff.isoformat()
    row.update(match_date=kickoff.date().isoformat(),kickoff_iso=kickoff.isoformat(),
               kickoff_time=kickoff.strftime("%H:%M:%S"),match_time=kickoff.strftime("%H:%M:%S"),raw_json=json.dumps(raw))
    return row
def seed(*,at=NOW,used=1,extra=0,unknown=False,older_outside=False):
    conn=sqlite3.connect(":memory:");conn.row_factory=sqlite3.Row
    conn.execute("CREATE TABLE matches("+",".join(k+" TEXT"+(" PRIMARY KEY" if k=="id" else "") for k in FIELDS)+")")
    conn.execute("""CREATE TABLE odds_snapshots(
       id TEXT PRIMARY KEY,match_id TEXT,external_id TEXT,source TEXT,sport_key TEXT,
       league_name TEXT,bookmaker TEXT,market TEXT,home_team TEXT,away_team TEXT,
       home_price TEXT,draw_price TEXT,away_price TEXT,commence_time TEXT,payload_json TEXT,created_at TEXT)""")
    odds._ensure_schema(conn);prediction.ensure_schema(conn)
    rows=[make_row(990011,True,at),make_row(990012,False,at)]+[make_row(990020+i,False,at) for i in range(extra)]
    for index,row in enumerate(rows):
        if unknown and index==0:
            raw=json.loads(row["raw_json"]);raw["league"]["country"]=""
            row["raw_json"]=json.dumps(raw)
        conn.execute("INSERT INTO matches("+",".join(FIELDS)+") VALUES("+",".join("?" for _ in FIELDS)+")",tuple(row[k] for k in FIELDS))
        subject=prediction.native_match(row,at);assert subject is not None
        forecast={"winner_id":subject["home_team_id"],"win_or_draw":False,
                  "market":"1X2","selection":"1","percent":{"home":"50%","draw":"25%","away":"25%"},
                  "advice":"OWNED ONLY","source":"API-Football","generation_at":None,
                  "calibrated_for_shark":False,"can_publish":False}
        body=prediction.packed({"contract":prediction.CONTRACT,"identity":subject,"forecast":forecast})
        received=at-timedelta(minutes=1)
        if older_outside and index>=2:received=at-timedelta(seconds=30-index)
        conn.execute("INSERT INTO "+prediction.TABLE+"(fixture_id,match_id,identity_json,received_at,status,forecast_json,payload_hash,next_due_at,lease_token,lease_until) VALUES(?,?,?,?,?,?,?,?,?,?)",
           (subject["fixture_id"],subject["match_id"],prediction.packed(subject),received.isoformat(),"AVAILABLE",body,hashlib.sha256(body.encode()).hexdigest(),(at+timedelta(hours=23)).isoformat(),"",""))
        item={**row,"fixture_id":subject["fixture_id"]}
        event={"fixture":{"id":int(subject["fixture_id"])},"update":(at-timedelta(hours=4)).isoformat(),
               "bookmakers":[{"id":8,"name":"OWNED Casa","bets":[{"id":1,"name":"Match Winner","values":[{"value":"Home","odd":"2.10"},{"value":"Draw","odd":"3.25"},{"value":"Away","odd":"3.80"}]}]}]}
        assert odds._persist_fixture(conn,item,event,at-timedelta(seconds=30))["inserted"]==1
    conn.execute("INSERT INTO "+odds.DAILY_TABLE+" VALUES(?,?,0,?)",(at.date().isoformat(),used,odds._stamp(at)))
    if used:
        conn.execute("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,created_at) VALUES('api_football',?,'OWNED_PREVIOUS_RESERVATION',?,0,'ALLOWED',?)",
                     (at.astimezone(odds.MADRID).date().isoformat(),used,odds._stamp(at)))
    conn.commit();return conn,rows
def claim(conn,*,at=NOW,limit=1,reverse=False):
    candidates=odds._candidates(conn,at,14)
    if reverse:candidates.reverse()
    cfg=odds._settings(ENV,limit)
    before=conn.execute("SELECT COUNT(*) FROM api_usage_guard").fetchone()[0]
    selected,rid,denied,due,reserved,day=odds._claim(conn,candidates,cfg,ENV,at)
    if rid:
        ledger=dict(conn.execute("SELECT estimated_calls,actual_calls,status FROM api_usage_guard WHERE id=?",(rid,)).fetchone())
        assert ledger=={"estimated_calls":reserved,"actual_calls":0,"status":"ALLOWED"}
        assert conn.execute("SELECT COUNT(*) FROM api_usage_guard").fetchone()[0]==before+1
        for item in selected:
            row=dict(conn.execute("SELECT * FROM "+odds.STATE_TABLE+" WHERE fixture_id=?",(item["fixture_id"],)).fetchone())
            assert row["status"]=="FETCHING" and odds._parse_stamp(row["lease_until"])==at+timedelta(seconds=90)
    else:
        assert not selected and not reserved and conn.execute("SELECT COUNT(*) FROM api_usage_guard").fetchone()[0]==before
    return selected,denied,reserved,due,cfg
def ids(rows):return [r["fixture_id"] for r in rows]


def test_native_claim_preserves_all_34_owned_partitions():
    # Retain the independently executed V2 partitions against the real module;
    # no compiled proposal, replacement implementation or borrowed baseline green.
    cases = []
    for reverse in (False,True):
        conn,_=seed()
        try:
            targets=odds._forecast_quote_targets(conn,NOW)
            assert targets["990011"]["forecast_competition_rank"]==1 and targets["990012"]["forecast_competition_rank"]==95
            chosen,denied,reserved,due,_=claim(conn,reverse=reverse)
            assert ids(chosen)==["990011"] and reserved==1 and due==2 and denied is None
            assert chosen[0]["forecast_competition_rank"]==1 and chosen[0]["forecast_received_at"]
            cases.append({"name":"single_slot_reverse_"+str(reverse),"selected":ids(chosen),"new_reservations":reserved})
        finally:conn.close()

    conn,_=seed()
    try:
        chosen,denied,reserved,due,_=claim(conn,limit=2)
        assert ids(chosen)==["990011","990012"] and reserved==2 and due==2
        cases.append({"name":"two_slots","selected":ids(chosen),"new_reservations":reserved})
    finally:conn.close()

    conn,_=seed(used=0)
    try:
        for fid,hours in (("990011",1),("990012",2)):
            conn.execute("INSERT INTO "+odds.STATE_TABLE+"(fixture_id,status,last_attempt_at,next_due_at) VALUES(?,'NO_DATA',?,?)",
                         (fid,odds._stamp(NOW-timedelta(hours=hours)),odds._stamp(NOW)))
        conn.commit()
        chosen,_,reserved,_,_=claim(conn)
        assert ids(chosen)==["990012"] and reserved==1
        cases.append({"name":"older_secondary_renewal_keeps_age_first","selected":ids(chosen)})
    finally:conn.close()

    conn,_=seed(unknown=True)
    try:
        targets=odds._forecast_quote_targets(conn,NOW)
        assert targets["990011"]["forecast_competition_rank"]==95
        chosen,_,_,_,_=claim(conn)
        assert ids(chosen)==["990012"]
        cases.append({"name":"unknown_native_country_does_not_inherit_denormalized_laliga","selected":ids(chosen),"principal_rank":95})
    finally:conn.close()

    conn,_=seed()
    try:
        conn.execute("UPDATE matches SET external_id='990099' WHERE id='af-990011'");conn.commit()
        assert "990011" not in odds._forecast_quote_targets(conn,NOW)
        chosen,_,reserved,_,_=claim(conn)
        assert ids(chosen)==["990012"] and reserved==1
        assert conn.execute("SELECT COUNT(*) FROM "+odds.STATE_TABLE+" WHERE fixture_id='990011'").fetchone()[0]==0
        cases.append({"name":"contradictory_identity_not_rank_authority","selected":ids(chosen)})
    finally:conn.close()

    conn,_=seed()
    try:
        chosen,denied,reserved,_,_=claim(conn,limit=0)
        assert chosen==[] and reserved==0 and denied
        assert conn.execute("SELECT estimated_calls FROM "+odds.DAILY_TABLE+" WHERE day_utc=?",(NOW.date().isoformat(),)).fetchone()[0]==1
        cases.append({"name":"cap_zero_no_reservation","new_reservations":0})
    finally:conn.close()

    at=NOW.replace(hour=0,minute=1)+timedelta(days=1)
    conn,_=seed(at=at,used=0)
    try:
        previous=(at-timedelta(days=1)).date().isoformat()
        conn.execute("INSERT INTO "+odds.DAILY_TABLE+" VALUES(?,60,0,?)",(previous,odds._stamp(at-timedelta(days=1))));conn.commit()
        chosen,_,reserved,_,_=claim(conn,at=at)
        assert ids(chosen)==["990011"] and reserved==1
        assert conn.execute("SELECT estimated_calls FROM "+odds.DAILY_TABLE+" WHERE day_utc=?",(previous,)).fetchone()[0]==60
        assert conn.execute("SELECT estimated_calls FROM "+odds.DAILY_TABLE+" WHERE day_utc=?",(at.date().isoformat(),)).fetchone()[0]==1
        cases.append({"name":"utc_rollover_does_not_reset_previous_day","selected":ids(chosen),"previous_day_used":60})
    finally:conn.close()

    group_rows=[]
    for fid,old,forecast in (("rf",True,True),("df",False,True),("ro",True,False),("do",False,False)):
        group_rows.append({"fixture_id":fid,"kickoff_at":NOW+timedelta(hours=3),
           "last_attempt_at":odds._stamp(NOW-timedelta(hours=1)) if old else "",
           "forecast_received_at":odds._stamp(NOW) if forecast else "",
           "forecast_competition_rank":1})
    rotation=[odds._select_due_fairly(group_rows,1,pos,NOW)[0]["fixture_id"] for pos in range(8)]
    assert rotation==["rf","df","ro","do"]*2
    assert ids(odds._select_due_fairly(group_rows,4,0,NOW))==["rf","df","ro","do"]
    cases.append({"name":"all_four_original_groups_keep_turns","sequence":rotation})

    conn,_=seed(extra=1)
    try:
        sequence=[]
        for minutes in (0,5,10,15,20):
            at=NOW+timedelta(minutes=minutes)
            targets=odds._forecast_quote_targets(conn,at);assert len(targets)<=6
            chosen,_,reserved,_,cfg=claim(conn,at=at)
            assert reserved==1 and len(chosen)==1
            sequence.extend(ids(chosen))
            odds._finish(conn,chosen[0],"AVAILABLE",cfg,at,observed=False,quote_updated_at=odds._stamp(NOW-timedelta(hours=4)))
            conn.commit()
        assert sequence==["990011","990012","990020","990011","990012"]
        cases.append({"name":"bounded_due_sequence_serves_principal_and_secondary","sequence":sequence,"admissions_per_step":1})
    finally:conn.close()

    conn,_=seed(used=2,extra=12,older_outside=True)
    try:
        targets=odds._forecast_quote_targets(conn,NOW)
        assert len(targets)==6 and "990011" not in targets
        conn.execute("INSERT INTO "+odds.STATE_TABLE+"(fixture_id,status,last_attempt_at,next_due_at) VALUES('990011','NO_DATA',?,?)",
                     (odds._stamp(NOW-timedelta(hours=2)),odds._stamp(NOW)));conn.commit()
        chosen,_,reserved,_,_=claim(conn)
        assert ids(chosen)==["990011"] and reserved==1
        assert chosen[0]["forecast_received_at"]=="" and chosen[0]["forecast_competition_rank"]==95
        cases.append({"name":"old_target_outside_hint_window_keeps_ordinary_renewal_turn","selected":ids(chosen),"rank":95})
    finally:conn.close()

    for field in ("next_due_at","lease_until"):
        conn,_=seed()
        try:
            future=odds._stamp(NOW+timedelta(hours=1))
            conn.execute("INSERT INTO "+odds.STATE_TABLE+"(fixture_id,status,"+field+") VALUES('990011','NO_DATA',?)",(future,));conn.commit()
            chosen,_,reserved,_,_=claim(conn)
            assert ids(chosen)==["990012"] and reserved==1
            assert conn.execute("SELECT "+field+" FROM "+odds.STATE_TABLE+" WHERE fixture_id='990011'").fetchone()[0]==future
            cases.append({"name":field+"_still_defers_principal","selected":ids(chosen)})
        finally:conn.close()

    assert all(odds._forecast_claim_rank({"forecast_competition_rank":value})==95 for value in (None,True,False,0,-1,"1",95,999))
    assert all(odds._forecast_claim_rank({"forecast_competition_rank":value})==value for value in (1,6,25,94))
    cases.append({"name":"rank_is_strict_typed_bounded_hint_not_user_authority"})
    def replace_league(conn,fid,lid,name,country):
        row=dict(conn.execute("SELECT * FROM matches WHERE id=?",("af-"+fid,)).fetchone())
        raw=json.loads(row["raw_json"]);raw["league"].update(id=lid,name=name,country=country)
        conn.execute("UPDATE matches SET competition_id=?,league_id=?,competition_name=?,league_name=?,country=?,raw_json=? WHERE id=?",
                     (str(lid),str(lid),name,name,country,json.dumps(raw),"af-"+fid))
        current=dict(conn.execute("SELECT * FROM matches WHERE id=?",("af-"+fid,)).fetchone())
        subject=prediction.native_match(current,NOW);assert subject is not None
        record=dict(conn.execute("SELECT * FROM "+prediction.TABLE+" WHERE fixture_id=?",(fid,)).fetchone())
        body=json.loads(record["forecast_json"]);body["identity"]=subject;packed=prediction.packed(body)
        conn.execute("UPDATE "+prediction.TABLE+" SET identity_json=?,forecast_json=?,payload_hash=? WHERE fixture_id=?",
                     (prediction.packed(subject),packed,hashlib.sha256(packed.encode()).hexdigest(),fid))
        conn.execute("UPDATE odds_snapshots SET league_name=? WHERE match_id=?",(name,"af-"+fid));conn.commit()


    for lid in (141,999999):
        conn,_=seed()
        try:
            replace_league(conn,"990012",lid,"La Liga","Spain")
            targets=odds._forecast_quote_targets(conn,NOW)
            assert targets["990011"]["forecast_competition_rank"]==1
            assert targets["990012"]["league_id"]==str(lid) and targets["990012"]["forecast_competition_rank"]==95
            chosen,_,reserved,_,_=claim(conn)
            assert ids(chosen)==["990011"] and reserved==1
            cases.append({"name":"native_unknown_or_141_cannot_borrow_laliga_name","league_id":lid,
                          "selected":ids(chosen),"spoof_rank":95})
        finally:conn.close()

    for label,country in (("LaLiga","Spain"),("La Liga","Spain"),("Spanish La Liga","España")):
        conn,_=seed()
        try:
            replace_league(conn,"990011",140,label,country)
            targets=odds._forecast_quote_targets(conn,NOW)
            assert targets["990011"]["forecast_competition_rank"]==1
            chosen,_,reserved,_,_=claim(conn)
            assert ids(chosen)==["990011"] and reserved==1
            cases.append({"name":"curated140_known_scoped_label","label":label,"country":country,
                          "selected":ids(chosen),"rank":1})
        finally:conn.close()

    metadata_cases=(
        ("raw_name_null","raw","name",None),("raw_name_empty","raw","name",""),
        ("raw_country_null","raw","country",None),("raw_country_empty","raw","country",""),
        ("raw_name_bool","raw","name",True),("raw_country_bool","raw","country",False),
        ("raw_name_other_league","raw","name","Segunda Division"),
        ("raw_country_other_country","raw","country","England"),
        ("row_country_conflict","row","country","Bangladesh"),
        ("row_league_name_conflict","row","league_name","Segunda Division"),
        ("row_competition_name_conflict","row","competition_name","Premier League"),
        ("row_secondary_league_id_conflict","row","league_id","141"),
        ("row_main_competition_id_conflict","row","competition_id","141"),
        ("row_country_nul","row","country","Spain\0"),
        ("row_league_name_oversize","row","league_name","La Liga"+"x"*801),
    )
    for name,where,field,value in metadata_cases:
        conn,_=seed()
        try:
            if where=="raw":
                row=dict(conn.execute("SELECT * FROM matches WHERE id='af-990011'").fetchone())
                raw=json.loads(row["raw_json"]);raw["league"][field]=value
                conn.execute("UPDATE matches SET raw_json=? WHERE id='af-990011'",(json.dumps(raw),))
            else:
                assert field in FIELDS
                conn.execute('UPDATE matches SET "'+field+'"=? WHERE id=?',(value,"af-990011"))
            conn.commit()
            targets=odds._forecast_quote_targets(conn,NOW)
            current=targets.get("990011")
            assert current is None or current["forecast_competition_rank"]==95
            # Ranking never deletes or rewrites the stored forecast, even when its
            # ordinary native identity validator can no longer admit this subject.
            assert conn.execute("SELECT COUNT(*) FROM "+prediction.TABLE+" WHERE fixture_id='990011'").fetchone()[0]==1
            cases.append({"name":name,"rank":None if current is None else current["forecast_competition_rank"],
                          "forecast_row_preserved":True})
        finally:conn.close()

    assert len(cases) == 34


class Choices(HTMLParser):
    def __init__(self, html):
        super().__init__(); self.available = []
        self.feed(html)
    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if (tag == "input" and values.get("type") == "checkbox"
                and values.get("name") == "pick_ids" and "disabled" not in values):
            self.available.append(values.get("value"))


def prepare_actual_app_subjects(p):
    """Replace only this disposable scenario's cohort; keep its actual budget history."""
    now = p["current"][0]
    # New native subjects avoid changing the identity of previously archived
    # fixture/quote observations from the reusable customer scenario.
    fids = tuple(fid+1000 for fid in p["fids"][:2])
    with closing(sqlite3.connect(p["db"])) as conn:
        conn.row_factory = sqlite3.Row
        raws = [json.loads(conn.execute("SELECT raw_json FROM matches WHERE id=?",
                ("af-"+str(fid),)).fetchone()[0]) for fid in p["fids"][:2]]
        conn.execute("DELETE FROM matches")
        conn.execute("DELETE FROM "+prediction.TABLE)
        conn.execute("DELETE FROM odds_snapshots")
        conn.execute("DELETE FROM "+odds.STATE_TABLE+" WHERE fixture_id IN (?,?)", tuple(map(str, fids)))
        for index, fid in enumerate(fids):
            raw = raws[index]
            raw["fixture"]["id"] = fid
            raw["league"].update(id=140 if index == 0 else 99000,
                name="La Liga" if index == 0 else "Owned Secondary Division",
                country="Spain" if index == 0 else "Owned Country",
                season=now.year, coverage={"predictions":True})
            raw["fixture"]["date"] = (now+timedelta(hours=3 if index == 0 else 1)).isoformat()
            assert live._upsert_fixture(conn, raw) == 1
            conn.execute("UPDATE matches SET bookmaker=NULL,odds_h2h_json=NULL,odds_updated_at=NULL WHERE id=?",
                         ("af-"+str(fid),))
            actual = dict(conn.execute("SELECT * FROM matches WHERE id=?", ("af-"+str(fid),)).fetchone())
            event = p["simulated_odds"]("odds", {"fixture":str(fid)}, 4)["response"][0]
            event["update"] = (now-timedelta(hours=4)).isoformat()
            assert odds._persist_fixture(conn, {**actual,"fixture_id":str(fid)}, event,
                                         now-timedelta(seconds=30))["inserted"] == 2
        conn.commit()

    prediction_calls = []
    def simulated_prediction(endpoint, params, timeout):
        assert endpoint == "predictions" and timeout == 4
        prediction_calls.append(str(params["fixture"]))
        with closing(sqlite3.connect(p["db"])) as conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM matches WHERE external_id=?", (str(params["fixture"]),)).fetchone())
        raw = json.loads(row["raw_json"])
        entry = {"league":{"id":raw["league"]["id"],"season":now.year},
                 "teams":{"home":{"id":int(row["home_team_id"])},"away":{"id":int(row["away_team_id"])}},
                 "predictions":{"winner":{"id":int(row["home_team_id"])},"win_or_draw":True,
                                "percent":{"home":"45%","draw":"45%","away":"10%"},
                                "advice":"Owned synthetic principal admission"}}
        return {"ok":True,"http_status":200,"response":[entry],
                "raw":{"get":"predictions","parameters":params,"errors":[],"response":[entry]}}
    for fid in fids:
        with closing(sqlite3.connect(p["db"])) as conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM matches WHERE id=?", ("af-"+str(fid),)).fetchone())
            persisted, _, trace = prediction.sync_prediction(conn, row, simulated_prediction, now)
            conn.commit()
            assert persisted == 1 and trace["external_calls"] == 1
    assert prediction_calls == list(map(str, fids))
    return fids


@pytest.mark.parametrize("response_kind", ["current", "stale", "empty"])
def test_actual_app_runner_and_reader_keep_priority_separate_from_quote_authority(
        customer_cohort, response_kind):
    p = customer_cohort
    fids = prepare_actual_app_subjects(p)
    now = p["current"][0]
    attempts = []
    def simulated_transport(endpoint, params, timeout):
        attempts.append(str(params["fixture"]))
        result = p["simulated_odds"](endpoint, params, timeout)
        if response_kind == "stale":
            result["response"][0]["update"] = (now-timedelta(hours=4)).isoformat()
        elif response_kind == "empty":
            result["response"] = []
        return result

    result = odds.refresh_api_football_odds_if_due(
        str(p["db"]), env=RUNNER_ENV, limit=1, transport=simulated_transport)
    assert attempts == [str(fids[0])] and result["selected_fixture_ids"] == attempts, result
    assert result["external_calls"] == 1 and result["local_usage_settlement"] == "PERSISTED"
    with closing(sqlite3.connect(p["db"])) as conn:
        conn.row_factory = sqlite3.Row
        state = dict(conn.execute("SELECT * FROM "+odds.STATE_TABLE+" WHERE fixture_id=?", (str(fids[0]),)).fetchone())
        if response_kind == "empty":
            assert state["status"] == "NO_DATA" and result["snapshots_inserted"] == 0
            assert odds._parse_stamp(state["next_due_at"]) == now+timedelta(seconds=10800)
        else:
            assert state["status"] == "AVAILABLE"
        original = conn.execute("SELECT odds_updated_at FROM matches WHERE id=?", ("af-"+str(fids[0]),)).fetchone()[0]
        expected = now if response_kind == "current" else now-timedelta(hours=4)
        assert odds._parse_stamp(original) == expected
        previous = dict(conn.execute("SELECT fixture_id,payload_hash FROM "+prediction.TABLE).fetchall())
        row = dict(conn.execute("SELECT * FROM matches WHERE id=?", ("af-"+str(fids[0]),)).fetchone())

    calls_before = len(p["prediction_attempts"]), len(p["odds_attempts"])
    captured = []
    def observe(sender, template, context, **kwargs):
        captured.append(context)
    template_rendered.connect(observe, p["a"].app, weak=False)
    try:
        response = p["clients"]["elite"].get("/picks")
        assert response.status_code == 200
        service = captured[-1]["data"]
        offers = [item for item in service["provider_opportunities"] if item["quotes"]]
        expected_ids = {"af-"+str(fids[0])} if response_kind == "current" else set()
        assert {item["forecast"]["match_id"] for item in offers} == expected_ids, [
            {key:item.get(key) for key in ("forecast","quote_state","reason_code","quotes")}
            for item in service["provider_opportunities"]]
        if offers:
            assert offers[0]["forecast"]["market"] == "DOUBLE_CHANCE"
            assert offers[0]["forecast"]["selection"] == "1X"
            assert all(q["match_id"] == "af-"+str(fids[0]) and q["market"] == "DOUBLE_CHANCE" for q in offers[0]["quotes"])
        response = p["clients"]["elite"].get("/combinadas", query_string={"q":row["home_team"]})
        assert response.status_code == 200
        assert bool(Choices(response.get_data(as_text=True)).available) == (response_kind == "current")
        if response_kind == "current":
            free = p["clients"]["free"].get("/picks")
            assert free.status_code == 200 and not captured[-1]["data"].get("provider_opportunities")
            free = p["clients"]["free"].get("/combinadas")
            assert free.status_code == 200 and not Choices(free.get_data(as_text=True)).available
    finally:
        template_rendered.disconnect(observe, p["a"].app)
    assert (len(p["prediction_attempts"]), len(p["odds_attempts"])) == calls_before
    with closing(sqlite3.connect(p["db"])) as conn:
        assert dict(conn.execute("SELECT fixture_id,payload_hash FROM "+prediction.TABLE).fetchall()) == previous


@pytest.mark.parametrize("bad", ["missing_native", "wrong_event", "wrong_team", "wrong_clock",
                                "missing_raw_team_name", "changed_after_snapshot"])
def test_resolved_competition_does_not_replace_current_native_fixture_proof(customer_cohort, monkeypatch, bad):
    from engines import combi_match_catalogue as catalogue
    from engines import client_combi_store as client_store
    from engines import fixture_identity_read_model as identity
    # Bind the original snapshot selector before the test-only mutation at the
    # additional native-proof check. The original C3 selector stays in place.
    from engines import fixture_snapshot_read_model
    p = customer_cohort
    fids = prepare_actual_app_subjects(p)
    now = p["current"][0]
    refreshed = odds.refresh_api_football_odds_if_due(
        str(p["db"]), env=RUNNER_ENV, limit=1, transport=p["simulated_odds"])
    assert refreshed["selected_fixture_ids"] == [str(fids[0])] and refreshed["external_calls"] == 1
    with closing(sqlite3.connect(p["db"])) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM matches WHERE id=?", ("af-"+str(fids[0]),)).fetchone())
        observations, truncated = catalogue._odds(conn, [row["id"]])
        assert not truncated
        user = client_store.actor(conn, p["identities"]["elite"]["id"], now)
        choices, _ = catalogue._assess_market_group(observations[0], row, observations, user, now)
        leg = next(choice for choice in choices if choice["eligible"])
        native_checks = []
        if bad == "changed_after_snapshot":
            original = identity.provider_fixture_groups
            def change_before_recheck(group, **kwargs):
                native_checks.append(True)
                group[0]["home_team_id"] = "999999999"
                return original(group, **kwargs)
            monkeypatch.setattr(identity, "provider_fixture_groups", change_before_recheck)
        else:
            raw = json.loads(row["raw_json"])
            if bad == "missing_native":raw["fixture"].pop("id")
            elif bad == "wrong_event":raw["fixture"]["id"] += 1
            elif bad == "wrong_team":raw["teams"]["home"]["id"] += 1
            elif bad == "wrong_clock":raw["fixture"]["date"] = (now+timedelta(hours=3,minutes=1)).isoformat()
            elif bad == "missing_raw_team_name":raw["teams"]["home"].pop("name")
            conn.execute("UPDATE matches SET raw_json=? WHERE id=?", (json.dumps(raw), row["id"]))
            conn.commit()
        before = conn.total_changes
        bound = client_store._bind_fixture_identity(conn, [leg])
        assert not bound[0].get("_verified_fixture_key")
        assert not leg.get("_verified_fixture_key") and conn.total_changes == before
        if bad == "changed_after_snapshot":assert native_checks == [True]
