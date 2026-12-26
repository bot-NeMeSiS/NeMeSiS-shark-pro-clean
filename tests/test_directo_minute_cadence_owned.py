"""Owned opt-in cadence controls; never access a provider or a real service."""
from datetime import datetime, timedelta, timezone
import json
import pytest
from tools import render_cron_master_tick as master

def _receipt(minute, *, full=False):
    return {"profile":"MINUTE_V1","state":"FULL_ROUND" if full else "LIVE_ONLY",
            "minute_slot":minute,"full_bucket":minute//5,
            "minute_claimed":True,"full_round_claimed":full}

def _fake_master(monkeypatch, *, full=False):
    monkeypatch.setenv("PUBLIC_BASE_URL","https://example.invalid")
    monkeypatch.setenv("AUTOMATION_SECRET","owned-cadence-secret")
    monkeypatch.setattr(master,"wait_for_web_ready",
                        lambda *_: {"readiness_status":"PASS","readiness_http":200})
    monkeypatch.setattr(master,"backup_due",lambda *_: True)
    calls=[]
    def lane(prefix):
        def run(*args, **kwargs):
            calls.append(prefix)
            value={prefix+"_http":200,prefix+"_status":"PASS",prefix+"_result":"PASS"}
            if prefix=="sports":
                value["sports_cadence"]=_receipt(29741042,full=full)
            return value
        return run
    for name,prefix in (("sports_tick","sports"),("odds_tick","odds"),
                       ("telegram_tick","telegram"),("highlights_tick","highlights"),
                       ("continuous_evolution_tick","continuous"),("backup_tick","backup"),
                       ("postmatch_tick","postmatch")):
        monkeypatch.setattr(master,name,lane(prefix))
    return calls

def test_flag_off_preserves_original_exact_lane_sequence(monkeypatch,capsys):
    monkeypatch.delenv("LIVE_MINUTE_TICKS_ENABLED",raising=False)
    calls=_fake_master(monkeypatch)
    assert master.main()==0
    assert calls==["sports","odds","telegram","highlights","continuous","backup","postmatch"]
    result=json.loads(capsys.readouterr().out)
    assert "cadence_profile" not in result

def test_opt_in_light_receipt_does_not_repeat_all_heavy_lanes(monkeypatch,capsys):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    calls=_fake_master(monkeypatch,full=False)
    assert master.main()==0
    assert calls==["sports"]
    result=json.loads(capsys.readouterr().out)
    assert result["odds"]["odds_status"]=="NOT_EXECUTED"
    assert result["telegram"]["telegram_result"]=="NOT_DUE_MINUTE_PROFILE"

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
from engines import live_minute_cadence as cadence
from engines import daily_automation_engine as daily
from engines import api_football_live_tracker_engine as tracker
from engines.cron_request_budget import CronRequestBudget

T0=datetime(2026,12,3,12,1,tzinfo=timezone.utc)

def _db(tmp_path):
    path=str(tmp_path/"owned-cadence.sqlite3")
    daily.ensure_automation_schema(path)
    return path

def _clock(monkeypatch, current):
    monkeypatch.setattr(cadence,"utc_now",lambda:current[0])
    monkeypatch.setattr(daily,"madrid_now",lambda:current[0].astimezone(ZoneInfo("Europe/Madrid")))

def test_real_claims_delayed_full_round_not_minute_modulo(tmp_path,monkeypatch):
    path=_db(tmp_path); current=[T0+timedelta(minutes=3)]
    _clock(monkeypatch,current)
    first=cadence.claim_sports_minute(path)
    assert first["full_round_claimed"] is True  #12:04 is not minute%5==0
    assert cadence.claim_sports_minute(path)["minute_claimed"] is False
    current[0]+=timedelta(seconds=91)  #queued after a full run >60s
    second=cadence.claim_sports_minute(path)
    assert second["full_round_claimed"] is True  #new current5minute bucket, not replay
    assert second["minute_slot"]-first["minute_slot"]==1
    assert cadence.claim_sports_minute(path)["full_round_claimed"] is False

