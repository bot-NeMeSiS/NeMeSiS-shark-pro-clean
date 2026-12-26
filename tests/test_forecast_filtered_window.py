"""Own App/SQLite: filter metadata before the unchanged twelve-receipt read."""
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
import json
import sqlite3
import time
import tracemalloc

import pytest

from engines import api_football_prediction_engine as prediction
from engines import client_combi_store as store
from engines.combi_advisor_engine import market_family
from test_tipster_customer_journey import customer_cohort, _newer_unquoted_receipts, open_owned_page, browser


def noise(p, count=12):
    mids = _newer_unquoted_receipts(p, count=count)
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        for mid in mids:
            raw = json.loads(conn.execute('SELECT raw_json FROM matches WHERE id=?', (mid,)).fetchone()[0])
            raw['league'].update(name='Other Owned League', country='Other Owned Country')
            conn.execute('UPDATE matches SET competition_name=?,league_name=?,country=?,raw_json=? WHERE id=?',
                         ('Other Owned League', 'Other Owned League', 'Other Owned Country', json.dumps(raw), mid))
    return mids


def persisted(p):
    with closing(sqlite3.connect(p['db'])) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {name: conn.execute('SELECT * FROM '+name+' ORDER BY rowid').fetchall()
                for name in ('matches', 'picks', prediction.TABLE, 'odds_snapshots', 'client_combi_drafts',
                             'api_usage_guard', 'api_football_odds_state', 'api_football_odds_daily') if name in names}


@pytest.mark.parametrize('customer_cohort', [{'same_day': True}], indirect=True)
@pytest.mark.parametrize('query', ['team', 'league', 'explicit', 'today', 'competition'])
def test_filtered_own_app_keeps_matches_before_twelve_receipts(customer_cohort, query):
    p = customer_cohort
    at = p['current'][0]
    who = p['identities']['elite']['id']
    filters = {'team': {'q': 'Owned HTTP Home'}, 'league': {'league': 'LaLiga'},
               'competition': {'q': 'laLIGA'}, 'today': {'date_mode': 'today'},
               'explicit': {'day': at.astimezone(__import__('zoneinfo').ZoneInfo('Europe/Madrid')).date().isoformat()}}[query]
    before = store.read_provider_service(p['db'], who, now=at, filters=filters)
    assert len(before['provider_predictions']) == 3 and len(before['provider_proposals']) == 2
    originals = deepcopy(before)
    noise(p)
    saved = persisted(p)
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    result = store.read_provider_service(p['db'], who, now=p['current'][0], filters=filters)
    response = p['clients']['elite'].get('/picks', query_string=filters)
    assert response.status_code == 200
    assert {f['match_id'] for f in result['provider_predictions']} == {'af-'+str(fid) for fid in p['fids']}
    assert len(result['provider_opportunities']) == 3 and len(result['provider_proposals']) == 2
    assert all(item['quotes'] for item in result['provider_opportunities'])
    assert result['provider_predictions'] == originals['provider_predictions']
    assert [p['id'] for p in result['provider_proposals']] == [p['id'] for p in originals['provider_proposals']]
    html = response.get_data(as_text=True)
    assert 'No hay predicciones del proveedor disponibles para esta consulta' not in html
    assert 'Owned HTTP Home 0' in html and 'Predicción de API-Football' in html
    assert len(result['provider_predictions']) <= 6
    assert all(len(prediction.read_predictions(p['db'], match_id='af-'+str(fid), now=p['current'][0])) == 1 for fid in p['fids'])
    assert persisted(p) == saved
    assert calls == (len(p['odds_attempts']), len(p['prediction_attempts']))
    print('OWNED_FILTERED_RECEIPTS', json.dumps({'query': filters, 'noise': 12,
          'predictions': len(result['provider_predictions']), 'proposals': len(result['provider_proposals']),
          'business_unchanged': True, 'new_provider_calls': 0}))


