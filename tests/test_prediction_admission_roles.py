"""Real App/cache selection and deep runner; owned SQLite and simulated transport."""
from contextlib import closing
import sqlite3
import pytest
from engines import api_exploitation_engine as base
from datetime import datetime,timedelta,timezone
import json
from engines import api_football_live_tracker_engine as live
from engines import api_football_prediction_engine as prediction
from test_statistics_refresh_integration import statistics_db,fixture_payload,offline

def seed(path,include_live=True):
    now=datetime.now(timezone.utc)
    with closing(sqlite3.connect(path)) as conn,conn:
        conn.row_factory=sqlite3.Row
        if include_live:
            assert live._upsert_fixture(conn,fixture_payload(99001,status="1H"))==1
        item=fixture_payload(99002,status="NS")
        item["fixture"].update(date=(now+timedelta(days=1)).isoformat(),status={"short":"NS","elapsed":None})
        item["goals"]={"home":None,"away":None}
        item["teams"]["home"].update(id=30)
        item["teams"]["away"].update(id=40)
        assert live._upsert_fixture(conn,item)==1
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-99002'").fetchone())
    assert prediction.native_match(row,now)["fixture_id"]=="99002"
    return now


def transport(monkeypatch):
    calls=[]
    def get(endpoint,params=None,timeout=18):
        calls.append((endpoint,params))
        if endpoint=="status":
            return {"ok":True,"response":{"subscription":{"plan":"Pro"},"requests":{}},"quota":{}}
        if endpoint=="predictions":
            assert params=={"fixture":"99002"}
            item={"league":{"id":140,"season":datetime.now(timezone.utc).year},
                  "teams":{"home":{"id":30},"away":{"id":40}},
                  "predictions":{"winner":{"id":40},"win_or_draw":False,
                  "percent":{"home":"10%","draw":"20%","away":"70%"},"advice":"Owned synthetic forecast"}}
            raw={"get":"predictions","parameters":params,"errors":[],"response":[item]}
            return {"ok":True,"http_status":200,"response":[item],"raw":raw}
        return {"ok":True,"http_status":200,"response":[]}
    monkeypatch.setattr(base,"_api_get",get)
    return calls



@pytest.fixture
def canonical_admission(app_module):
    return base,app_module._api_football_deep_enrichment_candidates


def fake(monkeypatch,module):
    # Reuse the same simulated response as the unmodified-runner counterexample.
    calls=transport(monkeypatch)
    monkeypatch.setattr(module,"_api_get",base._api_get)
    return calls


@pytest.mark.parametrize("cap",[1,2,4,7])
def test_two_identity_roles_share_the_original_cap(statistics_db,app_module,canonical_admission,monkeypatch,cap):
    seed(statistics_db)
    module,selection=canonical_admission
    assert app_module._api_football_deep_enrichment_candidates(limit=1)==["99001"]
    candidates=selection(limit=1,with_prediction_roles=True)
    assert candidates=={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}}
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_cycle(statistics_db,fixture_ids=[v["fixture_id"] for v in candidates.values()],selection_roles=candidates,deep_limit=1,
                                           max_external_calls=cap)
    assert len(calls)==result["metrics"]["external_calls"]<=cap
    assert result["selected_fixture_ids"]==["99001"]
    assert ("predictions",{"fixture":"99002"}) in calls if cap>=2 else len(calls)==1
    assert result["metrics"]["predictions_inserted"]==int(cap>=2)
    assert "fixtures/headtohead" not in [p for p,_ in calls]
    if cap>=2:assert calls[:2]==[("status",None),("predictions",{"fixture":"99002"})]
    for endpoint,params in calls:
        if endpoint.startswith("fixtures/") or endpoint=="injuries":
            assert params["fixture"]=="99001"
    if cap==7:assert len(calls)==7