def test_full_job_over60_in_same_bucket_does_not_repeat_heavy(tmp_path,monkeypatch):
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    first=cadence.claim_sports_minute(path)
    current[0]+=timedelta(seconds=91)
    next_run=cadence.claim_sports_minute(path)
    assert first["full_round_claimed"] is True
    assert next_run["minute_claimed"] is True and next_run["full_round_claimed"] is False
    assert next_run["minute_slot"]==first["minute_slot"]+1
    #This is an observed scheduling delay; claims never pretend gap<120.
    assert (current[0]-T0).total_seconds()==91

@pytest.mark.parametrize("instant",[
    datetime(2026,12,3,23,59,tzinfo=timezone.utc),
    datetime(2026,10,25,0,59,tzinfo=timezone.utc),
    datetime(2026,3,29,0,59,tzinfo=timezone.utc),
])
def test_utc_day_and_madrid_dst_use_unique_current_slots(tmp_path,monkeypatch,instant):
    path=_db(tmp_path); current=[instant]; _clock(monkeypatch,current)
    first=cadence.claim_sports_minute(path)
    current[0]+=timedelta(minutes=1)
    second=cadence.claim_sports_minute(path)
    assert second["minute_slot"]==first["minute_slot"]+1
    assert first["full_round_claimed"] is True and second["full_round_claimed"] is True

def test_sqlite_concurrent_same_slot_has_single_winner(tmp_path,monkeypatch):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:cadence.claim_sports_minute(path),range(16)))
    assert sum(r["minute_claimed"] is True for r in results)==1
    assert sum(r["full_round_claimed"] is True for r in results)==1
    assert all(cadence.sanitize_cadence(r) is not None for r in results)

def test_two_minute_workers_share_one_full_bucket(tmp_path,monkeypatch):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda t:cadence.claim_sports_minute(path,now=t),
                              [T0,T0+timedelta(minutes=1)]))
    assert sum(r["minute_claimed"] is True for r in results)==2
    assert sum(r["full_round_claimed"] is True for r in results)==1

@pytest.mark.parametrize("clock",[None,datetime(2026,12,3,12),False,"2026-12-03T12:00Z"])
def test_unknown_clock_has_no_admission_or_file(tmp_path,monkeypatch,clock):
    path=tmp_path/"must-not-be-created.sqlite3"
    monkeypatch.setattr(cadence,"utc_now",lambda:clock)
    result=cadence.claim_sports_minute(str(path))
    assert result["minute_claimed"] is None and result["state"]=="INVALID_CLOCK"
    assert not path.exists()

def test_missing_or_old_schema_falls_back_without_creation(tmp_path,monkeypatch):
    _clock(monkeypatch,[T0])
    missing=tmp_path/"absent.sqlite3"
    assert cadence.claim_sports_minute(str(missing))["state"]=="UNAVAILABLE"
    assert not missing.exists()
    old=tmp_path/"old.sqlite3"
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE owned_payload(value TEXT)")
        conn.execute("INSERT INTO owned_payload VALUES ('keep')")
    before=old.read_bytes()
    assert cadence.claim_sports_minute(str(old))["state"]=="UNAVAILABLE"
    assert old.read_bytes()==before

def test_second_claim_error_rolls_back_first_claim(tmp_path,monkeypatch):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    original=daily.claim_dedupe
    def fail_full(conn,job_key,*args,**kwargs):
        if job_key=="directo_full_v1": raise sqlite3.OperationalError("owned full failure")
        return original(conn,job_key,*args,**kwargs)
    monkeypatch.setattr(daily,"claim_dedupe",fail_full)
    assert cadence.claim_sports_minute(path)["state"]=="UNAVAILABLE"
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_dedupe").fetchone()[0]==0

def test_exhausted_origin_budget_does_not_open_or_claim(tmp_path,monkeypatch):
    path=tmp_path/"no-open.sqlite3"; _clock(monkeypatch,[T0])
    with CronRequestBudget(seconds=0):
        result=cadence.claim_sports_minute(str(path))
    assert result["state"]=="TIME_BUDGET" and not path.exists()