def test_unfiltered_path_stays_the_original_six_of_twelve(customer_cohort, monkeypatch):
    p = customer_cohort
    newest = _newer_unquoted_receipts(p, count=12)
    before = persisted(p)
    def forbidden(*args, **kwargs):
        pytest.fail('An unfiltered read must not scan filter metadata')
    monkeypatch.setattr(store, '_filtered_prediction_rows', forbidden)
    results = [store.read_provider_service(p['db'], p['identities']['elite']['id'], now=p['current'][0], filters=f)
               for f in (None, {}, {'q': '  ', 'league': '', 'day': '', 'date_mode': 'upcoming'})]
    for result in results:
        assert len(result['provider_predictions']) == 6
        assert {f['match_id'] for f in result['provider_predictions']} <= set(newest)
        assert result['provider_proposals'] == []
    assert results[0]['provider_predictions'] == results[1]['provider_predictions'] == results[2]['provider_predictions']
    assert len(prediction.read_predictions(p['db'], now=p['current'][0], limit=99)) == 6
    assert persisted(p) == before


def test_filtered_body_read_and_current_native_validation_stay_at_twelve(customer_cohort, monkeypatch):
    p = customer_cohort
    noise(p)
    calls = []
    real = prediction.native_match
    def checked(row, now):
        calls.append(row['id'])
        return real(row, now)
    monkeypatch.setattr(prediction, 'native_match', checked)
    with store.connection(p['db']) as conn:
        user = store.actor(conn, p['identities']['elite']['id'], p['current'][0])
        rows = store._filtered_prediction_rows(conn, day='', q='owned', league='')
        assert len(rows) == 12 and len(set(rows)) == 12
        trace = []
        conn.set_trace_callback(trace.append)
        result = store._provider_service(conn, user, p['current'][0], filters={'q': 'owned'})
        assert conn.in_transaction
    reads = [sql for sql in trace if 'forecast_json' in sql and 'FROM '+prediction.TABLE in sql]
    assert len(reads) == 1 and 'LIMIT 12' in reads[0] and '.rowid IN (' in reads[0]
    assert len(calls) == 12 and len(result['provider_predictions']) == 6
    assert not ({f['fixture_id'] for f in result['provider_predictions']} & set(map(str, p['fids'])))
    assert result['provider_proposals'] == []  # No refill with a thirteenth full body.


@pytest.mark.parametrize('case', ['hash', 'identity', 'expired', 'future', 'live', 'old_quote', 'missing_dc'])
def test_filtered_hints_never_replace_receipt_quote_or_native_authority(customer_cohort, case):
    p = customer_cohort
    noise(p)
    mid = 'af-'+str(p['fids'][0])
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        if case == 'hash':
            conn.execute('UPDATE '+prediction.TABLE+' SET payload_hash=? WHERE match_id=?', ('0'*64, mid))
        elif case == 'expired':
            conn.execute('UPDATE '+prediction.TABLE+' SET received_at=? WHERE match_id=?',
                         ((p['current'][0]-timedelta(hours=25)).isoformat(), mid))
        elif case == 'future':
            conn.execute('UPDATE '+prediction.TABLE+' SET received_at=? WHERE match_id=?',
                         ((p['current'][0]+timedelta(seconds=1)).isoformat(), mid))
        elif case in ('identity', 'live'):
            raw = json.loads(conn.execute('SELECT raw_json FROM matches WHERE id=?', (mid,)).fetchone()[0])
            if case == 'identity':
                raw['teams']['home']['id'] += 1
                conn.execute('UPDATE matches SET raw_json=? WHERE id=?', (json.dumps(raw), mid))
            else:
                raw['fixture']['status'] = {'short': '1H', 'elapsed': 1}
                conn.execute('UPDATE matches SET status=?,raw_json=? WHERE id=?', ('1H', json.dumps(raw), mid))
        else:
            for sid, market, raw_body in conn.execute('SELECT id,market,payload_json FROM odds_snapshots WHERE match_id=?', (mid,)).fetchall():
                if case == 'missing_dc' and market_family(market) == 'double_chance':
                    conn.execute('DELETE FROM odds_snapshots WHERE id=?', (sid,))
                elif case == 'old_quote':
                    raw = json.loads(raw_body)
                    old = (p['current'][0]-timedelta(hours=4)).isoformat()
                    raw['odds_updated_at'] = raw['last_update'] = old
                    # A new receipt time does not rejuvenate the provider price.
                    conn.execute('UPDATE odds_snapshots SET created_at=?,payload_json=? WHERE id=?',
                                 (p['current'][0].isoformat(), json.dumps(raw), sid))
    before = persisted(p)
    result = store.read_provider_service(p['db'], p['identities']['elite']['id'], now=p['current'][0], filters={'q': 'Owned HTTP Home 0'})
    if case in ('old_quote', 'missing_dc'):
        assert len(result['provider_predictions']) == 1
        assert result['provider_predictions'][0]['market'] == 'DOUBLE_CHANCE'
        assert len(result['provider_opportunities']) == 1 and result['provider_opportunities'][0]['quotes'] == []
        assert result['provider_opportunities'][0]['state'] == 'NO_CURRENT_QUOTE'
    else:
        assert result['provider_predictions'] == result['provider_opportunities'] == []
    assert result['provider_proposals'] == [] and persisted(p) == before


