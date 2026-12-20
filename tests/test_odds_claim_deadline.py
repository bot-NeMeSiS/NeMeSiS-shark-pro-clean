"""Own-clock deadline after real fair selection, before claim reservation writes.

Actual runner, SQLite transaction and App caller; no provider/network transport.
The delegated selector runs unchanged before the test advances the parent clock.
"""
from contextlib import closing, nullcontext
from copy import deepcopy
from datetime import timedelta
import json
import sqlite3

import pytest

from engines import api_football_odds_engine as odds
from engines import cron_request_budget as request_budget
from engines.api_football_allocation_receipt import sanitize_allocation_receipt
from engines.cron_request_budget import CronRequestBudget
from tests.test_api_football_odds_refresh import store, ENV, NOW, payload


TABLES = ('api_usage_guard', odds.DAILY_TABLE, odds.STATE_TABLE, 'matches', 'odds_snapshots')


def _snapshot(path):
    with closing(sqlite3.connect(path)) as conn:
        return {name: conn.execute('SELECT * FROM '+name+' ORDER BY rowid').fetchall()
                for name in TABLES}


def _prepare(path, prior):
    with closing(sqlite3.connect(path)) as conn, conn:
        odds._ensure_schema(conn)
        if prior:
            conn.execute('''INSERT INTO api_usage_guard
                (provider,window_key,job_key,estimated_calls,actual_calls,status,details_json,created_at)
                VALUES(?,?,?,?,?,?,?,?)''',
                ('api_football', NOW.date().isoformat(), 'owned-prior-uncertain',
                 2, 0, 'ALLOWED', '{"settlement":"UNKNOWN"}', NOW.isoformat()))
            conn.execute('INSERT INTO '+odds.DAILY_TABLE+
                         '(day_utc,estimated_calls,actual_calls,updated_at) VALUES(?,?,?,?)',
                         (NOW.date().isoformat(), 2, 0, NOW.isoformat()))
            conn.execute('INSERT INTO '+odds.STATE_TABLE+
                         '(fixture_id,status,last_attempt_at,lease_token,lease_until) VALUES(?,?,?,?,?)',
                         ('owned-other', 'FETCHING', NOW.isoformat(), 'owned-uncertain-lease',
                          (NOW+timedelta(minutes=5)).isoformat()))
    return _snapshot(path)


def _instrument(monkeypatch, elapsed, *, advance_to):
    real_claim, real_select = odds._claim, odds._select_due_fairly
    observed = {'trace': [], 'claim_count': 0, 'selection_count': 0}

    def claim(conn, *args, **kwargs):
        observed['claim_count'] += 1
        assert observed['claim_count'] == 1
        assert conn.in_transaction is False  # _claim owns its new transaction.
        observed['conn'] = conn
        observed['receipt_ref'] = kwargs['allocation_evidence']
        observed['changes_before'] = conn.total_changes
        conn.set_trace_callback(observed['trace'].append)
        try:
            value = real_claim(conn, *args, **kwargs)
            observed['returned'] = deepcopy(value)
            return value
        finally:
            observed['transaction_after'] = conn.in_transaction
            observed['changes_after'] = conn.total_changes
            active_scope = request_budget._CURRENT.get()
            observed['active_scope_deferred'] = active_scope.deferred if active_scope is not None else None
            observed['scope_nested'] = active_scope.parent is not None if active_scope is not None else False
            conn.set_trace_callback(None)

    def select(*args, **kwargs):
        selected = real_select(*args, **kwargs)
        observed['selection_count'] += 1
        assert observed['conn'].in_transaction is True
        assert [item['fixture_id'] for item in selected] == ['501']
        assert all('lease_token' not in item for item in selected)
        observed['allocation_at_selection'] = deepcopy(observed['receipt_ref'])
        observed['changes_at_selection'] = observed['conn'].total_changes
        if advance_to is not None:
            elapsed[0] = advance_to
        return selected

    monkeypatch.setattr(odds, '_claim', claim)
    monkeypatch.setattr(odds, '_select_due_fairly', select)
    return observed


def _receipt_unchanged(inner, observed):
    receipt = inner['account_allocation']
    assert receipt == observed['allocation_at_selection']
    assert receipt == sanitize_allocation_receipt(receipt)
    assert receipt['state'] == 'CALCULATED_AT_CLAIM'
    assert receipt['claim_at_utc'] == NOW.isoformat()
    assert receipt['usage_scope'] == 'CONSERVATIVE_UPPER_BOUND_INCLUDING_RESERVATIONS_AND_UNCERTAINTY'
    # Unobserved numbers remain unknown; the explicit unverified flag stays False.
    numeric = receipt['numeric_capacity_observation']
    assert numeric == {'state': 'UNKNOWN_OR_NONCURRENT', 'observed_at_utc': None,
                       'daily_limit': None, 'minute_limit': None}
    assert receipt['subscription_observation']['documentary_verified'] is False
    assert receipt['account_usage_upper_bound'] is None


