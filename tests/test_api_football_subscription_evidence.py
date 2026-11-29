"""Account subscription observations have an independent authority clock."""
from datetime import datetime, timezone
from email.utils import formatdate
from types import SimpleNamespace
import sqlite3

import pytest
from engines import api_football_account_control as guard


@pytest.fixture
def evidence_account(tmp_path):
    path=tmp_path/"owned-subscription.sqlite"
    sqlite3.connect(path).close()
    clock=[datetime(2026,11,29,12,tzinfo=timezone.utc).timestamp()]
    a=guard.Account(path,"owned-test-credential",clock=lambda:clock[0])
    return a,clock


def quota_headers(at, remaining=7499):
    return {"Date":formatdate(at,usegmt=True),
            "x-ratelimit-requests-limit":"7500",
            "x-ratelimit-requests-remaining":str(remaining),
            "X-RateLimit-Limit":"300","X-RateLimit-Remaining":"299"}


def status_response(a, at, subscription):
    permit=a.reserve("exploitation");a.start(permit)
    h=quota_headers(at)
    a.finish(permit,h,200)
    response=SimpleNamespace(account_controller=a,account_permit=permit,
                             account_status_endpoint=True,account_quota=guard.safe_headers(h))
    return response,{"response":{"subscription":subscription}}


def observe(response_and_body):
    guard.observe_status_plan(*response_and_body)


@pytest.mark.parametrize("negative_first",[False,True])
def test_negative_status_is_not_superseded_by_numeric_headers(evidence_account,negative_first):
    a,clock=evidence_account
    inactive=status_response(a,clock[0],{"active":False})
    b=guard.Account(a.path,"owned-test-credential",clock=lambda:clock[0])
    pending=b.reserve("live");b.start(pending)
    if negative_first:observe(inactive)
    clock[0]+=1
    b.finish(pending,quota_headers(clock[0],7498),200)
    if not negative_first:observe(inactive)
    snap=a.snapshot()
    assert snap["daily_cap"]==100
    assert snap["can_expand"] is False


def test_numeric_capacity_does_not_invent_subscription_documentation(evidence_account):
    a,clock=evidence_account
    observe(status_response(a,clock[0],{}))
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT plan_active,plan_until,plan_observed FROM af_account_state").fetchone()==(None,None,None)
        allocation=guard.adaptive_allocation(c,{"API_FOOTBALL_KEY":"owned-test-credential"},clock[0])
    snap=a.snapshot()
    assert snap["daily_cap"]==7500 and snap["can_expand"] is True
    assert snap["mode"]=="VERIFIED_NATURAL_CAPACITY"
    assert snap["numeric_capacity_observation"]["state"]=="CURRENT_NUMERIC_HEADERS"
    for value in (snap,allocation):
        assert value["subscription_observation"]=={
            "state":"UNKNOWN","observed_at_utc":None,"expires_at_utc":None,
            "plan_name":None,"documentary_verified":False}
    assert allocation["feature"]==500


def test_older_subscription_replay_cannot_reactivate_negative(evidence_account):
    a,clock=evidence_account
    old=status_response(a,clock[0],{"active":True,"end":"2027-02-01T12:00:00Z"})
    clock[0]+=2
    negative=status_response(a,clock[0],{"active":False})
    observe(negative);observe(old)
    assert a.snapshot()["can_expand"] is False
    assert a.snapshot()["subscription_observation"]["state"]=="INACTIVE_OBSERVED"


@pytest.mark.parametrize("later_numeric_first",[False,True])
def test_later_positive_subscription_can_reactivate_with_current_numeric_evidence(evidence_account,later_numeric_first):
    a,clock=evidence_account
    observe(status_response(a,clock[0],{"active":False}))
    assert not a.snapshot()["can_expand"]
    clock[0]+=2
    positive=status_response(a,clock[0],{"active":True,"end":"2027-02-01T12:00:00Z"})
    if later_numeric_first:
        p=a.reserve("live");a.start(p);clock[0]+=1
        a.finish(p,quota_headers(clock[0],7496),200)
    observe(positive)
    snap=a.snapshot()
    assert snap["daily_cap"]==7500 and snap["can_expand"] is True
    assert snap["subscription_observation"]["state"]=="ACTIVE_OBSERVED"
    assert snap["subscription_observation"]["documentary_verified"] is False