def test_filters_are_conjunctive_literal_and_keep_the_existing_roles(customer_cohort, monkeypatch):
    p = customer_cohort
    noise(p)
    who = p['identities']['elite']['id']
    for filters in ({'q': 'Owned HTTP Home 0', 'league': 'Other Owned League'},
                    {'q': "%' OR 1=1 --"}, {'day': '1999-01-01'}, {'q': 'does-not-exist'}):
        result = store.read_provider_service(p['db'], who, now=p['current'][0], filters=filters)
        assert result['provider_predictions'] == result['provider_proposals'] == []
        assert result['provider_read_state'] == 'OBSERVED'
    with pytest.raises(store.CombiError) as invalid:
        store.read_provider_service(p['db'], who, now=p['current'][0], filters={'day': '2026-99-99'})
    assert invalid.value.code == 'INVALID_DATE'
    assert p['clients']['elite'].get('/api/client/combinadas?view=provider&day=2026-99-99').status_code == 400
    for role, expected in (('free', 403), ('pro', 200), ('elite', 200)):
        response = p['clients'][role].get('/api/client/combinadas?view=provider&q=Owned+HTTP+Home')
        assert response.status_code == expected
        if role == 'pro':
            assert 'data-provider-match' in response.get_json()['html']
            assert 'data-provider-proposal=' not in response.get_json()['html']
    assert p['a'].app.test_client().get('/api/client/combinadas?view=provider&q=Owned').status_code == 401
    def forbidden(*args, **kwargs):
        pytest.fail('Locked users must not reach filter metadata')
    monkeypatch.setattr(store, '_filtered_prediction_rows', forbidden)
    locked = store.read_provider_service(p['db'], p['identities']['free']['id'], now=p['current'][0], filters={'q': 'Owned'})
    assert locked['provider_read_state'] == 'LOCKED' and locked['provider_predictions'] == []


def metadata_db(count):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    # No receipt-body or raw-native column exists: metadata must not request one.
    conn.execute('CREATE TABLE '+prediction.TABLE+'(match_id TEXT, received_at TEXT, status TEXT)')
    conn.execute('CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,competition_name TEXT,league_name TEXT,country TEXT,kickoff_iso TEXT)')
    for index in range(count):
        conn.execute('INSERT INTO '+prediction.TABLE+' VALUES(?,?,?)', (str(index), f'{index:024d}', 'AVAILABLE'))
        conn.execute('INSERT INTO matches VALUES(?,?,?,?,?,?,?)',
                     (str(index), 'Benfica' if index < 3 else 'Other own team', 'Away', 'Own League', 'Own League', 'Portugal', '2026-12-21T12:00:00+00:00'))
    conn.commit()
    return conn