def test_existing_due_window_does_not_get_an_extra_attempt(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,selection=canonical_admission
    calls=fake(monkeypatch,module)
    roles=selection(limit=1,with_prediction_roles=True)
    args=dict(fixture_ids=[v["fixture_id"] for v in roles.values()],selection_roles=roles,deep_limit=1)
    first=module.run_api_exploitation_if_due(statistics_db,**args)
    assert first["metrics"]["predictions_inserted"]==1 and len(calls)==7
    previous=list(calls)
    second=module.run_api_exploitation_if_due(statistics_db,**args)
    assert second["status"]=="SKIPPED_NOT_DUE" and second["external_calls"]==0
    assert calls==previous


def test_foreign_forecast_role_cannot_enter_the_selected_set(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,_=canonical_admission
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_cycle(statistics_db,fixture_ids=["99001"],selection_roles={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}},deep_limit=1,
                                           max_external_calls=7)
    assert "predictions" not in [p for p,_ in calls]
    assert "fixtures/headtohead" in [p for p,_ in calls]
    assert len(calls)==result["metrics"]["external_calls"]==7


def test_current_identity_is_revalidated_before_forecast_admission(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,selection=canonical_admission
    candidates=selection(limit=1,with_prediction_roles=True)
    with sqlite3.connect(statistics_db) as conn:
        conn.execute("UPDATE matches SET home_team_id='999' WHERE id='af-99002'")
    calls=fake(monkeypatch,module)
    module.run_api_exploitation_cycle(statistics_db,fixture_ids=[v["fixture_id"] for v in candidates.values()],selection_roles=candidates,deep_limit=1,
                                     max_external_calls=7)
    assert "predictions" not in [p for p,_ in calls]


def test_single_prematch_keeps_one_candidate(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db,include_live=False)
    module,selection=canonical_admission
    candidates=selection(limit=1,with_prediction_roles=True)
    assert candidates=={"primary":{"match_id":"af-99002","fixture_id":"99002"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}}
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_if_due(statistics_db,fixture_ids=[v["fixture_id"] for v in candidates.values()],selection_roles=candidates,deep_limit=1)
    assert result["metrics"]["predictions_inserted"]==1 and len(calls)==7


def test_missing_primary_h2h_identity_does_not_add_a_call(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,_=canonical_admission
    with sqlite3.connect(statistics_db) as conn:
        conn.execute("UPDATE matches SET home_team_id=NULL WHERE id='af-99001'")
        conn.execute("UPDATE api_football_live_snapshots SET home_team_id=NULL WHERE fixture_id='99001'")
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_cycle(statistics_db,fixture_ids=["99001","99002"],selection_roles={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}},deep_limit=1,
                                           max_external_calls=7)
    assert "predictions" not in [p for p,_ in calls]
    assert "fixtures/headtohead" not in [p for p,_ in calls]
    assert len(calls)==result["metrics"]["external_calls"]==6



def test_two_upcoming_roles_cannot_reorder_the_existing_primary(statistics_db,app_module,canonical_admission,monkeypatch):
    from datetime import datetime,timedelta,timezone
    import json
    from engines import api_football_live_tracker_engine as tracker
    seed(statistics_db)
    now=datetime.now(timezone.utc)
    with sqlite3.connect(statistics_db) as conn:
        for fid,days,league in [("99001",2,140),("99002",1,999999)]:
            raw=json.loads(conn.execute("SELECT raw_json FROM matches WHERE external_id=?",(fid,)).fetchone()[0])
            raw["fixture"].update(date=(now+timedelta(days=days)).isoformat(),status={"short":"NS","elapsed":None})
            raw["goals"]={"home":None,"away":None}
            raw["league"].update(id=league,name="LaLiga" if league==140 else "Owned QA League")
            if fid=="99001":raw["teams"]["home"]["id"]=None
            conn.row_factory=sqlite3.Row;tracker._upsert_fixture(conn,raw)
        # The producer preserves old known IDs when a later payload omits them.
        # Model the inherited genuinely incomplete primary in this owned fixture.
        conn.execute("UPDATE matches SET home_team_id=NULL WHERE id='af-99001'")
        conn.execute("UPDATE api_football_live_snapshots SET home_team_id=NULL WHERE fixture_id='99001'")
    assert app_module._api_football_deep_enrichment_candidates(limit=1)==["99001"]
    module,selection=canonical_admission
    candidates=selection(limit=1,with_prediction_roles=True)
    assert candidates=={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}}
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_if_due(statistics_db,fixture_ids=[v["fixture_id"] for v in candidates.values()],selection_roles=candidates,deep_limit=1)
    assert result["selected_fixture_ids"]==["99001"],result["selected_fixture_ids"]
    assert "predictions" not in [p for p,_ in calls]
    assert "fixtures/headtohead" not in [p for p,_ in calls]
    assert ("fixtures/lineups",{"fixture":"99001"}) in calls
    assert len(calls)==6


def test_explicit_forecast_survives_more_than_forty_other_rows(statistics_db,app_module,canonical_admission,monkeypatch):
    from datetime import datetime,timedelta,timezone
    import json
    from engines import api_football_live_tracker_engine as tracker
    from test_statistics_refresh_integration import fixture_payload
    now=datetime.now(timezone.utc)
    monkeypatch.setattr(tracker,"_now_iso",lambda:(now-timedelta(seconds=180)).isoformat())
    seed(statistics_db)
    with sqlite3.connect(statistics_db) as conn:
        conn.row_factory=sqlite3.Row
        primary=json.loads(conn.execute("SELECT raw_json FROM matches WHERE id='af-99001'").fetchone()[0])
        for fid in range(99100,99145):
            raw=fixture_payload(fid,status="NS")
            raw["fixture"].update(date=(now+timedelta(days=2)).isoformat(),status={"short":"NS"})
            raw["league"].update(id=999999,name="Owned QA League",coverage={"predictions":False})
            monkeypatch.setattr(tracker,"_now_iso",lambda fid=fid:(now-timedelta(seconds=60)+timedelta(milliseconds=fid-99100)).isoformat())
            tracker._upsert_fixture(conn,raw)
        monkeypatch.setattr(tracker,"_now_iso",lambda:now.isoformat())
        tracker._upsert_fixture(conn,primary)
    module,selection=canonical_admission
    candidates=selection(limit=1,with_prediction_roles=True)
    assert candidates=={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}}
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_if_due(statistics_db,fixture_ids=[v["fixture_id"] for v in candidates.values()],selection_roles=candidates,deep_limit=1)
    assert result["selected_fixture_ids"]==["99001"]
    assert ("predictions",{"fixture":"99002"}) in calls,calls
    assert result["metrics"]["predictions_inserted"]==1
    assert len(calls)==7


