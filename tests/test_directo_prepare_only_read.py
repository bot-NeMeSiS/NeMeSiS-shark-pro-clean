"""Owned Directo HTTP: omit only a Home derivation discarded by this consumer."""
from collections import defaultdict
from contextlib import contextmanager
from functools import wraps
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from flask import template_rendered
import pytest

from test_directo_render_context import owned_directo, client_for
from test_realtime_request_read_efficiency import _cohort, _freeze
from test_picks_read_path_efficiency import business_state
from test_v1000_auth_layout_browser import auth_server


@contextmanager
def observed(a, monkeypatch):
    spans = defaultdict(lambda: {'calls': 0, 'wall_ms': 0.0, 'cpu_ms': 0.0})
    def wrap(name, real):
        @wraps(real)
        def call(*args, **kwargs):
            key = name
            if name == 'build_sports_home_sections':
                key += ':cache_acceptance' if a._v991_cache_acceptance.get() else ':request'
            start, cpu = time.perf_counter(), time.thread_time()
            try:
                return real(*args, **kwargs)
            finally:
                spans[key]['calls'] += 1
                spans[key]['wall_ms'] += (time.perf_counter() - start) * 1000
                spans[key]['cpu_ms'] += (time.thread_time() - cpu) * 1000
        return call
    with monkeypatch.context() as spies:
        for name in ('get_public_home_sports_summary', 'build_sports_home_sections',
                     '_v991_operation_for', '_v991_realtime_projection',
                     'v931_live_context', 'get_sports_metrics_contract',
                     '_v991_saved_statistics', 'get_favorites', 'render_template'):
            spies.setattr(a, name, wrap(name, getattr(a, name)))
        yield spans


def request_evidence(a, client, monkeypatch, url='/directo'):
    captured = []
    def capture(sender, template, context, **kwargs):
        if template.name == 'live.html':
            data = context['data']
            live = data['live_experience']
            captured.append(dict(
                metrics=data['sports_metrics'],
                fixture_identity=data['v934_realtime']['fixture_identity'],
                cards=[dict(id=row.get('id'), source=row.get('source'),
                            clock=row.get('last_synced_at'), state=row.get('realtime_state'))
                       for row in live['matches']],
                retained=live.get('retained_observations'),
                bootstrap=live['fixture_bootstrap'],
                scope=data['v932_authenticated_scope']))
    template_rendered.connect(capture, a.app, weak=False)
    try:
        with observed(a, monkeypatch) as spans:
            start = time.perf_counter()
            response = client.get(url)
            elapsed = (time.perf_counter() - start) * 1000
    finally:
        template_rendered.disconnect(capture, a.app)
    assert response.status_code == 200 and len(captured) == 1
    assert b'NEMESIS-DIRECTO-LIVE-ONLY-V1' in response.data
    return dict(elapsed_ms=elapsed, spans=dict(spans), output=captured[0],
                html_sha256=hashlib.sha256(response.data).hexdigest(),
                html_bytes=len(response.data))


def same_directo_response(new, old):
    # This route returns HTML, never the Home-quality diagnostic. The full
    # response bytes and every other captured metric/identity/clock stay equal.
    # Keep the deliberately unrequested Home-only field explicit in evidence;
    # do not call the whole internal metrics dictionaries identical.
    assert new['html_sha256'] == old['html_sha256']
    assert new['html_bytes'] == old['html_bytes']
    new_output, old_output = dict(new['output']), dict(old['output'])
    new_metrics, old_metrics = dict(new_output['metrics']), dict(old_output['metrics'])
    assert new_metrics.pop('sports_quality') == {}
    quality = old_metrics.pop('sports_quality')
    assert set(quality) == {'live_real', 'live_conflicts', 'tier_sa_available',
                            'tier_sa_surfaced', 'unknown', 'stale', 'last_sync', 'external_calls'}
    assert quality['external_calls'] == 0
    new_output['metrics'], old_output['metrics'] = new_metrics, old_metrics
    assert new_output == old_output


@pytest.mark.parametrize('count,role', [(398, 'anonymous'), (398, 'ELITE'),
                                      (0, 'anonymous'), (0, 'ELITE')],
                         ids=['public-400', 'elite-400', 'public-2', 'elite-2'])