@pytest.mark.parametrize("changes",[
    {"minute_claimed":1},{"full_round_claimed":"true"},{"full_round_claimed":None},
    {"minute_slot":True},{"full_bucket":0},{"profile":"other"},{"state":"OK"},
    {"minute_claimed":False,"full_round_claimed":True},
])
def test_unknown_or_forged_receipt_cannot_authorize_full(changes):
    assert cadence.sanitize_cadence({**_receipt(29741042,full=True),**changes}) is None

@pytest.mark.parametrize("value",["", "0", "true", "yes", "on", "2"])
def test_flag_only_explicit_one_enables(value,monkeypatch):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED",value)
    assert master.live_minute_ticks_enabled() is False

def test_opt_in_full_receipt_keeps_all_original_lanes(monkeypatch,capsys):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    calls=_fake_master(monkeypatch,full=True)
    assert master.main()==0
    assert calls==["sports","odds","telegram","highlights","continuous","backup","postmatch"]

@pytest.mark.parametrize("receipt",[None,{},{"full_round_claimed":True},_receipt(29741042)])
def test_unknown_or_light_does_not_authorize_later_http(monkeypatch,capsys,receipt):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    calls=_fake_master(monkeypatch)
    def sports(*args):
        calls.append("sports")
        return {"sports_http":200,"sports_status":"PASS","sports_cadence":receipt}
    monkeypatch.setattr(master,"sports_tick",sports)
    master.main()
    assert calls==["sports"]
    result=json.loads(capsys.readouterr().out)
    assert result["global_execution_verified"] is False and result["overall"]!="PASS"

def test_readiness_failure_does_not_start_sports_or_claim(monkeypatch,capsys):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    calls=_fake_master(monkeypatch)
    monkeypatch.setattr(master,"wait_for_web_ready",
                        lambda *_:{"readiness_status":"FAIL","readiness_result":"UNREADY"})
    assert master.main()==2 and calls==[]

class _Response:
    def __init__(self,value): self.body=json.dumps(value).encode(); self.status=200
    def read(self,*args): return self.body
    def __enter__(self): return self
    def __exit__(self,*args): return False

@pytest.mark.parametrize("enabled,expected",[("0",{}),("1",{"cadence_profile":"minute_v1"})])
def test_same_sports_endpoint_exact_post_body_and_secret_not_in_url(monkeypatch,enabled,expected):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED",enabled)
    calls=[]
    def response(request,timeout):
        calls.append(request)
        return _Response({"ok":True,"status":"OK","sports_cadence":_receipt(29741042)})
    monkeypatch.setattr(master.urllib.request,"urlopen",response)
    result=master.sports_tick("https://example.invalid","owned-secret")
    assert len(calls)==1 and calls[0].full_url.endswith(master.SPORTS_ENDPOINT)
    assert json.loads(calls[0].data)==expected
    assert "owned-secret" not in calls[0].full_url
    assert result["sports_cadence"]["full_round_claimed"] is False

def test_uncertain_sports_post_is_never_replayed_or_followed_by_lanes(monkeypatch,capsys):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    calls=_fake_master(monkeypatch)
    def failed(*args):
        calls.append("sports")
        return {"sports_http":502,"sports_status":"FAIL","sports_result":"HTTP_502"}
    monkeypatch.setattr(master,"sports_tick",failed)
    assert master.main()==2 and calls==["sports"]

def _enable_tracker(monkeypatch):
    monkeypatch.setenv("API_FOOTBALL_KEY","owned-synthetic-key")
    monkeypatch.setenv("ENABLE_API_FOOTBALL_PROVIDER","true")
    monkeypatch.setenv("ENABLE_API_FOOTBALL_LIVE_TRACKER","true")
    monkeypatch.setenv("API_FOOTBALL_LIVE_CACHE_SECONDS","55")

