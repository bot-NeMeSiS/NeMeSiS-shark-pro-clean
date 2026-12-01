"""A14 evidence lifecycle: owned QA memory only, no real CompanyOS."""
import pytest
from engines.autonomous_product_qa_engine import record_product_qa_run,load_product_qa_memory


def test_incomplete_retests_cannot_resolve_an_owned_navigation_issue(tmp_path):
    root=tmp_path/'owned';storage=root/'qa'
    failed={'scope':'full','evidence_complete':True,'navigation_clicks':[{
        'screen':'/app','viewport':'desktop','element':'owned-link','expected_path':'/calendar',
        'actual_path':'/app','clicked':False,'hit_target':False,'page_ready':True,'http_status':200}]}
    first=record_product_qa_run(failed,project_root=root,storage_root=storage,now='2026-12-01T10:00:00+01:00')
    issue_id=next(x['issue_id'] for x in first['issues'] if x['category']=='NAVIGATION')
    for minute in (1,2):
        record_product_qa_run({'scope':'full','evidence_complete':False},project_root=root,
            storage_root=storage,now=f'2026-12-01T10:0{minute}:00+01:00')
    issue=load_product_qa_memory(root,storage)['issues'][issue_id]
    assert issue['status']=='OPEN_REAL'
    assert not any(x['event'] in {'NOT_REPRODUCED','DETERMINISTIC_RETEST_PASS'} for x in issue['history'])


@pytest.mark.parametrize('provided',[None,[]])
def test_absent_or_empty_workers_do_not_claim_every_worker(tmp_path,provided):
    observation={'scope':'full','evidence_complete':False}
    if provided is not None:observation['workers_executed']=provided
    result=record_product_qa_run(observation,project_root=tmp_path/'owned',
        storage_root=tmp_path/'qa',write=False,now='2026-12-01T10:00:00+01:00')
    assert result['workers_executed']==[]


def test_explicit_worker_remains_explicit(tmp_path):
    from engines.autonomous_product_qa_engine import WORKERS
    worker=next(iter(WORKERS))
    result=record_product_qa_run({'workers_executed':[worker],'evidence_complete':False},
        project_root=tmp_path/'owned',storage_root=tmp_path/'qa',write=False,
        now='2026-12-01T10:00:00+01:00')
    assert result['workers_executed']==[worker]

@pytest.mark.parametrize('provided',[False,None,0,'true',{},['unknown'],[True],['unknown','unknown']])
def test_invalid_worker_reports_do_not_invent_execution(tmp_path,provided):
    result=record_product_qa_run({'workers_executed':provided,'evidence_complete':False},
        project_root=tmp_path/'owned',storage_root=tmp_path/'qa',write=False,
        now='2026-12-01T10:00:00+01:00')
    assert result['workers_executed']==[]


def test_explicit_workers_are_known_and_counted_once(tmp_path):
    from engines.autonomous_product_qa_engine import WORKERS
    worker=next(iter(WORKERS))
    result=record_product_qa_run({'workers_executed':[worker,'unknown',worker],
        'evidence_complete':False},project_root=tmp_path/'owned',
        storage_root=tmp_path/'qa',write=False,now='2026-12-01T10:00:00+01:00')
    assert result['workers_executed']==[worker]


@pytest.mark.parametrize('value',[None,0,'false','true',1])
def test_coverage_requires_explicit_boolean_evidence(tmp_path,value):
    result=record_product_qa_run({'evidence_complete':value},project_root=tmp_path/'owned',
        storage_root=tmp_path/'qa',write=False,now='2026-12-01T10:00:00+01:00')
    assert result['evidence_complete'] is False
    assert result['result']!='PASS'

@pytest.mark.parametrize('other_context',[{'screen':'/other'},{'viewport':'mobile_390x844'}])
def test_a_complete_check_of_another_context_cannot_close_navigation(tmp_path,other_context):
    root=tmp_path/'owned';storage=root/'qa'
    click={'screen':'/app','viewport':'desktop','element':'owned-link','expected_path':'/calendar',
        'actual_path':'/app','clicked':False,'hit_target':False,'page_ready':True,'http_status':200}
    first=record_product_qa_run({'scope':'full','evidence_complete':True,'navigation_clicks':[click]},
        project_root=root,storage_root=storage,now='2026-12-01T10:00:00+01:00')
    issue_id=next(x['issue_id'] for x in first['issues'] if x['category']=='NAVIGATION')
    other={**click,'actual_path':'/calendar','clicked':True,'hit_target':True,**other_context}
    for minute in (1,2):
        record_product_qa_run({'scope':'full','evidence_complete':True,'navigation_clicks':[other]},
            project_root=root,storage_root=storage,now=f'2026-12-01T10:0{minute}:00+01:00')
    assert load_product_qa_memory(root,storage)['issues'][issue_id]['status']=='OPEN_REAL'