def test_directo_omits_request_home_derivation(owned_directo, monkeypatch, tmp_path, count, role):
    a, path, anchor = _cohort(owned_directo, count=count)
    assert a.local_safe_mode_enabled()
    assert Path(path).resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    _freeze(a, monkeypatch, anchor)
    client = client_for(owned_directo, role)
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    before = business_state(path)
    invalidate_realtime_cache()
    cold = request_evidence(a, client, monkeypatch)
    warm = request_evidence(a, client, monkeypatch)
    assert business_state(path) == before
    with sqlite3.connect(path) as conn:
        subjects = conn.execute("SELECT COUNT(*) FROM matches WHERE id IN ('af-980000021','af-980000022') OR id LIKE 'af-981000%'").fetchone()[0]
    assert subjects == count + 2
    evidence = dict(scope='Actual own App/SQLite HTTP, frozen evaluation datetime; real elapsed clocks',
                    subject_count=subjects, role=role, cold=cold, warm=warm,
                    phases_are_inclusive_not_additive=True, production_acceptance=False)
    target = tmp_path / 'directo-home-cost.json'
    target.write_text(json.dumps(evidence, indent=2, default=str), encoding='utf-8')
    print('OWNED_DIRECTO_HOME_COST', json.dumps(dict(role=role, subjects=subjects,
          cold_ms=cold['elapsed_ms'], warm_ms=warm['elapsed_ms'],
          cold_home=cold['spans'].get('build_sports_home_sections:request'),
          warm_home=warm['spans'].get('build_sports_home_sections:request'),
          evidence=str(target))))
    # Cache-acceptance validation and actual metrics remain real. Only the
    # prepared consumer's unused Home derivation must be absent.
    assert cold['spans'].get('build_sports_home_sections:request', {}).get('calls', 0) == 0
    assert warm['spans'].get('build_sports_home_sections:request', {}).get('calls', 0) == 0
    assert cold['spans']['get_sports_metrics_contract']['calls'] == 1
    assert warm['spans']['get_sports_metrics_contract']['calls'] == 1


@pytest.mark.parametrize('role', ['anonymous', 'ELITE'])
def test_directo_same_output_and_paired_cost_on_real_http(owned_directo, monkeypatch, tmp_path, role):
    a, path, anchor = _cohort(owned_directo, count=398)
    _freeze(a, monkeypatch, anchor)
    client = client_for(owned_directo, role)
    getter = a.get_public_home_sports_summary
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    before = business_state(path)
    samples = []
    for order in (('candidate', 'legacy'), ('legacy', 'candidate')):
        pair = {}
        for mode in order:
            with monkeypatch.context() as sample:
                if mode == 'legacy':
                    def legacy(*args, **kwargs):
                        if kwargs.get('_prepare_only') is True:
                            kwargs.pop('_prepare_only')
                            kwargs['_home_only'] = True
                        return getter(*args, **kwargs)
                    sample.setattr(a, 'get_public_home_sports_summary', legacy)
                invalidate_realtime_cache()
                cold = request_evidence(a, client, sample)
                warm = request_evidence(a, client, sample)
                pair[mode] = dict(cold=cold, warm=warm)
        (tmp_path / ('paired-'+str(len(samples))+'.json')).write_text(json.dumps(pair, indent=2, default=str), encoding='utf-8')
        for phase in ('cold', 'warm'):
            new, old = pair['candidate'][phase], pair['legacy'][phase]
            same_directo_response(new, old)
            assert new['spans'].get('build_sports_home_sections:request', {}).get('calls', 0) == 0
            assert old['spans']['build_sports_home_sections:request']['calls'] == 1
            assert new['spans']['get_sports_metrics_contract']['calls'] == old['spans']['get_sports_metrics_contract']['calls'] == 1
        assert pair['candidate']['cold']['spans'].get('build_sports_home_sections:cache_acceptance', {}).get('calls', 0) == pair['legacy']['cold']['spans'].get('build_sports_home_sections:cache_acceptance', {}).get('calls', 0)
        samples.append(dict(order=order, samples=pair))
    assert business_state(path) == before
    target = tmp_path / 'directo-paired-real-http.json'
    target.write_text(json.dumps(dict(role=role, subjects=400, samples=samples,
        scope='Same actual App/SQLite/client/evaluationclock; AB and BA order, separate cold/warm reads',
        phases_are_inclusive_not_additive=True, production_acceptance=False), indent=2, default=str), encoding='utf-8')
    print('OWNED_DIRECTO_PAIRED', str(target))


@pytest.mark.parametrize('role', ['anonymous', 'ADMIN'])
def test_default_consumer_still_builds_full_home_quality_after_directo(owned_directo, monkeypatch, role):
    a, path, anchor = _cohort(owned_directo, count=0)
    _freeze(a, monkeypatch, anchor)
    client = client_for(owned_directo, role)
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    with client:
        assert client.get('/directo').status_code == 200
        summary = a.get_public_home_sports_summary()
        quality = summary['sports_home']['quality']
        assert quality and a._v991_operation_for(summary) is not None
        assert a.get_sports_metrics_contract(summary)['sports_quality'] == quality


