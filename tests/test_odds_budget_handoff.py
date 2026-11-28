"""The local guard is not a provider contract, through the real Cron handoff."""
import pytest
from tests.test_api_football_odds_refresh import _master_odds_result


@pytest.mark.parametrize('scope,limit,used', [
    ('LOCAL_FEATURE_GUARD', 60, 60), ('LOCAL_APPLICATION_GUARD', 600, 605),
    ('LOCAL_FEATURE_GUARD', 0, 0),
])
def test_local_odds_budget_survives_both_handoffs(app_module, monkeypatch, scope, limit, used):
    blocked = {'ok': True, 'status': 'DAILY_BUDGET', 'external_calls': 0,
               'budget_scope': scope, 'budget_limit': limit, 'budget_used': used,
               'budget_remaining': 0, 'provider_quota_consulted': False}
    raw = {'ok': True, 'status': 'DAILY_BUDGET', 'external_calls': 0,
           'provider_results': {'api_football': blocked,
                               'the_odds_api': {'status': 'UNFUNDED_NOT_CONFIGURED', 'external_calls': 0}}}
    compact, master = _master_odds_result(app_module, raw, monkeypatch)
    for result in (compact, master):
        assert result['api_football_budget_scope'] == scope
        assert result['api_football_budget_limit'] == limit
        assert result['api_football_budget_used'] == used
        assert result['api_football_budget_remaining'] == 0
        assert result['api_football_provider_quota_consulted'] is False
        assert result['api_football_provider_http'] is None
        assert result['api_football_provider_observation_current'] is False


@pytest.mark.parametrize('bad', [None, True, -1, 1.5, '600', float('nan')])
def test_unknown_odds_counter_is_not_coerced_to_zero(app_module, monkeypatch, bad):
    blocked = {'ok': True, 'status': 'DAILY_BUDGET', 'external_calls': 0,
               'budget_scope': 'LOCAL_APPLICATION_GUARD', 'budget_limit': bad,
               'budget_used': 600, 'budget_remaining': 0, 'provider_quota_consulted': False}
    compact, master = _master_odds_result(app_module, {'ok': True, 'provider_results': {
        'api_football': blocked, 'the_odds_api': {'status': 'UNFUNDED_NOT_CONFIGURED'}}}, monkeypatch)
    for result in (compact, master):
        assert result['api_football_budget_limit'] is None
        assert result['api_football_provider_observation_current'] is False


@pytest.mark.parametrize('status,scope', [('OK', 'LOCAL_APPLICATION_GUARD'),
    ('DAILY_BUDGET', 'PROVIDER_QUOTA'), ('DAILY_BUDGET', 'PRIVATE_MUST_NOT_ESCAPE')])
def test_unattested_or_noncurrent_guard_does_not_become_a_local_limit(app_module, monkeypatch, status, scope):
    raw = {'ok': True, 'provider_results': {'api_football': {
        'status': status, 'budget_scope': scope, 'budget_limit': 600,
        'budget_used': 600, 'budget_remaining': 0, 'provider_quota_consulted': False},
        'the_odds_api': {'status': 'UNFUNDED_NOT_CONFIGURED'}}}
    compact, master = _master_odds_result(app_module, raw, monkeypatch)
    for result in (compact, master):
        assert result['api_football_budget_scope'] == ''
        assert result['api_football_budget_limit'] is None
        assert result['api_football_provider_quota_consulted'] is None
        assert 'PRIVATE_MUST_NOT_ESCAPE' not in repr(result)