@pytest.mark.parametrize('count', [0, prediction.MAX_ROWS, prediction.MAX_ROWS+1])
def test_filter_metadata_uses_existing_cache_capacity_without_reading_bodies(count):
    with closing(metadata_db(count)) as conn:
        before = conn.total_changes
        trace = []
        conn.set_trace_callback(trace.append)
        if count > prediction.MAX_ROWS:
            with pytest.raises(ValueError, match='capacity'):
                store._filtered_prediction_rows(conn, day='', q='benfica', league='')
        else:
            rows = store._filtered_prediction_rows(conn, day='', q='benfica', league='')
            assert len(rows) == min(count, 3) and len(rows) <= 12
        assert conn.total_changes == before
        assert not any('forecast_json' in sql or 'raw_json' in sql for sql in trace)
        assert not any(sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'BEGIN', 'COMMIT', 'PRAGMA')) for sql in trace)


def test_filter_oversized_metadata_is_unknown_and_reader_window_is_private(customer_cohort):
    p = customer_cohort
    mid = 'af-'+str(p['fids'][0])
    with closing(sqlite3.connect(p['db'])) as conn, conn:
        conn.execute('UPDATE matches SET home_team=? WHERE id=?', ('W'*961, mid))
    saved = persisted(p)
    result = store.read_provider_service(p['db'], p['identities']['elite']['id'], now=p['current'][0], filters={'q': 'owned'})
    assert result['provider_read_state'] == 'READ_UNAVAILABLE'
    assert result['provider_predictions'] == result['provider_proposals'] == []
    assert persisted(p) == saved
    with store.connection(p['db']) as conn:
        for value in ([], (True,), tuple(range(13))):
            with pytest.raises(ValueError):
                prediction._read_predictions_from_connection(conn, now=p['current'][0], native_reader=prediction.canonical,
                                                            _composition_window=True, _receipt_rows=value)
        with pytest.raises(ValueError):
            prediction._read_predictions_from_connection(conn, now=p['current'][0], _receipt_rows=(1,))


@pytest.mark.parametrize('utc,day', [('2026-03-29T22:30:00+00:00', '2026-03-30'),
                                   ('2026-10-25T23:30:00+00:00', '2026-10-26')])
def test_metadata_day_uses_madrid_and_its_own_dst_offset(utc, day):
    with closing(metadata_db(1)) as conn:
        conn.execute('UPDATE matches SET kickoff_iso=?', (utc,))
        assert store._filtered_prediction_rows(conn, day=day, q='', league='') == (1,)
        assert store._filtered_prediction_rows(conn, day=utc[:10], q='', league='') == ()


def test_metadata_normalization_matches_the_existing_scope_and_has_finite_cost():
    with closing(metadata_db(prediction.MAX_ROWS)) as conn:
        conn.execute('UPDATE matches SET home_team=? WHERE id=?', ('  Benfíca  ', '0'))
        tracemalloc.start()
        started = time.perf_counter()
        rows = store._filtered_prediction_rows(conn, day='', q='benfica', league='own league')
        elapsed = (time.perf_counter()-started)*1000
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert rows == (3, 2, 1)
        print('OWNED_FILTER_METADATA_COST', json.dumps({'available_metadata_rows': prediction.MAX_ROWS,
              'selected_receipt_pks': len(rows), 'full_receipt_bodies_read': 0,
              'wall_ms': elapsed, 'python_peak_bytes': peak, 'production_latency_claim': False}))


@pytest.mark.parametrize('width,height', [(320, 844), (1350, 538)])
def test_actual_filtered_document_is_usable_without_javascript(browser, customer_cohort, tmp_path, width, height):
    p = customer_cohort
    noise(p)
    original = persisted(p)
    context, page, requests, errors = open_owned_page(browser, p, width=width, height=height,
        javascript=False, assets_from_app=True, url='/picks?q=Owned+HTTP+Home')
    try:
        assert page.locator('[data-provider-match]').count() == 3
        assert page.locator('[data-provider-proposal]').count() == 2
        assert page.locator('[data-provider-service-form] input[name=q]').input_value() == 'Owned HTTP Home'
        assert page.get_by_text('No hay predicciones del proveedor disponibles para esta consulta', exact=False).count() == 0
        assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert not errors
        # Native keyboard still reaches visible links; no JS or forbidden handoff.
        reached = False
        for _ in range(70):
            page.keyboard.press('Tab')
            reached = page.evaluate('''() => {
              const e=document.activeElement, r=e?.getBoundingClientRect();
              return !!e?.matches('[data-provider-match] a') && !!r && r.width>0 && r.height>0;
            }''')
            if reached:
                break
        assert reached
        page.screenshot(path=str(tmp_path/'filtered-query.png'), full_page=False)
        assert persisted(p) == original and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize("customer_cohort", [{"same_day": True}], indirect=True)