@pytest.mark.parametrize("minute,age,expected",[(False,54,0),(True,54,1),(True,4,0)])
def test_tracker_scoped_cache_gate_keeps_legacy_and_caps_one_call(tmp_path,monkeypatch,minute,age,expected):
    _enable_tracker(monkeypatch)
    path=str(tmp_path/"owned-tracker.sqlite3")
    monkeypatch.setattr(tracker,"_last_sync_age",lambda conn:age)
    calls=[]
    monkeypatch.setattr(tracker,"_api_get",
                        lambda route,params=None,**kw: calls.append((route,params)) or
                        {"ok":True,"response":[]})
    result=tracker.sync_api_football_live_tracker(path,force=False,deep_limit=0,
                                                scheduled_minute=minute)
    assert len(calls)==expected and result["external_calls"]==expected
    if calls: assert [p for p,_ in calls]==["fixtures"]

def test_scheduled_profile_cannot_force_through_plan_backoff_or_add_deep(tmp_path,monkeypatch):
    _enable_tracker(monkeypatch)
    path=str(tmp_path/"owned-restriction.sqlite3")
    tracker.ensure_live_tracker_schema(path)
    with sqlite3.connect(path) as conn:
        conn.execute("""INSERT INTO api_football_live_sync_state
                     (key,last_sync_at,status,fixtures_count,error,payload_json)
                     VALUES ('live',?,'partial',0,?,'{}')""",
                     (tracker._now_iso(),"Free plan access restricted"))
    monkeypatch.setattr(tracker,"_last_sync_age",lambda conn:54)
    calls=[]
    monkeypatch.setattr(tracker,"_api_get",lambda *a,**k: calls.append(a))
    result=tracker.sync_api_football_live_tracker(path,force=True,deep_limit=100,
                                                scheduled_minute=True)
    assert result["provider_failure_backoff"] is True
    assert result["external_calls"]==0 and calls==[]

def _app_stubs(a,monkeypatch,path,priority=True):
    monkeypatch.setattr(a,"DB_PATH",path)
    monkeypatch.setattr(a,"has_request_context",lambda:False)
    calls=[]
    def window(*, minute_profile=False, scheduled_full=False):
        assert not (minute_profile and scheduled_full)
        calls.append("window")
        return {"live_refresh_required":True,"live_refresh_priority":priority}
    monkeypatch.setattr(a,"sports_sync_window_state",window)
    def cb(name):
        def run(*args,**kwargs):
            calls.append(name)
            return {"ok":True,"status":"OK","external_calls":1,"fixtures_count":1}
        return run
    for name,label in (("sync_api_football_match_window","calendar"),
                       ("sync_api_football_live_tracker","live"),
                       ("refresh_api_football_statistics_if_due","statistics"),
                       ("run_api_exploitation_if_due","deep"),("run_pick_grading","grading")):
        monkeypatch.setattr(a,name,cb(label))
    monkeypatch.setattr(a,"_api_football_deep_enrichment_candidates",lambda **kw:{})
    monkeypatch.setattr(a,"automation_safe_set",lambda *args,**kwargs:{"ok":True})
    monkeypatch.setattr(a,"invalidate_v934_realtime_cache",lambda *args: calls.append("invalidate"))
    monkeypatch.setattr(a,"api_exploitation_summary",lambda *args:{})
    monkeypatch.setattr(a,"_sports_entity_freshness_snapshot",lambda **kw:{})
    monkeypatch.setattr(a,"_build_sports_pipeline_diagnostics",lambda *args:{})
    return calls

def test_real_app_full_then_light_uses_one_existing_window_no_heavy_reads(app_module,tmp_path,monkeypatch):
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    a=app_module; calls=_app_stubs(a,monkeypatch,path)
    full=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert full["sports_cadence"]["full_round_claimed"] is True
    assert calls.index("live")<calls.index("calendar") and calls.count("live")==1
    calls.clear(); current[0]+=timedelta(minutes=1)
    light=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert light["sports_cadence"]["full_round_claimed"] is False
    assert calls==["window","live","invalidate"]
    assert light["window_after"] is light["window_before"]
    assert light["statistics"]["status"]=="NOT_DUE_MINUTE_PROFILE"
    assert "sports_pipeline" not in light
    calls.clear()
    duplicate=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert duplicate["sports_cadence"]["minute_claimed"] is False and calls==[]

