"""Real isolated Admin routes/readers/templates; all records and screenshots are owned QA."""
import html
import json
import mimetypes
import re
import secrets
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from werkzeug.security import generate_password_hash
from test_app_navigation_browser import browser

_loaded=sys.modules.get("app")
pytestmark=pytest.mark.skipif(not (_loaded and _loaded.local_safe_mode_enabled()),reason="Requires original isolated LOCAL SAFE supervisor")


def kpi(body,label):
    for article in re.findall(r'<article class="v933-kpi[^>]*>(.*?)</article>',body,re.S):
        text=html.unescape(re.sub('<[^>]+>',' ',article))
        if label in text:
            return html.unescape(re.search(r'<strong>(.*?)</strong>',article,re.S).group(1)).strip()
    raise AssertionError('KPI missing: '+label)


@pytest.fixture
def probe(app_module,tmp_path,monkeypatch):
    a=app_module
    assert a.local_safe_mode_enabled()
    assert tmp_path.resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    db=tmp_path/'owned-admin.sqlite'
    monkeypatch.setattr(a,'DB_PATH',str(db))
    monkeypatch.setattr(a,'_SEEDED_DB_PATH',None)
    monkeypatch.setattr(a,'_SEEDING_DB_PATH',None)
    monkeypatch.setattr(a,'APP_INITIALIZED',False)
    monkeypatch.setitem(a.app.config,'TESTING',False)
    a.seed_core()
    root=tmp_path/'owned-runtime';root.mkdir()
    monkeypatch.setattr(a,'BASE_DIR',root)
    monkeypatch.setattr(a,'__file__',str(root/'app.py'))
    runtime=root/'data/runtime/autonomous_company_sentinel';runtime.mkdir(parents=True)
    (root/'data/runtime/v933_reference_parity.json').write_text(json.dumps({'browser_screenshots':991}),encoding='utf-8')
    (runtime/'visual_fix_queue.json').write_text(json.dumps({'items':[]}),encoding='utf-8')
    (runtime/'browser_qa_status.json').write_text('{}',encoding='utf-8')
    for name in ('desktop','mobile'):(root/'reports/browser_qa_render'/name).mkdir(parents=True)
    users={};password=secrets.token_urlsafe(24)
    with sqlite3.connect(db) as conn:
        for role in ['ADMIN','FREE','PRO','ELITE']:
            ident='qa-admin-view-'+role.lower()+'-'+secrets.token_hex(4)
            users[role]=ident
            conn.execute("""INSERT INTO users(id,name,username,email,password_hash,role,membership,membership_source,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",(ident,'Owned '+role,ident,ident+'@example.invalid',generate_password_hash(password),role,role,'admin_manual','2026-01-01T00:00:00Z'))
    def login(role):
        c=a.app.test_client()
        if role=='ANONYMOUS':return c
        path='/admin-login' if role=='ADMIN' else '/login'
        assert c.get(path,base_url='http://127.0.0.1').status_code==200
        with c.session_transaction(base_url='http://127.0.0.1') as session: token=session['csrf_token']
        fields={'password':password,'csrf_token':token}
        fields['login' if role=='ADMIN' else 'email']=users[role] if role=='ADMIN' else users[role]+'@example.invalid'
        response=c.post(path,base_url='http://127.0.0.1',data=fields)
        assert response.status_code in (302,303)
        with c.session_transaction(base_url='http://127.0.0.1') as session: assert session.get('user_id')==users[role] and session.get('auth_session_id')
        return c
    return {'a':a,'root':root,'runtime':runtime,'login':login,'db':db}


def get(probe,role='ADMIN'):
    response=probe['login'](role).get('/admin/automation-workforce',base_url='http://127.0.0.1')
    return response,response.get_data(as_text=True)


def test_real_admin_does_not_borrow_reference_screenshots_for_empty_queue(probe):
    response,body=get(probe)
    assert response.status_code==200
    assert kpi(body,'Cola visual')=='0'
    assert kpi(body,'Browser QA')!='991'
    assert '991 capturas' not in body
    assert re.search(r'<small>0 archivos registrados</small>',body)
    assert 'Pertenencia y fecha por comprobar' in body


@pytest.mark.parametrize('role',['ANONYMOUS','FREE','PRO','ELITE'])
def test_real_non_admin_cannot_read_workforce_evidence(probe,role):
    response,body=get(probe,role)
    assert response.status_code in (302,303,401,403)
    assert '991' not in body and 'Cola visual' not in body


@pytest.mark.parametrize('bad',[None,True,False,-1,'0',0.0,{},[]])
def test_single_projection_rejects_unknown_or_non_integer_counts(bad):
    from engines.automation_orchestrator_engine import workforce_visual_evidence_view
    record={'v921_visual_queue_total':bad,'v921_visual_queue_blocked':0,'v921_visual_queue_ready':0,'v921_valid_screenshots_count':0,'v921_count_availability':{'queue':True,'screenshots':True}}
    result=workforce_visual_evidence_view(record)
    assert result['queue_total'] is None
    assert result['state']=='UNKNOWN'
    assert result['cohort_verified'] is False


@pytest.mark.parametrize('values,state',[
    ((0,0,0,0),'RECORDED'),((4,2,1,1),'RECORDED'),
    ((0,1,0,1),'INCONSISTENT'),((1,0,2,2),'INCONSISTENT'),
    ((3,2,2,2),'INCONSISTENT'),((2,0,1,0),'INCONSISTENT'),
])
def test_projection_keeps_zero_and_refuses_incoherent_aggregates(values,state):
    from engines.automation_orchestrator_engine import workforce_visual_evidence_view
    keys=('v921_visual_queue_total','v921_visual_queue_blocked','v921_visual_queue_ready','v921_valid_screenshots_count')
    source=dict(zip(keys,values));source['v921_count_availability']={'queue':True,'screenshots':True};original=dict(source)
    view=workforce_visual_evidence_view(source)
    assert view['state']==state and view['cohort_verified'] is False
    assert source==original
    if state=='RECORDED':
        assert [view[k] for k in ('queue_total','queue_blocked','queue_ready','screenshots')]==list(values)
    else:
        assert view['queue_ready'] is None and view['screenshots'] is None


def test_projection_does_not_inherit_alternate_versions_or_expose_payload():
    from engines.automation_orchestrator_engine import workforce_visual_evidence_view
    view=workforce_visual_evidence_view({'v920_visual_queue_total':7,'v933_browser_screenshots':991,'private_marker':'OWNED_PRIVATE_CANARY'})
    assert view['state']=='UNKNOWN' and view['queue_total'] is None and view['screenshots'] is None
    assert 'OWNED_PRIVATE_CANARY' not in json.dumps(view)



def test_real_reader_transition_keeps_new_zero_instead_of_older_positive_counts(probe,monkeypatch):
    a=probe['a'];runtime=probe['runtime'];captured=[]
    actual_status=a.v915_admin_workforce_status
    actual_v921=a.v921_browser_qa_artifact_run_runtime_summary
    shots=probe['root']/'reports/browser_qa_render/desktop';shots.mkdir(parents=True,exist_ok=True)
    def status_during_artifact_change():
        (runtime/'visual_fix_queue.json').write_text(json.dumps({'items':[
            {'status':'BLOCKED_NO_SCREENSHOT','private_marker':'OWNED_PRIVATE_QUEUE'},
            {'status':'READY_FOR_CODEX','screenshot_path':'owned.png'}]}),encoding='utf-8')
        image=shots/'owned.png';image.write_bytes(b'OWNED_NOT_VALIDATED_IMAGE')
        def next_projection():
            (runtime/'visual_fix_queue.json').write_text('{"items":[]}',encoding='utf-8')
            image.unlink(missing_ok=True)
            return actual_v921()
        with monkeypatch.context() as change:
            change.setattr(a,'v921_browser_qa_artifact_run_runtime_summary',next_projection)
            result=actual_status()
        captured.append(result)
        return result
    monkeypatch.setattr(a,'v915_admin_workforce_status',status_during_artifact_change)
    response,body=get(probe)
    assert response.status_code==200 and captured
    observed=captured[-1]
    assert observed['artifact_gate']['v920_visual_queue_total']==2
    assert observed['v921_gate']['v921_visual_queue_total']==0
    assert observed['v933_state']['v933_browser_screenshots']==991
    assert kpi(body,'Cola visual')=='0'
    assert kpi(body,'Marcados para revisión')=='0'
    assert '0 archivos registrados' in body and 'bloqueados de 0' in body
    assert 'OWNED_PRIVATE_QUEUE' not in body and '991 capturas' not in body
    assert observed['visual_evidence']['cohort_verified'] is False


@pytest.mark.parametrize('width',[320,360,390,768,1440])
@pytest.mark.parametrize('javascript',[False,True])
def test_owned_admin_full_shell_is_readable_without_actions(browser,probe,width,javascript,tmp_path):
    response,markup=get(probe)
    assert response.status_code==200
    # Existing static-shell QA convention: retain icons/localization, never
    # execute operational polling or actions from this intercepted document.
    markup=re.sub(r'<script\b([^>]*)>.*?</script>',lambda m:m.group(0) if any(
        name in m[1] for name in ('application/json','v930-icons.js','ui-localization.js')) else '',markup,flags=re.S|re.I)
    root=Path(__file__).resolve().parents[1]
    context=browser.new_context(viewport={'width':width,'height':900},java_script_enabled=javascript,reduced_motion='reduce',service_workers='block')
    page=context.new_page();calls=[];errors=[]
    page.on('pageerror',lambda error:errors.append(str(error)))
    def serve(route):
        url=urlsplit(route.request.url);calls.append((route.request.method,url.netloc,url.path))
        if url.netloc!='owned-admin.invalid':route.abort();return
        if url.path=='/admin/automation-workforce':
            route.fulfill(status=200,content_type='text/html; charset=utf-8',body=markup);return
        asset=(root/url.path.lstrip('/')).resolve()
        if url.path.startswith('/static/') and asset.is_relative_to(root/'static') and asset.is_file():
            route.fulfill(status=200,content_type=mimetypes.guess_type(str(asset))[0] or 'application/octet-stream',body=asset.read_bytes());return
        route.fulfill(status=200,content_type='text/html',body='<p>Owned QA destination</p>')
    page.route('**/*',serve)
    try:
        page.goto('https://owned-admin.invalid/admin/automation-workforce',wait_until='networkidle')
        assert page.get_by_text('Pertenencia y fecha por comprobar',exact=False).count()==1
        assert page.locator('h1').inner_text()=='Herramientas de comprobación'
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1')
        page.keyboard.press('Tab')
        assert page.evaluate("['A','BUTTON','INPUT','SELECT','SUMMARY'].includes(document.activeElement.tagName)"),page.evaluate("document.activeElement.outerHTML")
        assert page.evaluate("document.activeElement.matches(':focus-visible')")
        assert not errors
        assert all(method=='GET' and host=='owned-admin.invalid' for method,host,path in calls)
        assert not [path for method,host,path in calls if path.startswith('/api/')]
        if javascript and width in (320,1440):
            page.screenshot(path=str(tmp_path/('admin-evidence-'+str(width)+'.png')),full_page=True)
    finally:
        context.close()



@pytest.mark.parametrize('condition',['missing_queue','malformed_queue','ready_without_capture'])
def test_real_reader_unknown_or_inconsistent_evidence_is_not_rendered_as_ready(probe,condition):
    queue=probe['runtime']/'visual_fix_queue.json'
    if condition=='missing_queue':queue.unlink()
    elif condition=='malformed_queue':queue.write_text('{invalid owned JSON',encoding='utf-8')
    else:queue.write_text(json.dumps({'items':[{'status':'READY_FOR_CODEX'}]}),encoding='utf-8')
    response,body=get(probe)
    assert response.status_code==200
    assert kpi(body,'Cola visual')=='\u2014'
    assert kpi(body,'Marcados para revisi\u00f3n')=='\u2014'
    assert 'Evidencia por comprobar' in body and '991 capturas' not in body