@pytest.mark.parametrize('mode', ['empty', 'finished', 'filtered'])
def test_directo_other_views_keep_the_original_http(owned_directo, monkeypatch, mode):
    a, path, anchor = _cohort(owned_directo, count=0)
    _freeze(a, monkeypatch, anchor)
    if mode == 'empty':
        with sqlite3.connect(path) as conn:
            raw = json.loads(conn.execute('SELECT raw_json FROM matches WHERE id=?', ('af-980000021',)).fetchone()[0])
            kickoff = anchor.replace(microsecond=0) + __import__('datetime').timedelta(hours=2)
            raw['fixture'].update(date=kickoff.isoformat(), status={'short':'NS','elapsed':None})
            raw['goals'] = {'home':None,'away':None}
            conn.execute('UPDATE matches SET status=?,minute=NULL,home_score=NULL,away_score=NULL,kickoff_iso=?,kickoff_time=?,match_date=?,raw_json=? WHERE id=?',
                ('NS',kickoff.isoformat(),kickoff.strftime('%H:%M'),kickoff.date().isoformat(),json.dumps(raw),'af-980000021'))
    url = '/directo?f=finished' if mode == 'finished' else '/directo?q=NO_OWN_MATCH' if mode == 'filtered' else '/directo'
    client, getter = client_for(owned_directo, 'anonymous'), a.get_public_home_sports_summary
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    new = request_evidence(a, client, monkeypatch, url)
    def legacy(*args, **kwargs):
        if kwargs.get('_prepare_only') is True:
            kwargs.pop('_prepare_only'); kwargs['_home_only'] = True
        return getter(*args, **kwargs)
    with monkeypatch.context() as sample:
        sample.setattr(a, 'get_public_home_sports_summary', legacy)
        invalidate_realtime_cache()
        old = request_evidence(a, client, sample, url)
    same_directo_response(new, old)


def test_changed_summary_membership_is_not_reprepared_by_directo(owned_directo, monkeypatch):
    a, path, anchor = _cohort(owned_directo, count=0)
    _freeze(a, monkeypatch, anchor)
    client, getter = client_for(owned_directo, 'anonymous'), a.get_public_home_sports_summary
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    outputs = {}
    for mode in ('candidate', 'legacy'):
        changed = []
        def mutate_after_prepare(*args, **kwargs):
            prepare = kwargs.get('_prepare_only') is True
            if prepare and mode == 'legacy':
                kwargs.pop('_prepare_only'); kwargs['_home_only'] = True
            summary = getter(*args, **kwargs)
            if prepare:
                originals = summary['all_valid_matches']
                assert originals and a._v991_operation_for(summary) is not None
                summary['all_valid_matches'] = list(originals) + [dict(originals[0])]
                assert a._v991_operation_for(summary) is None
                changed.append(True)
            return summary
        with monkeypatch.context() as sample:
            sample.setattr(a, 'get_public_home_sports_summary', mutate_after_prepare)
            invalidate_realtime_cache()
            outputs[mode] = request_evidence(a, client, sample)
        assert changed == [True]
        assert outputs[mode]['output']['metrics']['identity_coverage']['state'] == 'UNPREPARED'
    same_directo_response(outputs['candidate'], outputs['legacy'])


def test_directo_keeps_the_same_response_with_an_actual_saved_favorite(owned_directo, monkeypatch):
    a, path, anchor = _cohort(owned_directo, count=0)
    _freeze(a, monkeypatch, anchor)
    owner = owned_directo[2]['client']['id']
    saved = a.add_favorite('match', 'af-980000021', label='Partido propio QA', user_id=owner)
    assert saved and saved['value'] == 'af-980000021'
    before_favorites = a.get_favorites(user_id=owner)
    client, getter = client_for(owned_directo, 'ELITE'), a.get_public_home_sports_summary
    before = business_state(path)
    from engines.v934_realtime_sports_engine import invalidate_realtime_cache
    invalidate_realtime_cache()
    new = request_evidence(a, client, monkeypatch)
    def legacy(*args, **kwargs):
        if kwargs.get('_prepare_only') is True:
            kwargs.pop('_prepare_only'); kwargs['_home_only'] = True
        return getter(*args, **kwargs)
    with monkeypatch.context() as sample:
        sample.setattr(a, 'get_public_home_sports_summary', legacy)
        invalidate_realtime_cache()
        old = request_evidence(a, client, sample)
    same_directo_response(new, old)
    assert a.get_favorites(user_id=owner) == before_favorites
    assert business_state(path) == before
