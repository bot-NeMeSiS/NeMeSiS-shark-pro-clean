"""New own-clock partition: local candidate work consumes the original budget.

Actual App caller, odds runner, claim/settlement and disposable SQLite. Only the
transport and the time spent by one real local phase are supplied by the test.
"""
import json
import sqlite3

import pytest

from engines import api_football_odds_engine as odds
from engines.cron_request_budget import CronRequestBudget
from tests.test_api_football_odds_refresh import store, ENV, NOW, payload


@pytest.mark.parametrize('expires_after', ['candidates', 'claim'])
def test_real_app_pretransport_deadline_admission(store, app_module, monkeypatch, expires_after):
    app = app_module
    elapsed = [0.0]
    transport_calls = []
    claim_calls = []
    original_candidates, original_claim = odds._candidates, odds._claim

    def candidates(*args, **kwargs):
        value = original_candidates(*args, **kwargs)
        assert value  # Identity/window/due candidates were actually read.
        if expires_after == 'candidates': elapsed[0] = 16.25
        return value

    def claim(*args, **kwargs):
        claim_calls.append(True)
        value = original_claim(*args, **kwargs)
        if expires_after == 'claim': elapsed[0] = 16.25
        return value

    def transport(*args, **kwargs):
        transport_calls.append((args, kwargs))
        pytest.fail('A known exhausted local budget must not reach transport')

    def engine(*args, **kwargs):
        return odds.refresh_api_football_odds_if_due(store, limit=2, env=ENV, transport=transport)

    monkeypatch.setattr(odds, '_candidates', candidates)
    monkeypatch.setattr(odds, '_claim', claim)
    monkeypatch.setattr(app, 'refresh_api_football_odds_if_due', engine)
    monkeypatch.setattr(app, 'odds_enabled', lambda: False)
    # Keep the actual nested 16-second App scope; the parent test clock models
    # elapsed local work without sleeping or giving the runner extra time.
    with CronRequestBudget(seconds=16, clock=lambda: elapsed[0]) as scope:
        result = app.bounded_odds_sync()
    with sqlite3.connect(store) as conn:
        guard = conn.execute('SELECT estimated_calls,actual_calls FROM api_usage_guard').fetchall()
        daily = conn.execute('SELECT estimated_calls,actual_calls FROM '+odds.DAILY_TABLE).fetchall()
        state = conn.execute('SELECT status,lease_token,lease_until,next_due_at FROM '+odds.STATE_TABLE).fetchall()
        snapshots = conn.execute('SELECT COUNT(*) FROM odds_snapshots').fetchone()[0]
    inner = result['api_football']
    evidence = {'case':expires_after, 'outer_status':result['status'], 'outer_ok':result['ok'],
                'inner':inner, 'claim_calls':len(claim_calls), 'transport_calls':len(transport_calls),
                'guard':guard, 'daily':daily, 'state':state, 'snapshots':snapshots,
                'parent_deferred':scope.deferred, 'elapsed_model_seconds':elapsed[0]}
    print('OWNED_ODDS_PRECALL', json.dumps(evidence, sort_keys=True))
    assert transport_calls == [] and inner['external_calls'] == 0 and snapshots == 0
    assert inner['provider_http'] is None and inner['provider_http_statuses'] == []
    assert inner['provider_observation_current'] is False
    if expires_after == 'candidates':
        # New acceptance invariant: no reservation is authorized once local
        # candidate reading has consumed the already-existing whole budget.
        assert claim_calls == []
        assert guard == daily == state == []
        assert inner['selected_fixture_ids'] == [] and inner['items'] == []
        assert inner['ok'] is True and inner['status'] == 'TIME_BUDGET'
        assert result['ok'] is True and result['status'] == 'TIME_BUDGET'
    else:
        # A committed reservation already exists: preserve conservative ledger
        # settlement uncertainty. A later check must never turn it into PASS.
        assert len(claim_calls) == 1
        assert guard == daily == [(1,0)]
        assert len(state) == 1 and state[0][0] == 'TIME_BUDGET'
        assert inner['selected_fixture_ids'] == ['501']
        assert inner['local_usage_settlement'] == 'TIME_BUDGET' and inner['ok'] is False
        assert result['ok'] is False and result['status'] == 'PROVIDER_FAILURE'
        assert inner['errors'] == ['API_FOOTBALL_ODDS_USAGE_SETTLEMENT_UNCONFIRMED']


@pytest.mark.parametrize('remaining', [0.249, 0.250])
def test_candidate_read_keeps_existing_exhaustion_threshold(store, monkeypatch, remaining):
    elapsed = [0.0]
    original = odds._candidates
    calls = []
    def candidates(*args, **kwargs):
        value = original(*args, **kwargs)
        elapsed[0] = 16.0 - remaining
        return value
    def transport(endpoint, params, timeout):
        calls.append((endpoint,params,timeout))
        return payload()
    monkeypatch.setattr(odds, '_candidates', candidates)
    with CronRequestBudget(seconds=16,clock=lambda:elapsed[0]):
        result = odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    with sqlite3.connect(store) as conn:
        guard = conn.execute('SELECT estimated_calls,actual_calls FROM api_usage_guard').fetchall()
        snapshots = conn.execute('SELECT COUNT(*) FROM odds_snapshots').fetchone()[0]
    if remaining < 0.25:
        assert calls == [] and guard == [] and snapshots == 0
        assert result['status'] == 'TIME_BUDGET' and result['ok'] is True
    else:
        assert calls == [('odds',{'fixture':'501'},4)]
        assert guard == [(1,1)] and snapshots == 1
        assert result['status'] == 'OK' and result['provider_http'] == 200


def test_expired_candidate_read_preserves_existing_uncertain_reservations(store, monkeypatch):
    with sqlite3.connect(store) as conn:
        odds._ensure_schema(conn)
        conn.execute("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,details_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     ('api_football',NOW.date().isoformat(),'owned-prior-uncertain',2,0,'ALLOWED','{}',NOW.isoformat()))
        conn.execute('INSERT INTO '+odds.DAILY_TABLE+'(day_utc,estimated_calls,actual_calls,updated_at) VALUES(?,?,?,?)',
                     (NOW.date().isoformat(),2,0,NOW.isoformat()))
        conn.execute('INSERT INTO '+odds.STATE_TABLE+'(fixture_id,status,last_attempt_at,lease_token,lease_until) VALUES(?,?,?,?,?)',
                     ('owned-other','FETCHING',NOW.isoformat(),'owned-uncertain-lease',NOW.isoformat()))
        before = {table:conn.execute('SELECT * FROM '+table).fetchall() for table in ('api_usage_guard',odds.DAILY_TABLE,odds.STATE_TABLE)}
    elapsed = [0.0]
    original = odds._candidates
    def candidates(*args, **kwargs):
        value = original(*args, **kwargs)
        elapsed[0] = 16.25
        return value
    def forbidden(*args, **kwargs):
        pytest.fail('Known exhausted candidate read reached claim or transport')
    monkeypatch.setattr(odds,'_candidates',candidates)
    monkeypatch.setattr(odds,'_claim',forbidden)
    with CronRequestBudget(seconds=16,clock=lambda:elapsed[0]):
        result = odds.refresh_api_football_odds_if_due(store,env=ENV,transport=forbidden)
    with sqlite3.connect(store) as conn:
        after = {table:conn.execute('SELECT * FROM '+table).fetchall() for table in before}
    assert before == after
    assert result['status'] == 'TIME_BUDGET' and result['external_calls'] == 0
    assert result['selected_fixture_ids'] == []