@pytest.mark.parametrize("priority",[False,None,1,"true"])
def test_light_requires_strict_proven_priority_not_raw_live(app_module,tmp_path,monkeypatch,priority):
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    cadence.claim_sports_minute(path)
    current[0]+=timedelta(minutes=1)
    calls=_app_stubs(app_module,monkeypatch,path,priority)
    result=app_module.bounded_sports_sync(cadence_profile="minute_v1")
    assert calls==["window"]
    assert result["live"]["status"]=="NO_PROVEN_LIVE_WINDOW" and result["external_calls"]==0

def test_origin_deadline_before_admission_preserves_unknown_and_no_new_window(app_module,tmp_path,monkeypatch):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    calls=_app_stubs(app_module,monkeypatch,path)
    with CronRequestBudget(seconds=0):
        result=app_module.bounded_sports_sync(cadence_profile="minute_v1")
    assert result["sports_cadence"]["full_round_claimed"] is None and calls==[]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_dedupe").fetchone()[0]==0

def test_light_window_spends_deadline_without_provider_or_replay(app_module,tmp_path,monkeypatch):
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    cadence.claim_sports_minute(path)
    current[0]+=timedelta(minutes=1)
    a=app_module; calls=_app_stubs(a,monkeypatch,path)
    elapsed=[0.0]
    def slow_window(*, minute_profile=False):
        calls.append("window"); elapsed[0]=16.0
        return {"live_refresh_priority":True}
    monkeypatch.setattr(a,"sports_sync_window_state",slow_window)
    with CronRequestBudget(clock=lambda:elapsed[0]):
        result=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert calls==["window","invalidate"]
    assert result["live"]["status"]=="TIME_BUDGET" and result["status"]=="PARTIAL"
    assert result["sports_cadence"]["minute_claimed"] is True

@pytest.mark.parametrize("profile,force",[("minute_v1",True),("unknown",False),(True,False)])
def test_closed_app_profile_cannot_force_or_fall_back_to_heavy(app_module,tmp_path,monkeypatch,profile,force):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    calls=_app_stubs(app_module,monkeypatch,path)
    result=app_module.bounded_sports_sync(force=force,cadence_profile=profile)
    assert result["ok"] is False and result["status"]=="INVALID_CADENCE_PROFILE" and calls==[]

def test_full_tracker_exhausts_before_calendar_never_gets_second_attempt(app_module,tmp_path,monkeypatch):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    a=app_module; calls=_app_stubs(a,monkeypatch,path)
    elapsed=[0.0]
    def live(*args,**kwargs):
        calls.append("live"); elapsed[0]=16.0
        assert kwargs=={"force":False,"deep_limit":0,"scheduled_minute":True}
        return {"ok":True,"status":"OK","external_calls":1,"fixtures_count":1}
    monkeypatch.setattr(a,"sync_api_football_live_tracker",live)
    with CronRequestBudget(clock=lambda:elapsed[0]):
        result=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert calls.count("live")==1 and "calendar" not in calls and "statistics" not in calls
    assert result["fixtures"]["status"]=="TIME_BUDGET" and result["status"]=="PARTIAL"
    assert result["sports_cadence"]["full_round_claimed"] is True

