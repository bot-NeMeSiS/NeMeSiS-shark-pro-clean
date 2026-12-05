"""Owned producer-to-consumer quote revision ordering, with no external network."""
import json
import sqlite3
from datetime import timedelta, timezone

import pytest
from engines import api_football_odds_engine as odds
from engines import client_combi_store as client
from test_api_football_odds_refresh import store, NOW, ENV
from test_api_football_double_chance import dual_payload
from test_odds_identity_candidate_bound import native_client_fixture
from test_match_record_ingestion import no_network


@pytest.mark.parametrize('family', ['1X2', 'DOUBLE_CHANCE'])
def test_later_receipt_of_older_provider_revision_preserves_current_quote(store, monkeypatch, family):
    native_client_fixture(store)
    observed = [NOW]
    monkeypatch.setattr(odds, '_now', lambda: observed[0])
    calls = []
    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        body = dual_payload()
        if len(calls) == 2:
            body['response'][0]['update'] = (NOW - timedelta(hours=4)).isoformat()
            body['response'][0]['bookmakers'][0]['bets'][0]['values'][0]['odd'] = '2.50'
            body['response'][0]['bookmakers'][0]['bets'][1]['values'][0]['odd'] = '1.50'
        return body
    env = {**ENV, 'API_FOOTBALL_ODDS_REFRESH_SECONDS': '600'}
    first = odds.refresh_api_football_odds_if_due(store, env=env, transport=transport)
    before = client.read_center(store, 'client', now=NOW, catalogue_filters={})['catalogue']
    original = [c for m in before['matches'] for g in m['groups'] for c in g['choices'] if c['market'] == family]
    assert len(original) == 3 and all(c['eligible'] for c in original)
    observed[0] += timedelta(minutes=10)
    second = odds.refresh_api_football_odds_if_due(store, env=env, transport=transport)
    assert first['external_calls'] == second['external_calls'] == 1
    assert calls == [('odds', {'fixture': '501'}, 4)] * 2
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT COUNT(*) FROM odds_snapshots').fetchone()[0] == 4
        latest = json.loads(conn.execute("SELECT odds_h2h_json FROM matches WHERE id='af-501'").fetchone()[0])
        assert latest['home'] == 2.1
        assert latest['odds_updated_at'] == odds._stamp(NOW - timedelta(minutes=5))
    after = client.read_center(store, 'client', now=observed[0], catalogue_filters={})['catalogue']
    current = [c for m in after['matches'] for g in m['groups'] for c in g['choices'] if c['market'] == family]
    assert len(current) == 3
    assert all(c['eligible'] for c in current), current
    assert [(c['quote_id'], c['odds'], c['observed_at']) for c in current] == [(c['quote_id'], c['odds'], c['observed_at']) for c in original]


def _observation(ident, receipt, original, family, *, price='2.1', closed=False, source='API-Football'):
    body = {'odds_updated_at': original, 'market_closed': closed}
    dc = family == 'double_chance'
    if dc:
        body.update(market=family, prices={'1X': price, 'X2': '1.9', '12': '1.25'})
    return {'id': ident, 'match_id': 'af-501', 'bookmaker': 'Own house', 'market': family,
            'home_team': 'Granada', 'away_team': 'Malaga', 'source': source,
            'created_at': receipt.isoformat(), 'payload_json': json.dumps(body),
            'home_price': None if dc else price, 'draw_price': None if dc else '3.25',
            'away_price': None if dc else '3.8'}


def _project(rows, family):
    from engines import combi_match_catalogue
    pick = {'market': family, 'selection': '1X' if family == 'double_chance' else '1',
            'bookmaker': 'Own house'}
    match = {'id': 'af-501', 'home_team': 'Granada', 'away_team': 'Malaga'}
    result = client._quote(pick, match, rows)
    assert result == combi_match_catalogue._market_quote(pick, match, rows)
    return result


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
@pytest.mark.parametrize('transition', ['latest_close', 'old_positive_after_close',
                                      'equal_positive_after_close', 'new_open', 'unknown_close'])
