"""OWNED dual-market contracts: one response, distinct prices, no provider network.
Market9912 is synthetic/opaque, not a documented provider-ID mapping.
"""
import json,sqlite3,uuid
from pathlib import Path
import pytest
from jinja2 import Environment,FileSystemLoader,select_autoescape
from engines import api_football_odds_engine as odds
from engines.madrid_time_engine import format_madrid_sync_label
from test_api_football_odds_refresh import store,NOW,ENV,payload
from test_odds_identity_candidate_bound import native_client_fixture

@pytest.fixture
def consumers():
    from engines import combi_advisor_engine,client_combi_store,combi_match_catalogue,editorial_quote_publication,combi_draft_review
    return {m.__name__.rsplit('.',1)[-1]:m for m in (combi_advisor_engine,client_combi_store,combi_match_catalogue,editorial_quote_publication,combi_draft_review)}

def dual_payload(include_dc=True):
    value = payload()
    if include_dc:
        value['response'][0]['bookmakers'][0]['bets'].append({'id': 9912, 'name': 'Double Chance', 'values': [{'value': 'Home/Draw', 'odd': '1.30'}, {'value': 'Draw/Away', 'odd': '1.90'}, {'value': 'Home/Away', 'odd': '1.25'}]})
    return value

@pytest.mark.parametrize('include_dc', [True, False])
def test_one_original_transport_preserves_separate_market_prices(store, include_dc):
    native_client_fixture(store)
    calls = []

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return dual_payload(include_dc)
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert calls == [('odds', {'fixture': '501'}, 4)] and result['external_calls'] == 1
    with sqlite3.connect(store) as conn:
        assert conn.execute("SELECT home_price,draw_price,away_price FROM odds_snapshots WHERE market='1x2'").fetchall() == [('2.1', '3.25', '3.8')]
        legacy = json.loads(conn.execute("SELECT odds_h2h_json FROM matches WHERE id='af-501'").fetchone()[0])
        assert legacy['market'] == '1X2' and (legacy['home'], legacy['draw'], legacy['away']) == (2.1, 3.25, 3.8)
        assert conn.execute('SELECT estimated_calls,actual_calls FROM ' + odds.DAILY_TABLE).fetchall() == [(1, 1)]
        observed = {row[0] for row in conn.execute('SELECT market FROM odds_snapshots')}
        assert observed == ({'1x2', 'double_chance'} if include_dc else {'1x2'})
        if include_dc:
            row = conn.execute("SELECT home_price,draw_price,away_price,payload_json FROM odds_snapshots WHERE market='double_chance'").fetchone()
            assert row[:3] == (None, None, None)
            market = json.loads(row[3])
            assert market['market'] == 'double_chance' and market['prices'] == {'1X': '1.3', 'X2': '1.9', '12': '1.25'}

def _run_owned_response(path, value):
    calls = []

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return value
    result = odds.refresh_api_football_odds_if_due(path, env=ENV, transport=transport)
    assert calls == [('odds', {'fixture': '501'}, 4)] and result['external_calls'] == 1
    return result

@pytest.mark.parametrize('bad', ['incomplete', 'conflict', 'partial_match', 'boolean', 'book_conflict'])
def test_invalid_dc_does_not_remove_or_relabel_the_valid_1x2(store, bad):
    from copy import deepcopy
    native_client_fixture(store)
    value = dual_payload()
    book = value['response'][0]['bookmakers'][0]
    dc = book['bets'][-1]
    if bad == 'incomplete':
        dc['values'].pop()
    elif bad == 'conflict':
        dc['values'].append({'value': '1X', 'odd': '1.4'})
    elif bad == 'partial_match':
        dc['name'] = 'Double Chance - First Half'
    elif bad == 'boolean':
        dc['values'][0]['odd'] = True
    else:
        duplicate = deepcopy(book)
        duplicate['bets'][-1]['values'][0]['odd'] = '1.4'
        value['response'][0]['bookmakers'].append(duplicate)
    _run_owned_response(store, value)
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT DISTINCT market FROM odds_snapshots').fetchall() == [('1x2',)]
        assert conn.execute('SELECT home_price,draw_price,away_price FROM odds_snapshots').fetchall() == [('2.1', '3.25', '3.8')]
        current = json.loads(conn.execute("SELECT odds_h2h_json FROM matches WHERE id='af-501'").fetchone()[0])
        assert current['market'] == '1X2' and (current['home'], current['draw'], current['away']) == (2.1, 3.25, 3.8)

