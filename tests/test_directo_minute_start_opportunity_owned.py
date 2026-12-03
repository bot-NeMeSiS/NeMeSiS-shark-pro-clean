"""New owned start-opportunity counterexample; not a production observation."""
from datetime import datetime, timedelta, timezone
import json
import pytest
from test_directo_minute_cadence_owned import _db,_clock,_app_stubs,T0
from engines import live_minute_cadence as cadence
from engines.fixture_realtime_projection import verify_native_fixture_owner
from engines.live_refresh_priority import _aware_iso
from engines.v935_launch_trust_engine import match_status_truth

@pytest.mark.parametrize("status",["NS","LIVE"])
def test_recent_native_kickoff_light_tick_has_update_opportunity(app_module,tmp_path,monkeypatch,status):
    path=_db(tmp_path);current=[T0];_clock(monkeypatch,current)
    cadence.claim_sports_minute(path)
    current[0]+=timedelta(minutes=1)
    kickoff=current[0]-timedelta(minutes=5)
    raw={"fixture":{"id":707,"date":kickoff.isoformat(),
                    "timestamp":int(kickoff.timestamp()),
                    "status":{"short":"NS" if status=="NS" else "1H"}},
         "league":{"id":91,"name":"Owned League","country":"Spain","season":2026},
         "teams":{"home":{"id":701,"name":"Owned Home"},"away":{"id":702,"name":"Owned Away"}}}
    row={"id":"af-707","external_id":"707","source":"api_football_live",
         "home_team":"Owned Home","away_team":"Owned Away",
         "home_team_id":"701","away_team_id":"702","competition_id":"91",
         "competition_name":"Owned League","country":"Spain","season":"2026",
         "kickoff_iso":kickoff.isoformat(),"match_date":kickoff.date().isoformat(),
         "match_time":kickoff.strftime("%H:%M"),"status":status,
         "status_short":"NS" if status=="NS" else "1H",
         "last_synced_at":current[0].isoformat(),"raw_json":json.dumps(raw)}
    assert verify_native_fixture_owner(row,kickoff_for=lambda item:_aware_iso(item.get("kickoff_iso"))) is not None
    truth=match_status_truth(row,current[0])
    assert truth["status_conflict"] is False
    if status=="NS":
        assert truth["is_live"] is False and truth["raw_lifecycle"]=="RESULT_PENDING"
    a=app_module;window=a.sports_sync_window_state
    calls=_app_stubs(a,monkeypatch,path)
    monkeypatch.setattr(a,"sports_sync_window_state",window)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    queries=[]
    monkeypatch.setattr(a,"rows",lambda query,params=():queries.append(query) or [row])
    result=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert result["sports_cadence"]["full_round_claimed"] is False
    assert len(queries)==2
    assert calls==["live","invalidate"]
    assert result["live"]["external_calls"]==1

from engines.live_minute_cadence import native_start_opportunity
from engines import api_football_live_tracker_engine as tracker
from test_directo_minute_cadence_owned import _enable_tracker
import sqlite3

def _start_row(now,*,elapsed=timedelta(minutes=5)):
    kickoff=now-elapsed
    raw={"fixture":{"id":707,"date":kickoff.isoformat(),
                    "timestamp":int(kickoff.timestamp()),"status":{"short":"NS"}},
         "league":{"id":91,"name":"Owned League","country":"Spain","season":2026},
         "teams":{"home":{"id":701,"name":"Owned Home"},"away":{"id":702,"name":"Owned Away"}}}
    return {"id":"af-707","external_id":"707","source":"api_football_live",
         "home_team":"Owned Home","away_team":"Owned Away",
         "home_team_id":"701","away_team_id":"702","competition_id":"91",
         "competition_name":"Owned League","country":"Spain","season":"2026",
         "kickoff_iso":kickoff.isoformat(),"match_date":kickoff.date().isoformat(),
         "match_time":kickoff.strftime("%H:%M"),"status":"NS","status_short":"NS",
         "last_synced_at":None,"raw_json":json.dumps(raw)}

@pytest.mark.parametrize("changes",[
    {"external_id":"808"},{"id":"af-808"},{"home_team_id":"999"},
    {"away_team_id":"701"},{"source":"sportsdb"},{"raw_json":"{}"},
    {"kickoff_iso":""},{"kickoff_iso":"2026-12-03T11:56:00"},
    {"kickoff_iso":"bad"},{"status":"FT"},{"provider_status":"CANCELLED"},
    {"payload_json":'{"fixture":{"status":{"short":"FT"}}}'},
    {"status":"LIVE","status_short":"1H"},
])
def test_native_start_opportunity_rejects_bad_identity_clock_terminal_or_mixed_signal(changes):
    row={**_start_row(T0),**changes}
    assert native_start_opportunity(row,now=T0) is False