def test_same_time_positive_replay_cannot_clear_negative(evidence_account):
    a,clock=evidence_account
    positive=status_response(a,clock[0],{"active":True,"end":"2027-02-01T12:00:00Z"})
    negative=status_response(a,clock[0],{"active":False})
    observe(negative);observe(positive)
    assert not a.snapshot()["can_expand"]


def test_same_time_negative_wins_over_ambiguous_positive(evidence_account):
    a,clock=evidence_account
    positive=status_response(a,clock[0],{"active":True,"end":"2027-02-01T12:00:00Z"})
    negative=status_response(a,clock[0],{"active":False})
    observe(positive);observe(negative)
    assert not a.snapshot()["can_expand"]


def test_missing_numeric_and_subscription_evidence_are_not_zero(evidence_account):
    a,clock=evidence_account
    snap=a.snapshot()
    assert snap["numeric_capacity_observation"]["daily_limit"] is None
    assert snap["numeric_capacity_observation"]["state"]=="UNKNOWN_OR_NONCURRENT"
    assert snap["subscription_observation"]["state"]=="UNKNOWN"
    assert not snap["can_expand"]


def test_expiry_unknown_is_separate_and_expired_positive_remains_restrictive(evidence_account):
    a,clock=evidence_account
    observe(status_response(a,clock[0],{"active":True}))
    assert a.snapshot()["subscription_observation"]["state"]=="ACTIVE_EXPIRY_UNKNOWN"
    assert a.snapshot()["can_expand"]
    clock[0]+=2
    observe(status_response(a,clock[0],{"active":True,"end":"2026-11-29T12:00:01Z"}))
    snap=a.snapshot()
    assert snap["subscription_observation"]["state"]=="EXPIRY_PASSED"
    assert snap["numeric_capacity_observation"]["state"]=="CURRENT_NUMERIC_HEADERS"
    assert snap["numeric_capacity_observation"]["daily_limit"]==7500
    assert snap["daily_cap"]==100 and not snap["can_expand"]


def test_explicit_zero_numeric_capacity_is_known_and_not_expandable(evidence_account):
    a,clock=evidence_account
    p=a.reserve("live");a.start(p)
    h={**quota_headers(clock[0]),"x-ratelimit-requests-limit":"0","x-ratelimit-requests-remaining":"0"}
    a.finish(p,h,200)
    snap=a.snapshot()
    assert snap["numeric_capacity_observation"]["daily_limit"]==0
    assert snap["numeric_capacity_observation"]["state"]=="CURRENT_NUMERIC_HEADERS"
    assert snap["subscription_observation"]["state"]=="UNKNOWN"
    assert snap["daily_balance_zero_observed"] and not snap["can_expand"]


@pytest.mark.parametrize("zero_capacity",[False,True])
def test_actual_readers_expose_distinct_evidence_without_writing(evidence_account,monkeypatch,zero_capacity):
    import hashlib
    from engines import api_usage_guard_engine as usage
    from engines import api_football_odds_engine as odds
    a,clock=evidence_account
    observe(status_response(a,clock[0],{}))
    with sqlite3.connect(a.path) as c:
        usage.ensure_api_usage_guard_schema(c)
    env={"API_FOOTBALL_KEY":"owned-test-credential","API_FOOTBALL_ODDS_DAILY_CALL_BUDGET":"auto"}
    monkeypatch.setattr(usage,"madrid_now",lambda:datetime.fromtimestamp(clock[0],usage.TZ))
    monkeypatch.setattr(odds,"_now",lambda:datetime.fromtimestamp(clock[0],timezone.utc))
    if zero_capacity:
        p=a.reserve("live");a.start(p)
        a.finish(p,{**quota_headers(clock[0]),"x-ratelimit-requests-limit":"0",
                    "x-ratelimit-requests-remaining":"0"},200)
    before=hashlib.sha256(a.path.read_bytes()).hexdigest()
    reports=[usage.api_usage_snapshot(str(a.path),env),odds.odds_runtime_status(str(a.path),env)]
    assert hashlib.sha256(a.path.read_bytes()).hexdigest()==before
    for report in reports:
        assert report["account_policy_mode"]==("NATURAL_DAILY_BALANCE_ZERO" if zero_capacity else "VERIFIED_NATURAL_CAPACITY")
        assert report["account_numeric_capacity_observation"]["state"]=="CURRENT_NUMERIC_HEADERS"
        assert report["account_numeric_capacity_observation"]["daily_limit"]==(0 if zero_capacity else 7500)
        assert report["account_subscription_observation"]["state"]=="UNKNOWN"
        assert report["account_subscription_observation"]["documentary_verified"] is False
