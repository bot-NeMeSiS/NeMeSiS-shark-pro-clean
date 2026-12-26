"""Own actual six-route overlap; only the existing current builder may publish."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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


# Directo's polling GET shares the agenda owner, not the legacy API cache.
_DIRECT_POLL = '/api/realtime/sports?scope=matches&consumer=directo-v2'


def test_only_immutable_payload_tokens_are_reused_within_one_build(monkeypatch):
    from engines import v935_launch_trust_engine as truth
    from types import SimpleNamespace
    now = datetime.now(timezone.utc).replace(microsecond=0)
    raw = json.dumps({'fixture': {'status': {'short': '2H'}}, 'ignored': ['x'] * 1200})
    other = json.dumps({'match_status': '2H'})
    row = dict(id='own', kickoff_iso=(now-timedelta(minutes=55)).isoformat(),
               last_synced_at=now.isoformat(), raw_json=raw, payload_json=other)
    calls = []
    def read(text):
        calls.append(text)
        return json.loads(text)
    monkeypatch.setattr(truth, 'json', SimpleNamespace(loads=read))
    with pytest.raises(RuntimeError, match='owner interrupted'):
        with truth.reuse_agenda_payload_signals():
            assert truth.match_status_truth(row, now+timedelta(seconds=119))['is_live']
            assert truth.match_status_truth(row, now+timedelta(seconds=121))['is_stale']
            row['status_info'] = {'is_finished': True}
            assert truth.match_status_truth(row, now)['status_conflict']
            assert calls == [raw, other]
            outer = truth._payload_signals.get()
            with truth.reuse_agenda_payload_signals():
                assert truth._status_values(row)[-1] == ('payload_json.match_status', '2h')
                assert truth._payload_signals.get() is not outer
            assert calls == [raw, other] * 2
            del row['status_info']
            row['raw_json'] = json.dumps({'fixture': {'status': {'short': 'FT'}}})
            assert truth.match_status_truth(row, now)['status_conflict']
            row['raw_json'] = {'status': 'FT'}
            assert truth.match_status_truth(row, now)['status_conflict']
            row['raw_json']['status'] = '2H'
            assert truth.match_status_truth(row, now)['is_live']
            assert len(outer) == 2
            raise RuntimeError('owner interrupted')
    assert truth._payload_signals.get() is None and not outer


def test_payload_shape_order_and_duplicates_match_without_reuse():
    from engines import v935_launch_trust_engine as truth
    for raw in ('{bad', '[]', 'null', 'x'*200001, '{"status":"FT","status":"LIVE"}',
                json.dumps({'fixture': {'status': {'short': 'HT', 'long': 'Half time'}}}),
                json.dumps({'status': {k: {n: 'live' for n in ('label','short','long','key','state','status')}
                                      for k in ('label','short','long','key','state','status')}})):
        row = dict(status='NS', raw_json=raw, payload_json=raw)
        expected = truth._status_values(row)
        with truth.reuse_agenda_payload_signals():
            for _ in range(2):
                assert truth._status_values(row) == expected
            if len(expected) > 65 or raw in ('{bad','[]','null') or len(raw)>200000:
                assert not truth._payload_signals.get()


def test_directo_native_inputs_still_revalidate_budget_and_membership(app_module):
    from engines import fixture_identity_read_model as identity
    from engines.fixture_snapshot_read_model import prepare_fixture_snapshot
    from test_v991_live_admission import _rows
    a = app_module
    row = _rows()[0][0]
    native = json.loads(row['raw_json'])
    native['statistics'] = ['unrelated'] * 500
    native['league']['name'] = 'Liga de fútbol'
    row['raw_json'] = json.dumps(native)
    original = identity.project_fixture_identity(row, kickoff_for=a.match_kickoff_madrid_dt)
    assert original is not None
    with identity.compact_directo_inputs():
        first = identity.project_fixture_identity(row, kickoff_for=a.match_kickoff_madrid_dt)
        assert first == original
        first[0]['raw_json']['teams']['home']['id'] = 9999
        assert identity.project_fixture_identity(row, kickoff_for=a.match_kickoff_madrid_dt) == original
        snapshot = prepare_fixture_snapshot({'current': [row]}, lambda keys: [],
                                            kickoff_for=a.match_kickoff_madrid_dt)
        assert snapshot.context_for(row).state != 'UNKNOWN_IDENTITY_CHANGED'
        memo = identity._directo_inputs.get()
        assert len(memo) == 1 and 'statistics' not in memo[row['raw_json']]
        with pytest.raises(identity._IdentityLimit):
            identity._identity_payload(row['raw_json'], [128], native=True)
        assert 'teams' not in identity._identity_payload(row['raw_json'], [0], native=False)
        row['home_team_id'] = '123'
        assert snapshot.context_for(row).state == 'UNKNOWN_IDENTITY_CHANGED'
        row['home_team_id'] = str(native['teams']['home']['id'])
        native['teams']['home']['id'] = 123
        row['raw_json'] = json.dumps(native)
        assert snapshot.context_for(row).state == 'UNKNOWN_IDENTITY_CHANGED'
        assert a._v991_owned_api_fixture(row, a.match_kickoff_madrid_dt) is None
        row['raw_json'] = 'x' * 131073
        assert snapshot.context_for(row).state == 'UNKNOWN_IDENTITY_LIMIT'
    assert not memo and identity._directo_inputs.get() is None


def test_directo_input_buffer_excludes_invalid_and_oversize_values():
    from engines import fixture_identity_read_model as identity
    def read(raw):
        return identity._identity_payload(raw, [0], native=True)
    with pytest.raises(RuntimeError, match='interrupted'):
        with identity.compact_directo_inputs():
            memo = identity._directo_inputs.get()
            bad = 'invalid' * 1000
            assert read(bad) == bad
            assert read(json.dumps({'strHomeTeam': 'a'*1024, 'ignored': 'x'*5000}))['strHomeTeam']
            assert not memo
            for i in range(801):
                text = json.dumps({'fixture': {'id': i}, 'discarded': 'x'*5000})
                assert read(text) == {'fixture': {'id': i}}
            assert len(memo) == 800
            raise RuntimeError('interrupted')
    assert identity._directo_inputs.get() is None and not memo


def test_directo_display_fill_is_never_an_ownership_grant(app_module, monkeypatch):
    from test_v991_live_admission import _rows
    a = app_module
    row = _rows()[0][0]
    original = a._v991_own_realtime_source
    calls = []
    def fill(source, parser):
        calls.append(source)
        return original(source, parser)
    monkeypatch.setattr(a, '_v991_own_realtime_source', fill)
    for value in (row, dict(row, external_id='777'), dict(row, home_team_id=123),
                  dict(row, raw_json='{bad')):
        result = a._v991_frame_source(value)
        assert result == original(value, a.match_kickoff_madrid_dt) and result is not value
        if value is not row:
            assert a._v991_owned_api_fixture(value, a.match_kickoff_madrid_dt) is None
    assert not calls
    for key in ('external_id','competition_id','home_team_id','away_team_id','season'):
        for value in (None, '', '0', '01', '-1', '２', False, [], '2'*19):
            source = dict(row, **{key: value})
            expected = original(source, a.match_kickoff_madrid_dt)
            assert a._v991_frame_source(source) == expected
            assert calls.pop() is source


@pytest.mark.parametrize('role', ['anonymous', 'ELITE'])
def test_exact_directo_responses_and_c3_checks_on_detailed_rows(owned_directo, monkeypatch, role):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from engines import fixture_identity_read_model as identity
    from engines import v935_launch_trust_engine as truth
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
    from test_realtime_request_read_efficiency import _cohort, _freeze
    a, path, anchor = _cohort(owned_directo, count=18)
    _freeze(a, monkeypatch, anchor)
    client = client_for(owned_directo, role)
    with sqlite3.connect(path) as db:
        for mid, text in db.execute('SELECT id,raw_json FROM matches').fetchall():
            raw = json.loads(text)
            raw['statistics'] = [{'type': 'stat', 'value': i} for i in range(510)]
            db.execute('UPDATE matches SET raw_json=? WHERE id=?', (json.dumps(raw), mid))
    before = business_state(path)
    original_check = PreparedFixtureSnapshot._checked_identity
    def read(reuse):
        seen, decoded, checked = [], [], []
        def signals(text):
            if a._v991_cache_acceptance.get() and len(text)>4096:
                seen.append(text)
            return json.loads(text)
        def loads(text):
            if len(text)>4096:
                decoded.append(text)
            return json.loads(text)
        def check(self, row):
            checked.append(row['id'])
            return original_check(self, row)
        cache.invalidate_realtime_cache()
        with monkeypatch.context() as spy:
            spy.setattr(truth, 'json', SimpleNamespace(loads=signals, dumps=json.dumps))
            spy.setattr(identity, 'json', SimpleNamespace(loads=loads, dumps=json.dumps))
            spy.setattr(PreparedFixtureSnapshot, '_checked_identity', check)
            if not reuse:
                spy.setattr(a, '_reuse_agenda_payload_signals', nullcontext)
                spy.setattr(a, '_v991_compact_directo_inputs', nullcontext)
                spy.setattr(a, '_v991_frame_source',
                            lambda row: a._v991_own_realtime_source(row, a.match_kickoff_madrid_dt))
            html = client.get('/directo')
            data = client.get(_DIRECT_POLL)
            assert html.status_code == data.status_code == 200
            assert b'af-980000021' in html.data and b'af-980000021' in data.data
            assert data.get_json()['no_external_calls'] is True
            return html.data, data.get_json(), checked, seen, decoded
    old = read(False)
    new = read(True)
    assert new[:3] == old[:3] and len(set(new[2])) == 20
    assert set(new[3]) == set(old[3]) and len(new[3]) < len(old[3]) / 2
    assert set(new[4]) == set(old[4]) and len(new[4]) < len(old[4]) / 2
    assert before == business_state(path)


@pytest.mark.parametrize('condition', ['current', 'invalidated', 'stalled'])
def test_directo_poll_racing_elite_home_after_invalidation(owned_directo, monkeypatch, condition):
    a, path, _, _ = owned_directo
    client = client_for(owned_directo, 'ELITE')
    before = business_state(path)
    key = a._public_sports_cache_key()
    cache.invalidate_realtime_cache()
    entered, competing, release = threading.Event(), threading.Event(), threading.Event()
    real, read = a._v991_validated_base_summary, a.cached_v934_realtime_snapshot
    calls = []
    def build():
        calls.append(a.request.path)
        entered.set()
        assert release.wait(8)
        return real()
    def observe(cache_key, *args, **kwargs):
        if a.request.path == '/api/realtime/sports':
            assert cache_key == key and kwargs['wait_for_build'] is False
            assert 0 < kwargs['coalesce_seconds'] <= 2
        return read(cache_key, *args, **kwargs)
    from contextlib import contextmanager
    admission = cache._snapshot_build_admission
    @contextmanager
    def observed_admission(lock, wait_for_build):
        with admission(lock, wait_for_build) as acquired:
            if a.request.path == '/api/realtime/sports':
                assert not acquired
                competing.set()
            yield acquired
    monkeypatch.setattr(cache, '_snapshot_build_admission', observed_admission)
    monkeypatch.setattr(a, '_v991_validated_base_summary', build)
    monkeypatch.setattr(a, 'cached_v934_realtime_snapshot', observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(client.get, '/app')
        try:
            assert entered.wait(5)
            request = pool.submit(a.app.test_client().get, _DIRECT_POLL)
            assert competing.wait(5)
            if condition == 'invalidated':
                cache.invalidate_realtime_cache(key)
            if condition != 'stalled':
                release.set()
            response = request.result(timeout=5)
            if condition == 'current':
                assert response.status_code == 200 and b'af-980000021' in response.data
                assert response.get_json()['no_external_calls'] is True
            else:
                assert response.status_code == 503 and response.headers['Cache-Control'] == 'no-store'
                assert response.get_json()['error'] == 'sports_refresh_in_progress'
                assert 'matches' not in response.get_json()
                if condition == 'stalled':
                    assert not owner.done()
        finally:
            release.set()
        assert owner.result(timeout=8).status_code == 200
    assert calls == ['/app'] and before == business_state(path)


def _seed_details(owned_directo, monkeypatch):
    from test_realtime_request_read_efficiency import _cohort, _freeze
    a, path, anchor = _cohort(owned_directo, count=10)
    _freeze(a, monkeypatch, anchor)
    with sqlite3.connect(path) as db:
        for mid, text in db.execute('SELECT id,raw_json FROM matches').fetchall():
            raw = json.loads(text)
            raw['statistics'] = [{'type': 'stat', 'value': i} for i in range(260)]
            raw.update(coverage={'odds': True, 'events': False}, stats_observed_at=anchor.isoformat())
            db.execute('UPDATE matches SET raw_json=? WHERE id=?', (json.dumps(raw), mid))
    return a, path


def test_picks_skips_unused_home_without_skipping_private_validation(owned_directo, monkeypatch):
    a, path = _seed_details(owned_directo, monkeypatch)
    from test_directo_prepare_only_read import observed
    client = a.app.test_client()
    before = business_state(path)
    cache.invalidate_realtime_cache()
    with observed(a, monkeypatch) as calls:
        response = client.get('/picks')
    assert response.status_code == 200 and business_state(path) == before
    assert calls['build_sports_home_sections:cache_acceptance']['calls'] == 1
    assert calls['get_sports_metrics_contract']['calls'] == 1
    assert calls['build_sports_home_sections:request']['calls'] == 0


def test_directo_conditional_get_does_not_decode_large_observations_per_consumer(owned_directo, monkeypatch):
    from collections import Counter
    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, 'ELITE')
    before = business_state(path)
    cache.invalidate_realtime_cache()
    first = client.get(_DIRECT_POLL)
    assert first.status_code == 200 and len(first.get_json()['matches']) == 12
    loads, seen = json.loads, Counter()
    def read(raw, *args, **kwargs):
        if type(raw) is str and '"statistics": [' in raw and len(raw) >= 4096:
            seen[raw] += 1
        return loads(raw, *args, **kwargs)
    with monkeypatch.context() as spy:
        spy.setattr(json, 'loads', read)
        same = client.get(_DIRECT_POLL, headers={'If-None-Match': first.headers['ETag']})
    assert same.status_code == 304 and same.data == b''
    assert same.headers['ETag'] == first.headers['ETag']
    assert business_state(path) == before
    # Identity and observation inputs each decode once. The LIVE frame
    # retains its independent saved-statistics ownership check.
    counts = {loads(text)['fixture']['id']: n for text, n in seen.items()}
    assert len(seen) == len(counts) == 12
    assert counts.pop(980000021) == 3
    assert set(counts.values()) == {2}


def test_observation_inputs_retain_clocks_not_authority():
    from engines import v935_launch_trust_engine as truth
    from engines.realtime_state_engine import build_realtime_match_evidence as evidence
    now = datetime.now(timezone.utc).replace(microsecond=0)
    raw = {'fixture': {'status': {'short': '2H', 'elapsed': 62}},
           'coverage': {'events': True, 'stats': False}, 'statistics': ['unused'] * 640}
    for index, key in enumerate(truth.OBSERVATION_FIELDS[1:]):
        raw[key] = (now - timedelta(seconds=10 + index)).isoformat()
    row = dict(id='af-987', kickoff_iso=(now - timedelta(minutes=62)).isoformat(),
               source='api_football_live', last_synced_at=now.isoformat(),
               raw_json=json.dumps(raw), home_score=1, away_score=0, minute=62)
    initial = evidence(row, now)
    later = evidence(row, now + timedelta(seconds=121))
    with pytest.raises(RuntimeError, match='interrupted'):
        with truth.reuse_observation_inputs():
            first = evidence(row, now)
            assert first == initial and first[0]['is_live']
            store = truth._observation_inputs.get()
            assert len(store) == 1 and 'statistics' not in store[row['raw_json']]
            first[0]['coverage'].clear()
            assert evidence(row, now) == initial
            with truth.reuse_observation_inputs():
                assert not truth._observation_inputs.get()
                assert evidence(row, now + timedelta(seconds=119))[0]['is_live']
            assert truth._observation_inputs.get() is store
            assert evidence(row, now + timedelta(seconds=121)) == later and later[0]['is_stale']
            row.update(status='FT', stats_observed_at='bad', coverage={'events': False})
            changed = evidence(row, now)[0]
            assert changed['status_conflict'] and changed['stats_observed_at'] is None
            assert changed['coverage'] != initial[0]['coverage']
            raw['fixture']['status'] = {'short': 'FT'}
            row['raw_json'] = json.dumps(raw)
            assert evidence(row, now)[0]['is_finished'] and len(store) == 2
            raise RuntimeError('interrupted')
    assert not store and truth._observation_inputs.get() is None


def test_observation_inputs_keep_all_signals_and_obey_limits():
    from engines import v935_launch_trust_engine as truth
    from engines.realtime_state_engine import build_realtime_match_evidence as evidence
    now = datetime.now(timezone.utc)
    payload = {'status': 'FT', 'strStatus': '2H', 'strProgress': 'HT', 'progress': 'NS',
               'match_status': {'state': 'SUSP'}, 'fixture_status': '1H',
               'fixture': {'status': {'long': 'LIVE'}}, 'extra': 'x' * 5000}
    row = {'raw_json': json.dumps(payload), 'payload_json': {'status': 'FT'}}
    for mutable in ('FT', 'HT'):
        row['payload_json']['status'] = mutable
        expected = truth._status_values(row)
        with truth.reuse_observation_inputs():
            evidence(row, now)
            assert truth._status_values(row) == expected
            row['payload_json']['status'] = 'PST'
            assert truth._status_values(row) != expected
    # Invalid, oversized, mutable and oversized projections use the ordinary path.
    cases = ['{' * 2 + 'x' * 4500, '[]' + ' ' * 5000, json.dumps(payload) + ' ' * 131072,
             json.dumps(dict(payload, coverage={'extra': 'a' * 1025})),
             json.dumps(dict(payload, stats_observed_at=float('nan'))), bytearray(json.dumps(payload), 'utf8')]
    for raw in cases:
        row = dict(raw_json=raw)
        expected = evidence(row, now)
        with truth.reuse_observation_inputs():
            assert evidence(row, now) == evidence(row, now) == expected
            assert not truth._observation_inputs.get()
    with truth.reuse_observation_inputs():
        for number in range(801):
            raw = json.dumps({'status': 'NS', 'extra': 'x' * 4100, 'number': number})
            assert truth.read_observation_fields(raw, remember=True)['status'] == 'NS'
        assert len(truth._observation_inputs.get()) == 800


@pytest.mark.parametrize('role', ('anonymous', 'FREE', 'PRO', 'ELITE'))
def test_picks_detailed_filtered_response_same_as_home_derivation(owned_directo, monkeypatch, role):
    from contextlib import nullcontext
    from test_picks_read_path_efficiency import capture, same_provider_read_cutoff
    from engines import client_combi_store as service
    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, role)
    same_provider_read_cutoff(monkeypatch)
    calls = []
    actual = service.read_provider_service
    def read(*args, **kwargs):
        calls.append(kwargs['filters'])
        return actual(*args, **kwargs)
    monkeypatch.setattr(service, 'read_provider_service', read)
    before = business_state(path)
    getter = a.get_public_home_sports_summary
    def legacy(*args, **kwargs):
        if kwargs.pop('_prepare_only', False):
            kwargs['_home_only'] = True
        return getter(*args, **kwargs)
    result = []
    for proposed in (False, True):
        cache.invalidate_realtime_cache()
        with monkeypatch.context() as m, capture(a) as captures:
            if not proposed:
                m.setattr(a, '_reuse_observation_inputs', nullcontext)
                m.setattr(a, '_v991_compact_directo_inputs', nullcontext)
                m.setattr(a, 'get_public_home_sports_summary', legacy)
            page = client.get('/picks?q=Madrid&league=140&date_mode=today')
            assert page.status_code == 200 and len(captures) == 1
            data = captures[0]
            metrics = data['sports_metrics']
            quality = metrics.pop('sports_quality')
            assert bool(quality) is (not proposed)
            assert metrics['identity_coverage']['state'] == 'PREPARED'
            assert data['pick_readiness']['upcoming_count'] == 10
            result.append((page.data, metrics, data['pick_watchlist'], data['pick_readiness'],
                           data['v925_picks'], data['v925_odds'], data.get('provider_opportunities')))
    assert result[0] == result[1]
    expected = {'q': 'Madrid', 'league': '140', 'day': '', 'date_mode': 'today'}
    assert calls == ([expected, expected] if role in ('PRO', 'ELITE') else [])
    assert before == business_state(path)


def test_directo_conditions_expire_and_recover_with_own_new_score(owned_directo, monkeypatch):
    from test_realtime_request_read_efficiency import _freeze
    a, path, _, _ = owned_directo
    client = client_for(owned_directo, 'ELITE')
    mid = 'af-980000021'
    with sqlite3.connect(path) as db:
        raw, observed = db.execute('SELECT raw_json,last_synced_at FROM matches WHERE id=?', (mid,)).fetchone()
        payload = json.loads(raw)
        payload['statistics'] = ['padding'] * 620
        db.execute('UPDATE matches SET raw_json=? WHERE id=?', (json.dumps(payload), mid))
    clock = datetime.fromisoformat(observed)
    def poll(age, etag=None):
        with monkeypatch.context() as m:
            _freeze(a, m, clock + timedelta(seconds=age))
            response = client.get(_DIRECT_POLL, headers={'If-None-Match': etag} if etag else {})
            assert response.status_code == 200 and response.headers['ETag'] != etag
            frames = [x['realtime_state'] for x in response.get_json()['matches'] if x['id'] == mid]
            return response.headers['ETag'], frames
    cache.invalidate_realtime_cache()
    initial = business_state(path)
    fresh, rows = poll(119)
    assert len(rows) == 1 and rows[0]['is_live'] and rows[0]['score_home'] == 1
    expired, rows = poll(121, fresh)
    assert not rows and business_state(path) == initial
    with sqlite3.connect(path) as db:
        payload['goals']['home'] = 2
        updated = (clock + timedelta(seconds=125)).isoformat()
        db.execute('UPDATE matches SET raw_json=?,last_synced_at=?,updated_at=?,home_score=2 WHERE id=?',
                   (json.dumps(payload), updated, updated, mid))
    cache.invalidate_realtime_cache()
    updated_state = business_state(path)
    refreshed, rows = poll(126, expired)
    assert refreshed != fresh and len(rows) == 1 and rows[0]['is_live'] and rows[0]['score_home'] == 2
    assert datetime.fromisoformat(rows[0]['provider_observed_at']) == datetime.fromisoformat(updated)
    assert business_state(path) == updated_state


@pytest.mark.parametrize("role", ["anonymous", "ELITE"])
def test_plain_refresh_decodes_native_inputs_once_per_consumer(owned_directo, monkeypatch, role):
    from collections import Counter
    from contextlib import nullcontext
    from engines import fixture_identity_read_model as identity
    from engines import v935_launch_trust_engine as truth
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, role)
    before = business_state(path)
    real, check = json.loads, PreparedFixtureSnapshot._checked_identity

    def trace(compact):
        reads, checked = Counter(), []
        def decode(raw, *args, **kwargs):
            if type(raw) is str and '"statistics": [' in raw and len(raw) >= 4096:
                reads[raw] += 1
            return real(raw, *args, **kwargs)
        def record(self, row):
            checked.append(row["id"])
            return check(self, row)
        cache.invalidate_realtime_cache()
        with monkeypatch.context() as m:
            if not compact:
                m.setattr(a, "_v991_compact_directo_inputs", nullcontext)
                m.setattr(a, "_reuse_observation_inputs", nullcontext)
            m.setattr(json, "loads", decode)
            m.setattr(PreparedFixtureSnapshot, "_checked_identity", record)
            response = client.get("/api/realtime/sports")
            assert response.status_code == 200 and response.get_json()["no_external_calls"]
            first = (response.data, response.headers["ETag"])
            warmed = client.get("/api/realtime/sports", headers={"If-None-Match": first[1]})
            assert warmed.status_code == 304 and not warmed.data
            assert truth._observation_inputs.get() is identity._directo_inputs.get() is None
        return first, checked, reads
    old, checks, baseline = trace(False)
    new, current, reduced = trace(True)
    assert old == new and current == checks and len(set(checks)) == 12
    assert len(baseline) == 12 and reduced.keys() == baseline.keys()
    assert sum(reduced.values()) < sum(baseline.values()) // 2
    assert business_state(path) == before


def test_directo_preflight_checks_lock_without_sorting_schedule(owned_directo, monkeypatch, tmp_path):
    from engines import bounded_fixture_read
    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, "ELITE")
    calls = []
    read = bounded_fixture_read.read_match_rows
    def trace(conn, order, params):
        calls.append(params[-1])
        return read(conn, order, params)
    monkeypatch.setattr(bounded_fixture_read, "read_match_rows", trace)
    cache.invalidate_realtime_cache()
    first = client.get("/directo")
    second = client.get("/directo")
    assert first.status_code == second.status_code == 200
    assert b'af-980000021' in first.data and b'af-980000021' in second.data
    assert calls == [800]
    with a.app.test_request_context("/directo"):
        from flask import session, request
        session["user_id"] = owned_directo[2]["client"]["id"]
        assert a.v932_authenticated_request_preflight() == "ok"
        # The app DB uses WAL. A writer there does not block readers. Use
        # a separate rollback-journal DB to exercise a real blocked reader.
        locked = tmp_path / "locked.sqlite"
        monkeypatch.setattr(a, "DB_PATH", str(locked))
        recorded = []
        monkeypatch.setattr(a, "v932_record_authenticated_issue", lambda *args: recorded.append(args))
        with sqlite3.connect(locked) as db:
            db.execute("CREATE TABLE matches(id TEXT PRIMARY KEY)")
            db.commit()
            db.execute("BEGIN EXCLUSIVE")
            try:
                assert a.v932_authenticated_request_preflight() == "database_locked"
                assert len(recorded) == 1
                assert request.environ["nemesis.v932.database_locked"] is True
            finally:
                db.rollback()


@pytest.mark.parametrize("role, route", [("anonymous", "/live"), ("ELITE", "/directo")])
def test_directo_page_identity_inputs_shared_only_during_read(owned_directo, monkeypatch, role, route):
    from collections import Counter
    from contextlib import nullcontext
    from types import SimpleNamespace
    from engines import fixture_identity_read_model as identity
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot

    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, role)
    before = business_state(path)
    check = PreparedFixtureSnapshot._checked_identity

    def trace(compact):
        reads, checked = Counter(), []
        def decode(raw, *args, **kwargs):
            if type(raw) is str and '"statistics": [' in raw and len(raw) >= 4096:
                reads[raw] += 1
            return json.loads(raw, *args, **kwargs)
        def record(self, row):
            checked.append(row["id"])
            return check(self, row)
        cache.invalidate_realtime_cache()
        with monkeypatch.context() as m:
            if not compact:
                m.setattr(a, "_v991_compact_directo_inputs", nullcontext)
            m.setattr(identity, "json", SimpleNamespace(loads=decode, dumps=json.dumps))
            m.setattr(PreparedFixtureSnapshot, "_checked_identity", record)
            response = client.get(route)
            assert response.status_code == 200 and b"af-980000021" in response.data
            assert identity._directo_inputs.get() is None
        return response.data, checked, reads

    original, checks, baseline = trace(False)
    actual, current, reduced = trace(True)
    assert original == actual and current == checks and len(set(checks)) == 12
    assert len(baseline) == 12 and reduced.keys() == baseline.keys()
    assert sum(baseline.values()) > len(reduced) and sum(reduced.values()) == 12
    assert business_state(path) == before


def test_directo_page_rechecks_changed_subject_and_discards_on_failure(owned_directo, monkeypatch):
    from engines import fixture_identity_read_model as identity
    a, path = _seed_details(owned_directo, monkeypatch)
    before = business_state(path)
    captured = []
    def interrupt(summary, **kwargs):
        store = identity._directo_inputs.get()
        assert store and len(store) == 12
        captured.append(store)
        operation = a._v991_operation_for(summary)
        row = a._v991_current_rows(summary, operation)[0]
        original = row["raw_json"]
        assert original in store
        prior = operation.snapshot.context_for(row).state
        assert prior != "UNKNOWN_IDENTITY_CHANGED"
        changed = json.loads(original)
        changed["teams"]["home"]["id"] = 123456789
        try:
            row["raw_json"] = json.dumps(changed)
            assert operation.snapshot.context_for(row).state == "UNKNOWN_IDENTITY_CHANGED"
        finally:
            row["raw_json"] = original
        assert operation.snapshot.context_for(row).state == prior
        raise RuntimeError("interrupted during live read")
    monkeypatch.setattr(a, "v931_live_context", interrupt)
    cache.invalidate_realtime_cache()
    with a.app.test_request_context("/directo"):
        with pytest.raises(RuntimeError, match="interrupted during live read"):
            a.live_page()
        assert captured == [{}] and identity._directo_inputs.get() is None
    assert business_state(path) == before

@pytest.mark.parametrize('role', ['anonymous', 'ELITE'])
def test_poll_preparation_and_frames_share_only_native_input_text(owned_directo, monkeypatch, role):
    from collections import Counter
    from types import SimpleNamespace
    from engines import fixture_identity_read_model as identity
    from engines import live_recovery_poll as recovery
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot

    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, role)
    before = business_state(path)
    reads, ownership, checked = Counter(), [], []
    original_owner = recovery.verify_native_fixture_owner
    original_check = PreparedFixtureSnapshot._checked_identity

    def decode(text):
        if type(text) is str and len(text) >= 4096 and '"statistics": [' in text:
            reads[text] += 1
        return json.loads(text)

    def verify(row, **kwargs):
        ownership.append(row['id'])
        return original_owner(row, **kwargs)

    def check(self, row):
        checked.append(row['id'])
        return original_check(self, row)

    cache.invalidate_realtime_cache()
    warm = client.get(_DIRECT_POLL)
    assert warm.status_code == 200 and len(warm.get_json()['matches']) == 12
    monkeypatch.setattr(identity, 'json', SimpleNamespace(loads=decode, dumps=json.dumps))
    monkeypatch.setattr(recovery, 'verify_native_fixture_owner', verify)
    monkeypatch.setattr(PreparedFixtureSnapshot, '_checked_identity', check)
    for conditional in (False, True):
        reads.clear()
        ownership.clear()
        checked.clear()
        result = client.get(_DIRECT_POLL, headers={'If-None-Match': warm.headers['ETag']} if conditional else {})
        assert result.status_code == (304 if conditional else 200)
        assert result.data == (b'' if conditional else warm.data)
        assert result.headers['ETag'] == warm.headers['ETag']
        assert identity._directo_inputs.get() is None
        assert len(set(checked)) == 12
        decoded = {json.loads(raw)['fixture']['id']: n for raw, n in reads.items()}
        assert len(decoded) == 12 and decoded.pop(980000021) == 2  # saved statistics
        assert set(decoded.values()) == {1}
        assert not any(mid.startswith('af-981') for mid in ownership)
    assert business_state(path) == before


def test_recovery_excludes_future_owner_work_only_after_full_selection(monkeypatch):
    from engines import live_recovery_poll as recovery
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
    from test_local_recovery_identity_owned import row, NOW, prepared

    fixtures = [row()]
    for idx, delta in enumerate([1, 0, -10800, -10801], 708):
        kickoff = NOW + timedelta(seconds=delta)
        other = row(id='af-'+str(idx), external_id=str(idx), kickoff_iso=kickoff.isoformat(),
                    kickoff_time=kickoff.strftime('%H:%M'), match_date=kickoff.date().isoformat())
        other['raw_json']['fixture'].update(id=idx, date=kickoff.isoformat())
        fixtures.append(other)
    snapshot = prepared(fixtures)
    owners, checked = [], []
    original_owner = recovery.verify_native_fixture_owner
    original_check = PreparedFixtureSnapshot._checked_identity
    def verify(subject, **kwargs):
        owners.append(subject['id'])
        return original_owner(subject, **kwargs)
    def check(self, subject):
        checked.append(subject['id'])
        return original_check(self, subject)
    monkeypatch.setattr(recovery, 'verify_native_fixture_owner', verify)
    monkeypatch.setattr(PreparedFixtureSnapshot, '_checked_identity', check)
    actual = recovery.local_recovery_poll_rows(fixtures, now=NOW, fixture_snapshot=snapshot)
    assert fixtures[0] in actual
    assert set(checked) == {f['id'] for f in fixtures}
    assert set(owners) == {'af-707','af-709','af-710'}

def test_poll_input_scope_fails_closed_and_resets_on_interruption(owned_directo, monkeypatch):
    from engines import fixture_identity_read_model as identity
    a, path = _seed_details(owned_directo, monkeypatch)
    before = business_state(path)
    captured = []
    def interrupt(summary, *args, **kwargs):
        store = identity._directo_inputs.get()
        assert store and len(store) == 12
        captured.append(store)
        operation = a._v991_operation_for(summary)
        row = a._v991_current_rows(summary, operation)[0]
        payload = json.loads(row['raw_json'])
        payload['teams']['away']['id'] = 999998
        row['raw_json'] = json.dumps(payload)
        assert operation.snapshot.context_for(row).state == 'UNKNOWN_IDENTITY_CHANGED'
        raise RuntimeError('interrupted during poll')
    monkeypatch.setattr(a, '_v991_project_frames', interrupt)
    cache.invalidate_realtime_cache()
    with a.app.test_request_context(_DIRECT_POLL):
        with pytest.raises(RuntimeError, match='interrupted during poll'):
            a.api_v934_realtime_sports()
        assert captured == [{}] and identity._directo_inputs.get() is None
    assert business_state(path) == before


@pytest.mark.parametrize("role, route", [("anonymous", _DIRECT_POLL), ("ELITE", "/directo")])
def test_directo_checks_all_identities_without_normalizing_absent_categories(
        owned_directo, monkeypatch, role, route):
    from engines import fixture_identity_read_model as identity
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot

    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, role)
    before = business_state(path)
    original_category = identity._category
    original_check = PreparedFixtureSnapshot._checked_identity
    missing, checks = [], []

    def category(value):
        if value is None:
            missing.append(value)
        return original_category(value)

    def check(self, row):
        checks.append(row["id"])
        return original_check(self, row)

    monkeypatch.setattr(identity, "_category", category)
    monkeypatch.setattr(PreparedFixtureSnapshot, "_checked_identity", check)
    cache.invalidate_realtime_cache()
    for _ in range(2):
        checks.clear()
        response = client.get(route)
        assert response.status_code == 200 and b"af-980000021" in response.data
        assert len(set(checks)) == 12
    assert business_state(path) == before
    assert len(missing) == 0


@pytest.mark.parametrize("side", ["home", "away"])
def test_directo_current_category_and_status_limits_still_apply(side):
    from collections import UserDict
    from engines import fixture_identity_read_model as identity
    from test_local_recovery_identity_owned import row, prepared

    fixture = row()
    fixture["status_info"] = UserDict({"short": "2H", "is_live": True})
    snapshot = prepared([fixture])
    initial = snapshot.context_for(fixture).state
    assert initial not in {"UNKNOWN_IDENTITY_LIMIT", "UNKNOWN_IDENTITY_CHANGED"}
    for suffix in ("gender", "category", "age_group", "team_gender", "team_category",
                   "team_age_group", "team_name", "team_id", "canonical_team_id"):
        field = side + "_" + suffix
        changed = dict(fixture, **{field: "U19" if not suffix.endswith("_id") else "987"})
        original = dict(fixture)
        try:
            fixture.update(changed)
            assert snapshot.context_for(fixture).state == "UNKNOWN_IDENTITY_CHANGED"
            fixture[field] = True if suffix.endswith("_id") else "x" * 1025
            assert snapshot.context_for(fixture).state == "UNKNOWN_IDENTITY_LIMIT"
        finally:
            fixture.clear()
            fixture.update(original)
    assert snapshot.context_for(fixture).state == initial
    fixture["status_info"]["short"] = "FT"
    assert snapshot.context_for(fixture).state == "UNKNOWN_IDENTITY_CHANGED"
    fixture["status_info"]["status"] = fixture["status_info"]
    assert snapshot.context_for(fixture).state == "UNKNOWN_IDENTITY_LIMIT"
    budget = [125]
    assert identity._identity_status({"short": "2H", "is_live": True}, budget) == {
        "short": "2H", "is_live": True}
    assert budget == [128]
    with pytest.raises(identity._IdentityLimit):
        identity._identity_status(None, budget)


def test_directo_gap_while_preparing_removes_minute_without_moving_clocks(owned_directo, monkeypatch):
    from test_realtime_request_read_efficiency import _freeze
    a, path, _, _ = owned_directo
    client = client_for(owned_directo, "ELITE")
    mid = "af-980000021"
    with sqlite3.connect(path) as db:
        raw, observed = db.execute(
            "SELECT raw_json,last_synced_at FROM matches WHERE id=?", (mid,)).fetchone()
        anchor = datetime.fromisoformat(observed)
        stats = anchor - timedelta(seconds=420)
        doc = json.loads(raw)
        doc["stats_observed_at"] = stats.isoformat()
        db.execute("UPDATE matches SET raw_json=? WHERE id=?", (json.dumps(doc), mid))
    before = business_state(path)
    cache.invalidate_realtime_cache()
    original_project = a._v991_realtime_projection

    with monkeypatch.context() as m:
        _freeze(a, m, anchor + timedelta(seconds=62))
        first = client.get(_DIRECT_POLL)
    assert first.status_code == 200
    frame = next(x for x in first.get_json()["matches"] if x["id"] == mid)
    state = frame["realtime_state"]
    assert state["is_live"] and state["minute"] == "62"
    assert datetime.fromisoformat(state["stats_observed_at"]) == stats
    assert datetime.fromisoformat(state["provider_observed_at"]) == anchor
    assert datetime.fromisoformat(state["live_valid_until_madrid"]) == anchor + timedelta(seconds=121)

    # Reach projection four seconds after starting a near-expiry read.
    # No extra ingestion, cache reset or simulated promotion of the match.
    with monkeypatch.context() as early:
        _freeze(a, early, anchor + timedelta(seconds=118))
        def delayed(*args, **kwargs):
            early.undo()
            with monkeypatch.context() as late:
                _freeze(a, late, anchor + timedelta(seconds=122))
                return original_project(*args, **kwargs)
        early.setattr(a, "_v991_realtime_projection", delayed)
        expired = client.get(_DIRECT_POLL, headers={"If-None-Match": first.headers["ETag"]})
    assert expired.status_code == 200 and expired.headers["ETag"] != first.headers["ETag"]
    payload = expired.get_json()
    assert payload["no_external_calls"] and payload["local_recovery_pending"]
    assert payload["counts"]["stale_live"] == 1
    assert all(x["id"] != mid for x in payload["matches"])
    assert payload["last_safe_sync"] == first.get_json()["last_safe_sync"]
    assert business_state(path) == before


@pytest.mark.parametrize("noise,expected", [
    ("old-live", True), ("missing-iso", True), ("unconfirmed", False),
])
def test_visible_fixture_keeps_its_minute_opportunity_in_a_full_window(
        owned_directo, monkeypatch, noise, expected):
    """Exercise the real GET and minute admission with a local tracker double."""
    from engines import live_minute_cadence as cadence
    a, path, _, _ = owned_directo
    client = client_for(owned_directo, "ELITE")
    mid = "af-980000021"
    now = datetime.now(a.TZ).replace(microsecond=0)
    ancient = now - timedelta(days=2)
    old = noise == "old-live"
    with sqlite3.connect(path) as db:
        if old and not any(r[1] == "status_short" for r in db.execute("PRAGMA table_info(matches)")):
            db.execute("ALTER TABLE matches ADD COLUMN status_short TEXT")
        if not expected:
            db.execute("UPDATE matches SET kickoff_iso='', status='NS', raw_json='{}' WHERE id=?", (mid,))
        # Old live flags precede the subject in the live query. Date/time-only
        # subjects precede it in the nearby query on the standard App schema.
        db.executemany("""INSERT INTO matches
            (rowid,id,match_date,match_time,kickoff_iso,status,updated_at,last_synced_at,
             home_team,away_team,competition_name,source)
            VALUES(?,?,?,?,?,?,?,?,'Madrid','Barcelona','La Liga','api_football_live')""",
            ((-i if old else i + 1000, f"older-{i}", (ancient if old else now).date().isoformat(),
              now.strftime("%H:%M"), ancient.isoformat() if old else "", "2H" if old else "NS",
              ancient.isoformat(), ancient.isoformat()) for i in range(1, 601)))
    cache.invalidate_realtime_cache()
    initial = business_state(path)
    route = "/api/realtime/sports?scope=matches&consumer=directo-v2"

    def visible():
        response = client.get(route)
        assert response.status_code == 200
        data = response.get_json()
        assert data["no_external_calls"]
        return [r["realtime_state"]["provider_observed_at"] for r in data["matches"]
                if r["id"] == mid and r["realtime_state"]["is_live"]]

    before = visible()
    assert len(before) == int(expected)
    slot = now.astimezone(timezone.utc).replace(minute=5 * (now.minute // 5))
    assert cadence.claim_sports_minute(str(path), now=slot)["state"] == "FULL_ROUND"
    monkeypatch.setattr(cadence, "utc_now", lambda: slot + timedelta(minutes=1))
    attempts = []

    def tracker(db_path, **options):
        attempts.append(options)
        return {"ok": True, "status": "NO_DATA", "external_calls": 0, "fixtures_count": 0}

    monkeypatch.setattr(a, "sync_api_football_live_tracker", tracker)
    with a.app.test_request_context("/api/automation/sports/sync", method="POST"):
        result = a.bounded_sports_sync(cadence_profile="minute_v1")
        duplicate = a.bounded_sports_sync(cadence_profile="minute_v1")
    assert result["sports_cadence"]["state"] == "LIVE_ONLY"
    assert duplicate["sports_cadence"]["state"] == "DUPLICATE"
    assert result["window_before"]["complete_cached_matches"] <= 600
    assert result["window_before"]["live_refresh_priority"] is expected
    assert attempts == ([{"scheduled_minute": True, "force": False, "deep_limit": 0}] if expected else [])
    assert result["processed"] == result["external_calls"] == 0
    assert visible() == before and business_state(path) == initial


def test_minute_window_keeps_first_subject_and_full_round_order(owned_directo, monkeypatch):
    a, _, _, _ = owned_directo
    now = datetime.now(a.TZ)
    old = now - timedelta(days=3)
    rows = [{"id": str(i), "home_team": "Madrid", "away_team": "Barcelona",
             "competition_name": "La Liga", "source": "api_football_live", "status": "2H",
             "kickoff_iso": old.isoformat(), "match_date": old.date().isoformat(),
             "last_synced_at": old.isoformat()} for i in range(600)]
    newer = dict(rows[0], kickoff_iso=(now - timedelta(minutes=45)).isoformat(),
                 match_date=now.date().isoformat(), last_synced_at=now.isoformat())
    near = [newer]
    queries = []
    def read(query, params):
        queries.append(query)
        return rows if "status_short" in query else near
    monkeypatch.setattr(a, "_sports_window_rows", read)
    # A later row with the same identity cannot replace its first observation.
    assert not a.sports_sync_window_state(minute_profile=True)["live_refresh_priority"]
    near.append(dict(newer, id="distinct"))
    full = a.sports_sync_window_state()
    light = a.sports_sync_window_state(minute_profile=True)
    assert full["complete_cached_matches"] == light["complete_cached_matches"] == 600
    assert not full["live_refresh_priority"] and light["live_refresh_priority"]
    assert full["live_refresh_required"] and light["live_refresh_required"]
    assert len(queries) == 6 and all("LIMIT 600" in query for query in queries)


@pytest.mark.parametrize("old,setup,calendar_cost", [
    (600, 0, 10), (600, 6, 0), (600, 6, 10), (599, 6, 10), (600, 16, 0)
])
def test_scheduled_round_keeps_visible_tracker_ahead_of_calendar(
        owned_directo, monkeypatch, old, setup, calendar_cost):
    """Simulated initialization and calendar costs share the real request deadline."""
    from engines import live_minute_cadence as cadence
    from engines.cron_request_budget import CronRequestBudget

    a, path, _, _ = owned_directo
    now = datetime.now(a.TZ).replace(microsecond=0)
    then = now - timedelta(days=2)
    mid = "af-980000021"
    with sqlite3.connect(path) as db:
        if not any(r[1] == "status_short" for r in db.execute("PRAGMA table_info(matches)")):
            db.execute("ALTER TABLE matches ADD COLUMN status_short TEXT")
        db.executemany("""INSERT INTO matches
            (rowid,id,match_date,match_time,kickoff_iso,status,updated_at,last_synced_at,
             home_team,away_team,competition_name,source)
            VALUES(?,?,?,?,?,?,?,?,'Madrid','Barcelona','La Liga','api_football_live')""",
            ((-i, f"ancient-{i}", then.date().isoformat(), then.strftime("%H:%M"),
              then.isoformat(), '2H', then.isoformat(), then.isoformat()) for i in range(1, old + 1)))

    client = client_for(owned_directo, "ELITE")
    initial = business_state(path)

    def visible():
        response = client.get("/api/realtime/sports?scope=matches&consumer=directo-v2")
        assert response.status_code == 200 and response.get_json()["no_external_calls"]
        return [r["realtime_state"]["provider_observed_at"] for r in response.get_json()["matches"]
                if r["id"] == mid and r["realtime_state"]["is_live"]]

    before = visible()
    assert len(before) == 1
    slot = now.astimezone(timezone.utc).replace(minute=5 * (now.minute // 5))
    monkeypatch.setattr(cadence, "utc_now", lambda: slot)
    elapsed = [0.]
    calls = []

    def stage(name):
        def simulate(*args, **kwargs):
            calls.append((name, kwargs))
            if name == "calendar":
                elapsed[0] += calendar_cost
            return {"ok": True, "status": "NO_DATA", "external_calls": 0, "fixtures_count": 0}
        return simulate

    for func, name in [("sync_api_football_live_tracker", "live"),
                       ("sync_api_football_match_window", "calendar"),
                       ("refresh_api_football_statistics_if_due", "statistics"),
                       ("run_api_exploitation_if_due", "deep"), ("run_pick_grading", "grading")]:
        monkeypatch.setattr(a, func, stage(name))
    monkeypatch.setattr(a, "_api_football_deep_enrichment_candidates", lambda **kw: {})
    monkeypatch.setattr(a, "automation_safe_set", lambda *args, **kw: {"ok": True})
    monkeypatch.setattr(a, "api_exploitation_summary", lambda *args: {})
    monkeypatch.setattr(a, "_sports_entity_freshness_snapshot", lambda **kw: {})
    monkeypatch.setattr(a, "_build_sports_pipeline_diagnostics", lambda *args: {})
    with a.app.test_request_context("/api/automation/sports/sync", method="POST"):
        with CronRequestBudget(clock=lambda: elapsed[0]):
            elapsed[0] += setup
            result = a.bounded_sports_sync(cadence_profile="minute_v1")
        if setup == 16:
            assert calls == [] and result["controlled_deferrals"] == ["TIME_BUDGET"]
        else:
            assert result["sports_cadence"]["state"] == "FULL_ROUND"
            assert result["window_before"]["live_refresh_priority"] is True
            assert "minute_start_opportunity" not in result["window_before"]
            assert result["window_before"]["complete_cached_matches"] <= 600
            assert result["live"]["status"] == "NO_DATA"
            assert result["window_after"]["observation_scope"] == "BEFORE_REFRESH_REUSED"
            duplicate = a.bounded_sports_sync(cadence_profile="minute_v1")
            assert duplicate["sports_cadence"]["state"] == "DUPLICATE"
            assert calls[0] == ("live", {"scheduled_minute": True, "force": False, "deep_limit": 0})
            assert calls[1][0] == "calendar"
            assert [name for name, _ in calls].count("live") == 1
            if setup + calendar_cost == 16:
                assert len(calls) == 2 and result["statistics"]["status"] == "TIME_BUDGET"
    assert result["external_calls"] == result["processed"] == 0
    assert visible() == before and business_state(path) == initial


def test_scheduled_round_preserves_first_observation_and_clock_veto(owned_directo, monkeypatch):
    a, _, _, _ = owned_directo
    now = datetime.now(a.TZ)
    old = now - timedelta(days=2)
    rows = [{"id": str(i), "home_team": "Madrid", "away_team": "Barcelona",
             "competition_name": "La Liga", "source": "api_football_live", "status": "2H",
             "kickoff_iso": old.isoformat(), "match_date": old.date().isoformat(),
             "last_synced_at": old.isoformat()} for i in range(600)]
    newer = dict(rows[0], kickoff_iso=(now - timedelta(minutes=45)).isoformat(),
                 match_date=now.date().isoformat(), last_synced_at=now.isoformat())
    near = [newer, dict(newer, id="unknown", kickoff_iso=now.replace(tzinfo=None).isoformat())]
    queries = []

    def read(query, params):
        queries.append(query)
        return rows if "status_short" in query else near

    monkeypatch.setattr(a, "_sports_window_rows", read)
    assert not a.sports_sync_window_state(scheduled_full=True)["live_refresh_priority"]
    near.append(dict(newer, id="distinct"))
    assert a.sports_sync_window_state(scheduled_full=True)["live_refresh_priority"]
    assert not a.sports_sync_window_state()["live_refresh_priority"]
    assert len(queries) == 6 and all("LIMIT 600" in query for query in queries)


def _write_observed_fixture(db, monkeypatch, at, status, kickoff, ident=980021283):
    from engines import api_football_live_tracker_engine as live
    from test_statistics_refresh_integration import fixture_payload

    item = fixture_payload(ident, status=status)
    item['fixture']['date'] = kickoff.isoformat()
    if status == 'NS':
        item['fixture']['status'] = {'short': 'NS', 'long': 'Not Started', 'elapsed': None}
        item['goals'] = {'home': None, 'away': None}
    with monkeypatch.context() as m:
        m.setattr(live, '_now_iso', lambda: at.isoformat())
        assert live._upsert_fixture(db, item) == 1
    return 'af-' + str(ident)


@pytest.mark.parametrize('case', [
    'draft', 'incomplete', 'maintenance', 'live_only', 'empty', 'missing', 'future',
    'malformed', 'stale_clock', 'valid', 'ended', 'auxiliary', 'clock_1200', 'clock_1201',
    'provider', 'conflict', 'date_only', 'slight_future'
])
def test_general_sync_uses_observed_fixture_only(auth_server, monkeypatch, case):
    from engines import api_football_live_tracker_engine as live
    from test_realtime_request_read_efficiency import _freeze
    a, path, *_ = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now - timedelta(minutes=25)
    recent = now - timedelta(seconds=60)
    live.ensure_live_tracker_schema(str(path))
    expected = old
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        if not any(r[1] == 'live_updated_at' for r in db.execute('PRAGMA table_info(matches)')):
            db.execute('ALTER TABLE matches ADD COLUMN live_updated_at TEXT')
        if not any(r[1] == 'updated_at' for r in db.execute('PRAGMA table_info(picks)')):
            db.execute('ALTER TABLE picks ADD COLUMN updated_at TEXT')
        assert not db.execute('SELECT id FROM matches').fetchall()
        active = case in ('live_only', 'stale_clock', 'ended', 'valid', 'malformed')
        kickoff = now - timedelta(hours=1) if active else now + timedelta(hours=2)
        observed = recent if case == 'valid' else old
        if case in ('clock_1200', 'clock_1201'):
            expected = observed = now - timedelta(seconds=int(case[-4:]))
        if case != 'empty':
            mid = _write_observed_fixture(db, monkeypatch, observed, '2H' if active else 'NS', kickoff)
            row = db.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone()
            assert row['last_synced_at'] == row['updated_at'] == observed.isoformat()
            if active:
                assert row['live_updated_at'] == row['last_synced_at']
        if case in ('draft', 'empty'):
            db.execute("INSERT INTO picks(id, status, updated_at) VALUES('private','draft',?)",
                       (recent.isoformat(),))
            if case == 'empty':
                expected = None
        elif case == 'incomplete':
            db.execute("INSERT INTO matches(id,match_date,updated_at,last_synced_at) VALUES('partial',?,?,?)",
                       (now.date().isoformat(), recent.isoformat(), recent.isoformat()))
        elif case == 'maintenance':
            db.execute("UPDATE matches SET match_time='00:00', kickoff_time='00:00', match_date='2000-01-01'")
            assert a.normalize_existing_match_times_to_madrid(db) == 1
            row = db.execute('SELECT updated_at,last_synced_at FROM matches').fetchone()
            assert row[0] != old.isoformat() and row[1] == old.isoformat()
        elif case == 'live_only':
            db.execute('UPDATE matches SET live_updated_at=?', (recent.isoformat(),))
            expected = recent
        elif case == 'missing':
            db.execute("UPDATE matches SET last_synced_at='',updated_at=?", (recent.isoformat(),))
            expected = None
        elif case in ('future', 'slight_future'):
            future = now + (timedelta(hours=2) if case == 'future' else timedelta(seconds=1))
            db.execute("UPDATE matches SET last_synced_at=?", (future.isoformat(),))
            expected = None
        elif case == 'conflict':
            _write_observed_fixture(db, monkeypatch, recent, '2H', kickoff)
            expected = None
        elif case == 'date_only':
            db.execute('UPDATE matches SET last_synced_at=?', (now.date().isoformat(),))
            expected = None
        elif case == 'provider':
            if not any(r[1] == 'provider_updated_at' for r in db.execute('PRAGMA table_info(matches)')):
                db.execute('ALTER TABLE matches ADD COLUMN provider_updated_at TEXT')
            db.execute('UPDATE matches SET provider_updated_at=?', (recent.isoformat(),))
            expected = recent
        elif case == 'malformed':
            db.execute("UPDATE matches SET live_updated_at='bad',last_synced_at=?", (recent.isoformat(),))
            expected = None
        elif case == 'stale_clock':
            db.execute("UPDATE matches SET updated_at=?,last_synced_at=?", (recent.isoformat(), recent.isoformat()))
        elif case == 'ended':
            assert _write_observed_fixture(db, monkeypatch, recent, 'FT', kickoff) == mid
            expected = recent
        elif case == 'auxiliary':
            db.execute("UPDATE matches SET odds_updated_at=?,updated_at=?", (recent.isoformat(), recent.isoformat()))
        elif case == 'valid':
            expected = recent
    cache.invalidate_realtime_cache()
    initial = business_state(path)
    client = a.app.test_client()
    with monkeypatch.context() as m:
        _freeze(a, m, now)
        first = client.get('/api/realtime/sports')
        warm = client.get('/api/realtime/sports')
    assert first.status_code == warm.status_code == 200
    shown = first.get_json()
    assert warm.get_json()['cache_state'] == 'hit'
    assert warm.get_json()['last_safe_sync'] == shown['last_safe_sync']
    assert shown['no_external_calls'] and not shown.get('picks')
    assert business_state(path) == initial
    stamp = shown.get('last_safe_sync') or ''
    actual = datetime.fromisoformat(stamp) if stamp else None
    clocks = [(x['id'], x['realtime_state']['provider_observed_at'], x['is_live']) for x in shown['matches']]
    assert actual == expected
    if case in ('valid', 'live_only', 'provider', 'ended'):
        assert len(clocks) == 1 and datetime.fromisoformat(clocks[0][1]) == expected
    if case in ('valid', 'live_only'):
        assert len(shown['live']) == 1
    else:
        assert not shown['live']


def test_general_sync_summary_and_response_cache_keep_their_own_age(auth_server, monkeypatch):
    from types import SimpleNamespace
    from engines import api_football_live_tracker_engine as live
    from test_realtime_request_read_efficiency import _freeze
    a, path, *_ = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now - timedelta(minutes=25)
    kickoff = now + timedelta(hours=2)
    live.ensure_live_tracker_schema(str(path))
    with closing(sqlite3.connect(path)) as db, db:
        _write_observed_fixture(db, monkeypatch, old, 'NS', kickoff)
    cache.invalidate_realtime_cache()
    client = a.app.test_client()
    reads = []
    real = a._v991_validated_base_summary

    def observe():
        reads.append(1)
        return real()

    monkeypatch.setattr(a, '_v991_validated_base_summary', observe)

    def verify(offset, expected, builds, hit):
        before = business_state(path)
        with monkeypatch.context() as m:
            _freeze(a, m, now + timedelta(seconds=offset))
            m.setattr(cache, 'time', SimpleNamespace(monotonic=lambda: 500.0 + offset))
            response = client.get('/api/realtime/sports')
        assert response.status_code == 200 and business_state(path) == before
        payload = response.get_json()
        assert len(reads) == builds and (payload['cache_state'] == 'hit') is hit
        assert datetime.fromisoformat(payload['last_safe_sync']) == expected
        assert datetime.fromisoformat(payload['matches'][0]['realtime_state']['provider_observed_at']) == expected

    verify(0, old, 1, False)
    fresh = now + timedelta(seconds=1)
    with closing(sqlite3.connect(path)) as db, db:
        _write_observed_fixture(db, monkeypatch, fresh, 'NS', kickoff)
    # No invalidation in this experiment. A hit never moves the stored clock.
    verify(14, old, 1, True)
    verify(16, old, 1, False)
    verify(301, fresh, 2, False)


def test_general_sync_uses_only_the_read_window(auth_server, monkeypatch):
    from engines import api_football_live_tracker_engine as live
    a, path, *_ = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now - timedelta(minutes=25)
    live.ensure_live_tracker_schema(str(path))
    with closing(sqlite3.connect(path)) as db, db:
        for i in range(800):
            _write_observed_fixture(db, monkeypatch, old, 'NS', now + timedelta(minutes=30 + i),
                                    ident=981000000 + i)
        outside = _write_observed_fixture(db, monkeypatch, now, 'NS', now + timedelta(days=6))
        assert db.execute('SELECT COUNT(*) FROM matches').fetchone()[0] == 801
    cache.invalidate_realtime_cache()
    original = business_state(path)
    client = a.app.test_client()
    response = client.get('/api/realtime/sports')
    assert response.status_code == 200 and business_state(path) == original
    payload = response.get_json()
    assert len(payload['matches']) == 800
    assert outside not in {row['id'] for row in payload['matches']}
    assert datetime.fromisoformat(payload['last_safe_sync']) == old


@pytest.mark.parametrize('present', [True, False])
def test_general_sync_sportsdb_observation_not_import_time(auth_server, monkeypatch, present):
    a, path, *_ = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    kickoff = now + timedelta(hours=2)
    old = (now - timedelta(minutes=25)).isoformat() if present else ''
    with closing(sqlite3.connect(path)) as db, db:
        a._write_sportsdb_match_snapshot(db.cursor(), {
            'match_date': kickoff.date().isoformat(), 'kickoff_iso': kickoff.isoformat(),
            'competition_name': 'La Liga', 'home_team': 'Local Norte', 'away_team': 'Deportivo Sur',
            'home_team_id': '19381', 'away_team_id': '19382', 'last_synced_at': old,
        }, 'sportsdb-984314')
        observed, written = db.execute('SELECT last_synced_at,updated_at FROM matches').fetchone()
        assert observed == old and written and written != old
    cache.invalidate_realtime_cache()
    original = business_state(path)
    response = a.app.test_client().get('/api/realtime/sports')
    assert response.status_code == 200 and business_state(path) == original
    payload = response.get_json()
    assert [row['id'] for row in payload['matches']] == ['sportsdb-984314']
    if present:
        assert datetime.fromisoformat(payload['last_safe_sync']) == datetime.fromisoformat(old)
    else:
        assert not payload['last_safe_sync']
        monkeypatch.setattr(a, 'get_api_sports_status', lambda *_: {'last_sync': now.isoformat()})
        context = a.get_v932_real_sports_value_context()
        assert not context['last_safe_sync']


@pytest.mark.parametrize('mode', [
    'legacy', 'live_only', 'paired_live', 'previous_final', 'independent',
    'invalid', 'other_team', 'other_kickoff', 'provider_only', 'older_result', 'different_sync',
])
def test_general_sync_producer_preserves_original_fixture_clock(auth_server, monkeypatch, mode):
    from engines import api_football_live_tracker_engine as live
    from test_statistics_refresh_integration import fixture_payload
    a, path, *_ = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now - timedelta(minutes=25)
    observed = now - timedelta(minutes=27 if mode == 'older_result' else 1)
    has_live = mode not in ('legacy', 'provider_only')
    has_provider = mode not in ('legacy', 'live_only')
    kickoff = now - timedelta(hours=1)
    live.ensure_live_tracker_schema(str(path))
    with closing(sqlite3.connect(path)) as db, db:
        if has_live:
            db.execute('ALTER TABLE matches ADD COLUMN live_updated_at TEXT')
        if has_provider:
            db.execute('ALTER TABLE matches ADD COLUMN provider_updated_at TEXT')
        first_status = 'FT' if mode == 'previous_final' else '2H'
        mid = _write_observed_fixture(db, monkeypatch, old, first_status, kickoff)
        provider_stamp = (now - timedelta(minutes=2)).isoformat() if mode == 'independent' else old.isoformat()
        if mode == 'invalid':
            provider_stamp = 'bad'
        if has_provider:
            db.execute('UPDATE matches SET provider_updated_at=? WHERE id=?', (provider_stamp, mid))
        db.row_factory = sqlite3.Row
        before = dict(db.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone())
        assert before['status'] == first_status and before['last_synced_at'] == old.isoformat()
        if has_provider:
            assert before['provider_updated_at'] == provider_stamp
        if has_live and first_status == '2H':
            assert before['live_updated_at'] == old.isoformat()
        if mode == 'other_team':
            db.execute("UPDATE matches SET away_team_id='76543'")
        if mode == 'other_kickoff':
            db.execute('UPDATE matches SET kickoff_iso=?', ((kickoff + timedelta(minutes=5)).isoformat(),))
        if mode == 'different_sync':
            db.execute('UPDATE matches SET last_synced_at=?', ((old - timedelta(minutes=5)).isoformat(),))
    final = fixture_payload(980021283, status='FT')
    final['fixture']['date'] = kickoff.isoformat()
    calls = []

    def fixture_response(endpoint, params):
        calls.append(endpoint)
        return {'ok': True, 'response': [final]}

    monkeypatch.setattr(live, 'tracker_enabled', lambda: True)
    monkeypatch.setattr(live, '_api_get', fixture_response)
    monkeypatch.setattr(live, '_now_iso', lambda: observed.isoformat())
    result = live.sync_api_football_live_tracker(str(path), scheduled_minute=True)
    assert calls == ['fixtures'] and result['fixtures_count'] == 1
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        stored = dict(db.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone())
        assert stored['status'] == 'FT' and not stored.get('live_updated_at')
        assert stored['last_synced_at'] == observed.isoformat()
        assert ('live_updated_at' in stored) is has_live
        assert ('provider_updated_at' in stored) is has_provider
        if has_provider:
            assert stored['provider_updated_at'] == ('' if mode == 'paired_live' else provider_stamp)
    cache.invalidate_realtime_cache()
    initial = business_state(path)
    response = a.app.test_client().get('/api/realtime/sports')
    assert response.status_code == 200 and business_state(path) == initial
    payload = response.get_json()
    assert not payload['live'] and [r['id'] for r in payload['matches']] == [mid]
    assert payload['matches'][0]['is_finished'] is True
    fixture_clock = payload['matches'][0]['realtime_state']['provider_observed_at']
    if mode == 'invalid':
        assert not fixture_clock and not payload['last_safe_sync']
    else:
        expected = observed if not has_provider or mode == 'paired_live' else datetime.fromisoformat(provider_stamp)
        assert datetime.fromisoformat(fixture_clock) == expected
        assert datetime.fromisoformat(payload['last_safe_sync']) == expected
    assert calls == ['fixtures']


def test_general_sync_empty_live_round_does_not_refresh_agenda(auth_server, monkeypatch):
    from engines import api_football_live_tracker_engine as live
    a, path, *_ = auth_server
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now - timedelta(minutes=25)
    live.ensure_live_tracker_schema(str(path))
    with closing(sqlite3.connect(path)) as db, db:
        _write_observed_fixture(db, monkeypatch, old, 'NS', now + timedelta(hours=2))
    calls = []

    def empty_live(endpoint, params):
        calls.append(endpoint)
        return {'ok': True, 'response': []}

    monkeypatch.setattr(live, 'tracker_enabled', lambda: True)
    monkeypatch.setattr(live, '_api_get', empty_live)
    monkeypatch.setattr(live, '_now_iso', lambda: now.isoformat())
    outcome = live.sync_api_football_live_tracker(str(path), scheduled_minute=True)
    assert outcome['fixtures_count'] == 0 and calls == ['fixtures']
    cache.invalidate_realtime_cache()
    initial = business_state(path)
    response = a.app.test_client().get('/api/realtime/sports')
    assert response.status_code == 200 and business_state(path) == initial
    assert datetime.fromisoformat(response.get_json()['last_safe_sync']) == old
    assert calls == ['fixtures']


@pytest.mark.parametrize("role", ["anonymous", "FREE", "ELITE"])
def test_picks_watchlist_uses_only_current_request_observation_inputs(owned_directo, monkeypatch, role):
    from types import SimpleNamespace
    from test_picks_read_path_efficiency import capture, same_provider_read_cutoff
    from engines import v935_launch_trust_engine as truth
    from engines import fixture_identity_read_model as identity
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot

    a, path = _seed_details(owned_directo, monkeypatch)
    client = client_for(owned_directo, role)
    same_provider_read_cutoff(monkeypatch)
    state = business_state(path)
    original, check = a.client_pick_readiness, PreparedFixtureSnapshot._checked_identity

    def trace(legacy):
        checked, decoded, ranked = [], [], []
        rank = a.v565_league_rank

        def decode(raw, *args, **kw):
            if type(raw) is str and '"statistics": [' in raw and len(raw) >= 4096:
                decoded.append(raw)
            return json.loads(raw, *args, **kw)

        def record(self, row):
            checked.append(row["id"])
            return check(self, row)

        def ranking(match):
            ranked.append(match["id"])
            return rank(match)

        def watch(summary, **kw):
            assert identity._directo_inputs.get() is None
            with monkeypatch.context() as m:
                m.setattr(truth, "json", SimpleNamespace(loads=decode, dumps=json.dumps))
                m.setattr(a, "v565_league_rank", ranking)
                if legacy:
                    # Previously all 10 subjects got the full presentation on
                    # a separate input scope, then only six cards were shown.
                    with truth.reuse_observation_inputs():
                        ready, cards = original(summary, watchlist_limit=12, **kw)
                    assert len(cards) == 10
                    return ready, cards[:6]
                return original(summary, **kw)

        cache.invalidate_realtime_cache()
        with monkeypatch.context() as m, capture(a) as contexts:
            m.setattr(a, "client_pick_readiness", watch)
            m.setattr(PreparedFixtureSnapshot, "_checked_identity", record)
            pages = []
            for _ in range(2):
                response = client.get("/picks?q=Madrid&league=140&date_mode=today")
                assert response.status_code == 200 and truth._observation_inputs.get() is None
                pages.append(response.data)
            assert len(contexts) == 2
            data = [(c["pick_watchlist"], c["pick_readiness"], c["v925_picks"], c["v925_odds"],
                     c.get("provider_opportunities"), c["sports_metrics"]) for c in contexts]
        return (pages, data, checked), decoded, ranked

    original_view, repeated, all_ranks = trace(True)
    client_view, reads, ranks = trace(False)
    assert original_view == client_view
    assert {f"af-{981000000 + i}" for i in range(10)} <= set(client_view[2])
    assert len(set(repeated)) == 10 and len(repeated) == 40
    assert not reads
    assert len(all_ranks) == 20 and ranks == all_ranks[:6] + all_ranks[10:16]
    assert business_state(path) == state


@pytest.mark.parametrize("limit", [0, 1, 6, 12])
def test_watchlist_tail_counts_every_original_market_without_building_hidden_cards(
        app_module, monkeypatch, limit):
    from copy import deepcopy
    from test_picks_scope_forecast_presentation import match

    a = app_module
    rows = [match(a, i, quoted=i >= 6, partial=i == 8,
                  age_minutes=2880 if i == 9 else 0,
                  quote_source="Unknown owned source" if i == 10 else "The Odds API")
            for i in range(12)]
    rows[-1]["status"] = "FT"
    source = {"valid_upcoming_matches": rows}
    previous = deepcopy(source)
    full, cards = a.client_pick_readiness(source, watchlist_limit=12, locked_count=2)
    pricing, status = [], []
    evaluate, classify = a.market_implied_forecast, a.canonical_match_status

    def market(row, **kw):
        value = evaluate(row, **kw)
        pricing.append((row["id"], kw["is_upcoming"], value["state"]))
        return value

    def classify_one(row, *args, **kw):
        status.append(row["id"])
        return classify(row, *args, **kw)

    monkeypatch.setattr(a, "market_implied_forecast", market)
    monkeypatch.setattr(a, "canonical_match_status", classify_one)
    counts, shown = a.client_pick_readiness(source, watchlist_limit=limit, locked_count=2)
    assert counts == full and shown == cards[:limit] and source == previous
    assert (counts["upcoming_count"], counts["complete_market_count"]) == (12, 2)
    assert [entry[0] for entry in pricing] == [row["id"] for row in rows]
    assert pricing[8][2] == "INCOMPLETE_MARKET" and pricing[10][2] == "UNVERIFIED_SOURCE"
    assert not pricing[11][1] and pricing[9][2] != "CURRENT"
    assert status == [row["id"] for i, row in enumerate(rows) for _ in range(2 if i < limit else 1)]


def test_picks_watchlist_failure_releases_inputs_and_never_uses_changed_text(owned_directo, monkeypatch):
    from engines import v935_launch_trust_engine as truth

    a, path = _seed_details(owned_directo, monkeypatch)
    client = a.app.test_client()
    before = business_state(path)
    start = a.client_pick_readiness
    observed = []

    def interrupted(summary, **kw):
        row = dict(summary["valid_upcoming_matches"][-1])
        inputs = truth._observation_inputs.get()
        assert inputs and row["raw_json"] in inputs
        observed.append(inputs)
        raw = json.loads(row["raw_json"])
        raw["fixture"]["status"]["short"] = "FT"
        row["raw_json"] = json.dumps(raw)
        assert not a.canonical_match_status(row)["is_upcoming"]
        assert row["raw_json"] not in inputs
        raise RuntimeError("owned interruption")

    cache.invalidate_realtime_cache()
    with monkeypatch.context() as m:
        m.setattr(a, "client_pick_readiness", interrupted)
        with a.app.test_request_context("/picks"):
            with pytest.raises(RuntimeError, match="owned interruption"):
                a.picks_page()
            assert truth._observation_inputs.get() is None and observed == [{}]
    assert a.client_pick_readiness is start
    assert client.get("/picks").status_code == 200 and business_state(path) == before


def test_picks_json_counts_the_seventh_price_only_while_current(auth_server, monkeypatch):
    from test_picks_scope_forecast_presentation import match, fill_owned_database
    from test_realtime_request_read_efficiency import _freeze

    a, path, *_ = auth_server
    rows = [match(a, i, quoted=i == 7) for i in range(1, 8)]
    fill_owned_database(a, path, rows)
    anchor = datetime.now(timezone.utc).replace(microsecond=0)
    cache.invalidate_realtime_cache()
    state = business_state(path)
    client = a.app.test_client()
    for hours, complete in [(0, 1), (24, 0)]:
        with monkeypatch.context() as m:
            _freeze(a, m, anchor + timedelta(hours=hours))
            response = client.get("/api/picks")
            assert response.status_code == 200
            value = response.get_json()
            assert value["picks"] == [] and len(value["watchlist"]) == 6
            assert rows[-1]["id"] not in {card["id"] for card in value["watchlist"]}
            assert value["readiness"]["upcoming_count"] == 7
            assert value["readiness"]["complete_market_count"] == complete
    assert business_state(path) == state