def test_both_market_families_stay_within_the_original60_record_ceiling(store):
    from copy import deepcopy
    native_client_fixture(store)
    value = dual_payload()
    book = value['response'][0]['bookmakers'][0]
    value['response'][0]['bookmakers'] = [dict(deepcopy(book), id=i, name='Own house ' + str(i)) for i in range(1, 61)]
    result = _run_owned_response(store, value)
    assert result['snapshots_inserted'] == 60
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT COUNT(*) FROM odds_snapshots').fetchone()[0] == 60
        assert conn.execute('SELECT DISTINCT market FROM odds_snapshots').fetchall() == [('1x2',)]

def test_received_time_does_not_rejuvenate_the_original_stale_clock(store):
    from datetime import timedelta
    from engines.client_combi_store import read_center
    native_client_fixture(store)
    value = dual_payload()
    original = odds._stamp(NOW - timedelta(hours=4))
    value['response'][0]['update'] = original
    _run_owned_response(store, value)
    with sqlite3.connect(store) as conn:
        dc = json.loads(conn.execute("SELECT payload_json FROM odds_snapshots WHERE market='double_chance'").fetchone()[0])
        assert dc['odds_updated_at'] == original and dc['last_update'] == original
        assert conn.execute("SELECT created_at FROM odds_snapshots WHERE market='double_chance'").fetchone()[0] == odds._stamp(NOW)
    cat = read_center(store, 'client', now=NOW, catalogue_filters={'q': 'Granada'})['catalogue']
    assert all((not c['eligible'] for g in cat['matches'][0]['groups'] for c in g['choices']))

def test_invalid_duplicate_dc_cannot_borrow_valid_bookmaker_authority(store):
    from copy import deepcopy
    native_client_fixture(store)
    value = dual_payload()
    duplicate = deepcopy(value['response'][0]['bookmakers'][0])
    duplicate['bets'][-1]['values'].pop()
    value['response'][0]['bookmakers'].append(duplicate)
    _run_owned_response(store, value)
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT DISTINCT market FROM odds_snapshots').fetchall() == [('1x2',)]
        assert conn.execute('SELECT home_price,draw_price,away_price FROM odds_snapshots').fetchall() == [('2.1', '3.25', '3.8')]

def test_dual_market_receipt_does_not_count_dc_as_a_second_1x2_bookmaker(store):
    native_client_fixture(store)
    result = _run_owned_response(store, dual_payload())
    assert result['snapshots_inserted'] == 2
    assert result['bookmakers_with_1x2'] == 1
    assert result['items'][0]['bookmakers_with_1x2'] == 1

def test_ignored_dc_insert_is_not_reported_as_persisted(store):
    native_client_fixture(store)
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TRIGGER own_ignore_dc BEFORE INSERT ON odds_snapshots WHEN NEW.market='double_chance' BEGIN SELECT RAISE(IGNORE); END")
    result = _run_owned_response(store, dual_payload())
    assert result['snapshots_inserted'] == 1
    assert result['bookmakers_with_1x2'] == 1
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT DISTINCT market FROM odds_snapshots').fetchall() == [('1x2',)]
        assert conn.execute('SELECT estimated_calls,actual_calls FROM ' + odds.DAILY_TABLE).fetchall() == [(1, 1)]