def test_due_forecast_receipt_does_not_backfill_h2h(statistics_db,canonical_admission,monkeypatch):
    from engines import api_football_prediction_engine as prediction
    from datetime import datetime,timezone
    seed(statistics_db)
    module,selection=canonical_admission
    candidates=selection(limit=1,with_prediction_roles=True)
    calls=fake(monkeypatch,module)
    module.ensure_api_exploitation_schema(statistics_db)
    with closing(sqlite3.connect(statistics_db)) as conn:
        conn.row_factory=sqlite3.Row
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-99002'").fetchone())
        assert prediction.sync_prediction(conn,row,module._api_get,datetime.now(timezone.utc))[0]==1
        conn.commit()
    calls.clear()
    result=module.run_api_exploitation_cycle(statistics_db,selection_roles=candidates,
        fixture_ids=[v["fixture_id"] for v in candidates.values()],deep_limit=1,max_external_calls=7)
    assert len(calls)==result["metrics"]["external_calls"]==6
    assert "predictions" not in [p for p,_ in calls]
    assert "fixtures/headtohead" not in [p for p,_ in calls]
    assert result["capabilities"]["predictions"]["reason"]=="not_due_or_leased"


def test_missing_bound_primary_defers_without_replacing_it(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,selection=canonical_admission
    candidates=selection(limit=1,with_prediction_roles=True)
    with sqlite3.connect(statistics_db) as conn:conn.execute("DELETE FROM matches WHERE id='af-99001'")
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_if_due(statistics_db,selection_roles=candidates,
        fixture_ids=[v["fixture_id"] for v in candidates.values()],deep_limit=1)
    assert result["status"]=="SKIPPED_NO_API_FOOTBALL_FIXTURE"
    assert result["external_calls"]==0 and calls==[]


@pytest.mark.parametrize("exhausted",[False,True])
def test_full_app_sports_hook_carries_bound_roles_only(statistics_db,app_module,canonical_admission,monkeypatch,exhausted):
    from engines.cron_request_budget import CronRequestBudget
    seed(statistics_db)
    module,_=canonical_admission
    calls=fake(monkeypatch,module)
    original_safe=app_module._safe_sports_sync_call
    seen=[]
    def stage(label,callback,*args,**kwargs):
        if label=="api_football_deep_enrichment":
            seen.append(kwargs)
            return original_safe(label,callback,*args,**kwargs)
        return {"ok":True,"status":"OWNED_OTHER_STAGE","processed":0,"external_calls":0}
    monkeypatch.setattr(app_module,"_safe_sports_sync_call",stage)
    with CronRequestBudget(0 if exhausted else 16):
        result=app_module.run_sports_sync_cycle(include_odds=False)
    assert seen and seen[0]["deep_limit"]==1
    if exhausted:
        assert seen[0]["selection_roles"]=={} and calls==[]
        assert result["deep_enrichment"]["status"]=="TIME_BUDGET"
    else:
        assert seen[0]["selection_roles"]=={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":{"match_id":"af-99002","fixture_id":"99002"}}
        assert result["deep_fixture_ids"]==["99001"]
        assert result["deep_enrichment"]["metrics"]["predictions_inserted"]==1
        assert len(calls)==result["deep_external_calls"]==7


def test_failed_cache_selection_is_typed_and_does_not_expand_scope(statistics_db,app_module,monkeypatch):
    def unavailable(*a,**k):raise sqlite3.OperationalError("owned read unavailable")
    monkeypatch.setattr(app_module,"rows",unavailable)
    select=app_module._api_football_deep_enrichment_candidates
    assert select(limit=1,with_prediction_roles=True)=={}
    assert select(limit=1)==[]


def test_malformed_forecast_role_never_replaces_primary(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,_=canonical_admission
    calls=fake(monkeypatch,module)
    result=module.run_api_exploitation_cycle(statistics_db,selection_roles={"primary":{"match_id":"af-99001","fixture_id":"99001"},"forecast":"invalid"},
        fixture_ids=["99001","99002"],deep_limit=1,max_external_calls=7)
    assert result["selected_fixture_ids"]==["99001"]
    assert "predictions" not in [p for p,_ in calls]
    assert ("fixtures/lineups",{"fixture":"99001"}) in calls
    assert len(calls)==7


def test_same_ceiling_is_not_claimed_to_mean_identical_actual_consumption(statistics_db,canonical_admission,monkeypatch):
    seed(statistics_db)
    module,selection=canonical_admission
    roles=selection(limit=1,with_prediction_roles=True)
    old_calls=transport(monkeypatch)
    ordinary=base._api_get
    def h2h_pre_network_deferred(endpoint,params=None,timeout=18):
        if endpoint=="fixtures/headtohead":
            return {"ok":False,"response":[],"external_calls":0,"reason_code":"LOCAL_ACCOUNT_TIME_BUDGET"}
        return ordinary(endpoint,params,timeout)
    monkeypatch.setattr(base,"_api_get",h2h_pre_network_deferred)
    old=base.run_api_exploitation_cycle(statistics_db,fixture_ids=["99001"],deep_limit=1,max_external_calls=7)
    assert old["metrics"]["external_calls"]==len(old_calls)==6
    new_calls=fake(monkeypatch,module)
    new=module.run_api_exploitation_cycle(statistics_db,selection_roles=roles,
        fixture_ids=[v["fixture_id"] for v in roles.values()],deep_limit=1,max_external_calls=7)
    assert new["metrics"]["external_calls"]==len(new_calls)==7
    # A simulated H2H-specific pre-network deferral is not a productive policy
    # claim. It proves that a seven-call ceiling alone cannot imply equal use.



def _next_owned_forecast(path, now):
    item=fixture_payload(99003,status="NS")
    item["fixture"].update(date=(now+timedelta(hours=2)).isoformat(),status={"short":"NS","elapsed":None})
    item["goals"]={"home":None,"away":None}
    item["teams"]["home"].update(id=50)
    item["teams"]["away"].update(id=60)
    item["league"].update(id=99991,name="Owned secondary competition")
    with closing(sqlite3.connect(path)) as conn,conn:
        conn.row_factory=sqlite3.Row
        assert live._upsert_fixture(conn,item)==1
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-99003'").fetchone())
    assert prediction.native_match(row,now)["fixture_id"]=="99003"
    return row


def _next_owned_transport(monkeypatch):
    calls=transport(monkeypatch)
    original=base._api_get
    def get(endpoint,params=None,timeout=18):
        if endpoint!="predictions" or params!={"fixture":"99003"}:
            return original(endpoint,params,timeout)
        calls.append((endpoint,params))
        item={"league":{"id":99991,"season":datetime.now(timezone.utc).year},
              "teams":{"home":{"id":50},"away":{"id":60}},
              "predictions":{"winner":{"id":60},"win_or_draw":False,
              "percent":{"home":"20%","draw":"30%","away":"50%"},"advice":"Owned second forecast"}}
        return {"ok":True,"http_status":200,"response":[item],
                "raw":{"get":"predictions","parameters":params,"errors":[],"response":[item]}}
    monkeypatch.setattr(base,"_api_get",get)
    return calls


def test_a_different_due_forecast_does_not_inherit_the_detail_window(statistics_db,app_module,monkeypatch):
    now=seed(statistics_db)
    calls=_next_owned_transport(monkeypatch)
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    first=base.run_api_exploitation_if_due(statistics_db,refresh_hours=24,
        fixture_ids=["99001","99002"],selection_roles=roles,deep_limit=1)
    assert first["metrics"]["predictions_inserted"]==1 and len(calls)==7
    _next_owned_forecast(statistics_db,now)
    with sqlite3.connect(statistics_db) as conn:
        detail_before=conn.execute("SELECT id,finished_at,status FROM api_exploitation_runs ORDER BY id").fetchall()
        picks_before=conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0]
    second=base.run_api_exploitation_if_due(statistics_db,refresh_hours=24,
        fixture_ids=["99001","99003"],selection_roles={"primary":roles["primary"],
            "forecast":{"match_id":"af-99003","fixture_id":"99003"}},deep_limit=1)
    assert second.get("metrics",{}).get("predictions_inserted")==1
    assert second["metrics"]["external_calls"]==2 and len(calls)==9
    assert calls[-2:]==[("status",None),("predictions",{"fixture":"99003"})]
    assert second["selected_fixture_ids"]==[]  # no new detail sample
    assert len(prediction.read_predictions(statistics_db,match_id="af-99003",now=now+timedelta(seconds=10)))==1
    with sqlite3.connect(statistics_db) as conn:
        assert conn.execute("SELECT id,finished_at,status FROM api_exploitation_runs ORDER BY id").fetchall()==detail_before
        assert conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0]==picks_before


def test_forecast_selection_rotates_past_a_not_due_higher_ranked_subject(statistics_db,app_module,monkeypatch):
    now=seed(statistics_db)
    calls=_next_owned_transport(monkeypatch)
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert roles["forecast"]["fixture_id"]=="99002"
    base.run_api_exploitation_if_due(statistics_db,refresh_hours=24,
        fixture_ids=["99001","99002"],selection_roles=roles,deep_limit=1)
    assert len(calls)==7
    _next_owned_forecast(statistics_db,now)
    selected=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    assert selected["primary"]==roles["primary"]
    assert selected["forecast"]=={"match_id":"af-99003","fixture_id":"99003"}
    assert len(calls)==7  # selecting cache subjects never calls the provider



def test_forecast_error_cannot_fall_through_to_an_extra_detail_round(statistics_db,app_module,monkeypatch):
    now=seed(statistics_db)
    calls=_next_owned_transport(monkeypatch)
    roles=app_module._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    base.run_api_exploitation_if_due(statistics_db,refresh_hours=24,
        fixture_ids=["99001","99002"],selection_roles=roles,deep_limit=1)
    assert len(calls)==7
    _next_owned_forecast(statistics_db,now)
    def fail(*args,**kwargs):
        raise ValueError("Owned synthetic prediction failure")
    monkeypatch.setattr(prediction,"sync_prediction",fail)
    with pytest.raises(ValueError,match="Owned synthetic prediction failure"):
        base.run_api_exploitation_if_due(statistics_db,refresh_hours=24,
            fixture_ids=["99001","99003"],selection_roles={"primary":roles["primary"],
                "forecast":{"match_id":"af-99003","fixture_id":"99003"}},deep_limit=1)
    assert calls[-1:]==[("status",None)] and len(calls)==8
    with sqlite3.connect(statistics_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM api_exploitation_runs").fetchone()[0]==1



def _forecast_only_setup(path, app, monkeypatch):
    now=seed(path)
    calls=_next_owned_transport(monkeypatch)
    roles=app._api_football_deep_enrichment_candidates(limit=1,with_prediction_roles=True)
    base.run_api_exploitation_if_due(path,refresh_hours=24,
        fixture_ids=["99001","99002"],selection_roles=roles,deep_limit=1)
    assert len(calls)==7
    row=_next_owned_forecast(path,now)
    args=dict(refresh_hours=24,fixture_ids=["99001","99003"],selection_roles={"primary":roles["primary"],
        "forecast":{"match_id":"af-99003","fixture_id":"99003"}},deep_limit=1)
    return now,calls,row,args


def test_forecast_only_preserves_lease_and_has_no_status_backfill(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    lease=(now+timedelta(seconds=90)).isoformat()
    with sqlite3.connect(statistics_db) as conn:
        conn.execute("INSERT INTO api_football_prediction_receipts(fixture_id,match_id,identity_json,lease_token,lease_until) VALUES(?,?,?,?,?)",
                     ("99003","af-99003","{}","owned-existing-lease",lease))
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["status"]=="SKIPPED_NOT_DUE" and result["external_calls"]==0 and len(calls)==7
    with sqlite3.connect(statistics_db) as conn:
        assert conn.execute("SELECT lease_token,lease_until FROM api_football_prediction_receipts WHERE fixture_id='99003'").fetchone()==("owned-existing-lease",lease)


def test_forecast_only_shared_budget_defers_before_account_transport(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    from engines import api_usage_guard_engine as usage
    with sqlite3.connect(statistics_db) as conn:
        conn.execute("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,created_at) VALUES(?,?,?,?,?,?,?)",
            ("api_football",now.astimezone(usage.TZ).date().isoformat(),"owned-filled-budget",100000,100000,"ALLOWED",now.isoformat()))
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["status"]=="SKIPPED_QUOTA_GUARD" and result["external_calls"]==0
    assert result["capabilities"]["predictions"]["reason"]=="shared_budget" and len(calls)==7


def test_forecast_only_revalidates_current_identity_after_account_io(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def mutate(endpoint,params=None,timeout=18):
        response=original(endpoint,params,timeout)
        if endpoint=="status":
            with sqlite3.connect(statistics_db) as conn:
                conn.execute("UPDATE matches SET home_team_id='999' WHERE id='af-99003'")
        return response
    monkeypatch.setattr(base,"_api_get",mutate)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["external_calls"]==1 and result["metrics"]["predictions_inserted"]==0
    assert result["capabilities"]["predictions"]["reason"]=="unverified_prematch_identity"
    assert len(calls)==8 and calls[-1]==("status",None)


def test_forecast_only_no_data_is_not_available_and_is_not_retried(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def no_data(endpoint,params=None,timeout=18):
        response=original(endpoint,params,timeout)
        if endpoint=="predictions" and params=={"fixture":"99003"}:
            response["response"]=[];response["raw"]["response"]=[]
        return response
    monkeypatch.setattr(base,"_api_get",no_data)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["external_calls"]==2 and result["metrics"]["predictions_inserted"]==0
    assert result["capabilities"]["predictions"]["state"]=="NO_DATA"
    assert prediction.read_predictions(statistics_db,match_id="af-99003",now=now+timedelta(seconds=10))==[]
    again=base.run_api_exploitation_if_due(statistics_db,**args)
    assert again["status"]=="SKIPPED_NOT_DUE" and again["external_calls"]==0 and len(calls)==9


def test_forecast_scheduler_hint_is_readonly_bounded_and_keeps_original_objects(statistics_db,app_module,monkeypatch,tmp_path):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    before=open(statistics_db,"rb").read()
    assert prediction.due_prediction_rows(statistics_db,[row],now=now)==[row]
    assert prediction.due_prediction_rows(statistics_db,[row],now=now)[0] is row
    assert open(statistics_db,"rb").read()==before
    assert prediction.due_prediction_rows(statistics_db,[row]*161,now=now)==[]
    missing=tmp_path/"never-created.sqlite"
    assert prediction.due_prediction_rows(missing,[row],now=now)==[] and not missing.exists()
    from engines.cron_request_budget import CronRequestBudget
    with CronRequestBudget(seconds=0):
        assert prediction.due_prediction_rows(statistics_db,[row],now=now)==[]
    assert len(calls)==7



@pytest.mark.parametrize("deep_limit",[0,-1,None,"1"])
def test_forecast_only_requires_the_explicit_existing_detail_slot(statistics_db,app_module,monkeypatch,deep_limit):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    args["deep_limit"]=deep_limit
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["status"]=="SKIPPED_NOT_DUE" and result["external_calls"]==0 and len(calls)==7


@pytest.mark.parametrize("mutate",["missing_primary","foreign_forecast"])
def test_forecast_only_does_not_promote_or_import_an_unbound_subject(statistics_db,app_module,monkeypatch,mutate):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    if mutate=="missing_primary":
        with sqlite3.connect(statistics_db) as conn:
            conn.execute("DELETE FROM matches WHERE id='af-99001'")
    else:
        args["fixture_ids"]=["99001"]
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["status"]=="SKIPPED_NOT_DUE" and result["external_calls"]==0 and len(calls)==7



def test_forecast_only_storage_cap_is_not_a_provider_or_quota_failure(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    with sqlite3.connect(statistics_db) as conn:
        count=conn.execute("SELECT COUNT(*) FROM api_football_prediction_receipts").fetchone()[0]
        conn.executemany("INSERT INTO api_football_prediction_receipts(fixture_id,match_id,identity_json) VALUES(?,?,?)",
            ((str(100000+i),"af-"+str(100000+i),"{}") for i in range(prediction.MAX_ROWS-count)))
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["status"]=="SKIPPED_NOT_DUE" and result["external_calls"]==0
    assert result["capabilities"]["predictions"]["reason"]=="store_capacity" and len(calls)==7
    with sqlite3.connect(statistics_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM api_football_prediction_receipts").fetchone()[0]==prediction.MAX_ROWS



@pytest.mark.parametrize("earlier_seconds",[0,8])
def test_natural_forecasts_cannot_displace_the_existing_price_refresh(statistics_db,app_module,monkeypatch,earlier_seconds):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    from engines.cron_request_budget import CronRequestBudget,request_timeout
    ticks=[0.0];order=[]
    real_transport=base._api_get
    def timed_transport(endpoint,params=None,timeout=18):
        request_timeout(4)
        order.append(endpoint)
        ticks[0]+=4
        return real_transport(endpoint,params,timeout)
    monkeypatch.setattr(base,"_api_get",timed_transport)
    def owned_price_refresh(*args,**kwargs):
        request_timeout(4)
        order.append("existing_price_refresh")
        ticks[0]+=4
        return {"ok":True,"status":"OWNED_PRICE_REFRESH_EXECUTED","external_calls":1}
    monkeypatch.setattr(app_module,"refresh_api_football_odds_if_due",owned_price_refresh)
    original_safe=app_module._safe_sports_sync_call
    def stage(label,callback,*args,**kwargs):
        if label in {"api_football_deep_enrichment","api_football_odds"}:
            return original_safe(label,callback,*args,**kwargs)
        if label in {"api_football_match_window","api_football_statistics"}:
            ticks[0]+=earlier_seconds/2
        return {"ok":True,"status":"OWNED_OTHER_STAGE","processed":0,"external_calls":0}
    monkeypatch.setattr(app_module,"_safe_sports_sync_call",stage)
    with CronRequestBudget(16,clock=lambda:ticks[0]):
        result=app_module.run_sports_sync_cycle(include_odds=True)
    assert order[0]=="existing_price_refresh"
    if earlier_seconds:
        assert order==["existing_price_refresh","status"]
        assert result["deep_enrichment"]["status"]=="TIME_BUDGET"
        assert result["deep_external_calls"]==1 and len(calls)==8
    else:
        assert order==["existing_price_refresh","status","predictions"]
        assert result["deep_enrichment"]["metrics"]["predictions_inserted"]==1
        assert result["deep_external_calls"]==2 and len(calls)==9
    assert ticks[0]<=16



def _natural_forecast_pipeline_receipt(app, result, now, history=None):
    from tools.render_cron_master_tick import sanitized_sports_pipeline
    stamp=now.isoformat()
    run={"ok":True,"status":"OK","deep_enrichment":result,"finished_at":stamp}
    diagnostics=app._build_sports_pipeline_diagnostics(run,history or {})
    compact=app._cron_compact_payload("sports_sync",{"ok":True,"sports_pipeline":diagnostics},stamp,stamp)
    return sanitized_sports_pipeline(compact,"owned-secret-canary")


@pytest.mark.parametrize("observation",["account","forecast"])
def test_natural_forecast_receipt_preserves_observed_success(statistics_db,app_module,monkeypatch,observation):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["metrics"]["predictions_inserted"]==1 and len(calls)==9
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    if observation=="account":
        assert receipt["provider_access"]["state"]=="AUTHENTICATED"
        assert receipt["provider_access"]["authenticated"] is True
    else:
        item=receipt["coverage"]["capabilities"]["predictions"]
        assert item["received"]==1 and item["persisted"]==1
        assert item["state"]=="RECEIVED"
    assert "owned-secret-canary" not in str(receipt)


def test_natural_forecast_receipt_shared_deferral_is_not_failed_access(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    from engines import api_usage_guard_engine as usage
    with sqlite3.connect(statistics_db) as conn:
        conn.execute("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,created_at) VALUES(?,?,?,?,?,?,?)",
            ("api_football",now.astimezone(usage.TZ).date().isoformat(),"owned-filled-budget",100000,100000,"ALLOWED",now.isoformat()))
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["external_calls"]==0 and len(calls)==7
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    assert receipt["provider_access"]["state"]=="NOT_CHECKED"
    assert receipt["provider_access"]["authenticated"] is None


def test_natural_forecast_receipt_keeps_an_actual_failed_access(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def failed(endpoint,params=None,timeout=18):
        if endpoint=="status":
            calls.append((endpoint,params))
            return {"ok":False,"http_status":401,"external_calls":1,"response":[],"error":"owned-secret-canary"}
        return original(endpoint,params,timeout)
    monkeypatch.setattr(base,"_api_get",failed)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["external_calls"]==1 and len(calls)==8
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    assert receipt["provider_access"]["state"]=="ACCESS_FAILED"
    assert receipt["provider_access"]["authenticated"] is False
    assert "owned-secret-canary" not in str(receipt)


@pytest.mark.parametrize("cached_ok",[False,True])
def test_natural_forecast_receipt_zero_call_account_is_not_current_access(statistics_db,app_module,monkeypatch,cached_ok):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def local(endpoint,params=None,timeout=18):
        value=original(endpoint,params,timeout)
        if endpoint=="status":
            value.update(ok=cached_ok,external_calls=0,http_status=200 if cached_ok else 0)
            if not cached_ok:value["reason_code"]="LOCAL_ACCOUNT_TIME_BUDGET"
        return value
    monkeypatch.setattr(base,"_api_get",local)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    assert receipt["provider_access"]["state"]=="NOT_CHECKED"
    assert receipt["provider_access"]["authenticated"] is None
    assert result["external_calls"]==int(cached_ok)
    assert len(calls)==8+int(cached_ok)


def test_natural_forecast_receipt_empty_response_is_known_empty(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def empty(endpoint,params=None,timeout=18):
        value=original(endpoint,params,timeout)
        if endpoint=="predictions" and params=={"fixture":"99003"}:
            value["response"]=[];value["raw"]["response"]=[]
        return value
    monkeypatch.setattr(base,"_api_get",empty)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    assert result["capabilities"]["predictions"]["state"]=="NO_DATA"
    item=receipt["coverage"]["capabilities"]["predictions"]
    assert item["received"]==0 and item["persisted"]==0 and item["state"]=="NO_DATA"
    assert len(calls)==9



@pytest.mark.parametrize("count",[None,False,"0",-1,2])
def test_natural_forecast_receipt_unverified_count_is_not_current_access(statistics_db,app_module,monkeypatch,count):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    result["capabilities"]["account"]["external_calls"]=count
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    assert receipt["provider_access"]["authenticated"] is None
    assert receipt["provider_access"]["is_current"] is False
    assert len(calls)==9


def test_natural_forecast_receipt_historical_access_stays_historical(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    from engines import api_usage_guard_engine as usage
    with sqlite3.connect(statistics_db) as conn:
        conn.execute("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,created_at) VALUES(?,?,?,?,?,?,?)",
            ("api_football",now.astimezone(usage.TZ).date().isoformat(),"owned-filled-budget",100000,100000,"ALLOWED",now.isoformat()))
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    history={"latest_account":{"ok":True,"external_calls":1,"http_status":200},
             "latest_run":{"finished_at":(now-timedelta(hours=1)).isoformat()}}
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now,history)
    access=receipt["provider_access"]
    assert access["state"]=="AUTHENTICATED" and access["authenticated"] is True
    assert access["is_current"] is False and access["source"]=="LAST_PERSISTED_DEEP_SAMPLE"
    assert receipt["provider_access_freshness"]=="LAST_OBSERVED_NOT_CURRENT"
    assert result["external_calls"]==0 and len(calls)==7



@pytest.mark.parametrize("kind,expected",[("provider","PROVIDER_UNAVAILABLE"),("identity","INVALID_IDENTITY"),("response","INVALID_RESPONSE"),("no_data_object","NO_DATA"),("local","PROVIDER_UNAVAILABLE")])
def test_natural_forecast_receipt_failure_partitions(statistics_db,app_module,monkeypatch,kind,expected):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def reply(endpoint,params=None,timeout=18):
        value=original(endpoint,params,timeout)
        if endpoint=="predictions" and params=={"fixture":"99003"}:
            if kind in {"provider","local"}:
                value.update(ok=False,http_status=503 if kind=="provider" else 0,
                             external_calls=1 if kind=="provider" else 0,response=[])
                value["raw"]["response"]=[]
                if kind=="local":value["reason_code"]="LOCAL_ACCOUNT_TIME_BUDGET"
            elif kind=="identity":
                value["response"][0]["teams"]["home"]["id"]=999
            elif kind=="response":
                value["response"][0]["predictions"]["win_or_draw"]="true"
            else:
                value["response"][0]["predictions"]={}
        return value
    monkeypatch.setattr(base,"_api_get",reply)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    trace=result["capabilities"]["predictions"]
    assert trace["state"]==expected and trace["persisted"]==0
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    capability=receipt["coverage"]["capabilities"]["predictions"]
    assert capability["state"]==("NOT_REQUESTED" if kind=="local" else expected)
    assert capability["persisted"]==0
    assert receipt["provider_access"]["state"]=="AUTHENTICATED"
    assert result["external_calls"]==(1 if kind=="local" else 2) and len(calls)==9



@pytest.mark.parametrize("unknown",[None,[],"FUTURE_UNKNOWN"])
def test_natural_forecast_receipt_unknown_state_is_not_received(statistics_db,app_module,monkeypatch,unknown):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["metrics"]["predictions_inserted"]==1
    result["capabilities"]["predictions"]["state"]=unknown
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now)
    capability=receipt["coverage"]["capabilities"]["predictions"]
    assert capability["state"]=="UNKNOWN"
    assert capability["received"]==1 and capability["persisted"]==1 and len(calls)==9



def test_natural_forecast_receipt_old_failed_access_cannot_override_current_data(statistics_db,app_module,monkeypatch):
    now,calls,row,args=_forecast_only_setup(statistics_db,app_module,monkeypatch)
    original=base._api_get
    def cached(endpoint,params=None,timeout=18):
        value=original(endpoint,params,timeout)
        if endpoint=="status":value["external_calls"]=0
        return value
    monkeypatch.setattr(base,"_api_get",cached)
    result=base.run_api_exploitation_if_due(statistics_db,**args)
    assert result["metrics"]["predictions_inserted"]==1 and result["external_calls"]==1
    history={"latest_account":{"ok":False,"external_calls":1,"http_status":401},
             "latest_run":{"finished_at":(now-timedelta(hours=1)).isoformat()}}
    receipt=_natural_forecast_pipeline_receipt(app_module,result,now,history)
    assert receipt["provider_access"]["state"]=="ACCESS_FAILED"
    assert receipt["provider_access"]["is_current"] is False
    assert receipt["provider_access"]["source"]=="LAST_PERSISTED_DEEP_SAMPLE"
    assert receipt["coverage"]["source"]=="CURRENT_DEEP_RUN"
    assert receipt["coverage"]["capabilities"]["predictions"]["state"]=="RECEIVED"
    assert len(calls)==9