def test_nonunique_old_dedupe_schema_is_unknown_without_writes(tmp_path,monkeypatch):
    path=tmp_path/"nonunique.sqlite3"; _clock(monkeypatch,[T0])
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE automation_dedupe
            (dedupe_key TEXT,job_key TEXT,created_at TEXT,expires_at TEXT)""")
    before=path.read_bytes()
    assert cadence.claim_sports_minute(str(path))["state"]=="UNAVAILABLE"
    assert path.read_bytes()==before

def test_postcommit_uncertainty_holds_actual_claims_and_defers(tmp_path,monkeypatch):
    path=_db(tmp_path); _clock(monkeypatch,[T0])
    original=sqlite3.connect
    class LateCommit(sqlite3.Connection):
        def commit(self):
            super().commit()
            raise sqlite3.OperationalError("owned postcommit uncertainty")
    monkeypatch.setattr(cadence.sqlite3,"connect",
                        lambda *args,**kwargs:original(*args,**kwargs,factory=LateCommit))
    result=cadence.claim_sports_minute(path)
    assert result["minute_claimed"] is None and result["full_round_claimed"] is None
    monkeypatch.setattr(cadence.sqlite3,"connect",original)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM automation_dedupe").fetchone()[0]==2
    assert cadence.claim_sports_minute(path)["minute_claimed"] is False

def test_full_claim_survives_minute_cleanup_and_old_slot_has_no_client_authority(tmp_path,monkeypatch):
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    original=cadence.claim_sports_minute(path)
    current[0]+=timedelta(minutes=3)
    after_cleanup=cadence.claim_sports_minute(path)
    assert after_cleanup["minute_claimed"] is True
    assert after_cleanup["full_round_claimed"] is False
    with sqlite3.connect(path) as conn:
        keys=[r[0] for r in conn.execute("SELECT dedupe_key FROM automation_dedupe")]
    assert "directo-minute-v1:live:"+str(original["minute_slot"]) not in keys
    assert "directo-minute-v1:full:"+str(original["full_bucket"]) in keys
    #Repeating the old Cron request body still admits the SERVER's current slot.
    assert cadence.claim_sports_minute(path)["minute_claimed"] is False
    current[0]+=timedelta(minutes=1)
    assert cadence.claim_sports_minute(path)["full_round_claimed"] is True

def test_full_receipt_with_non200_does_not_authorize_later_lanes(monkeypatch,capsys):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    calls=_fake_master(monkeypatch)
    def failed(*args):
        calls.append("sports")
        return {"sports_http":502,"sports_status":"FAIL",
                "sports_cadence":_receipt(29741042,full=True)}
    monkeypatch.setattr(master,"sports_tick",failed)
    assert master.main()==2 and calls==["sports"]

@pytest.mark.parametrize("kind",["unknown600","lower100"])
def test_minute_tracker_still_defers_to_real_account_ledger_not_shared788(tmp_path,monkeypatch,kind):
    from engines import api_football_account_control as account_guard
    _enable_tracker(monkeypatch)
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    account=account_guard.Account(path,"owned-synthetic-key",clock=lambda:T0.timestamp())
    account.snapshot()
    with sqlite3.connect(path) as conn:
        if kind=="unknown600":
            conn.execute("UPDATE af_account_days SET admitted=600,legacy_carry=0")
            reason="UNKNOWN_CAPTURE_LIMIT"
        else:
            conn.execute("""UPDATE af_account_days SET daily_limit=100,minute_limit=10,
                         header_at=?,last_complete=1,upper_used=100""",(T0.timestamp(),))
            reason="DAILY_CAP"
    assert cadence.claim_sports_minute(path)["minute_claimed"] is True
    attempts=[]
    def real_admission_no_transport(request,timeout,caller):
        attempts.append(caller)
        return account.reserve(caller)  #Must throw before any actual transport.
    monkeypatch.setattr(tracker,"guarded_urlopen",real_admission_no_transport)
    with pytest.raises(account_guard.AccountDeferred,match=reason) as failure:
        tracker.sync_api_football_live_tracker(path,scheduled_minute=True)
    assert failure.value.external_calls==0 and attempts==["live"]

def _wire_app_transport(a,monkeypatch,calls):
    original=master.sports_tick
    def sports(base,secret):
        calls.append("sports")
        return original(base,secret)
    monkeypatch.setattr(master,"sports_tick",sports)
    def response(request,timeout):
        assert request.full_url.endswith(master.SPORTS_ENDPOINT)
        payload=json.loads(request.data)
        assert payload=={"cadence_profile":"minute_v1"}
        result=a.bounded_sports_sync(cadence_profile=payload["cadence_profile"])
        compact=a._cron_compact_payload("sports_sync",result,T0.isoformat(),T0.isoformat())
        return _Response(compact)
    monkeypatch.setattr(master.urllib.request,"urlopen",response)

@pytest.mark.parametrize("duration",[91,181])
def test_actual_runner_to_web_delayed_full_lifecycle_does_not_multiply_other_lanes(
        app_module,tmp_path,monkeypatch,capsys,duration):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    a=app_module; _app_stubs(a,monkeypatch,path)
    real_sports=master.sports_tick
    calls=_fake_master(monkeypatch)
    monkeypatch.setattr(master,"sports_tick",real_sports)
    _wire_app_transport(a,monkeypatch,calls)
    def continuous(*args):
        calls.append("continuous"); current[0]+=timedelta(seconds=duration)
        return {"continuous_http":200,"continuous_status":"PASS"}
    monkeypatch.setattr(master,"continuous_evolution_tick",continuous)
    assert master.main()==0
    first=json.loads(capsys.readouterr().out)
    assert first["sports"]["sports_cadence"]["full_round_claimed"] is True
    assert calls==["sports","odds","telegram","highlights","continuous","backup","postmatch"]
    calls.clear()
    assert master.main()==0
    second=json.loads(capsys.readouterr().out)
    assert second["sports"]["sports_cadence"]["full_round_claimed"] is False
    assert calls==["sports"] and second["overall"]=="PARTIAL"
    assert current[0]-T0==timedelta(seconds=duration)  #No claim hides this gap.

def test_readiness_delay_crosses_bucket_before_actual_server_admission(
        app_module,tmp_path,monkeypatch,capsys):
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED","1")
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    previous=cadence.claim_sports_minute(path)
    current[0]=T0+timedelta(minutes=3,seconds=59)
    a=app_module; _app_stubs(a,monkeypatch,path)
    real_sports=master.sports_tick
    calls=_fake_master(monkeypatch)
    monkeypatch.setattr(master,"sports_tick",real_sports)
    _wire_app_transport(a,monkeypatch,calls)
    readiness=[]
    def delayed(*args):
        readiness.append("probe")
        if len(readiness)==1: current[0]+=timedelta(seconds=70)
        return {"readiness_status":"PASS","readiness_http":200}
    monkeypatch.setattr(master,"wait_for_web_ready",delayed)
    assert master.main()==0
    result=json.loads(capsys.readouterr().out)
    actual=result["sports"]["sports_cadence"]
    assert actual["full_round_claimed"] is True
    assert actual["full_bucket"]==int(current[0].timestamp())//300
    assert actual["full_bucket"]!=previous["full_bucket"]
    assert len(readiness)>=2 and calls.count("sports")==1

@pytest.mark.parametrize("body",[{},{"cadence_profile":None}])
def test_route_default_keeps_original_runner_and_no_profile_arguments(app_module,monkeypatch,body):
    a=app_module; captured=[]
    monkeypatch.setattr(a,"automation_header_secret_status",lambda:{"ok":True})
    monkeypatch.setattr(a,"cron_force_requested",lambda:False)
    original=a.bounded_sports_sync
    def capture(endpoint,keys,runner,**kwargs):
        captured.append((endpoint,runner,kwargs)); return "owned"
    monkeypatch.setattr(a,"automation_cron_result",capture)
    with a.app.test_request_context("/api/automation/sports/sync",method="POST",json=body):
        assert a.api_automation_sports_sync()=="owned"
    assert captured==[("sports_sync",original,{"force":False})]

@pytest.mark.parametrize("profile,force",[("minute_v1",True),("unknown",False),(True,False)])
def test_route_profile_force_or_unknown_is_rejected_before_runner(app_module,monkeypatch,profile,force):
    a=app_module
    monkeypatch.setattr(a,"automation_header_secret_status",lambda:{"ok":True})
    monkeypatch.setattr(a,"cron_force_requested",lambda:force)
    monkeypatch.setattr(a,"automation_cron_result",
                        lambda *args,**kwargs: pytest.fail("must not start runner"))
    with a.app.test_request_context("/api/automation/sports/sync",method="POST",
                                    json={"cadence_profile":profile}):
        response,status=a.api_automation_sports_sync()
    assert status==400 and response.get_json()["external_calls"]==0

def test_route_auth_precedes_profile_body_and_old_slot_has_no_authority(app_module,monkeypatch):
    a=app_module; calls=[]
    monkeypatch.setattr(a,"automation_header_secret_status",lambda:{"ok":False})
    monkeypatch.setattr(a,"automation_header_json_forbidden",lambda:("owned_forbidden",403))
    monkeypatch.setattr(a,"automation_cron_result",
                        lambda *args,**kwargs: pytest.fail("unauthenticated runner"))
    with a.app.test_request_context("/api/automation/sports/sync",method="POST",
                                    json={"cadence_profile":"minute_v1"}):
        with monkeypatch.context() as scoped:
            scoped.setattr(a.request,"get_json",lambda **kwargs:pytest.fail("body before auth"))
            assert a.api_automation_sports_sync()==("owned_forbidden",403)
    monkeypatch.setattr(a,"automation_header_secret_status",lambda:{"ok":True})
    monkeypatch.setattr(a,"cron_force_requested",lambda:False)
    monkeypatch.setattr(a,"bounded_sports_sync",lambda **kwargs:calls.append(kwargs) or "owned_result")
    monkeypatch.setattr(a,"automation_cron_result",
                        lambda endpoint,keys,runner,**kwargs:runner(**kwargs))
    with a.app.test_request_context("/api/automation/sports/sync",method="POST",
                                    json={"cadence_profile":"minute_v1","minute_slot":1,"full_round_claimed":True}):
        assert a.api_automation_sports_sync()=="owned_result"
    assert calls==[{"force":False,"cadence_profile":"minute_v1"}]

def test_full_authority_is_never_replayed_by_tracker_cache(app_module,tmp_path,monkeypatch):
    path=_db(tmp_path); current=[T0]; _clock(monkeypatch,current)
    _enable_tracker(monkeypatch)
    a=app_module; calls=_app_stubs(a,monkeypatch,path)
    age=[1000000]; transport=[]
    monkeypatch.setattr(tracker,"_last_sync_age",lambda conn:age[0])
    monkeypatch.setattr(tracker,"_api_get",
                        lambda *args,**kwargs:transport.append(args) or {"ok":True,"response":[]})
    def live(*args,**kwargs):
        calls.append("live")
        return tracker.sync_api_football_live_tracker(*args,**kwargs)
    monkeypatch.setattr(a,"sync_api_football_live_tracker",live)
    first=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert first["sports_cadence"]["full_round_claimed"] is True and len(transport)==1
    age[0]=2; current[0]+=timedelta(seconds=2)
    duplicate=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert duplicate["sports_cadence"]["full_round_claimed"] is False
    assert duplicate["sports_cadence"]["minute_claimed"] is False and calls.count("live")==1
    current[0]+=timedelta(minutes=1)
    cached=a.bounded_sports_sync(cadence_profile="minute_v1")
    assert cached["live"]["status"]=="cache" and cached["live"]["external_calls"]==0
    assert cached["sports_cadence"]["full_round_claimed"] is False
    compact=a._cron_compact_payload("sports_sync",cached,T0.isoformat(),T0.isoformat())
    assert compact["sports_cadence"]["state"]=="LIVE_ONLY" and len(transport)==1
    with sqlite3.connect(path) as conn:
        payload=conn.execute("SELECT payload_json FROM api_football_live_sync_state WHERE key='live'").fetchone()[0]
    assert "full_round_claimed" not in payload and "sports_cadence" not in payload
