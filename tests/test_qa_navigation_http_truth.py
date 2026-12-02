"""Observed exact-navigation status must agree across QA consumers."""
import pytest
from engines.autonomous_product_qa_engine import detect_product_qa_issues, _regression_result_defaults, navigation_click_succeeded, navigation_click_result
from tools.run_autonomous_product_qa import _mobile_navigation_journey


def recorded_click(**changes):
    return {'screen':'/app','viewport':'mobile_390x844','element':'Owned route',
        'expected_path':'/calendar','actual_path':'/calendar','clicked':True,
        'hit_target':True,'page_ready':True,'http_status':200,**changes}


def assert_consumers(click,success):
    observation={'navigation_clicks':[click]}
    assert navigation_click_succeeded(click) is success
    verdict=navigation_click_result(click)
    assert bool([item for item in detect_product_qa_issues(observation) if item['category']=='NAVIGATION']) is (verdict=='FAIL')
    defaults=_regression_result_defaults(observation)
    assert defaults['TOPBAR_REAL_NAVIGATION']['status']==verdict
    assert defaults['MOBILE_BOTTOM_NAV']['status']==verdict
    assert _mobile_navigation_journey([click],'mobile_390x844')['pass'] is (None if verdict=='NOT_RUN' else success)


@pytest.mark.parametrize('status',[None,0,False,True,'200',200.0,199,200,201,204,299,300,401,403,404,429,500])
def test_only_observed_integer_success_statuses_pass(status):
    assert_consumers(recorded_click(http_status=status),type(status) is int and 200<=status<300)


@pytest.mark.parametrize('changes',[
    {'clicked':False},{'hit_target':False},{'page_ready':False},
    {'clicked':1},{'hit_target':1},{'page_ready':1},
    {'actual_path':'/calendar/unexpected'},{'expected_path':''},{'actual_path':''},
])
def test_success_status_does_not_replace_exact_click_evidence(changes):
    assert_consumers(recorded_click(**changes),False)


@pytest.mark.parametrize('field',['http_status','clicked','hit_target','page_ready'])
def test_absent_evidence_cannot_be_filled_with_success(field):
    click=recorded_click();click.pop(field)
    assert_consumers(click,False)
