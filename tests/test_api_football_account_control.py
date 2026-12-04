"""Owned SQLite and fake transport only: never a provider request."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import formatdate
import sqlite3
import pytest
from engines import api_football_account_control as guard

@pytest.fixture
def account(tmp_path):
    db=tmp_path/"owned.sqlite"
    sqlite3.connect(db).close()
    clock=[datetime(2026,11,29,12,tzinfo=timezone.utc).timestamp()]
    return guard.Account(db,"owned-test-credential",clock=lambda:clock[0]),clock

def headers(now, limit=7500,remaining=7000,minute=300,left=299):
    return {"Date":formatdate(now,usegmt=True),"x-ratelimit-requests-limit":str(limit),
            "x-ratelimit-requests-remaining":str(remaining),
            "X-RateLimit-Limit":str(minute),"X-RateLimit-Remaining":str(left)}
def receipt(a,t,**kwargs):
    p=a.reserve("live"); a.start(p); a.finish(p,headers(t,**kwargs),200); return p

def test_unknown_usage_is_not_zero(account):
    a,t=account
    snap=a.snapshot()
    assert snap["provider_used_upper"] is None and not snap["can_expand"]
    assert a.reserve("live")["mode"]=="UNKNOWN_LEGACY_CAPTURE"

def test_free_pro_free_uses_numeric_contract_not_plan_label(account):
    a,t=account
    receipt(a,t[0],limit=100,remaining=99,minute=10,left=9)
    assert a.snapshot()["daily_cap"]==100
    t[0]+=2
    receipt(a,t[0],limit=7500,remaining=7498)
    assert a.snapshot()["daily_cap"]==7500
    t[0]+=2
    receipt(a,t[0],limit=100,remaining=97,minute=10,left=7)
    assert a.snapshot()["daily_cap"]==100
    assert a.snapshot()["minute_cap"]==10

def test_other_credential_cannot_reuse_baseline(account):
    a,t=account
    receipt(a,t[0])
    b=guard.Account(a.path,"different-test-credential",clock=lambda:t[0])
    assert b.snapshot()["provider_used_upper"] is None
    assert not b.snapshot()["can_expand"]

@pytest.mark.parametrize("missing",["Date","x-ratelimit-requests-limit","x-ratelimit-requests-remaining","X-RateLimit-Limit","X-RateLimit-Remaining"])
def test_missing_headers_remain_unknown(account,missing):
    a,t=account
    p=a.reserve("live"); a.start(p)
    h=headers(t[0]); del h[missing]; a.finish(p,h,200)
    assert not a.snapshot()["can_expand"]

def test_late_response_never_restores_spent_balance(account):
    a,t=account
    p=a.reserve("live"); a.start(p)
    t[0]+=2
    receipt(a,t[0],remaining=10)
    a.finish(p,headers(t[0]-2,remaining=7000),200)
    assert a.snapshot()["provider_used_upper"]>=7490

def test_same_second_contract_cannot_upgrade_on_reordering(account):
    a,t=account
    p=a.reserve("live");a.start(p)
    receipt(a,t[0],limit=100,remaining=98,minute=10,left=8)
    a.finish(p,headers(t[0]),200)
    assert a.snapshot()["daily_cap"]==100

def test_last_minute_slot_is_shared_between_transports(account):
    a,t=account
    receipt(a,t[0],left=1)
    t[0]+=.1
    a.reserve("warehouse")
    with pytest.raises(guard.AccountDeferred,match="PROVIDER_MINUTE"):
        a.reserve("postmatch")

def test_last_daily_slot_atomic_between_connections(account):
    a,t=account
    receipt(a,t[0],remaining=1)
    def reserve(caller):
        b=guard.Account(a.path,"owned-test-credential",clock=lambda:t[0])
        try: b.reserve(caller); return True
        except guard.AccountDeferred: return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(reserve,["warehouse","postmatch"]))
    assert sum(results)==1

def test_uncertain_transport_consumed_and_refund_only_before_start(account):
    a,t=account
    p=a.reserve("live")
    assert a.refund_before_network(p) is True
    assert a.refund_before_network(p) is False
    p=a.reserve("live");a.start(p);a.finish(p,None,None)
    assert a.refund_before_network(p) is False
    assert a.snapshot()["platform_admitted"]==2

def test_429_persistent_breaker_without_sleep(account):
    a,t=account
    p=a.reserve("postmatch");a.start(p);a.finish(p,{"Retry-After":"120"},429)
    b=guard.Account(a.path,"owned-test-credential",clock=lambda:t[0]+119)
    with pytest.raises(guard.AccountDeferred,match="RETRY_AFTER"): b.reserve("live")
    t[0]+=121
    a.reserve("live")

def test_clock_regression_is_not_new_capacity(account):
    a,t=account
    a.reserve("live"); t[0]-=1
    with pytest.raises(guard.AccountDeferred,match="CLOCK_REGRESSION"): a.reserve("live")

def test_utc_day_changes_without_madrid_reset(account):
    a,t=account
    t[0]=datetime(2026,11,29,23,59,59,tzinfo=timezone.utc).timestamp()
    p=a.reserve("live");a.start(p)
    t[0]+=2
    assert a.snapshot()["day_utc"]=="2026-11-30"
    assert a.snapshot()["legacy_estimate_carried"]==1
    a.finish(p,headers(t[0]),200)
    assert not a.snapshot()["can_expand"]

def test_expired_subscription_does_not_keep_pro_capacity(account):
    a,t=account
    p=receipt(a,t[0])
    a.plan(p,{"active":True,"end":"2026-11-29T12:00:01Z"},observed_at=t[0])
    t[0]+=2
    assert a.snapshot()["daily_cap"]==100
    assert not a.snapshot()["can_expand"]

def test_offline_returns_before_storage_or_transport(tmp_path,monkeypatch):
    def forbidden(*a,**kw): pytest.fail("network forbidden")
    monkeypatch.setattr(guard,"_open_once",forbidden)
    req=guard.urllib.request.Request("https://v3.football.api-sports.io/fixtures",headers={"x-apisports-key":"test"})
    with pytest.raises(guard.AccountDeferred,match="LOCAL_SAFE"):
        guard.guarded_urlopen(req,4,caller="live",path=tmp_path/"missing.sqlite",env={"NEMESIS_OFFLINE_MODE":"1"})
    assert not (tmp_path/"missing.sqlite").exists()

def test_header_allowlist_does_not_leak_secret():
    result=guard.safe_headers({"x-apisports-key":"private","Set-Cookie":"private"})
    assert "private" not in str(result)
    assert result["daily_remaining"] is None

@pytest.mark.parametrize("transport",["live","exploitation","api_sports","warehouse","postmatch"])
def test_real_physical_callers_share_one_guard(account,monkeypatch,transport):
    import json,time
    from engines import api_football_live_tracker_engine as live
    from engines import api_exploitation_engine as deep
    from engines import api_sports_provider_engine as sports
    from engines import football_data_warehouse_engine as warehouse
    from engines.postmatch_sources import OfficialSources
    a,t=account
    monkeypatch.setenv("DB_PATH",str(a.path))
    monkeypatch.setenv("API_FOOTBALL_KEY","owned-test-credential")
    monkeypatch.setenv("NEMESIS_OFFLINE_MODE","0")
    monkeypatch.setenv("NEMESIS_LOCAL_SAFE_MODE","0")
    monkeypatch.setenv("ENABLE_API_SPORTS_NETWORK_CALLS","1")
    # The only I/O seam is a fake. The outer supervisor still forbids sockets.
    class Response:
        status=200
        headers=headers_for_response=headers(time.time())
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,*args): return json.dumps({"response":[],"errors":[]}).encode()
    seen=[]
    def fake(request,timeout):
        seen.append(request.full_url); return Response()
    monkeypatch.setattr(guard,"_open_once",fake)
    if transport=="live": result=live._api_get("fixtures")
    elif transport=="exploitation": result=deep._api_get("fixtures")
    elif transport=="api_sports": result=sports.api_sports_safe_request("fixtures",cache_key="owned-account-test")
    elif transport=="warehouse": result=warehouse._api_football_get("fixtures")
    else:
        req=guard.urllib.request.Request("https://v3.football.api-sports.io/fixtures",headers={"x-apisports-key":"owned-test-credential"})
        result=OfficialSources._http(req,4)
    assert len(seen)==1
    with sqlite3.connect(a.path) as c:
        rows=c.execute("SELECT caller,state FROM af_account_attempts").fetchall()
        assert rows==[(transport,"HTTP")]
        assert c.execute("SELECT admitted FROM af_account_days").fetchone()==(1,)
    if transport=="exploitation":
        assert result["quota"]["daily_limit"]==7500

def test_old_missing_receipt_does_not_erase_new_verified_contract(account):
    a,t=account
    old=a.reserve("live");a.start(old)
    t[0]+=2
    receipt(a,t[0])
    a.finish(old,{},200)
    assert a.snapshot()["can_expand"]

def test_free_limit_survives_midnight_unknown_state(account):
    a,t=account
    receipt(a,t[0],limit=100,remaining=99,minute=10,left=9)
    t[0]=datetime(2026,11,30,0,0,1,tzinfo=timezone.utc).timestamp()
    assert a.snapshot()["daily_cap"]==100
    assert a.snapshot()["minute_cap"]==10
    assert a.snapshot()["provider_used_upper"] is None

def test_allocation_adapts_to_contract_and_demand_without_erasing_operator_cap(account):
    a,t=account
    env={"API_FOOTBALL_KEY":"owned-test-credential"}
    def policy():
        with sqlite3.connect(a.path) as c:
            c.row_factory=sqlite3.Row
            return guard.adaptive_allocation(c,env,t[0])
    receipt(a,t[0],limit=100,remaining=99,minute=10,left=9)
    assert policy()["feature"]==100 and policy()["shared"]==100
    t[0]+=2
    receipt(a,t[0],limit=7500,remaining=7498)
    assert policy()["feature"]==500
    assert policy()["shared"]==500+288+288
    env["API_FOOTBALL_ODDS_DAILY_CALL_BUDGET"]="98"
    assert policy()["feature"]==98
    env["API_FOOTBALL_ODDS_DAILY_CALL_BUDGET"]="auto"
    assert policy()["feature"]==500
    t[0]+=2
    receipt(a,t[0],limit=100,remaining=97,minute=10,left=7)
    assert policy()["shared"]==100
    assert policy()["feature"]==100

def test_expired_evidence_does_not_expand_allocation(account):
    a,t=account
    receipt(a,t[0])
    t[0]+=901
    with sqlite3.connect(a.path) as c:
        c.row_factory=sqlite3.Row
        p=guard.adaptive_allocation(c,{"API_FOOTBALL_KEY":"owned-test-credential"},t[0])
    assert p["mode"]=="UNKNOWN_LEGACY_CAPTURE"
    assert p["feature"]==60 and p["shared"]==600

def test_missing_store_read_does_not_initialize_tables(account):
    a,t=account
    with sqlite3.connect(a.path) as c:
        c.row_factory=sqlite3.Row
        p=guard.adaptive_allocation(c,{"API_FOOTBALL_KEY":"owned-test-credential"},t[0])
        assert c.execute("SELECT name FROM sqlite_master").fetchall()==[]
    assert p["provider_usage"] is None

def test_rate_windows_cross_utc_boundary(account):
    a,t=account
    t[0]=datetime(2026,11,29,23,59,59,tzinfo=timezone.utc).timestamp()+.9
    for _ in range(5): a.reserve("live")
    t[0]+=.2
    with pytest.raises(guard.AccountDeferred,match="ROLLING_RATE"): a.reserve("warehouse")

def test_stale_plan_does_not_override_newer_status_observation(account):
    a,t=account
    old=receipt(a,t[0])
    t[0]+=2
    new=receipt(a,t[0])
    a.plan(new,{"active":False,"end":"2026-11-29T12:00:01Z"},observed_at=t[0])
    a.plan(old,{"active":True,"end":"2027-02-01T12:00:00Z"},observed_at=t[0]-2)
    assert a.snapshot()["daily_cap"]==100

def test_429_numeric_downgrade_is_immediate(account):
    a,t=account
    receipt(a,t[0])
    t[0]+=2
    p=a.reserve("live");a.start(p)
    a.finish(p,{**headers(t[0],limit=100,remaining=20,minute=10,left=0),"Retry-After":"60"},429)
    assert a.snapshot()["daily_cap"]==100 and a.snapshot()["minute_cap"]==10

def test_transport_does_not_hold_sqlite_lock_during_http(account,monkeypatch):
    a,t=account
    class Response:
        status=200; headers={}
    def fake(request,timeout):
        with sqlite3.connect(a.path,timeout=.01) as c:
            c.execute("BEGIN IMMEDIATE")
            assert c.execute("SELECT state FROM af_account_attempts").fetchone()==("ATTEMPTED",)
        return Response()
    monkeypatch.setattr(guard,"_open_once",fake)
    req=guard.urllib.request.Request("https://v3.football.api-sports.io/fixtures",headers={"x-apisports-key":"owned-test-credential"})
    guard.guarded_urlopen(req,4,caller="live",path=a.path,env={})

def test_unknown_transport_exception_is_not_refunded(account,monkeypatch):
    a,t=account
    def fake(*args,**kwargs): raise TimeoutError("owned-timeout")
    monkeypatch.setattr(guard,"_open_once",fake)
    req=guard.urllib.request.Request("https://v3.football.api-sports.io/fixtures",headers={"x-apisports-key":"owned-test-credential"})
    with pytest.raises(TimeoutError):
        guard.guarded_urlopen(req,4,caller="live",path=a.path,env={})
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT state FROM af_account_attempts").fetchone()==("UNCERTAIN",)
        assert c.execute("SELECT refunded FROM af_account_days").fetchone()==(0,)

def test_redirect_is_rejected_without_second_request():
    handler=guard.NoRedirect()
    req=guard.urllib.request.Request("https://v3.football.api-sports.io/fixtures")
    with pytest.raises(guard.urllib.error.HTTPError,match="DIRECT_REDIRECT_BLOCKED"):
        handler.redirect_request(req,None,302,"redirect",{},"https://other.invalid")

def test_bootstrap_carries_legacy_reservations_without_claiming_provider_zero(account):
    a,t=account
    with sqlite3.connect(a.path) as c:
        c.execute("CREATE TABLE api_usage_guard(provider,window_key,status,estimated_calls)")
        c.execute("INSERT INTO api_usage_guard VALUES('api_football','2026-11-29','ALLOWED',213)")
    snap=a.snapshot()
    assert snap["legacy_estimate_carried"]==213
    assert snap["provider_used_upper"] is None

def test_warehouse_caller_releases_its_transaction_before_account_reservation(account,monkeypatch):
    import json
    from engines import football_data_warehouse_engine as warehouse
    a,t=account
    monkeypatch.setenv("DB_PATH",str(a.path))
    monkeypatch.setenv("API_FOOTBALL_KEY","owned-test-credential")
    monkeypatch.setenv("ENABLE_API_FOOTBALL_PROVIDER","1")
    monkeypatch.setenv("NEMESIS_OFFLINE_MODE","0")
    monkeypatch.setenv("NEMESIS_LOCAL_SAFE_MODE","0")
    class Response:
        status=200;headers={}
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,*args):return b'{"response":[],"errors":[]}'
    seen=[]
    def fake(request,timeout):
        seen.append(True)
        return Response()
    monkeypatch.setattr(guard,"_open_once",fake)
    result=warehouse.sync_football_data_warehouse(str(a.path),limit=20,days_back=0,days_ahead=1)
    assert result["ok"] is True
    assert len(seen)==2
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT COUNT(*) FROM af_account_attempts WHERE state='HTTP'").fetchone()==(2,)

@pytest.mark.parametrize("missing_after",[False,True])
def test_explicit_zero_capacity_is_not_missing_evidence(account,missing_after):
    a,t=account
    p=a.reserve("live");a.start(p)
    pending=a.reserve("live") if missing_after else None
    if pending: a.start(pending)
    a.finish(p,headers(t[0],limit=0,remaining=0,minute=0,left=0),200)
    if pending:
        t[0]+=2
        a.finish(pending,{},200)
    assert a.snapshot()["daily_cap"]==0 and a.snapshot()["minute_cap"]==0
    with pytest.raises(guard.AccountDeferred):
        a.reserve("warehouse")

def test_status_body_missing_current_does_not_invent_full_balance(monkeypatch):
    from engines import api_exploitation_engine as deep
    monkeypatch.setattr(deep,"_api_get",lambda *a,**k:{
        "ok":True,"http_status":200,"response":{"requests":{"limit_day":7500}},
        "quota":{}})
    report=deep.probe_api_football_account()
    assert report["quota"]["daily_used"] is None
    assert report["quota"]["daily_remaining"] is None

def test_deferred_transport_trace_is_not_a_provider_request():
    from engines import api_exploitation_engine as deep
    trace=deep._provider_trace({"ok":False,"external_calls":0,"reason_code":"LOCAL_ACCOUNT_DAILY_CAP"},0)
    assert trace["requested"] is False and trace["external_calls"]==0

def test_local_account_deferral_retains_reason_without_provider_failure(app_module):
    def deferred():
        raise guard.AccountDeferred("DAILY_CAP")
    result=app_module._safe_sports_sync_call("owned",deferred)
    assert result["ok"] is True and result["external_calls"]==0
    assert result["reason_code"]=="LOCAL_ACCOUNT_DAILY_CAP"

def test_fixture_payload_cannot_supply_status_subscription():
    called=[]
    class FakeAccount:
        def plan(self,*args):called.append(args)
    class Response:
        account_controller=FakeAccount()
        account_permit={}
        account_status_endpoint=False
    guard.observe_status_plan(Response(),{"response":{"subscription":{"active":False}}})
    assert called==[]

@pytest.mark.parametrize("settle_before_current_receipt",[False,True])
def test_prior_utc_request_remains_reserved_in_new_day_receipt(account,settle_before_current_receipt):
    a,t=account
    t[0]=datetime(2026,11,29,23,59,59,tzinfo=timezone.utc).timestamp()
    old=a.reserve("live");a.start(old)
    t[0]+=2
    current=a.reserve("warehouse");a.start(current)
    h=headers(t[0],limit=100,remaining=1,minute=10,left=9)
    if settle_before_current_receipt:a.finish(old,h,200)
    a.finish(current,h,200)
    assert a.snapshot()["provider_used_upper"]>=100
    with pytest.raises(guard.AccountDeferred):a.reserve("postmatch")

@pytest.mark.parametrize("fields,expected_day,expected_minute",[
    ({"x-ratelimit-requests-limit":"100"},100,300),
    ({"X-RateLimit-Limit":"10"},7500,10),
    ({"x-ratelimit-requests-limit":"100","X-RateLimit-Limit":"10"},100,10),
])
def test_partial_contract_can_reduce_but_cannot_expand(account,fields,expected_day,expected_minute):
    a,t=account
    receipt(a,t[0])
    t[0]+=2
    p=a.reserve("live");a.start(p)
    a.finish(p,{"Date":formatdate(t[0],usegmt=True),**fields},200)
    s=a.snapshot()
    assert (s["daily_cap"],s["minute_cap"])==(expected_day,expected_minute)
    assert s["unknown_capture_limit"]==min(600,expected_day)
    assert s["can_expand"] is False

def test_explicit_partial_daily_zero_is_persistent_and_clears_only_at_utc_day(account):
    a,t=account
    receipt(a,t[0])
    t[0]+=2
    p=a.reserve("live");a.start(p)
    a.finish(p,{"Date":formatdate(t[0],usegmt=True),"x-ratelimit-requests-remaining":"0"},200)
    other=guard.Account(a.path,"owned-test-credential",clock=lambda:t[0])
    with pytest.raises(guard.AccountDeferred,match="PROVIDER_DAILY_BALANCE"):other.reserve("warehouse")
    assert other.snapshot()["daily_balance_zero_observed"]
    t[0]=datetime(2026,11,30,0,0,1,tzinfo=timezone.utc).timestamp()
    assert not a.snapshot()["daily_balance_zero_observed"]
    assert a.snapshot()["provider_used_upper"] is None
    a.reserve("warehouse")

def test_same_capacity_receipt_cannot_restore_explicit_zero_balance(account):
    a,t=account
    receipt(a,t[0])
    p=a.reserve("live");a.start(p)
    pending=a.reserve("warehouse");a.start(pending)
    t[0]+=2
    a.finish(p,{"Date":formatdate(t[0],usegmt=True),"x-ratelimit-requests-remaining":"0"},200)
    t[0]+=2
    a.finish(pending,headers(t[0],remaining=7000),200)
    with pytest.raises(guard.AccountDeferred,match="PROVIDER_DAILY_BALANCE"):a.reserve("postmatch")

def test_verified_later_capacity_upgrade_can_supersede_previous_exhaustion(account):
    a,t=account
    receipt(a,t[0],limit=100,remaining=99,minute=10,left=9)
    p=a.reserve("live");a.start(p)
    pending=a.reserve("warehouse");a.start(pending)
    t[0]+=2
    a.finish(p,headers(t[0],limit=100,remaining=0,minute=10,left=0),200)
    t[0]+=2
    a.finish(pending,headers(t[0],limit=7500,remaining=7400),200)
    assert not a.snapshot()["daily_balance_zero_observed"]
    assert a.snapshot()["daily_cap"]==7500
    a.reserve("postmatch")

def test_madrid_midnight_does_not_reset_direct_account_utc_balance(account):
    a,t=account
    t[0]=datetime(2026,11,29,22,59,59,tzinfo=timezone.utc).timestamp()
    receipt(a,t[0],limit=100,remaining=0,minute=10,left=9)
    t[0]+=2
    assert a.snapshot()["day_utc"]=="2026-11-29"
    with pytest.raises(guard.AccountDeferred,match="PROVIDER_DAILY_BALANCE"):
        a.reserve("warehouse")

@pytest.mark.parametrize("spent,expected_timeout",[(.2,.3),(.4,None)])
def test_reservation_time_stays_inside_existing_cron_deadline(account,monkeypatch,spent,expected_timeout):
    from engines.cron_request_budget import CronRequestBudget,CronTimeBudget
    a,_=account
    elapsed=[0.]
    original=guard.Account.start
    def start(self,permit):
        original(self,permit)
        elapsed[0]+=spent
    monkeypatch.setattr(guard.Account,"start",start)
    seen=[]
    class Response:
        status=200;headers={}
    def fake(request,timeout):
        seen.append(timeout)
        return Response()
    monkeypatch.setattr(guard,"_open_once",fake)
    request=guard.urllib.request.Request("https://v3.football.api-sports.io/fixtures",
        headers={"x-apisports-key":"owned-test-credential"})
    with CronRequestBudget(seconds=.5,clock=lambda:elapsed[0]):
        if expected_timeout is None:
            with pytest.raises(CronTimeBudget):
                guard.guarded_urlopen(request,4,caller="live",path=a.path,env={})
            assert not seen
        else:
            guard.guarded_urlopen(request,4,caller="live",path=a.path,env={})
            assert seen==[pytest.approx(expected_timeout)]

@pytest.mark.parametrize("attempted,reason,status",[(0,"DAILY_CAP","LOCAL_ACCOUNT_DEFERRED"),(1,"TIME_BUDGET","TIME_BUDGET")])
def test_deep_cycle_reports_controlled_deferral_and_actual_attempt_count(account,monkeypatch,attempted,reason,status):
    from engines import api_exploitation_engine as deep
    a,_=account
    monkeypatch.setenv("API_FOOTBALL_KEY","owned-test-credential")
    monkeypatch.setenv("ENABLE_API_FOOTBALL_PROVIDER","1")
    def deferred(*args,**kwargs):
        if attempted:raise guard.CronTimeBudget(external_calls=1)
        raise guard.AccountDeferred(reason)
    monkeypatch.setattr(deep,"guarded_urlopen",deferred)
    result=deep.run_api_exploitation_cycle(str(a.path),limit=1,deep_limit=0)
    assert result["status"]==status
    assert result["ok"] is True
    assert result["metrics"]["external_calls"]==attempted
    assert not result["errors"]

def test_missing_receipt_does_not_confuse_account_usage_with_capture_allowance(account):
    a,t=account
    receipt(a,t[0],remaining=5500)
    t[0]+=2
    p=a.reserve("live");a.start(p);a.finish(p,None,None)
    s=a.snapshot()
    assert s["mode"]=="UNKNOWN_LEGACY_CAPTURE" and not s["can_expand"]
    assert s["provider_used_upper"]==2001
    assert s["unknown_capture_limit"]==600 and s["unknown_capture_used"]==1
    a.reserve("warehouse")

def test_unknown_capture_is_bounded_and_closed_attempts_do_not_poison_next_utc_day(account):
    a,t=account
    receipt(a,t[0],remaining=5500)
    for _ in range(600):
        t[0]+=2
        p=a.reserve("live");a.start(p);a.finish(p,None,None)
    with pytest.raises(guard.AccountDeferred,match="UNKNOWN_CAPTURE_LIMIT"):
        a.reserve("warehouse")
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT admitted,refunded,completed,settled FROM af_account_days").fetchone()==(601,0,1,601)
    t[0]=datetime(2026,11,30,0,0,1,tzinfo=timezone.utc).timestamp()
    s=a.snapshot()
    assert s["legacy_estimate_carried"]==0
    assert s["provider_used_upper"] is None
    a.reserve("warehouse")

def test_uncertain_transport_finishing_after_utc_cut_is_still_reserved_current_day(account):
    a,t=account
    t[0]=datetime(2026,11,29,23,59,59,tzinfo=timezone.utc).timestamp()
    p=a.reserve("live");a.start(p)
    t[0]+=2;a.finish(p,None,None)
    q=a.reserve("warehouse");a.start(q)
    a.finish(q,headers(t[0],limit=100,remaining=1,minute=10,left=9),200)
    assert a.snapshot()["provider_used_upper"]>=100
    with pytest.raises(guard.AccountDeferred):a.reserve("postmatch")

def test_same_day_uncertainty_is_consumed_even_after_later_good_headers(account):
    a,t=account
    receipt(a,t[0],remaining=5500)
    t[0]+=2;p=a.reserve("live");a.start(p);a.finish(p,None,None)
    t[0]+=2;q=a.reserve("warehouse");a.start(q);a.finish(q,headers(t[0],remaining=5500),200)
    assert a.snapshot()["provider_used_upper"]>=2002
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT refunded FROM af_account_days").fetchone()==(0,)

@pytest.mark.parametrize("dated",[True,False])
def test_old_complete_receipt_cannot_override_newer_partial_restriction(account,dated):
    a,t=account
    receipt(a,t[0],remaining=7450)
    old=a.reserve("live");a.start(old)
    t[0]+=2
    low=a.reserve("warehouse");a.start(low)
    fields={"x-ratelimit-requests-limit":"100","X-RateLimit-Limit":"10"}
    if dated:fields["Date"]=formatdate(t[0],usegmt=True)
    a.finish(low,fields,200)
    a.finish(old,headers(t[0]-1,remaining=7450),200)
    s=a.snapshot()
    assert s["daily_cap"]==100 and s["minute_cap"]==10
    assert not s["can_expand"]
    t[0]+=2
    fresh=a.reserve("live");a.start(fresh)
    a.finish(fresh,headers(t[0],remaining=7400),200)
    assert a.snapshot()["daily_cap"]==7500 and a.snapshot()["can_expand"]

def test_older_partial_limits_do_not_poison_a_newer_complete_contract(account):
    a,t=account
    old=a.reserve("live");a.start(old)
    t[0]+=2
    receipt(a,t[0],remaining=7450)
    a.finish(old,{"Date":formatdate(t[0]-1,usegmt=True),
        "x-ratelimit-requests-limit":"100","X-RateLimit-Limit":"10"},200)
    s=a.snapshot()
    assert s["daily_cap"]==7500 and s["minute_cap"]==300
    assert s["can_expand"]

def test_natural_zero_usage_counter_does_not_refund_a_physical_attempt(account):
    a,t=account
    receipt(a,t[0],limit=100,remaining=100)
    assert a.snapshot()["provider_used_upper"]>=1
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT admitted,refunded FROM af_account_days").fetchone()==(1,0)

def test_total_physical_day_ceiling_holds_when_endpoint_counter_is_zero(account):
    a,t=account
    for _ in range(100):
        p=a.reserve("live");a.start(p)
        a.finish(p,headers(t[0],limit=100,remaining=100),200)
        t[0]+=2
    with pytest.raises(guard.AccountDeferred,match="DAILY_CAP"):
        a.reserve("warehouse")
    assert a.snapshot()["platform_admitted"]==100

def test_subscription_negative_is_ordered_by_status_not_numeric_capacity(account):
    a,t=account
    old=receipt(a,t[0])
    t[0]+=2;current=receipt(a,t[0])
    a.plan(old,{"active":False,"end":"2026-11-29T12:00:01Z"},observed_at=t[0]-2)
    # A newer numeric limit is not subscription reactivation evidence.
    assert a.snapshot()["daily_cap"]==100 and not a.snapshot()["can_expand"]
    a.plan(current,{"active":False,"end":"2026-11-29T12:00:01Z"},observed_at=t[0])
    assert a.snapshot()["daily_cap"]==100 and not a.snapshot()["can_expand"]

@pytest.mark.parametrize("dated",[True,False])
def test_subscription_observation_uses_bound_status_clock_only(dated):
    calls=[]
    class Controller:
        def plan(self,*args,**kwargs):calls.append(kwargs["observed_at"])
    class Response:
        account_controller=Controller()
        account_permit={}
        account_status_endpoint=True
        account_quota={"date":formatdate(1795953600,usegmt=True)} if dated else {}
    guard.observe_status_plan(Response(),{"response":{"subscription":{"active":True}}})
    assert calls==([1795953600] if dated else [])


def test_bootstrap_legacy_reservations_remain_reserved_after_first_receipt(account):
    a,t=account
    with sqlite3.connect(a.path) as c:
        c.execute("CREATE TABLE api_usage_guard(provider,window_key,status,estimated_calls,actual_calls)")
        c.execute("INSERT INTO api_usage_guard VALUES('api_football','2026-11-29','ALLOWED',2,0)")
    p=a.reserve("live");a.start(p)
    a.finish(p,headers(t[0],limit=100,remaining=99,minute=10,left=9),200)
    assert a.snapshot()["provider_used_upper"] >= 3


def _old_reserved_and_new_day(a,t):
    t[0]=datetime(2026,11,29,23,59,59,tzinfo=timezone.utc).timestamp()
    old=a.reserve("live")
    t[0]+=2
    return old

def test_cross_utc_pending_not_duplicated_in_legacy_and_physical_floor(account):
    a,t=account;old=_old_reserved_and_new_day(a,t)
    b=a.reserve("live");a.start(b)
    a.finish(b,headers(t[0],limit=100,remaining=99,minute=10,left=9),200)
    assert a.snapshot()["provider_used_upper"] == 2

def test_cancelled_before_network_reconciles_materialized_next_day_carry(account):
    a,t=account;old=_old_reserved_and_new_day(a,t)
    assert a.snapshot()["legacy_estimate_carried"] == 1
    assert a.refund_before_network(old) is True
    assert a.snapshot()["legacy_estimate_carried"] == 0
    assert a.snapshot()["unknown_capture_used"] == 0
    assert a.refund_before_network(old) is False

@pytest.mark.parametrize("cancel_before_receipt",[False,True])
def test_prior_refund_releases_only_identified_charge_once(account,cancel_before_receipt):
    a,t=account;old=_old_reserved_and_new_day(a,t)
    b=a.reserve("live");a.start(b)
    if cancel_before_receipt:assert a.refund_before_network(old)
    a.finish(b,headers(t[0],limit=100,remaining=99,minute=10,left=9),200)
    if not cancel_before_receipt:assert a.refund_before_network(old)
    assert a.snapshot()["provider_used_upper"] == 1
    assert a.refund_before_network(old) is False
    assert a.snapshot()["provider_used_upper"] == 1

def test_unbound_legacy_estimates_remain_conservative_after_identified_refund(account):
    a,t=account;old=_old_reserved_and_new_day(a,t)
    with sqlite3.connect(a.path) as c:
        c.execute("CREATE TABLE api_usage_guard(provider,window_key,status,estimated_calls,actual_calls)")
        c.execute("INSERT INTO api_usage_guard VALUES('api_football','2026-11-30','ALLOWED',2,0)")
    b=a.reserve("live");a.start(b)
    a.finish(b,headers(t[0],limit=100,remaining=99,minute=10,left=9),200)
    assert a.snapshot()["provider_used_upper"] == 4
    a.refund_before_network(old)
    assert a.snapshot()["provider_used_upper"] == 3