@pytest.mark.parametrize("elapsed,expected",[
    (timedelta(minutes=-1),False),(timedelta(seconds=0),True),
    (timedelta(hours=3),True),(timedelta(hours=3,seconds=1),False),
])
def test_native_start_uses_existing_lookback_and_never_extends_future_window(elapsed,expected):
    row=_start_row(T0,elapsed=elapsed)
    assert native_start_opportunity(row,now=T0) is expected
    assert match_status_truth(row,T0)["is_live"] is False

@pytest.mark.parametrize("now",[None,T0.replace(tzinfo=None),"2026-12-03T12:01:00Z"])
def test_native_start_needs_own_aware_decision_clock(now):
    assert native_start_opportunity(_start_row(T0),now=now) is False

@pytest.mark.parametrize("changes",[
    {"external_id":"808"},{"kickoff_iso":""},{"status":"FT"},
])
def test_invalid_start_row_does_not_authorize_light_transport(
        app_module,tmp_path,monkeypatch,changes):
    path=_db(tmp_path);current=[T0];_clock(monkeypatch,current)
    cadence.claim_sports_minute(path);current[0]+=timedelta(minutes=1)
    row={**_start_row(current[0]),**changes}
    a=app_module;window=a.sports_sync_window_state
    calls=_app_stubs(a,monkeypatch,path)
    monkeypatch.setattr(a,"sports_sync_window_state",window)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    queries=[]
    monkeypatch.setattr(a,"rows",lambda query,params=():queries.append(query) or [row])
    result=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert result["window_before"]["minute_start_opportunity"] is False
    assert result["live"]["external_calls"]==0 and calls==[] and len(queries)==2

def test_native_ns_opportunity_receives_real_tracker_persistence_before_becoming_live(
        app_module,tmp_path,monkeypatch):
    path=_db(tmp_path);current=[T0];_clock(monkeypatch,current)
    cadence.claim_sports_minute(path);current[0]+=timedelta(minutes=1)
    row=_start_row(current[0])
    #Owned matches-compatible schema: actual tracker insert/mirror, not Appinit.
    columns=("id external_id sport_key match_date kickoff_time match_time kickoff_iso "
             "competition_id competition_key competition_name league_name country home_team away_team "
             "home_team_id away_team_id home_logo away_logo status minute score home_score away_score "
             "venue season round priority source legal_note raw_json sync_status last_synced_at "
             "updated_at live_updated_at").split()
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE matches("+",".join(
            c+" TEXT PRIMARY KEY" if c=="id" else c+" TEXT" for c in columns)+")")
        fields=[c for c in columns if c in row]
        conn.execute("INSERT INTO matches("+",".join(fields)+") VALUES ("+
                     ",".join("?" for _ in fields)+")",[row[c] for c in fields])
    assert match_status_truth(row,current[0])["is_live"] is False
    a=app_module;window=a.sports_sync_window_state
    calls=_app_stubs(a,monkeypatch,path)
    monkeypatch.setattr(a,"sports_sync_window_state",window)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    queries=[]
    monkeypatch.setattr(a,"rows",lambda query,params=():queries.append(query) or [row])
    _enable_tracker(monkeypatch)
    monkeypatch.setattr(tracker,"_now_iso",lambda:current[0].isoformat())
    monkeypatch.setattr(tracker,"utc_stamp",lambda:current[0].isoformat())
    transport=[]
    def received(route,params=None,**kwargs):
        assert match_status_truth(row,current[0])["is_live"] is False
        transport.append((route,params))
        raw=json.loads(row["raw_json"])
        raw["fixture"]["status"]={"short":"1H","long":"FirstHalf","elapsed":5}
        raw["goals"]={"home":1,"away":0}
        return {"ok":True,"response":[raw]}
    monkeypatch.setattr(tracker,"_api_get",received)
    monkeypatch.setattr(a,"sync_api_football_live_tracker",tracker.sync_api_football_live_tracker)
    result=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert result["window_before"]["live_refresh_priority"] is False
    assert result["window_before"]["minute_start_opportunity"] is True
    assert len(queries)==2 and len(transport)==1 and transport[0][0]=="fixtures"
    assert result["live"]["fixtures_count"]==1 and result["live"]["external_calls"]==1
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        stored=dict(conn.execute("SELECT * FROM matches WHERE id='af-707'").fetchone())
    assert stored["status"]=="1H" and stored["last_synced_at"]==current[0].isoformat()
    observed=match_status_truth(stored,current[0])
    assert observed["is_live"] is True and observed["status_conflict"] is False
    assert row["status"]=="NS" and row["last_synced_at"] is None
