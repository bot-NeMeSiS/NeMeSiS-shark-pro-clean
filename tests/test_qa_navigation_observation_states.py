"""Missing evidence is neither successful navigation nor an observed product fault."""
import pytest
from engines.autonomous_product_qa_engine import detect_product_qa_issues,_regression_result_defaults
from tools.run_autonomous_product_qa import _mobile_navigation_journey
from test_qa_navigation_http_truth import recorded_click

@pytest.mark.parametrize("changes",[{"http_status":None},{"http_status":0},{"http_status":False},{"http_status":"200"},{"http_status":200.0},{"clicked":None},{"page_ready":1},{"actual_path":""}])
def test_incomplete_observation_is_not_a_confirmed_navigation_failure(changes):
    click=recorded_click(**changes)
    observed={"navigation_clicks":[click]}
    assert not [x for x in detect_product_qa_issues(observed) if x["category"]=="NAVIGATION"]
    assert _regression_result_defaults(observed)["TOPBAR_REAL_NAVIGATION"]["status"]=="NOT_RUN"
    journey=_mobile_navigation_journey([click],"mobile_390x844")
    assert journey["pass"] is None
    assert journey["actual"]=="NOT_OBSERVED"

@pytest.mark.parametrize("changes",[{"http_status":404},{"http_status":500},{"clicked":False},{"actual_path":"/wrong"}])
def test_observed_failures_stay_failures(changes):
    click=recorded_click(**changes);observed={"navigation_clicks":[click]}
    assert any(x["category"]=="NAVIGATION" for x in detect_product_qa_issues(observed))
    assert _regression_result_defaults(observed)["TOPBAR_REAL_NAVIGATION"]["status"]=="FAIL"

@pytest.mark.parametrize("status",[None,0,False,"200",200.0,600])
def test_incomplete_retests_cannot_resolve_previous_navigation_issue(tmp_path,status):
    from engines.autonomous_product_qa_engine import record_product_qa_run
    root=tmp_path/"owned-qa-memory"
    first=record_product_qa_run({"scope":"full","evidence_complete":True,"navigation_clicks":[recorded_click(http_status=404)]},storage_root=root)
    issue=next(x for x in first["issues"] if x["category"]=="NAVIGATION")
    for _ in range(2):
        result=record_product_qa_run({"scope":"full","evidence_complete":True,"navigation_clicks":[recorded_click(http_status=status)]},storage_root=root)
        preserved=next(x for x in result["open_issues"] if x["issue_id"]==issue["issue_id"])
        assert preserved["status"]=="OPEN_REAL"
        assert result["evidence_complete"] is False
        assert result["result"]!="PASS"

@pytest.mark.parametrize("statuses,expected",[([200,0],"NOT_RUN"),([404,0],"FAIL"),([200,201],"PASS"),([],"NOT_RUN")])
def test_aggregate_preserves_observed_failures_without_filling_gaps(statuses,expected):
    from engines.autonomous_product_qa_engine import navigation_result
    assert navigation_result([recorded_click(http_status=status) for status in statuses])==expected

@pytest.mark.parametrize("invalid",[None,False,1,"record"])
def test_invalid_record_does_not_disappear_beside_a_success(invalid):
    from engines.autonomous_product_qa_engine import navigation_result
    assert navigation_result([recorded_click(),invalid])=="NOT_RUN"
    assert _regression_result_defaults({"navigation_clicks":[recorded_click(),invalid]})["TOPBAR_REAL_NAVIGATION"]["status"]=="NOT_RUN"