def test_extra_dc_write_abort_preserves_the_valid_1x2_transaction(store):
    native_client_fixture(store)
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TRIGGER own_abort_dc BEFORE INSERT ON odds_snapshots WHEN NEW.market='double_chance' BEGIN SELECT RAISE(ABORT,'OWNED_DC_STORAGE_FAILURE'); END")
    result = _run_owned_response(store, dual_payload())
    assert result['snapshots_inserted'] == 1 and result['bookmakers_with_1x2'] == 1
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT DISTINCT market FROM odds_snapshots').fetchall() == [('1x2',)]
        assert conn.execute('SELECT home_price,draw_price,away_price FROM odds_snapshots').fetchall() == [('2.1', '3.25', '3.8')]
        assert conn.execute('SELECT estimated_calls,actual_calls FROM ' + odds.DAILY_TABLE).fetchall() == [(1, 1)]

def test_extra_dc_write_full_rollback_is_not_reported_as_preserved_data(store):
    native_client_fixture(store)
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TRIGGER own_rollback_dc BEFORE INSERT ON odds_snapshots WHEN NEW.market='double_chance' BEGIN SELECT RAISE(ROLLBACK,'OWNED_TRANSACTION_LOST'); END")
    result = _run_owned_response(store, dual_payload())
    assert result['snapshots_inserted'] == 0
    assert 'bookmakers_with_1x2' not in result
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT COUNT(*) FROM odds_snapshots').fetchone()[0] == 0
        assert conn.execute('SELECT estimated_calls,actual_calls FROM ' + odds.DAILY_TABLE).fetchall() == [(1, 1)]

@pytest.mark.parametrize('kind', ['exact_price', 'distinct_conflict'])
def test_dc_preserves_decimal_precision_and_does_not_merge_distinct_quotes(store, kind):
    from copy import deepcopy
    native_client_fixture(store)
    value = dual_payload()
    dc = value['response'][0]['bookmakers'][0]['bets'][-1]
    dc['values'][0]['odd'] = '1.234567890123456789012345' if kind == 'exact_price' else '1.3000000000001'
    if kind == 'distinct_conflict':
        duplicate = deepcopy(value['response'][0]['bookmakers'][0])
        duplicate['bets'][-1]['values'][0]['odd'] = '1.3000000000002'
        value['response'][0]['bookmakers'].append(duplicate)
    _run_owned_response(store, value)
    with sqlite3.connect(store) as conn:
        rows = conn.execute("SELECT payload_json FROM odds_snapshots WHERE market='double_chance'").fetchall()
        if kind == 'distinct_conflict':
            assert rows == []
        else:
            assert json.loads(rows[0][0])['prices']['1X'] == '1.234567890123456789012345'
        assert conn.execute("SELECT home_price,draw_price,away_price FROM odds_snapshots WHERE market='1x2'").fetchall() == [('2.1', '3.25', '3.8')]

def test_extra_dc_parse_defers_at_original_deadline_after_1x2_without_replay(store):
    from engines.cron_request_budget import CronRequestBudget
    native_client_fixture(store)
    elapsed = [0.0]
    calls = []

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return dual_payload()

    def after_1x2(cursor, match_id, snapshot_id):
        elapsed[0] = 1.0
    with CronRequestBudget(seconds=1, clock=lambda: elapsed[0]):
        result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport, snapshot_callback=after_1x2)
    assert calls == [('odds', {'fixture': '501'}, 4)] and result['external_calls'] == 1
    assert result['snapshots_inserted'] == 1 and result['status'] == 'PARTIAL' and (result['ok'] is False)
    assert result['local_usage_settlement'] == 'TIME_BUDGET'
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT DISTINCT market FROM odds_snapshots').fetchall() == [('1x2',)]
        assert conn.execute('SELECT estimated_calls,actual_calls FROM ' + odds.DAILY_TABLE).fetchall() == [(1, 0)]