def test_provider_revision_order_never_bypasses_closure(family, transition):
    original = NOW - timedelta(minutes=5)
    rows = [_observation('current', NOW, original.isoformat(), family)]
    closure_time = None if transition == 'unknown_close' else (original - timedelta(minutes=5)).isoformat()
    rows.append(_observation('closed', NOW + timedelta(minutes=1), closure_time, family, closed=True))
    if transition != 'latest_close':
        replay_time = original + timedelta(minutes=1) if transition == 'new_open' else original
        if transition == 'old_positive_after_close':
            replay_time -= timedelta(hours=4)
        rows.append(_observation('opening', NOW + timedelta(minutes=2), replay_time.isoformat(), family))
    quote = _project(rows, family)
    assert quote['closed'] is (transition != 'new_open')
    assert quote['id'] == ('opening' if transition == 'new_open' else 'closed')


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
@pytest.mark.parametrize('problem', ['missing_clock', 'broken_payload', 'invalid_price', 'equal_clock_conflict', 'receipt_conflict'])
def test_uncertain_latest_evidence_is_not_replaced_by_a_favorable_price(family, problem):
    original = (NOW - timedelta(minutes=5)).isoformat()
    first = _observation('current', NOW, original, family)
    later = _observation('uncertain', NOW + timedelta(minutes=1), original, family, price='2.4')
    if problem == 'missing_clock':
        body = json.loads(later['payload_json']); body['odds_updated_at'] = None
        later['payload_json'] = json.dumps(body)
    elif problem == 'broken_payload':
        later['payload_json'] = 'not-json'
    elif problem == 'invalid_price':
        if family == 'double_chance':
            body = json.loads(later['payload_json']); body['prices']['1X'] = False
            later['payload_json'] = json.dumps(body)
        else:
            later['home_price'] = False
    rows = [first, later]
    if problem == 'receipt_conflict':
        first['created_at'] = later['created_at']
    quote = _project(rows, family)
    if problem == 'missing_clock' or (problem == 'broken_payload' and family == '1x2'):
        assert quote['id'] == 'uncertain' and quote['observed_at'] is None
    else:
        assert quote == {}


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
def test_revision_order_does_not_cross_identity_source_or_market(family):
    original = NOW - timedelta(minutes=5)
    first = _observation('current', NOW, original.isoformat(), family)
    foreign = _observation('foreign', NOW + timedelta(minutes=1), (NOW - timedelta(days=1)).isoformat(), family, closed=True)
    for field in ('match_id', 'bookmaker', 'home_team', 'away_team', 'market'):
        bad = {**foreign, field: 'unrelated'}
        assert _project([first, bad], family)['id'] == 'current'
    different_source = _observation('other-source', NOW + timedelta(minutes=1), (NOW - timedelta(days=1)).isoformat(), family, source='The Odds API')
    assert _project([first, different_source], family)['id'] == 'other-source'


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
def test_later_original_revision_and_equivalent_clock_preserve_current_authority(family):
    first = _observation('first', NOW, (NOW - timedelta(minutes=5)).isoformat(), family)
    later = _observation('new', NOW + timedelta(minutes=1), (NOW - timedelta(minutes=4)).isoformat(), family, price='2.4')
    assert _project([first, later], family)['id'] == 'new'
    same = _observation('same', NOW + timedelta(minutes=2), (NOW - timedelta(minutes=4)).astimezone(timezone(timedelta(hours=2))).isoformat(), family, price='2.4')
    quote = _project([same, first, later], family)
    assert quote['id'] == 'same' and quote['odds'] == '2.4'


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
def test_full_observation_window_decodes_each_bound_revision_once(family, monkeypatch):
    original = (NOW - timedelta(minutes=5)).isoformat()
    first = _observation('current', NOW, original, family)
    rows = [first] + [_observation(str(i), NOW + timedelta(seconds=i + 1),
              (NOW - timedelta(hours=4)).isoformat(), family) for i in range(3999)]
    calls = [0]
    decode = client._json
    def counted(value):
        calls[0] += 1
        return decode(value)
    monkeypatch.setattr(client, '_json', counted)
    pick = {'market': family, 'selection': '1X' if family == 'double_chance' else '1', 'bookmaker': 'Own house'}
    match = {'id': 'af-501', 'home_team': 'Granada', 'away_team': 'Malaga'}
    quote = client._quote(pick, match, rows)
    assert quote['id'] == 'current'
    assert calls[0] <= len(rows) + 6
    assert client._quote(pick, match, rows, complete=False) == {'observations_complete': False}


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
@pytest.mark.parametrize('field', ['clock', 'source'])
def test_conflicting_latest_cohort_clock_or_source_is_unknown(family, field):
    first = _observation('one', NOW, (NOW - timedelta(minutes=5)).isoformat(), family)
    other = _observation('two', NOW, (NOW - timedelta(minutes=4 if field == 'clock' else 5)).isoformat(), family,
                         source='The Odds API' if field == 'source' else 'API-Football')
    assert _project([first, other], family) == {}


