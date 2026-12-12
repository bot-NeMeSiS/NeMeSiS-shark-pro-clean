"""Real owned HTTP reads; no provider, forged context or row-only memoization.

Run with the original LOCAL SAFE supervisor. Timings are observations, while
the regression assertion concerns a discarded derivation, never an OS deadline.
"""
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
import json
import sqlite3
import sys
import time
import hashlib

import pytest

from test_directo_render_context import owned_directo, client_for
from test_v1000_auth_layout_browser import auth_server
from test_picks_read_path_efficiency import business_state


def _cohort(owned, count=180):
    a, path, _users, _password = owned
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        original = dict(conn.execute('SELECT * FROM matches WHERE id=?', ('af-980000021',)).fetchone())
        for number in range(count):
            row = dict(original)
            fixture = 981000000 + number
            kickoff = now + timedelta(hours=2, minutes=number)
            row.update(id='af-' + str(fixture), external_id=str(fixture),
                       home_team='Owned Home ' + str(number), away_team='Owned Away ' + str(number),
                       match_date=kickoff.date().isoformat(), kickoff_iso=kickoff.isoformat(),
                       kickoff_time=kickoff.strftime('%H:%M'), status='NS', minute=None,
                       home_score=None, away_score=None,
                       updated_at=now.isoformat(), last_synced_at=now.isoformat())
            raw = json.loads(row['raw_json'])
            raw['fixture'].update(id=fixture, date=kickoff.isoformat(), status={'short': 'NS', 'elapsed': None})
            raw['teams']['home']['name'] = row['home_team']
            raw['teams']['away']['name'] = row['away_team']
            raw['goals'] = {'home': None, 'away': None}
            raw['owned_context'] = 'own payload ' * 60
            row['raw_json'] = json.dumps(raw)
            conn.execute('INSERT INTO matches(' + ','.join(row) + ') VALUES(' + ','.join('?' for _ in row) + ')', tuple(row.values()))
    return a, path, now


