"""Actual LOCAL SAFE HTTP equivalence; no change to sports/permission builders."""
from contextlib import contextmanager
from copy import deepcopy
import cProfile
import ast
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET
import hashlib
import json
import math
import pstats
import sqlite3
import time

from flask import template_rendered
import pytest

from test_shark_functional_flow import prepared_probe as prepared_probe
from test_shark_selected_pick_boundary import shark_probe as shark_probe


@contextmanager
def capture(a):
    contexts=[]
    def receive(sender,template,context,**kwargs):
        contexts.append(deepcopy(context.get('data') or {}))
    template_rendered.connect(receive,a.app,weak=False)
    try:
        yield contexts
    finally:
        template_rendered.disconnect(receive,a.app)


def business_state(path):
    result={}
    with sqlite3.connect(path) as conn:
        names={row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('matches','picks','combis','shark_memory','shark_context_snapshots'):
            if table in names:
                rows=conn.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall()
                result[table]=hashlib.sha256(json.dumps(rows,default=str,sort_keys=True).encode()).hexdigest()
    return result


def measured_page(a,client,**kwargs):
    profiler=cProfile.Profile()
    with capture(a) as contexts:
        profiler.enable()
        try:
            response=client.get('/picks',base_url='http://127.0.0.1',**kwargs)
        finally:
            profiler.disable()
    stats=pstats.Stats(profiler).stats
    wanted={'build_sports_metrics_contract','_v991_prepare_summary_operation','_v991_realtime_projection','_v931_minimal_client_data','_picks_client_data'}
    counts={name:sum(value[1] for key,value in stats.items() if key[2]==name) for name in wanted}
    assert contexts and response.status_code==200
    return response,contexts[-1],counts


def differing_leaves(left,right,path=''):
    if type(left) is not type(right):
        return [path+':TYPE']
    if isinstance(left,dict):
        return [item for key in left.keys()|right.keys() for item in (
            differing_leaves(left[key],right[key],path+'.'+str(key))
            if key in left and key in right else [path+'.'+str(key)+':MISSING'])]
    if isinstance(left,list):
        if len(left)!=len(right):return [path+':LENGTH']
        return [item for index,(a,b) in enumerate(zip(left,right)) for item in differing_leaves(a,b,path+'['+str(index)+']')]
    return [] if left==right else [path]


def assert_same_with_elapsed_age(left,right,max_elapsed):
    """Observation clocks/statuses remain exact; only evaluation age may grow."""
    assert type(left) is type(right)
    if isinstance(left,dict):
        assert left.keys()==right.keys()
        for key in left:
            if key=='age_seconds' and left[key]!=right[key]:
                assert type(left[key]) in (int,float) and type(right[key]) in (int,float)
                assert 0<=right[key]-left[key]<=max_elapsed
            else:
                assert_same_with_elapsed_age(left[key],right[key],max_elapsed)
    elif isinstance(left,list):
        assert len(left)==len(right)
        for a,b in zip(left,right):assert_same_with_elapsed_age(a,b,max_elapsed)
    else:
        assert left==right


def with_current_provider_projection(source):
    """Keep the separately tested Jornada feature equal in old-work controls.

    Callers still verify their immutable historical source before adding this
    current composition. No historical hash or removed-work assertion changes.
    """
    target='    return render_template("picks.html", data=data)'
    assert source.count(target)==1
    addition='''    if user.get("id") and prediction_membership_allows(get_user_membership(user), "PRO"):
        from engines.client_combi_store import read_provider_service, CombiError
        try:
            data.update(read_provider_service(DB_PATH,user["id"],filters={
                k:request.args.get(k,'')[:160] for k in ('q','day','date_mode','league')}))
        except (CombiError,ValueError,TypeError,KeyError):
            data["provider_read_state"]="READ_UNAVAILABLE"
'''
    return source.replace(target,addition+target)


def same_provider_read_cutoff(monkeypatch):
    """Hold only the added read projection's evaluation clock equal for a pair.

    Keep real persisted source clocks, dashboard ages, authentication and policy
    functions. The new data-combi-as-of contains microseconds and cannot be
    byte-identical across two different evaluation instants.
    """
    from datetime import datetime, timezone
    from engines import client_combi_store as service
    original=service.read_provider_service
    cutoff=datetime.now(timezone.utc)
    monkeypatch.setattr(service,'read_provider_service',lambda *args,**kwargs:
        original(*args,**{**kwargs,'now':cutoff}))


_loaded_app=sys.modules.get('app')
_owned_supervisor=bool(
    _loaded_app is not None and _loaded_app.local_safe_mode_enabled()
    and Path(_loaded_app.DB_PATH).resolve().is_relative_to(Path(_loaded_app.LOCAL_SAFE_DATA_DIR).resolve())
)

if _owned_supervisor:
    @pytest.mark.parametrize('principal',('ANONYMOUS','FREE','PRO','ELITE'))
    def test_picks_display_and_authorization_equal_original_with_less_recomputation(prepared_probe,monkeypatch,principal):
        probe=prepared_probe;a=probe['a']
        client=a.app.test_client() if principal=='ANONYMOUS' else probe['login'](principal)[0]
        same_provider_read_cutoff(monkeypatch)
        # Warm only the owned fixture's actual normal source cache, never inject a
        # summary, identity result, principal or membership predicate. The
        # independent new read-projection cutoff is held equal above.
        warm=client.get('/picks',base_url='http://127.0.0.1')
        assert warm.status_code==200
        before=business_state(probe['path'])
        compared_at=time.perf_counter()
        candidate,data,calls=measured_page(a,client)
        if principal=='ELITE':
            time.sleep(1.1)  # Real elapsed time, to expose only evaluation metadata.
        actual=a.v932_safe_dashboard_data
        def previous_path(*args,**kwargs):
            kwargs.pop('_picks_view',None)
            return actual(*args,**kwargs)
        with monkeypatch.context() as control:
            control.setattr(a,'v932_safe_dashboard_data',previous_path)
            original,prior,old_calls=measured_page(a,client)
        max_elapsed=math.ceil(time.perf_counter()-compared_at)+1
        assert candidate.get_data()==original.get_data()
        for key in ('picks','locked_pick_count','pick_stats','v925_picks','v925_odds','pick_readiness','pick_watchlist'):
            if data[key]!=prior[key]:
                print('PICKS_CONTEXT_DIFFERENCES '+json.dumps({'key':key,'paths':differing_leaves(data[key],prior[key])}))
            assert_same_with_elapsed_age(data[key],prior[key],max_elapsed)
        for key in ('matches_today','matches_available','live_confirmed','picks_ready','matches_with_picks','finished_verified','incomplete_excluded','stale_live_excluded','snapshot_id'):
            assert data['sports_metrics'][key]==prior['sports_metrics'][key]
        assert calls['_picks_client_data']==1 and calls['_v931_minimal_client_data']==0
        assert old_calls['_v931_minimal_client_data']==1
        assert calls['build_sports_metrics_contract']<old_calls['build_sports_metrics_contract']
        assert calls['_v991_prepare_summary_operation']==old_calls['_v991_prepare_summary_operation']==1
        assert calls['_v991_realtime_projection']==old_calls['_v991_realtime_projection']==0
        assert 'v934_realtime' not in data and 'v934_odds' not in data
        html=candidate.get_data(as_text=True)
        assert probe['draft_canary'] not in html
        if principal in ('ANONYMOUS','FREE','PRO'):
            assert probe['published_canary'] not in html
        assert business_state(probe['path'])==before
        print('PICKS_EQUIVALENCE '+json.dumps({'principal':principal,'html_byte_equal':True,'business_tables_unchanged':True,'candidate_calls':calls,'original_calls':old_calls}))


    @pytest.mark.parametrize('principal',('ANONYMOUS','ELITE'))
    def test_picks_existing_locked_read_guard_is_preserved(prepared_probe,monkeypatch,principal):
        probe=prepared_probe;a=probe['a']
        client=a.app.test_client() if principal=='ANONYMOUS' else probe['login'](principal)[0]
        same_provider_read_cutoff(monkeypatch)
        # Keep the actual diagnostic writers/content active. Only their filesystem
        # root is bound synchronously to this owned fixture, never the source tree.
        # No access/route/DB/freshness function is replaced by this adapter.
        for name in ('v931_record_client_route_issue','v932_record_authenticated_issue'):
            writer=getattr(a,name)
            def isolated_writer(*args,_writer=writer,**kwargs):
                with monkeypatch.context() as owned:
                    owned.setattr(a,'BASE_DIR',probe['path'].parent)
                    return _writer(*args,**kwargs)
            monkeypatch.setattr(a,name,isolated_writer)
        fault={'environ_overrides':{'nemesis.v932.database_locked':True}}
        candidate,data,_=measured_page(a,client,**fault)
        actual=a.v932_safe_dashboard_data
        def previous_path(*args,**kwargs):
            kwargs.pop('_picks_view',None)
            return actual(*args,**kwargs)
        with monkeypatch.context() as control:
            control.setattr(a,'v932_safe_dashboard_data',previous_path)
            original,prior,_=measured_page(a,client,**fault)
        assert candidate.get_data()==original.get_data()
        assert data['pick_readiness']==prior['pick_readiness']
        assert data['sports_metrics']['scope']==prior['sports_metrics']['scope']=='unprepared_observations'
        assert data['sports_metrics']['matches_available']==0
        assert data['pick_watchlist']==[]
        issue_path=probe['path'].parent/'data/runtime/sentinel_client_route_issues.json'
        issues=json.loads(issue_path.read_text(encoding='utf-8'))['issues']
        assert any(row['route']=='/picks' and row['count']==2 for row in issues)

else:
    def test_picks_contracts_in_original_guarded_process(tmp_path):
        """Standard pytest must execute all six actual owned HTTP cases."""
        root=Path(__file__).resolve().parents[1]
        runner=root/'tools/check_local_candidate.py'
        bootstrap=(
            'import platform,runpy,sys;platform.uname();platform.platform();'
            "sys.argv=[sys.argv[1],sys.argv[2],'-s','--tb=short'];"
            "runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        env=dict(os.environ,PYTEST_ADDOPTS='',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',PYTHONDONTWRITEBYTECODE='1')
        result=subprocess.run([sys.executable,'-B','-c',bootstrap,str(runner),str(Path(__file__).resolve())],
            cwd=root,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,
            encoding='utf-8',errors='replace',timeout=180)
        (tmp_path/'guarded.stdout.txt').write_text(result.stdout,encoding='utf-8')
        (tmp_path/'guarded.stderr.txt').write_text(result.stderr,encoding='utf-8')
        assert result.returncode==0,(result.stdout[-10000:],result.stderr[-2000:])
        output_lines=[line.removeprefix('QA_OUTPUT ') for line in result.stdout.splitlines() if line.startswith('QA_OUTPUT ')]
        boundary_lines=[line.removeprefix('BOUNDARY_EVENTS ') for line in result.stdout.splitlines() if line.startswith('BOUNDARY_EVENTS ')]
        assert len(output_lines)==len(boundary_lines)==1
        output=Path(output_lines[0]).resolve()
        assert output.is_relative_to((root/'data/local_dev').resolve())
        assert output.name.startswith('candidate-') and not output.is_symlink()
        assert ast.literal_eval(boundary_lines[0])==[]
        suite=ET.parse(output/'result.xml').find('testsuite')
        assert suite is not None and suite.attrib['tests']=='6'
        assert all(suite.attrib[key]=='0' for key in ('failures','errors','skipped'))
        proof={'guarded_output':str(output),'actual_HTTP_cases':6,'failures':0,'errors':0,'skips':0,
               'boundary_events':[],'supervisor':'original tools/check_local_candidate.py',
               'application_or_policy_replacement':False}
        (tmp_path/'guarded-proof.json').write_text(json.dumps(proof,indent=2),encoding='utf-8')
        print('PICKS_STANDARD_GUARDED_PROOF '+json.dumps(proof))