def _print(case, result, observed, before, after, calls):
    # The connection itself must never enter a persisted proof.
    proof = {key: value for key, value in observed.items() if key not in ('conn', 'receipt_ref')}
    print('OWNED_ODDS_CLAIM_DEADLINE', json.dumps({
        'case': case, 'result': result, 'transaction': proof,
        'rows_equal': before == after, 'before': before, 'after': after,
        'transport_calls': calls}, sort_keys=True, default=str))


def _assert_expired(inner, observed, before, after, calls):
    assert calls == []
    assert observed['claim_count'] == observed['selection_count'] == 1
    _receipt_unchanged(inner, observed)
    assert before == after  # Includes every byte/value of prior uncertain rows.
    assert observed['changes_before'] == observed['changes_at_selection'] == observed['changes_after']
    assert observed['transaction_after'] is False
    trace = [line.strip().upper() for line in observed['trace']]
    assert trace[0] == 'BEGIN IMMEDIATE' and trace[-1] == 'ROLLBACK'
    assert not any(line.startswith(('INSERT', 'UPDATE', 'DELETE', 'COMMIT')) for line in trace)
    selected, reservation, blocked, due, reserved, day = observed['returned']
    assert selected == [] and reservation is None and reserved == 0 and day == ''
    assert due == 1 and blocked == {'status': 'TIME_BUDGET', 'budget_scope': 'LOCAL_REQUEST_TIME_BUDGET'}
    assert inner['ok'] is True and inner['status'] == 'TIME_BUDGET' and inner['skipped'] is True
    assert inner['budget_scope'] == 'LOCAL_REQUEST_TIME_BUDGET'
    assert inner['selected_fixture_ids'] == inner['items'] == inner['errors'] == []
    assert inner['external_calls'] == inner['snapshots_inserted'] == inner['processed'] == 0
    assert inner['provider_http'] is None and inner['provider_http_statuses'] == []
    assert inner['provider_observation_current'] is inner['provider_quota_consulted'] is False
    assert inner['provider_observed_at'] == '' and inner['failure_category'] == ''
    assert inner['failure_categories'] == [] and inner['provider_failure_backoff'] is False
    assert inner['budget_limit'] is inner['budget_used'] is inner['budget_remaining'] is None
    assert 'local_usage_settlement' not in inner


@pytest.mark.parametrize('prior', [False, True], ids=['empty-ledger', 'uncertain-prior'])
def test_app_deadline_after_real_fair_selection_rolls_back_owned_claim(store, app_module, monkeypatch, prior):
    before = _prepare(store, prior)
    elapsed, calls = [0.0], []
    observed = _instrument(monkeypatch, elapsed, advance_to=16.25)

    def transport(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail('Expired, uncommitted claim must not reach transport')

    def engine(*args, **kwargs):
        return odds.refresh_api_football_odds_if_due(store, limit=2, env=ENV, transport=transport)

    monkeypatch.setattr(app_module, 'refresh_api_football_odds_if_due', engine)
    monkeypatch.setattr(app_module, 'odds_enabled', lambda: False)
    with CronRequestBudget(seconds=16, clock=lambda: elapsed[0]) as scope:
        result = app_module.bounded_odds_sync()
    after = _snapshot(store)
    inner = result['api_football']
    _print('app-prior-'+str(prior), result, observed, before, after, calls)
    _assert_expired(inner, observed, before, after, calls)
    assert result['ok'] is True and result['status'] == 'TIME_BUDGET'
    assert observed['active_scope_deferred'] is True and observed['scope_nested'] is True
    assert scope.deferred is False  # The actual inner App scope owns the deferral.


@pytest.mark.parametrize('remaining', [0.249, 0.250, None], ids=['below-threshold', 'threshold', 'no-scope'])
def test_claim_selection_retains_original_threshold_and_unscoped_behavior(store, monkeypatch, remaining):
    before = _prepare(store, False)
    elapsed, calls = [0.0], []
    observed = _instrument(monkeypatch, elapsed, advance_to=None if remaining is None else 16.0-remaining)

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return payload()

    scope = CronRequestBudget(seconds=16, clock=lambda: elapsed[0]) if remaining is not None else nullcontext()
    with scope:
        inner = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    after = _snapshot(store)
    _print('remaining-'+str(remaining), inner, observed, before, after, calls)
    _receipt_unchanged(inner, observed)
    if remaining is not None and remaining < 0.25:
        _assert_expired(inner, observed, before, after, calls)
    else:
        assert calls == [('odds', {'fixture': '501'}, 4)]
        assert inner['status'] == 'OK' and inner['ok'] is True
        assert inner['external_calls'] == inner['snapshots_inserted'] == 1
        assert inner['selected_fixture_ids'] == ['501']
        assert observed['transaction_after'] is False
        assert observed['changes_after']-observed['changes_before'] == 3
        assert observed['returned'][1] is not None and observed['returned'][4:] == (1, NOW.date().isoformat())
        assert observed['trace'][-1].strip().upper() == 'COMMIT'
        with closing(sqlite3.connect(store)) as conn:
            assert conn.execute('SELECT estimated_calls,actual_calls FROM api_usage_guard').fetchall() == [(1, 1)]
            assert conn.execute('SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE).fetchall() == [(1, 1)]
