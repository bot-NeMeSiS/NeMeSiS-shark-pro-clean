"""Owned counterexample for shared allocation; no provider transport."""
from datetime import datetime, timedelta, timezone
import sqlite3
import pytest
from engines import api_football_account_control as account_control
from engines import api_usage_guard_engine as usage
from test_api_football_predictions import subject, sync, response, NOW, db
from test_api_football_account_control import headers, receipt

@pytest.fixture
def allocated(subject,monkeypatch):
    path,row=subject
    key="owned-allocation-credential"
    monkeypatch.setenv("API_FOOTBALL_KEY",key)
    monkeypatch.setenv("API_FOOTBALL_DAILY_CALL_BUDGET","auto")
    monkeypatch.setenv("API_FOOTBALL_ODDS_DAILY_CALL_BUDGET","auto")
    monkeypatch.setenv("ENABLE_API_FOOTBALL_PROVIDER","1")
    account=account_control.Account(path,key,clock=lambda:NOW.timestamp())
    permit=account.reserve("live");account.start(permit)
    account.finish(permit,headers(NOW.timestamp(),remaining=7499),200)
    def reserve(count):
        with sqlite3.connect(path) as c:
            usage.ensure_api_usage_guard_schema(c)
            day=NOW.astimezone(usage.TZ).date().isoformat()
            c.executemany("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,created_at) VALUES('api_football',?,?,1,1,'ALLOWED',?)",
                [(day,"odds" if n<500 else "statistics",NOW.isoformat()) for n in range(count)])
    return subject,account,reserve

@pytest.mark.parametrize("minute",["0","1"])
def test_due_enabled_prediction_gets_automatic_demand_after_other_consumers(allocated,monkeypatch,minute):
    value,account,reserve=allocated;reserve(788)
    monkeypatch.setenv("LIVE_MINUTE_TICKS_ENABLED",minute)
    seen=[]
    result=sync(value,lambda *a,**k:seen.append(1) or response())
    assert result[0]==1 and seen==[1],result[2]

def test_one_slot_control_and_physical_live_capacity_are_separate(allocated):
    value,account,reserve=allocated;reserve(787)
    seen=[]
    result=sync(value,lambda *a,**k:seen.append(1) or response())
    assert result[0]==1 and seen==[1]
    assert account.reserve("live")["mode"]==account_control.VERIFIED_CAPACITY


@pytest.mark.parametrize("flag",["0","false","off","invalid"])
def test_disabled_provider_adds_no_prediction_demand(allocated,flag):
    value,account,reserve=allocated
    with sqlite3.connect(value[0]) as c:
        env={"API_FOOTBALL_KEY":"owned-allocation-credential","ENABLE_API_FOOTBALL_PROVIDER":flag}
        p=account_control.adaptive_allocation(c,env,NOW)
    assert p["feature"]==500 and p["shared"]==788

@pytest.mark.parametrize("ceiling",[0,600,1000,5000])
def test_explicit_shared_ceiling_stays_restrictive(allocated,ceiling):
    value,account,reserve=allocated
    with sqlite3.connect(value[0]) as c:
        p=account_control.adaptive_allocation(c,{"API_FOOTBALL_KEY":"owned-allocation-credential",
            "API_FOOTBALL_DAILY_CALL_BUDGET":str(ceiling)},NOW)
    assert p["shared"]==min(500+288+288,ceiling)

@pytest.mark.parametrize("capacity,expected",[(100,100),(800,800),(7500,500+288+288)])
def test_numeric_capacity_still_caps_shared_demand(allocated,capacity,expected):
    value,account,reserve=allocated
    later=NOW+__import__("datetime").timedelta(seconds=2)
    account.clock=lambda:later.timestamp()
    permit=account.reserve("live");account.start(permit)
    account.finish(permit,headers(later.timestamp(),limit=capacity,remaining=capacity-2,minute=10 if capacity==100 else 300,left=8 if capacity==100 else 298),200)
    with sqlite3.connect(value[0]) as c:
        p=account_control.adaptive_allocation(c,{"API_FOOTBALL_KEY":"owned-allocation-credential"},later)
    assert p["shared"]==expected

@pytest.mark.parametrize("second, expected", [
    (58, "UNKNOWN_LEGACY_CAPTURE"),     # 23:59:59 UTC, same day but expired
    (59, "UNKNOWN_LEGACY_ALLOCATION"),  # 00:00:00 UTC, no allocation for the new day
])
def test_missing_or_expired_capacity_does_not_expand(db, second, expected):
    captured = datetime(2026, 12, 21, 23, 44, second, tzinfo=timezone.utc)
    env = {"API_FOOTBALL_KEY": "owned-allocation-credential"}
    account = account_control.Account(db, env["API_FOOTBALL_KEY"], clock=captured.timestamp)
    receipt(account, captured.timestamp(), remaining=7499)
    with sqlite3.connect(db) as c:
        assert account_control.adaptive_allocation(c, {}, captured)["shared"] == 600
        current = account_control.adaptive_allocation(c, env, captured + timedelta(seconds=900))
        assert current["mode"] == account_control.VERIFIED_CAPACITY
        stale = account_control.adaptive_allocation(c, env, captured + timedelta(seconds=901))
    assert stale["mode"] == expected
    assert stale["shared"] == 600 and stale["feature"] == 60

def test_not_due_forecast_adds_no_reservation_or_transport(allocated):
    value,account,reserve=allocated
    assert sync(value,lambda *a,**k:response())[0]==1
    with sqlite3.connect(value[0]) as c:
        before=c.execute("SELECT COUNT(*) FROM api_usage_guard").fetchone()[0]
    result=sync(value,lambda *a,**k:pytest.fail("Not due"))
    with sqlite3.connect(value[0]) as c:
        assert c.execute("SELECT COUNT(*) FROM api_usage_guard").fetchone()[0]==before
    assert result[2]["reason"]=="not_due_or_leased" and result[2]["external_calls"]==0

@pytest.mark.parametrize("minute",["0","1"])
def test_forecast_demand_matches_full_round_opportunities_not_live_minutes(allocated,minute):
    value,account,reserve=allocated
    with sqlite3.connect(value[0]) as c:
        p=account_control.adaptive_allocation(c,{"API_FOOTBALL_KEY":"owned-allocation-credential",
            "LIVE_MINUTE_TICKS_ENABLED":minute},NOW)
    assert p["feature"]==500
    assert p["demand_ceiling"]==p["shared"]==500+288+(24*60//5)


@pytest.mark.parametrize("used,admitted",[(500+288+288-1,True),(500+288+288,False)])
def test_exact_corrected_shared_ceiling_still_blocks_without_physical_call(allocated,used,admitted):
    value,account,reserve=allocated;reserve(used)
    calls=[]
    result=sync(value,lambda *a,**k:calls.append(1) or response())
    assert bool(result[0]) is admitted
    assert calls==([1] if admitted else [])
    if not admitted:assert result[2]["reason"]=="shared_budget" and result[2]["external_calls"]==0