def test_saved_mixed_draft_revalidates_without_rewriting_history_after_old_revision(store, monkeypatch):
    import uuid
    from test_api_football_double_chance import acquire
    from engines.combi_draft_review import review_draft
    monkeypatch.setitem(ENV, 'API_FOOTBALL_ODDS_REFRESH_SECONDS', '600')
    acquire(store, second=True)
    cat = client.read_center(store, 'client', now=NOW, catalogue_filters={})['catalogue']
    by = {(c['match_id'], c['market'], c['selection']): c for m in cat['matches'] for g in m['groups'] for c in g['choices']}
    legs = [by['af-501', '1X2', '1']['id'], by['af-502', 'DOUBLE_CHANCE', '1X']['id']]
    values = {'pick_ids': legs, 'stake': '0.10'}
    preview = client.make_preview(store, 'client', values, now=NOW)
    saved = client.save_draft(store, 'client', {**values, 'revision': preview['revision'], 'request_id': uuid.uuid4().hex}, now=NOW)
    later = NOW + timedelta(minutes=10)
    monkeypatch.setattr(odds, '_now', lambda: later)
    calls = []
    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        value = dual_payload()
        value['response'][0]['fixture']['id'] = int(params['fixture'])
        value['response'][0]['update'] = (NOW - timedelta(hours=4)).isoformat()
        return value
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert result['external_calls'] == len(calls) == 2 and result['snapshots_inserted'] == 4
    review = review_draft(store, 'client', saved['id'], now=later)
    assert review['blocked_count'] == review['changed_count'] == 0 and review['can_prepare']
    assert review['preview']['revision'] == preview['revision']
    reopened = client.read_center(store, 'client', now=later)['saved'][0]
    assert reopened['id'] == saved['id'] and reopened['payload'] == preview
    expired = review_draft(store, 'client', saved['id'], now=NOW + timedelta(hours=4))
    assert expired['blocked_count'] == 2 and expired['can_prepare'] is False
    assert client.read_center(store, 'client', now=later)['saved'][0]['payload'] == preview


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
@pytest.mark.parametrize('closed', [False, True])
def test_old_positive_after_uncertain_receipt_cannot_clear_prior_evidence(family, closed):
    original = NOW - timedelta(minutes=5)
    rows = [_observation('current', NOW, original.isoformat(), family)]
    if closed:
        rows.append(_observation('closed', NOW + timedelta(seconds=1), original.isoformat(), family, closed=True))
    rows += [_observation('unknown', NOW + timedelta(seconds=2), None, family),
             _observation('replay', NOW + timedelta(seconds=3), (original - timedelta(hours=4)).isoformat(), family)]
    quote = _project(rows, family)
    assert quote['id'] == 'unknown' and quote['observed_at'] is None
    assert quote['closed'] is closed


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
def test_original_clock_after_unknown_closure_receipt_proves_reopening(family):
    rows = [_observation('current', NOW, (NOW - timedelta(minutes=5)).isoformat(), family),
            _observation('closed', NOW + timedelta(minutes=1), None, family, closed=True),
            _observation('opening', NOW + timedelta(minutes=3), (NOW + timedelta(minutes=2)).isoformat(), family)]
    quote = _project(rows, family)
    assert quote['id'] == 'opening' and quote['closed'] is False
    assert quote['observed_at'] == (NOW + timedelta(minutes=2)).isoformat()


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
@pytest.mark.parametrize('after', [False, True])
@pytest.mark.parametrize('additional_close', [False, True])
def test_other_source_needs_original_after_closure_receipt_to_reopen(family, after, additional_close):
    rows = [_observation('current', NOW, (NOW - timedelta(minutes=5)).isoformat(), family),
            _observation('closed', NOW + timedelta(minutes=1), (NOW - timedelta(minutes=4)).isoformat(), family, closed=True),
            _observation('other', NOW + timedelta(minutes=3),
                (NOW + timedelta(minutes=2) if after else NOW - timedelta(minutes=2)).isoformat(), family, source='The Odds API')]
    if additional_close:
        rows.insert(2, _observation('second-closed', NOW + timedelta(minutes=2),
                    (NOW - timedelta(minutes=6)).isoformat(), family, closed=True, source='The Odds API'))
    quote = _project(rows, family)
    assert quote['closed'] is (not after)
    assert quote['id'] == ('other' if after else 'second-closed' if additional_close else 'closed')


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
def test_adding_closure_never_admits_an_already_blocked_revision(family):
    from itertools import product
    # Independent negative-evidence invariant across576 finite clock/source partitions.
    for first_clock, extra_source, extra_clock, final_source, final_clock in product(
            [1, None], ['A', 'B', 'C'], [-2, 1, 2, None], ['A', 'B', 'C'], [-1, 1, 2, 3]):
        def original(minutes):
            return (NOW + timedelta(minutes=minutes)).isoformat() if minutes is not None else None
        initial = [_observation('current', NOW, original(0), family, source='A'),
                   _observation('closed', NOW + timedelta(minutes=2), original(first_clock), family, closed=True, source='A')]
        final = _observation('opening', NOW + timedelta(minutes=4), original(final_clock), family, source=final_source)
        before = _project(initial + [final], family)
        extra = _observation('extra-close', NOW + timedelta(minutes=3), original(extra_clock), family, closed=True, source=extra_source)
        after = _project(initial + [extra, final], family)
        if before['closed']:
            assert after['closed'], (first_clock, extra_source, extra_clock, final_source, final_clock)


