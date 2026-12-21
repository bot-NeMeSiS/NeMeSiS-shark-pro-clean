"""Own actual six-route overlap; only the existing current builder may publish."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import sqlite3
import json
from datetime import datetime, timedelta, timezone

import pytest

from engines import v934_realtime_sports_engine as cache
from test_v1000_auth_layout_browser import auth_server
from test_directo_render_context import owned_directo, client_for
from test_picks_read_path_efficiency import business_state


def test_six_actual_routes_reuse_one_current_publication(owned_directo, monkeypatch):
    a,path,_,_=owned_directo
    owner_client=client_for(owned_directo,'ELITE')
    initial=business_state(path)
    cache.invalidate_realtime_cache()
    entered,release,all_competing=threading.Event(),threading.Event(),threading.Event()
    owner_id=[];calls=[];seen=set();mutex=threading.Lock()
    real=a._v991_validated_base_summary
    original_cache=a.cached_v934_realtime_snapshot
    key=a._public_sports_cache_key()
    routes=('/','/calendar','/live','/picks','/shark','/api/realtime/sports')
    def build():
        calls.append(a.request.path);owner_id.append(threading.get_ident());entered.set()
        assert release.wait(12)
        return real()
    def observe(*args,**kwargs):
        if args[0]==key and entered.is_set() and threading.get_ident() not in owner_id:
            with mutex:
                seen.add(a.request.path)
                if len(seen)==len(routes):all_competing.set()
        return original_cache(*args,**kwargs)
    def get(path):
        return a.app.test_client().get(path)
    monkeypatch.setattr(a,'_v991_validated_base_summary',build)
    monkeypatch.setattr(a,'cached_v934_realtime_snapshot',observe)
    with ThreadPoolExecutor(max_workers=7) as pool:
        owner=pool.submit(owner_client.get,'/app')
        readers=[]
        try:
            assert entered.wait(5)
            readers=[pool.submit(get,path) for path in routes]
            assert all_competing.wait(5)
            time.sleep(.6)  # Actual overlap beyond the earlier150ms Home-only case.
        finally:
            release.set()
        responses=[r.result(timeout=12) for r in readers]
        assert owner.result(timeout=12).status_code==200
    print('OWNED_SIX_ROUTE_OVERLAP',[(path,r.status_code,len(r.data)) for path,r in zip(routes,responses)])
    assert [r.status_code for r in responses]==[200]*len(routes)
    assert calls==['/app'] and seen==set(routes)
    assert business_state(path)==initial
    payload=responses[-1].get_json()
    assert payload['no_external_calls'] is True
    assert payload['live'] and payload['live'][0]['id']=='af-980000021'


@pytest.mark.parametrize('invalidate', [False,True])
def test_waiter_never_builds_or_bypasses_invalidation(invalidate):
    key='owned:coalescing:invalidation:'+str(invalidate)
    cache.invalidate_realtime_cache(key)
    entered,release=threading.Event(),threading.Event()
    calls=[]
    def build():
        calls.append(True);entered.set();assert release.wait(3)
        return {'clock':'OWN_ORIGINAL','score':[1,0]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner=pool.submit(cache.cached_realtime_snapshot,key,build)
        assert entered.wait(2)
        waiter=pool.submit(cache.cached_realtime_snapshot,key,lambda:pytest.fail('waiter started another builder'),
                           wait_for_build=False,coalesce_seconds=1.2)
        time.sleep(.05)
        if invalidate:cache.invalidate_realtime_cache(key)
        release.set()
        assert owner.result(timeout=2)[0]['clock']=='OWN_ORIGINAL'
        if invalidate:
            with pytest.raises(cache.SnapshotRefreshInProgress):waiter.result(timeout=2)
        else:
            value,status=waiter.result(timeout=2)
            assert value=={'clock':'OWN_ORIGINAL','score':[1,0]} and status=='hit'
            value['score'][0]=9
            assert cache._CACHE[key]['payload']['score']==[1,0]
    assert calls==[True]
    if invalidate:assert key not in cache._CACHE
    cache.invalidate_realtime_cache(key)


def test_existing_route_target_is_not_renewed_for_a_wait(app_module):
    a=app_module
    key='owned:coalescing:remaining'
    cache.invalidate_realtime_cache(key)
    lock=threading.Lock();lock.acquire();cache._CACHE_BUILD_LOCKS[key]=lock
    try:
        with a.app.test_request_context('/live'):
            a.g.v935_route_started=time.perf_counter()-1.75
            remaining=a._v935_refresh_coalesce_seconds()
            assert 0<remaining<=.25
            started=time.perf_counter()
            with pytest.raises(cache.SnapshotRefreshInProgress):
                cache.cached_realtime_snapshot(key,lambda:pytest.fail('busy owner duplicated'),
                                               wait_for_build=False,coalesce_seconds=remaining)
            assert time.perf_counter()-started<.5
            assert a._v935_refresh_coalesce_seconds()==0
    finally:lock.release();cache.invalidate_realtime_cache(key)


def test_eight_actual_gets_share_800_subject_build_without_artificial_wait(owned_directo, monkeypatch):
    a,path,_,_=owned_directo
    owner_client=client_for(owned_directo,'ELITE')
    now=datetime.now(timezone.utc).replace(microsecond=0)
    with sqlite3.connect(path) as conn:
        for i in range(800):
            fid,home=978000000+i,640000+i*2
            kickoff=now+timedelta(minutes=30+i*3)
            first,last='Club Norte '+str(home),'Deportivo Sur '+str(home+1)
            raw={'fixture':{'id':fid,'date':kickoff.isoformat(),'status':{'short':'NS','elapsed':None}},
                 'league':{'id':140,'name':'La Liga','country':'Spain','season':now.year},
                 'teams':{'home':{'id':home,'name':first},'away':{'id':home+1,'name':last}},
                 'goals':{'home':None,'away':None}}
            conn.execute('''INSERT INTO matches(id,external_id,sport_key,match_date,kickoff_iso,kickoff_time,
                home_team,away_team,home_team_id,away_team_id,competition_name,league_name,competition_id,
                season,country,status,source,raw_json,updated_at,last_synced_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                ('af-'+str(fid),str(fid),'soccer',kickoff.date().isoformat(),kickoff.isoformat(),kickoff.strftime('%H:%M'),
                 first,last,str(home),str(home+1),'La Liga','La Liga','140',str(now.year),'Spain','NS',
                 'api_football_live',json.dumps(raw),now.isoformat(),now.isoformat()))
    initial=business_state(path)
    cache.invalidate_realtime_cache()
    entered=threading.Event();calls=[];real=a._v991_validated_base_summary
    def observed():
        calls.append(True);entered.set()
        return real()
    monkeypatch.setattr(a,'_v991_validated_base_summary',observed)
    paths=('/api/realtime/sports','/','/calendar','/live','/picks','/shark','/api/realtime/sports','/')
    statuses=[];sizes=[]
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner=pool.submit(owner_client.get,'/app')
        assert entered.wait(10)
        for route in paths:
            response=a.app.test_client().get(route)
            statuses.append(response.status_code);sizes.append(len(response.data))
        assert owner.result(timeout=32).status_code==200
    print('OWNED_800_NO_HOLD',dict(subjects=800,paths=paths,statuses=statuses,bytes=sizes,base_builders=len(calls)))
    assert statuses==[200]*8 and calls==[True]
    assert business_state(path)==initial