def acquire(path, second=False):
    native_client_fixture(path)
    if second:
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT * FROM matches WHERE id='af-501'").fetchone())
            raw = json.loads(row['raw_json'])
            raw['fixture']['id'] = 502
            raw['teams'] = {'home': {'id': 103, 'name': 'Valencia'}, 'away': {'id': 104, 'name': 'Murcia'}}
            row.update(id='af-502', external_id='502', home_team='Valencia', away_team='Murcia', home_team_id='103', away_team_id='104', raw_json=json.dumps(raw))
            conn.execute('INSERT INTO matches (' + ','.join(row) + ') VALUES (' + ','.join(('?' for _ in row)) + ')', list(row.values()))
    calls = []

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        body = dual_payload()
        body['response'][0]['fixture']['id'] = int(params['fixture'])
        return body
    result = odds.refresh_api_football_odds_if_due(path, env=ENV, transport=transport)
    assert result['external_calls'] == len(calls) == (2 if second else 1)
    assert all((c[0] == 'odds' and set(c[1]) == {'fixture'} and (c[2] == 4) for c in calls))
    return result

def test_owned_consumers_keep_six_distinct_prices_and_no_dc_probability(store, consumers):
    acquire(store)
    db = consumers['client_combi_store']
    cat = db.read_center(store, 'client', now=NOW, catalogue_filters={'q': 'Granada'})['catalogue']
    groups = cat['matches'][0]['groups']
    assert len(groups) == 2
    choices = [c for g in groups for c in g['choices']]
    actual = {(c['market'], c['selection']): c['odds'] for c in choices if c['eligible']}
    assert actual == {('1X2', '1'): '2.1', ('1X2', 'X'): '3.25', ('1X2', '2'): '3.8', ('DOUBLE_CHANCE', '1X'): '1.3', ('DOUBLE_CHANCE', 'X2'): '1.9', ('DOUBLE_CHANCE', '12'): '1.25'}
    assert len({c['id'] for c in choices}) == 6
    dc = next((g for g in groups if g['market'] == 'double_chance'))
    assert dc['market_reading']['state'] == 'OVERLAPPING_OUTCOMES' and dc['market_reading']['probabilities'] == {}
    assert all((c['model_probability'] is None and 'market_implied_probability_pct' not in c for c in dc['choices']))
    editorial = consumers['editorial_quote_publication'].read_choices(store, 'editor', 'af-501', now=NOW)
    assert {(c['market'], c['selection']) for c in editorial} == set(actual)
    assert len({c['review_revision'] for c in editorial}) == 6

def test_owned_mixed_markets_save_reopen_revalidate_and_never_combine_same_fixture(store, consumers):
    acquire(store, second=True)
    db = consumers['client_combi_store']
    eng = consumers['combi_advisor_engine']
    cat = db.read_center(store, 'client', now=NOW, catalogue_filters={})['catalogue']
    choices = [c for m in cat['matches'] for g in m['groups'] for c in g['choices']]
    by = {(c['match_id'], c['market'], c['selection']): c for c in choices}
    left = by['af-501', '1X2', '1']
    right = by['af-502', 'DOUBLE_CHANCE', '1X']
    values = {'pick_ids': [left['id'], right['id']], 'stake': '0.10'}
    preview = db.make_preview(store, 'client', values, now=NOW)
    assert preview['total_odds'] == '2.73' and preview['probability'] is None
    assert [c['market'] for c in preview['legs']] == ['1X2', 'DOUBLE_CHANCE']
    assert 'Combinada 1X2' not in preview['copy_text'] and 'Valencia o empate' in preview['copy_text']
    values.update(revision=preview['revision'], request_id=uuid.uuid4().hex)
    saved = db.save_draft(store, 'client', values, now=NOW)
    reopened = db.read_center(store, 'client', now=NOW)['saved']
    assert reopened[0]['id'] == saved['id'] and reopened[0]['payload'] == preview and (reopened[0]['requires_revalidation'] is True)
    assert db.save_draft(store, 'client', values, now=NOW)['replayed'] is True
    assert db.make_preview(store, 'client', values, now=NOW)['revision'] == preview['revision']
    with pytest.raises(eng.CombiError) as duplicate:
        db.make_preview(store, 'client', {'pick_ids': [left['id'], by['af-501', 'DOUBLE_CHANCE', '1X']['id']], 'stake': '0.10'}, now=NOW)
    assert duplicate.value.code == 'DUPLICATE_EVENT'
    with sqlite3.connect(store) as conn:
        sid = right['quote_id']
        row = conn.execute('SELECT payload_json FROM odds_snapshots WHERE id=?', (sid,)).fetchone()
        body = json.loads(row[0])
        body['prices']['1X'] = '1.4'
        conn.execute('UPDATE odds_snapshots SET payload_json=? WHERE id=?', (json.dumps(body), sid))
    with pytest.raises(eng.CombiError) as changed:
        db.save_draft(store, 'client', {**values, 'request_id': uuid.uuid4().hex}, now=NOW)
    assert changed.value.code == 'QUOTE_CHANGED'
    assert db.read_center(store, 'client', now=NOW)['saved'][0]['payload'] == preview