@pytest.mark.parametrize('family', ['1x2', 'double_chance'])
def test_extra_closure_cannot_restore_an_eligible_market_in_the_real_catalogue(store, family):
    native_client_fixture(store)
    def put(row):
        with sqlite3.connect(store) as conn:
            conn.execute('INSERT INTO odds_snapshots (' + ','.join(row) + ') VALUES (' + ','.join('?' for _ in row) + ')', list(row.values()))
    put(_observation('current', NOW, NOW.isoformat(), family, source='API-Football'))
    put(_observation('opening', NOW + timedelta(minutes=4), (NOW - timedelta(minutes=1)).isoformat(), family, source='The Odds API'))
    def choices():
        cat = client.read_center(store, 'client', now=NOW + timedelta(minutes=4), catalogue_filters={})['catalogue']
        return [c for m in cat['matches'] for g in m['groups'] for c in g['choices']]
    control = choices()
    assert len(control) == 3 and all(c['eligible'] for c in control)
    assert all(c['odds_source'] == 'The Odds API' for c in control)
    put(_observation('closed-A', NOW + timedelta(minutes=2), (NOW + timedelta(minutes=1)).isoformat(), family, closed=True, source='API-Football'))
    assert all(not c['eligible'] for c in choices())
    put(_observation('closed-B', NOW + timedelta(minutes=3), (NOW - timedelta(minutes=2)).isoformat(), family, closed=True, source='The Odds API'))
    blocked = choices()
    assert len(blocked) == 3 and all(not c['eligible'] for c in blocked)
    assert all(any('cerrado o suspendido' in reason for reason in c['reasons']) for c in blocked)
