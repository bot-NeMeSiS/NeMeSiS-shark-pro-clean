"""Renewal must follow the saved provider clock, never a later cache receipt."""
from datetime import timedelta
from test_api_football_odds_refresh import store, payload, ENV, NOW, query
from engines import api_football_odds_engine as odds
from engines.v935_launch_trust_engine import get_odds_freshness


def test_runner_does_not_defer_a_nearly_expired_quote_for_three_more_hours(store, monkeypatch):
    original = NOW - timedelta(hours=2, minutes=59)
    calls = []
    def transport(*args, **kwargs):
        calls.append(True)
        return payload(update=original.isoformat())
    first = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert first['external_calls'] == 1 and first['snapshots_inserted'] == 1
    assert get_odds_freshness(original, NOW, odds=2.1, source='API-Football')['status'] == 'FRESH'
    expiry = original + timedelta(hours=3)
    state = query(store, 'SELECT next_due_at FROM '+odds.STATE_TABLE+" WHERE fixture_id='501'")[0][0]
    assert odds._parse_stamp(state) <= expiry
    later = NOW + timedelta(minutes=2)
    monkeypatch.setattr(odds, '_now', lambda: later)
    assert get_odds_freshness(original, later, odds=2.1, source='API-Football')['status'] == 'STALE'
    second = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert second['external_calls'] == 1
    assert second['snapshots_inserted'] == 0
    assert len(calls) == 2
    assert query(store, "SELECT odds_updated_at FROM matches WHERE id='af-501'")[0][0] == original.isoformat().replace('+00:00','Z')


def test_unchanged_expired_quote_does_not_retry_every_tick_or_rejuvenate(store, monkeypatch):
    original = NOW - timedelta(hours=4)
    calls=[]
    def transport(*args, **kwargs):
        calls.append(True); return payload(update=original.isoformat())
    first=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert first['items'][0]['renewal_basis']=='UNUSABLE_QUOTE_BACKOFF'
    assert first['items'][0]['next_due_at']==odds._stamp(NOW+timedelta(seconds=900))
    monkeypatch.setattr(odds,'_now',lambda: NOW+timedelta(minutes=5))
    assert odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)['external_calls']==0
    later=NOW+timedelta(minutes=16)
    monkeypatch.setattr(odds,'_now',lambda: later)
    second=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=transport)
    assert second['external_calls']==1 and second['snapshots_inserted']==0
    assert second['items'][0]['next_due_at']==odds._stamp(later+timedelta(seconds=900))
    assert query(store,"SELECT odds_updated_at FROM matches WHERE id='af-501'")[0][0]==odds._stamp(original)
    assert query(store,'SELECT COUNT(*) FROM odds_snapshots')==[(1,)]
    assert len(calls)==2


import pytest
@pytest.mark.parametrize('fresh_seconds', ['900','21600','86400','1','invalid'])
def test_renewal_uses_same_consumer_policy_even_with_longer_refresh(store, monkeypatch, fresh_seconds):
    from engines.v935_launch_trust_engine import api_football_odds_fresh_seconds
    monkeypatch.setenv('API_FOOTBALL_ODDS_FRESH_SECONDS',fresh_seconds)
    env={**ENV,'API_FOOTBALL_ODDS_FRESH_SECONDS':fresh_seconds,'API_FOOTBALL_ODDS_REFRESH_SECONDS':'86400'}
    original=NOW-timedelta(seconds=10)
    result=odds.refresh_api_football_odds_if_due(store,env=env,transport=lambda *a,**k:payload(update=original.isoformat()))
    expected=original+timedelta(seconds=api_football_odds_fresh_seconds())
    assert result['items'][0]['next_due_at']==odds._stamp(expected)
    assert get_odds_freshness(original,expected,odds=2.1,source='API-Football')['status']=='FRESH'
    assert get_odds_freshness(original,expected+timedelta(seconds=1),odds=2.1,source='API-Football')['is_publishable'] is False


def test_shorter_existing_refresh_is_not_extended(store):
    result=odds.refresh_api_football_odds_if_due(store,env={**ENV,'API_FOOTBALL_ODDS_REFRESH_SECONDS':'600'},transport=lambda *a,**k:payload(update=NOW.isoformat()))
    assert result['items'][0]['next_due_at']==odds._stamp(NOW+timedelta(seconds=600))


def test_future_provider_clock_does_not_postpone_renewal_for_hours(store):
    future=NOW+timedelta(hours=1)
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=lambda *a,**k:payload(update=future.isoformat()))
    assert result['items'][0]['renewal_basis']=='UNUSABLE_QUOTE_BACKOFF'
    assert result['items'][0]['next_due_at']==odds._stamp(NOW+timedelta(seconds=900))
    assert query(store,"SELECT odds_updated_at FROM matches WHERE id='af-501'")[0][0]==odds._stamp(future)


def test_legacy_due_and_failure_cooldowns_are_not_reset(store, monkeypatch):
    first=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=lambda *a,**k:payload())
    legacy_due=NOW+timedelta(hours=3)
    import sqlite3
    with sqlite3.connect(store) as conn:
        conn.execute('UPDATE '+odds.STATE_TABLE+' SET next_due_at=?', (odds._stamp(legacy_due),))
    monkeypatch.setattr(odds,'_now',lambda: NOW+timedelta(hours=1))
    calls=[]
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=lambda *a,**k:calls.append(True))
    assert result['external_calls']==0 and not calls
    assert query(store,'SELECT next_due_at FROM '+odds.STATE_TABLE+" WHERE fixture_id='501'")[0][0]==odds._stamp(legacy_due)


def test_extreme_future_timestamp_cannot_overflow_renewal(store):
    result=odds.refresh_api_football_odds_if_due(store,env=ENV,transport=lambda *a,**k:payload(update='9999-12-31T23:59:59Z'))
    assert result['items'][0]['renewal_basis']=='UNUSABLE_QUOTE_BACKOFF'
    assert result['items'][0]['quote_fresh_until'] is None
    assert result['items'][0]['next_due_at']==odds._stamp(NOW+timedelta(seconds=900))