@pytest.mark.parametrize('bad', ['stale', 'future', 'incomplete', 'contaminated', 'conflict', 'identity', 'closed'])
def test_owned_bad_dc_never_authorizes_a_leg_or_changes_current_1x2(store, consumers, bad):
    from datetime import timedelta
    acquire(store)
    db = consumers['client_combi_store']
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM odds_snapshots WHERE market='double_chance'").fetchone())
        body = json.loads(row['payload_json'])
        if bad == 'stale':
            body.update(last_update=(NOW - timedelta(hours=4)).isoformat(), odds_updated_at=(NOW - timedelta(hours=4)).isoformat())
        elif bad == 'future':
            body.update(last_update=(NOW + timedelta(minutes=1)).isoformat(), odds_updated_at=(NOW + timedelta(minutes=1)).isoformat())
        elif bad == 'incomplete':
            body['prices'].pop('12')
        elif bad == 'contaminated':
            row['home_price'] = '1.3'
        elif bad == 'identity':
            row['home_team'] = 'Unrelated own team'
        elif bad == 'closed':
            body['market_closed'] = True
        else:
            row['id'] = 'conflicting-dc-own'
            body['prices']['1X'] = '1.4'
        row['payload_json'] = json.dumps(body)
        if bad == 'conflict':
            conn.execute('INSERT INTO odds_snapshots (' + ','.join(row) + ') VALUES (' + ','.join(('?' for _ in row)) + ')', list(row.values()))
        else:
            conn.execute('UPDATE odds_snapshots SET payload_json=?,home_price=?,home_team=? WHERE id=?', (row['payload_json'], row['home_price'], row['home_team'], row['id']))
    cat = db.read_center(store, 'client', now=NOW, catalogue_filters={'q': 'Granada'})['catalogue']
    choices = [c for g in cat['matches'][0]['groups'] for c in g['choices']]
    valid = {(c['market'], c['selection']): c['odds'] for c in choices if c['eligible']}
    assert valid == {('1X2', '1'): '2.1', ('1X2', 'X'): '3.25', ('1X2', '2'): '3.8'}

def render(catalogue, template_root):
    env = Environment(loader=FileSystemLoader(str(template_root)), autoescape=select_autoescape(['html']))
    env.filters['madrid_datetime_label'] = format_madrid_sync_label
    return env.get_template('components/combi_match_catalogue.html').module.match_catalogue(catalogue, [])

def test_dual_market_view_does_not_count_one_house_twice_or_call_dc_a_1x2(store, consumers):
    acquire(store)
    catalogue = consumers['client_combi_store'].read_center(store, 'client', now=NOW, catalogue_filters={'q': 'Granada'})['catalogue']
    root = Path(__file__).resolve().parents[1]
    output = render(catalogue, root / 'templates')
    assert 'Ver 1 casa y cuotas' in output
    assert 'Doble oportunidad en Casa verificada' in output
    assert output.count('data-market-choice') == 6
    assert output.count('disabled') == 0
    assert 'Lectura implícita 1X2' in output
    assert output.count('Lectura implícita 1X2') == 1