def test_equal_league_earlier_kickoff_never_evicts_three_offers_and_two_proposals(customer_cohort):
    import hashlib
    p=customer_cohort
    other=_newer_unquoted_receipts(p,count=12)
    at=p['current'][0]
    wanted={'af-'+str(fid) for fid in p['fids']}
    with closing(sqlite3.connect(p['db'])) as db,db:
        db.row_factory=sqlite3.Row
        for i,mid in enumerate(other):
            kickoff=(at+timedelta(minutes=30+i)).isoformat()
            original=json.loads(db.execute('SELECT raw_json FROM matches WHERE id=?',(mid,)).fetchone()[0])
            assert original['league']['id']==140
            original['fixture']['date']=kickoff
            db.execute('UPDATE matches SET kickoff_iso=?,raw_json=? WHERE id=?',(kickoff,json.dumps(original),mid))
            row=dict(db.execute('SELECT * FROM matches WHERE id=?',(mid,)).fetchone())
            subject=prediction.native_match(row,at)
            assert subject is not None
            previous=json.loads(db.execute('SELECT forecast_json FROM '+prediction.TABLE+' WHERE match_id=?',(mid,)).fetchone()[0])
            previous['identity']=subject
            payload=prediction.packed(previous)
            db.execute('UPDATE '+prediction.TABLE+' SET identity_json=?,forecast_json=?,payload_hash=? WHERE match_id=?',(prediction.packed(subject),payload,hashlib.sha256(payload.encode()).hexdigest(),mid))
            if i>=6:
                db.execute('UPDATE '+prediction.TABLE+' SET received_at=? WHERE match_id=?',((at-timedelta(minutes=20+i)).isoformat(),mid))
    before=persisted(p)
    with closing(sqlite3.connect(p['db'])) as db:
        ids=[r[0] for r in db.execute('SELECT match_id FROM '+prediction.TABLE+' ORDER BY received_at DESC')]
    assert len(set(ids))==15 and set(ids[6:9])==wanted
    # The discarded six-newest plus six-earliest experiment loses all three.
    assert not (set(ids[:6]+other[6:]) & wanted)
    result=store.read_provider_service(p['db'],p['identities']['elite']['id'],now=at)
    assert len(result['provider_predictions'])==6
    assert {item['forecast']['match_id'] for item in result['provider_opportunities'] if item['quotes']}==wanted
    assert len(result['provider_proposals'])==2
    assert persisted(p)==before


@pytest.fixture
def restore_owned_offer_index(customer_cohort):
    # The supervisor keeps the App database across scenarios. Restore its
    # original index even on an assertion failure or an early return.
    path = customer_cohort['db']
    try:
        yield
    finally:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('DROP INDEX IF EXISTS idx_odds_snapshots_match')
            db.execute('DROP TABLE IF EXISTS other_owned')
            db.execute('CREATE INDEX idx_odds_snapshots_match ON odds_snapshots(match_id, created_at)')