@pytest.mark.parametrize("category,failed,other",[
    ("SPORTS_TRUTH",{"sports_truth":{"screen":"/app","confirmed_live_count":0,"displayed_live_count":2,"ft_rendered_live":0}}, {"sports_truth":{"screen":"/other","confirmed_live_count":0,"displayed_live_count":0,"ft_rendered_live":0}}),
    ("CLIENT_COPY",{"client_copy":{"screen":"/app","viewport":"desktop","visible_text":"Provider cache hit"}}, {"client_copy":{"screen":"/other","viewport":"desktop","visible_text":"Partidos disponibles"}}),
    ("MOBILE_LAYOUT",{"mobile":{"screen":"/app","viewport":"mobile_390x844","overflow":True}},{}),
    ("SECURITY",{"security":{"client_admin_separation":"FAIL","viewport":"desktop"}},{}),
])
def test_other_or_absent_domain_observation_cannot_resolve_an_issue(tmp_path,category,failed,other):
    root=tmp_path/"owned";storage=tmp_path/"qa"
    first=record_product_qa_run({"scope":"full","evidence_complete":True,**failed},project_root=root,storage_root=storage)
    issue_id=next(x["issue_id"] for x in first["issues"] if x["category"]==category)
    for i in range(2):
        record_product_qa_run({"scope":"full","evidence_complete":True,**other},project_root=root,storage_root=storage)
    issue=load_product_qa_memory(root,storage)["issues"][issue_id]
    assert issue["status"]=="OPEN_REAL"
    assert not any(x["event"]=="NOT_REPRODUCED" for x in issue["history"])


def test_same_navigation_label_with_a_different_target_is_not_a_retest(tmp_path):
    root=tmp_path/"owned";storage=tmp_path/"qa"
    click={"screen":"/app","viewport":"desktop","element":"owned-link","expected_path":"/calendar","actual_path":"/app","clicked":False,"hit_target":False,"page_ready":True,"http_status":200}
    first=record_product_qa_run({"scope":"full","evidence_complete":True,"navigation_clicks":[click]},project_root=root,storage_root=storage)
    issue_id=next(x["issue_id"] for x in first["issues"] if x["category"]=="NAVIGATION")
    changed={**click,"expected_path":"/results","actual_path":"/results","clicked":True,"hit_target":True}
    for i in range(2):record_product_qa_run({"scope":"full","evidence_complete":True,"navigation_clicks":[changed]},project_root=root,storage_root=storage)
    assert load_product_qa_memory(root,storage)["issues"][issue_id]["status"]=="OPEN_REAL"

@pytest.mark.parametrize("category,field,failed,clean",[
    ("SPORTS_TRUTH","sports_truth",{"screen":"/app","confirmed_live_count":0,"displayed_live_count":2,"ft_rendered_live":0},{"screen":"/app","confirmed_live_count":0,"displayed_live_count":0,"ft_rendered_live":0}),
    ("CLIENT_COPY","client_copy",{"screen":"/app","viewport":"desktop","visible_text":"Provider cache hit"},{"screen":"/app","viewport":"desktop","visible_text":"Partidos disponibles"}),
    ("MOBILE_LAYOUT","mobile",{"screen":"/app","viewport":"mobile_390x844","overflow":True},{"screen":"/app","viewport":"mobile_390x844","overflow":False}),
])
def test_two_admitted_positive_retests_of_the_same_context_still_resolve(tmp_path,category,field,failed,clean):
    root=tmp_path/"owned";storage=tmp_path/"qa"
    first=record_product_qa_run({"scope":"full","evidence_complete":True,field:failed},project_root=root,storage_root=storage)
    issue_id=next(x["issue_id"] for x in first["issues"] if x["category"]==category)
    for i in range(2):record_product_qa_run({"scope":"full","evidence_complete":True,field:clean},project_root=root,storage_root=storage)
    assert load_product_qa_memory(root,storage)["issues"][issue_id]["status"]=="RESOLVED"

@pytest.mark.parametrize("value",[None,False,0,"0"])
def test_unknown_overflow_does_not_replace_an_observed_clean_mobile_check(tmp_path,value):
    root=tmp_path/"owned";storage=tmp_path/"qa"
    mobile={"screen":"/app","viewport":"mobile_390x844","overflow":True}
    first=record_product_qa_run({"scope":"full","evidence_complete":True,"mobile":mobile},project_root=root,storage_root=storage)
    issue_id=next(x["issue_id"] for x in first["issues"] if x["category"]=="MOBILE_LAYOUT")
    # False is the explicit positive control; None, integer0 and text0 are unknown.
    for i in range(2):record_product_qa_run({"scope":"full","evidence_complete":True,"mobile":{**mobile,"overflow":value}},project_root=root,storage_root=storage)
    assert load_product_qa_memory(root,storage)["issues"][issue_id]["status"]==("RESOLVED" if value is False else "OPEN_REAL")