def _freeze(a, monkeypatch, anchor):
    """Only evaluation datetime aliases; clocks for durations/expiry stay real."""
    native = datetime
    class ClockMeta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, native)
        def __subclasscheck__(cls, value):
            return issubclass(value, native)
    class EvaluationClock(native, metaclass=ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return anchor.astimezone(tz) if tz else anchor.replace(tzinfo=None)
    for module in list(sys.modules.values()):
        name = getattr(module, '__name__', '')
        if (module is a or name.startswith('engines.')) and getattr(module, 'datetime', None) is native:
            monkeypatch.setattr(module, 'datetime', EvaluationClock)


@contextmanager
def _phases(a, monkeypatch):
    """Delegating spans are inclusive and are not added as independent time."""
    from engines import v934_realtime_sports_engine as cache
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
    data = defaultdict(lambda: {'calls': 0, 'wall': 0.0, 'cpu': 0.0})
    subjects = set()
    def observe(real, name):
        @wraps(real)
        def observed(*args, **kwargs):
            phase = name(*args, **kwargs) if callable(name) else name
            start, cpu = time.perf_counter(), time.thread_time()
            try:
                return real(*args, **kwargs)
            finally:
                data[phase]['calls'] += 1
                data[phase]['wall'] += time.perf_counter() - start
                data[phase]['cpu'] += time.thread_time() - cpu
        return observed
    with monkeypatch.context() as spies:
        for symbol in ('get_public_home_sports_summary', '_v932_read_table_rows',
                       '_v991_finish_summary', '_v991_operation_for',
                       'build_sports_home_sections', '_v991_legacy_sports_metrics_contract',
                       'build_v934_realtime_snapshot', 'jsonify'):
            spies.setattr(a, symbol, observe(getattr(a, symbol), symbol))
        def metric_phase(*args, **kwargs):
            return 'cache_acceptance_metrics' if a._v991_cache_acceptance.get() else 'discarded_prepared_metrics'
        spies.setattr(a, 'build_sports_metrics_contract', observe(a.build_sports_metrics_contract, metric_phase))
        spies.setattr(cache, 'clone_snapshot', observe(cache.clone_snapshot, 'cache_clone'))
        real_check = PreparedFixtureSnapshot._checked_identity
        def checked(self, row):
            subjects.add(str(row.get('id') or ''))
            return real_check(self, row)
        spies.setattr(PreparedFixtureSnapshot, '_checked_identity', checked)
        views = a.app.view_functions
        spies.setitem(views, 'api_v934_realtime_sports', observe(views['api_v934_realtime_sports'], 'view'))
        yield data, subjects


def test_plain_http_omits_only_discarded_prepared_metric_derivation(owned_directo, monkeypatch, tmp_path):
    a, path, now = _cohort(owned_directo)
    _freeze(a, monkeypatch, now)
    client = a.app.test_client()
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    before = business_state(path)
    with _phases(a, monkeypatch) as (phases, subjects):
        started = time.perf_counter()
        response = client.get('/api/realtime/sports', base_url='http://127.0.0.1')
        elapsed = time.perf_counter() - started
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['scope'] == 'all' and payload['no_external_calls'] is True
    assert payload['counts']['synchronized'] >= 182
    assert any(row['id'] == 'af-980000021' for row in payload['live'])
    assert len(subjects) >= 182, 'Each original subject must still get a fresh C3 check'
    assert phases['cache_acceptance_metrics']['calls'] == 1, 'Keep original producer acceptance boundary'
    assert business_state(path) == before
    (tmp_path / 'realtime-plain-phases.json').write_text(json.dumps({
        'scope': 'OWNED actual App/SQLite HTTP, default all; fixed evaluation clock; real duration clocks',
        'seconds': elapsed, 'phases_inclusive_not_additive': dict(phases),
        'checked_distinct_subjects': len(subjects), 'response_bytes': len(response.get_data()),
        'same_business_state': True,
    }, indent=2), encoding='utf-8')
    assert phases['discarded_prepared_metrics']['calls'] == 0, dict(phases)


@pytest.mark.parametrize('query,method', [
    ({}, 'HEAD'), ({'consumer': 'unknown'}, 'GET'), ({'consumer': ''}, 'GET'),
    ({'consumer': 'directo-v2', 'scope': 'all'}, 'GET'),
    ({'scope': 'live'}, 'GET'), ({'scope': ' ALL '}, 'GET'),
])
def test_other_request_shapes_keep_full_derivation(owned_directo, monkeypatch, query, method):
    a, _path, now = _cohort(owned_directo, count=3)
    _freeze(a, monkeypatch, now)
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    with _phases(a, monkeypatch) as (phases, _subjects):
        response = a.app.test_client().open('/api/realtime/sports', method=method,
            query_string=query, base_url='http://127.0.0.1')
    assert response.status_code == 200
    assert phases['discarded_prepared_metrics']['calls'] == 1
    assert phases['cache_acceptance_metrics']['calls'] == 1


@pytest.mark.parametrize('role', ['anonymous', 'FREE', 'PRO', 'ELITE', 'ADMIN'])
def test_plain_response_and_etag_equal_full_derivation_on_cold_and_warm_reads(
    owned_directo, monkeypatch, tmp_path, role,
):
    a, path, now = _cohort(owned_directo, count=60)
    client = client_for(owned_directo, role)
    _freeze(a, monkeypatch, now)
    from engines import v934_realtime_sports_engine as cache
    key = 'v934:sports:' + hashlib.sha256(str(a.DB_PATH).encode()).hexdigest()[:12]
    source = a.get_public_home_sports_summary
    def full(*args, **kwargs):
        kwargs.pop('_home_only', None)
        return source(*args, **kwargs)
    before = business_state(path)
    results, facts = {}, []
    for mode in ('full', 'current'):
        cache.invalidate_realtime_cache()
        with monkeypatch.context() as branch:
            if mode == 'full':
                branch.setattr(a, 'get_public_home_sports_summary', full)
            for phase in ('cold', 'base_cache_warm', 'outer_cache_warm'):
                if phase == 'base_cache_warm':
                    cache.invalidate_realtime_cache(key)
                started = time.perf_counter()
                response = client.get('/api/realtime/sports', base_url='http://127.0.0.1')
                elapsed = time.perf_counter() - started
                assert response.status_code == 200
                results[mode, phase] = (response.get_data(), response.headers['ETag'])
                payload = response.get_json()
                assert payload['counts']['synchronized'] >= 62
                assert payload['cache_state'] == ('hit' if phase == 'outer_cache_warm' else 'refreshed')
                facts.append({'mode': mode, 'phase': phase, 'seconds': elapsed,
                              'bytes': len(response.get_data()), 'sha256': hashlib.sha256(response.get_data()).hexdigest()})
                assert response.headers['Vary'] == 'Accept, Cookie'
    for phase in ('cold', 'base_cache_warm', 'outer_cache_warm'):
        assert results['current', phase] == results['full', phase]
    assert business_state(path) == before
    (tmp_path / 'realtime-owned-equivalence.json').write_text(json.dumps({
        'role': role, 'same_payload_and_etag': True, 'same_business_state': True,
        'scope': 'OWNED unprofiled actual HTTP, same database/cohort/principal/evaluationclock; real elapsed',
        'observations': facts,
    }, indent=2), encoding='utf-8')


def test_default_summary_and_explicit_realtime_input_keep_requested_metrics(owned_directo, monkeypatch):
    a, _path, now = _cohort(owned_directo, count=3)
    _freeze(a, monkeypatch, now)
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    with a.app.test_request_context('/picks'):
        summary = a.get_public_home_sports_summary()
        assert summary['sports_metrics']['identity_coverage']['state'] == 'PREPARED'
        metrics = summary['sports_metrics']
        snapshot = a.get_v934_realtime_context(summary)
        assert snapshot['sports_metrics']['contract'] == metrics['contract']
        assert snapshot['counts']['live'] == len(snapshot['live']) == 1
        assert summary['sports_metrics'] is metrics


def test_transient_identity_change_still_vetoes_local_recovery(owned_directo, monkeypatch):
    a, path, now = _cohort(owned_directo, count=3)
    expired = (now - timedelta(seconds=121)).isoformat()
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE matches SET updated_at=?,last_synced_at=? WHERE id=?',
                     (expired, expired, 'af-980000021'))
    _freeze(a, monkeypatch, now)
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    client = a.app.test_client()
    before = business_state(path)
    legitimate = client.get('/api/realtime/sports', base_url='http://127.0.0.1')
    assert legitimate.status_code == 200
    assert legitimate.get_json()['local_recovery_pending'] is True
    assert legitimate.get_json()['counts']['live'] == 0
    invalidate_realtime_cache()
    builder = a.build_v934_realtime_snapshot
    observed = []
    def changed(source, *args, **kwargs):
        observed.append({'prepared': kwargs.get('fixture_snapshot') is not None})
        row = next(item for item in source['retained_live_observations'] if item['id'] == 'af-980000021')
        original = row['external_id']
        observed.append({'before': kwargs['fixture_snapshot'].context_for(row).state})
        row['external_id'] = '999999'
        try:
            observed.append({'after': kwargs['fixture_snapshot'].context_for(row).state})
            return builder(source, *args, **kwargs)
        finally:
            row['external_id'] = original
    monkeypatch.setattr(a, 'build_v934_realtime_snapshot', changed)
    response = client.get('/api/realtime/sports', base_url='http://127.0.0.1')
    assert response.status_code == 200
    payload = response.get_json()
    # This owned catalog has no resolved competition authority. Preparation
    # still binds the original identity; do not manufacture RESOLVED evidence.
    assert observed == [{'prepared': True}, {'before': 'UNKNOWN'}, {'after': 'UNKNOWN_IDENTITY_CHANGED'}]
    assert not any(row['id'] == 'af-980000021' for row in payload['live'])
    assert payload['counts']['live'] == len(payload['live']) == 0
    assert payload['local_recovery_pending'] is False
    assert payload['poll_after_seconds'] == 180
    assert business_state(path) == before