@pytest.mark.usefixtures('restore_owned_offer_index')
@pytest.mark.parametrize('bad', ['old', 'unrelated', 'valid', 'older45', 'no_index', 'existing_offer'])
def test_unfiltered_uses_existing_original_prices_not_receipt_time(customer_cohort,bad):
    p=customer_cohort
    expected={'af-'+str(fid) for fid in p['fids']}
    noise(p, count={'older45':45, 'existing_offer':10}.get(bad,12))
    at=p['current'][0]
    with closing(sqlite3.connect(p['db'])) as db,db:
        if bad=='old':
            for sid,body in db.execute('SELECT id,payload_json FROM odds_snapshots').fetchall():
                data=json.loads(body)
                data['odds_updated_at']=data['last_update']=(at-timedelta(hours=6)).isoformat()
                db.execute('UPDATE odds_snapshots SET payload_json=?,created_at=? WHERE id=?',(json.dumps(data),at.isoformat(),sid))
        if bad=='no_index':
            db.execute('DROP INDEX idx_odds_snapshots_match')
        if bad=='unrelated':
            db.execute("UPDATE odds_snapshots SET external_id='99999999999'")
    before=persisted(p)
    calls=(len(p['odds_attempts']),len(p['prediction_attempts']))
    with store.connection(p['db']) as db:
        user=store.actor(db,p['identities']['elite']['id'],at)
        sql=[]
        db.set_trace_callback(sql.append)
        service=store._provider_service(db,user,at)
        assert db.in_transaction
    reads=[stmt for stmt in sql if 'forecast_json' in stmt and 'FROM '+prediction.TABLE in stmt]
    assert len(reads)==1 and 'LIMIT 12' in reads[0]
    priced={o['forecast']['match_id'] for o in service['provider_opportunities'] if o['quotes']}
    if bad=='existing_offer':
        assert priced=={'af-'+str(fid) for fid in p['fids'][1:]}
        assert len(service['provider_proposals'])==1
        return
    valid=bad in ('valid','older45')
    assert priced==(expected if valid else set())
    assert len(service['provider_proposals'])==(2 if valid else 0)
    if valid:
        for route in ('/app','/picks'):
            doc=p['clients']['elite'].get(route)
            assert doc.status_code==200
            assert all(('data-provider-match="'+mid+'"') in doc.get_data(as_text=True) for mid in expected)
            assert doc.data.count(b'data-provider-proposal=')==2
    assert before==persisted(p) and calls==(len(p['odds_attempts']),len(p['prediction_attempts']))


def test_front_page_hint_cannot_continue_after_losing_snapshot(customer_cohort, monkeypatch):
    p = customer_cohort
    at = p['current'][0]
    with store.connection(p['db']) as db:
        user = store.actor(db, p['identities']['elite']['id'], at)
        def lost(conn, now):
            conn.rollback()
            return None
        monkeypatch.setattr(store, '_front_page_receipts', lost)
        with pytest.raises(sqlite3.OperationalError, match='Lost forecast read snapshot'):
            store._provider_service(db, user, at)


def test_front_page_hints_stop_at_sixty_and_keep_receipt_ties(customer_cohort):
    p = customer_cohort
    mids = noise(p, count=60)
    with closing(sqlite3.connect(p['db'])) as db, db:
        db.execute('UPDATE '+prediction.TABLE+' SET received_at=? WHERE match_id IN ('+
                   ','.join('?' for _ in mids)+')', [p['current'][0].isoformat(), *mids])
    with store.connection(p['db']) as db:
        expected = prediction._read_predictions_from_connection(db, now=p['current'][0],limit=6)
        user = store.actor(db, p['identities']['elite']['id'], p['current'][0])
        assert store._front_page_receipts(db,p['current'][0]) is None
        result = store._provider_service(db,user,p['current'][0])
        assert len(expected)==6 and result['provider_predictions']==expected
        assert not result['provider_proposals']
        assert db.in_transaction

@pytest.mark.usefixtures('restore_owned_offer_index')
@pytest.mark.parametrize('layout', ['partial', 'other_table', 'nocase'])
def test_unusable_hint_index_keeps_ordinary_forecasts_and_prices(customer_cohort, layout):
    p = customer_cohort
    noise(p, count=9)
    now = p['current'][0]
    user_id = p['identities']['elite']['id']
    with closing(sqlite3.connect(p['db'])) as db, db:
        db.execute('DROP INDEX IF EXISTS idx_odds_snapshots_match')
    original = store.read_provider_service(p['db'], user_id, now=now)
    assert len(original['provider_predictions']) == 6 and len(original['provider_proposals']) == 2
    with closing(sqlite3.connect(p['db'])) as db, db:
        if layout == 'partial':
            db.execute("CREATE INDEX idx_odds_snapshots_match ON odds_snapshots(match_id) WHERE match_id='none'")
        elif layout == 'other_table':
            db.execute('CREATE TABLE other_owned(match_id TEXT)')
            db.execute('CREATE INDEX idx_odds_snapshots_match ON other_owned(match_id)')
        else:
            db.execute('CREATE INDEX idx_odds_snapshots_match ON odds_snapshots(match_id COLLATE NOCASE)')
    before = persisted(p)
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    with store.connection(p['db']) as conn:
        user = store.actor(conn, user_id, now)
        sql = []
        conn.set_trace_callback(sql.append)
        changes = conn.total_changes
        service = store._provider_service(conn, user, now)
        assert conn.in_transaction and changes == conn.total_changes
    assert service == original, service['provider_read_state']
    assert not any('INDEXED BY idx_odds_snapshots_match' in q for q in sql)
    assert len([q for q in sql if 'forecast_json' in q and 'FROM '+prediction.TABLE in q]) == 1
    page = p['clients']['elite'].get('/picks')
    assert page.status_code == 200 and page.data.count(b'data-provider-proposal=') == 2
    assert persisted(p) == before and calls == (len(p['odds_attempts']), len(p['prediction_attempts']))

