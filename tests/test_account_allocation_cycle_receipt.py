"""A claim's existing allocation reaches the existing cycle receipt without rereading."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from engines import api_football_account_control as account
from engines import api_football_odds_engine as odds
from engines import api_football_statistics_engine as stats
from tests.test_api_football_odds_refresh import store as odds_store, ENV as ODDS_ENV, NOW as ODDS_NOW
from tests.test_api_football_statistics_refresh import store as stats_store, ENV as STATS_ENV, NOW as STATS_NOW, seed, answer
from tools import render_cron_master_tick as master


def allocation(at):
    return {
        "mode":"VERIFIED_NATURAL_CAPACITY","feature":98,"shared":788,"provider_usage":0,
        "minute_cap":300,"account_cap":7500,"demand_ceiling":788,
        "numeric_capacity_observation":{
            "state":"CURRENT_NUMERIC_HEADERS","observed_at_utc":at.isoformat(),
            "daily_limit":7500,"minute_limit":300},
        "subscription_observation":{
            "state":"UNKNOWN","observed_at_utc":None,"expires_at_utc":None,
            "plan_name":None,"documentary_verified":False}}


def expected(raw, at):
    return {
        "state":"CALCULATED_AT_CLAIM","claim_at_utc":at.astimezone(timezone.utc).isoformat(),
        "mode":raw["mode"],"feature_allocation":raw["feature"],"shared_allocation":raw["shared"],
        "account_usage_upper_bound":raw["provider_usage"],
        "usage_scope":"CONSERVATIVE_UPPER_BOUND_INCLUDING_RESERVATIONS_AND_UNCERTAINTY",
        "minute_cap":raw["minute_cap"],"account_cap":raw["account_cap"],"demand_ceiling":raw["demand_ceiling"],
        "numeric_capacity_observation":deepcopy(raw["numeric_capacity_observation"]),
        "subscription_observation":deepcopy(raw["subscription_observation"])}


def through_app(app, raw, domain):
    source={"api_football_odds" if domain=="odds" else "statistics":raw}
    diagnostics=app._build_sports_pipeline_diagnostics(source,{})
    return app._cron_compact_payload("sports_sync",{"sports_pipeline":diagnostics},
                                    "2026-10-19T12:00:00+00:00","2026-10-19T12:00:01+00:00")


@pytest.mark.parametrize("domain",["odds","statistics"])
def test_actual_claim_allocation_survives_to_master(app_module,odds_store,stats_store,monkeypatch,domain):
    at=ODDS_NOW if domain=="odds" else STATS_NOW
    original=allocation(at)
    seen=[]
    def calculated(conn,env,now,**kwargs):
        seen.append(now)
        return deepcopy(original)
    monkeypatch.setattr(account,"adaptive_allocation",calculated)
    monkeypatch.setattr(account.Account,"snapshot",lambda *a,**k:pytest.fail("extra account snapshot"))
    monkeypatch.setattr(odds,"odds_runtime_status",lambda *a,**k:pytest.fail("extra runtime read"))
    if domain=="odds":
        with sqlite3.connect(odds_store) as c:
            odds._ensure_schema(c)
            c.execute("INSERT INTO api_football_odds_daily_usage VALUES(?,?,?,?)",
                      (at.date().isoformat(),97,97,at.isoformat()))
        raw=odds.refresh_api_football_odds_if_due(
            odds_store,env={**ODDS_ENV,"API_FOOTBALL_ODDS_DAILY_CALL_BUDGET":"98"},
            transport=lambda *a,**k:pytest.fail("PACED must not call provider"))
        assert raw["status"]=="PACED" and raw["external_calls"]==0
        with sqlite3.connect(odds_store) as c:
            assert c.execute("SELECT COUNT(*) FROM api_usage_guard").fetchone()[0]==0
            assert c.execute("SELECT COUNT(*) FROM api_football_odds_refresh_state WHERE lease_token!=''").fetchone()[0]==0
    else:
        db,clock=stats_store
        seed(db,101)
        monkeypatch.setattr(stats,"_api_get",lambda path,params,timeout:answer(params["ids"].split("-")))
        raw=stats.refresh_api_football_statistics_if_due(db,env=STATS_ENV)
        assert raw["external_calls"]==1
    assert len(seen)==1
    receipt=expected(original,at)
    assert raw.get("account_allocation")==receipt
    compact=through_app(app_module,raw,domain)
    projected=master.sanitized_sports_pipeline(compact,"allocation-secret-canary")
    lane="api_football_odds_refresh" if domain=="odds" else "statistics_refresh"
    assert projected["current_sync"][lane]["account_allocation"]==receipt
    assert len(seen)==1
    assert "allocation-secret-canary" not in json.dumps(projected)


@pytest.mark.parametrize("domain",["odds","statistics"])
def test_app_and_master_keep_existing_allocation_without_recomputing(app_module,monkeypatch,domain):
    receipt=expected(allocation(ODDS_NOW),ODDS_NOW)
    def forbidden(*a,**k):
        pytest.fail("projection must not reevaluate account allocation")
    monkeypatch.setattr(account,"adaptive_allocation",forbidden)
    raw={"ok":True,"status":"PACED","external_calls":0,"account_allocation":receipt}
    compact=through_app(app_module,raw,domain)
    lane="api_football_odds_refresh" if domain=="odds" else "statistics_refresh"
    assert compact["sports_pipeline"]["current_sync"][lane]["account_allocation"]==receipt
    out=master.sanitized_sports_pipeline(compact,"allocation-secret-canary")
    assert out["current_sync"][lane]["account_allocation"]==receipt


@pytest.mark.parametrize("domain",["odds","statistics"])
@pytest.mark.parametrize("outcome",["selected","blocked","no_due"])
def test_metadata_changes_neither_claim_sql_nor_reservations(odds_store,stats_store,monkeypatch,tmp_path,domain,outcome):
    from pathlib import Path
    from types import SimpleNamespace
    from engines.api_football_allocation_receipt import sanitize_allocation_receipt
    engine=odds if domain=="odds" else stats
    at=ODDS_NOW if domain=="odds" else STATS_NOW
    source=odds_store if domain=="odds" else stats_store[0]
    if domain=="statistics":seed(source,101)
    policy=allocation(at)
    if outcome=="blocked" and domain=="statistics":policy["shared"]=0
    monkeypatch.setattr(account,"adaptive_allocation",lambda *a,**k:deepcopy(policy))
    monkeypatch.setattr(engine.uuid,"uuid4",lambda:SimpleNamespace(hex="owned-fixed-lease"))
    env={**(ODDS_ENV if domain=="odds" else STATS_ENV),
         "API_FOOTBALL_ODDS_DAILY_CALL_BUDGET":"98"}
    with sqlite3.connect(source) as c:
        c.row_factory=sqlite3.Row
        engine._ensure_schema(c)
        if domain=="odds" and outcome=="blocked":
            c.execute("INSERT INTO api_football_odds_daily_usage VALUES(?,?,?,?)",
                      (at.date().isoformat(),97,97,at.isoformat()))
        c.commit()
        candidates=(odds._candidates(c,at,14) if domain=="odds" else stats._candidates(c,at))
    if outcome=="no_due":candidates=[]
    cfg=engine._settings(env,None)
    outputs=[];traces=[];metadata=[]
    for include in (False,True):
        clone=tmp_path/("claim-"+str(include)+".sqlite")
        clone.write_bytes(Path(source).read_bytes())
        with sqlite3.connect(clone) as c:
            c.row_factory=sqlite3.Row
            trace=[];c.set_trace_callback(trace.append)
            receipt=expected(allocation(at),at) if include else sanitize_allocation_receipt(None)
            kwargs={"allocation_evidence":receipt} if include else {}
            result=engine._claim(c,candidates,cfg,env,at,**kwargs)
            traces.append(list(trace));outputs.append(result);metadata.append(receipt)
    assert traces[0]==traces[1]
    assert outputs[0]==outputs[1]
    assert metadata[1]==(sanitize_allocation_receipt(None) if outcome=="no_due" else expected(policy,at))


@pytest.mark.parametrize("domain",["odds","statistics"])
@pytest.mark.parametrize("early",["not_configured","time_budget","no_candidates"])
def test_preallocation_return_remains_unknown_without_lookup(odds_store,stats_store,monkeypatch,domain,early):
    engine=odds if domain=="odds" else stats
    def forbidden(*a,**k):pytest.fail("no allocation was reached")
    monkeypatch.setattr(account,"adaptive_allocation",forbidden)
    env=ODDS_ENV if domain=="odds" else STATS_ENV
    path=odds_store if domain=="odds" else stats_store[0]
    if early=="not_configured":env={}
    if early=="time_budget":monkeypatch.setattr(engine,"exhausted",lambda:True)
    if early=="no_candidates":monkeypatch.setattr(engine,"_candidates",lambda *a,**k:[])
    result=(odds.refresh_api_football_odds_if_due(path,env=env) if domain=="odds"
            else stats.refresh_api_football_statistics_if_due(path,env=env))
    receipt=result["account_allocation"]
    assert receipt["state"]=="UNKNOWN" and receipt["claim_at_utc"] is None
    assert receipt["account_usage_upper_bound"] is None
    assert receipt["feature_allocation"] is None and receipt["shared_allocation"] is None
    assert receipt["subscription_observation"]["documentary_verified"] is None


@pytest.mark.parametrize("domain",["odds","statistics"])
def test_old_numeric_clock_and_inactive_subscription_are_not_promoted(app_module,domain):
    from datetime import timedelta
    from engines.api_football_allocation_receipt import claim_allocation_receipt
    old=ODDS_NOW-timedelta(days=2)
    policy=allocation(old)
    policy.update(mode="UNKNOWN_LEGACY_CAPTURE",feature=0,shared=0,provider_usage=0,account_cap=100,minute_cap=10)
    policy["numeric_capacity_observation"]["state"]="UNKNOWN_OR_NONCURRENT"
    policy["subscription_observation"].update(state="INACTIVE_OBSERVED",observed_at_utc=old.isoformat())
    receipt=claim_allocation_receipt(policy,ODDS_NOW)
    raw={"status":"DAILY_BUDGET","external_calls":0,"account_allocation":receipt}
    compact=through_app(app_module,raw,domain)
    lane="api_football_odds_refresh" if domain=="odds" else "statistics_refresh"
    out=master.sanitized_sports_pipeline(compact,"canary")["current_sync"][lane]["account_allocation"]
    assert out==expected(policy,ODDS_NOW)
    assert out["numeric_capacity_observation"]["observed_at_utc"]==old.isoformat()
    assert out["subscription_observation"]["state"]=="INACTIVE_OBSERVED"
    assert out["subscription_observation"]["documentary_verified"] is False
    assert out["account_usage_upper_bound"]==0 and out["feature_allocation"]==0


@pytest.mark.parametrize("bad",[True,False,-1,1.5,"0",None,{},[]])
def test_closed_projection_rejects_noninteger_counters_and_private_fields(app_module,bad):
    from engines.api_football_allocation_receipt import sanitize_allocation_receipt
    value=expected(allocation(ODDS_NOW),ODDS_NOW)
    for field in ("feature_allocation","shared_allocation","account_usage_upper_bound","minute_cap","account_cap","demand_ceiling"):
        value[field]=bad
    value.update(api_key="private-canary",credential_hash="private-canary",raw_headers={"key":"private-canary"},
                 payload="private-canary",path="private-canary",cookie="private-canary",env="private-canary")
    value["numeric_capacity_observation"].update(daily_limit=bad,minute_limit=bad,raw="private-canary")
    value["subscription_observation"].update(plan_name="private-canary",extra="private-canary")
    out=sanitize_allocation_receipt(value)
    assert out["state"]=="CALCULATED_AT_CLAIM"
    assert out["feature_allocation"] is None and out["account_usage_upper_bound"] is None
    assert out["numeric_capacity_observation"]["daily_limit"] is None
    assert out["subscription_observation"]["documentary_verified"] is False
    assert "private-canary" not in json.dumps(out)
    compact=through_app(app_module,{"account_allocation":value},"odds")
    final=master.sanitized_sports_pipeline(compact,"private-canary")
    assert "private-canary" not in json.dumps(final)


@pytest.mark.parametrize("bad",[None,True,[],{}, "2026-10-19T12:00:00", "https://private-canary"])
def test_unbound_or_invalid_claim_clock_cannot_assert_a_calculation(bad):
    from engines.api_football_allocation_receipt import sanitize_allocation_receipt
    raw=expected(allocation(ODDS_NOW),ODDS_NOW);raw["claim_at_utc"]=bad
    result=sanitize_allocation_receipt(raw)
    assert result["state"]=="UNKNOWN" and result["mode"]=="UNKNOWN"
    assert result["account_usage_upper_bound"] is None


def test_distinct_claims_remain_independent_copies():
    from datetime import timedelta
    from engines.api_football_allocation_receipt import claim_allocation_receipt
    raw=allocation(ODDS_NOW)
    first=claim_allocation_receipt(raw,ODDS_NOW)
    raw["shared"]=0
    raw["numeric_capacity_observation"]["daily_limit"]=0
    later=ODDS_NOW+timedelta(minutes=5)
    second=claim_allocation_receipt(raw,later)
    assert first["shared_allocation"]==788 and first["numeric_capacity_observation"]["daily_limit"]==7500
    assert second["shared_allocation"]==0 and second["numeric_capacity_observation"]["daily_limit"]==0
    assert first["claim_at_utc"]!=second["claim_at_utc"]
    assert second["numeric_capacity_observation"]["observed_at_utc"]==ODDS_NOW.isoformat()


def test_standalone_odds_app_to_actual_master_tick_keeps_claim(app_module,monkeypatch):
    import io
    receipt=expected(allocation(ODDS_NOW),ODDS_NOW)
    compact=app_module._cron_compact_payload("odds_sync",{
        "ok":True,"status":"PACED","external_calls":0,
        "provider_results":{"api_football":{"status":"PACED","external_calls":0,
            "budget_scope":"LOCAL_FEATURE_PACING","budget_limit":98,"budget_used":97,"budget_remaining":1,
            "provider_quota_consulted":False,"account_allocation":receipt},
            "the_odds_api":{"status":"UNFUNDED_NOT_CONFIGURED","external_calls":0,"funded":False}}},
        ODDS_NOW.isoformat(),ODDS_NOW.isoformat())
    class Response(io.BytesIO):
        status=200
    requests=[]
    def mock_http(request,timeout):
        requests.append(request)
        return Response(json.dumps(compact).encode())
    monkeypatch.setattr(master.urllib.request,"urlopen",mock_http)
    monkeypatch.setattr(account,"adaptive_allocation",lambda *a,**k:pytest.fail("extra lookup"))
    out=master.odds_tick("https://owned.invalid","owned-local-secret")
    assert len(requests)==1
    assert out["api_football_account_allocation"]==receipt
    assert out["api_football_budget_limit"]==98 and out["api_football_external_calls"]==0
    assert "owned-local-secret" not in json.dumps(out)