def test_original_1x2_only_view_is_preserved_and_quotes_stay_escaped(store, consumers):
    import sqlite3
    acquire(store)
    with sqlite3.connect(store) as conn:
        conn.execute("DELETE FROM odds_snapshots WHERE market='double_chance'")
    catalogue = consumers['client_combi_store'].read_center(store, 'client', now=NOW, catalogue_filters={'q': 'Granada'})['catalogue']
    root = Path(__file__).resolve().parents[1]
    output = render(catalogue, root / 'templates')
    assert output.count('data-market-choice') == 3 and 'Doble oportunidad' not in output
    catalogue['matches'][0]['groups'][0]['bookmaker'] = '<script>OWNED_UNSAFE</script>'
    safe = render(catalogue, root / 'templates')
    assert '<script>OWNED_UNSAFE</script>' not in safe and '&lt;script&gt;OWNED_UNSAFE&lt;/script&gt;' in safe


def test_canonical_dc_only_response_does_not_invent_1x2(store, consumers):
    native_client_fixture(store)
    value = dual_payload()
    value['response'][0]['bookmakers'][0]['bets'] = value['response'][0]['bookmakers'][0]['bets'][1:]
    calls = []

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        return value
    result = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert calls == [('odds', {'fixture': '501'}, 4)] and result['external_calls'] == 1
    assert result['snapshots_inserted'] == 1 and result['bookmakers_with_1x2'] == 0
    assert result['local_usage_settlement'] == 'PERSISTED'
    with sqlite3.connect(store) as conn:
        assert conn.execute('SELECT market,home_price,draw_price,away_price FROM odds_snapshots').fetchall() == [('double_chance', None, None, None)]
        assert conn.execute('SELECT odds_h2h_json FROM matches').fetchone()[0] is None
    catalogue = consumers['client_combi_store'].read_center(store, 'client', now=NOW, catalogue_filters={'q': 'Granada'})['catalogue']
    groups = catalogue['matches'][0]['groups']
    assert len(groups) == 1
    assert {(c['market'], c['selection'], c['odds']) for c in groups[0]['choices'] if c['eligible']} == {('DOUBLE_CHANCE', '1X', '1.3'), ('DOUBLE_CHANCE', 'X2', '1.9'), ('DOUBLE_CHANCE', '12', '1.25')}
    assert groups[0]['market_reading']['available'] is False and groups[0]['market_reading']['probabilities'] == {}



def test_dc_assessment_cannot_borrow_a_standalone_1x2_quote(store,consumers):
    native_client_fixture(store)
    odds.refresh_api_football_odds_if_due(store,env=ENV,transport=lambda *a,**kw:payload())
    with sqlite3.connect(store) as conn:
        conn.row_factory=sqlite3.Row
        match=dict(conn.execute("SELECT * FROM matches WHERE id='af-501'").fetchone())
        rows=[dict(r) for r in conn.execute('SELECT * FROM odds_snapshots')]
    actual_1x2=consumers['client_combi_store']._quote({'market':'1x2','selection':'1','bookmaker':'Casa verificada'},match,rows)
    selected={'id':'owned-market-dc','match_id':'af-501','market':'double_chance','selection':'1X','bookmaker':'Casa verificada','membership_required':'PRO'}
    leg=consumers['combi_advisor_engine'].assess_market_choice(selected,match,actual_1x2,{'id':'client','membership':'PRO'},now=NOW)
    assert leg['eligible'] is False



@pytest.mark.parametrize('bad',['book','market'])
def test_invalid_boolean_duplicate_identity_cannot_authorize_dc(store,bad):
    from copy import deepcopy
    native_client_fixture(store);value=dual_payload()
    duplicate=deepcopy(value['response'][0]['bookmakers'][0])
    if bad=='book':duplicate['id']=True
    else:duplicate['bets'][-1]['id']=True
    value['response'][0]['bookmakers'].append(duplicate)
    _run_owned_response(store,value)
    with sqlite3.connect(store) as conn:
        assert conn.execute("SELECT id FROM odds_snapshots WHERE market='double_chance'").fetchall()==[]
        rows=conn.execute("SELECT home_price,draw_price,away_price FROM odds_snapshots WHERE market='1x2'").fetchall()
        assert rows and set(rows)=={('2.1','3.25','3.8')}