@pytest.mark.parametrize('history', ['expired', 'expired_first', 'current', 'edge', 'mixed', 'conflict', 'invalid', 'oversize'])
def test_front_page_original_time_controls_promotion(customer_cohort, history):
    from test_tipster_customer_journey import odds, payload
    from engines.v935_launch_trust_engine import api_football_odds_fresh_seconds
    p = customer_cohort
    expected = {'af-'+str(fid) for fid in p['fids']}
    mids = noise(p)
    at = p['current'][0]
    mid = mids[0 if history == 'expired_first' else -1]
    window = api_football_odds_fresh_seconds()
    age = {'current':60, 'edge':window}.get(history, window+10)
    with closing(sqlite3.connect(p['db'])) as db, db:
        db.row_factory = sqlite3.Row
        match = dict(db.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone())
        match['fixture_id'] = mid[3:]
        for seconds in ([age, 30] if history in ('mixed', 'conflict') else [age]):
            event = payload(fixture_id=int(mid[3:]), update=(at-timedelta(seconds=seconds)).isoformat())['response'][0]
            received = at-timedelta(seconds=60) if history == 'mixed' and seconds == age else at
            assert odds._persist_fixture(db, match, event, received)['inserted'] == 1
        if history == 'invalid':
            db.execute("UPDATE odds_snapshots SET payload_json='{}' WHERE match_id=?", (mid,))
        if history == 'oversize':
            db.execute('UPDATE odds_snapshots SET payload_json=? WHERE match_id=?', ('x'*2000001, sorted(expected)[0]))
    before = persisted(p)
    calls = len(p['odds_attempts']), len(p['prediction_attempts'])
    with store.connection(p['db']) as db:
        user = store.actor(db, p['identities']['elite']['id'], at)
        sql = []
        db.set_trace_callback(sql.append)
        service = store._provider_service(db, user, at)
        assert db.in_transaction and db.total_changes == 0
    forecasts = [s for s in sql if 'forecast_json' in s and 'FROM '+prediction.TABLE in s]
    bodies = [s for s in sql if 'SELECT * FROM odds_snapshots WHERE match_id IN' in s]
    assert len(forecasts) == 1 and 'LIMIT 12' in forecasts[0]
    assert len(bodies) == 1
    assert len(service['provider_predictions']) == 6
    priced = {o['forecast']['match_id'] for o in service['provider_opportunities'] if o['quotes']}
    if history in ('expired', 'expired_first'):
        assert priced == expected
        assert [len(prop['legs']) for prop in service['provider_proposals']] == [2,3]
        response = p['clients']['elite'].get('/picks')
        assert response.status_code == 200 and response.data.count(b'data-provider-proposal=') == 2
        assert b'data-provider-proposal=' not in p['clients']['free'].get('/picks').data
    else:
        assert priced == ({mid} if history in ('edge', 'current', 'mixed') else set())
        assert not service['provider_proposals']
    print('HISTORY_GUARD', history, len(priced), len(service['provider_proposals']))
    assert before == persisted(p)
    assert calls == (len(p['odds_attempts']), len(p['prediction_attempts']))
