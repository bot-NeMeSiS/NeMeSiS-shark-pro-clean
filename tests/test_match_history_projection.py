"""Owned archive reader projection; no provider or production data."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3

import pytest
from engines import sports_history_engine as history
from engines.sports_history_match_center import attach_archived_sports_details
from test_sports_history_operations import fixture


@pytest.fixture
def detail_store(tmp_path):
    path = tmp_path / 'owned-detail-projection.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        history.ensure_schema(conn)
        ident = history.ingest_match(conn, fixture())
        history.persist_detail(conn, ident, 'events', 'sportsdb', 'goal',
            {'type': 'Goal', 'minute': 8, 'team_name': 'Home', 'player_name': 'Owned Player'})
        history.persist_detail(conn, ident, 'lineups', 'sportsdb', 'lineup',
            {'confirmed': True, 'team_id': 'h', 'team_name': 'Home', 'formation': '4-4-2',
             'starters': [{'id': 'p', 'name': 'Owned Player', 'position': 'GK'}]})
        history.persist_detail(conn, ident, 'statistics', 'sportsdb', 'shots',
            {'items': [{'label': 'Shots on Goal', 'home': 2, 'away': 1}]})
        for kind in ('picks', 'odds', 'highlights'):
            history.persist_detail(conn, ident, kind, 'owned', kind,
                {'unused_canary': kind, 'note': 'x'*32768}, retention_permitted=True)
        history.persist_detail(conn, ident, 'broadcasts', 'sportsdb', 'tv',
            {'available': True, 'observed_at': datetime.now(timezone.utc).isoformat(),
             'channels': [{'channel': 'Owned TV', 'country': 'Spain'}]})
        conn.commit()
    return path, ident


def _observe_details(monkeypatch):
    seen = []
    original = history.read_connection
    def connect(path):
        conn = original(path)
        def row(cursor, values):
            if [x[0] for x in cursor.description] == ['kind', 'source', 'external_id', 'payload', 'captured_at']:
                seen.append((values[0], len(values[3].encode('utf-8'))))
            return values
        conn.row_factory = row
        return conn
    monkeypatch.setattr(history, 'read_connection', connect)
    return seen


def test_match_center_does_not_load_unused_archived_kinds(detail_store, monkeypatch):
    path, _ident = detail_store
    detail = history.historical_match_detail(path, 'internal-s')
    seen = _observe_details(monkeypatch)
    attach_archived_sports_details(path, detail)
    assert {kind for kind, _size in seen} == {'events', 'lineups', 'statistics'}
    assert len(detail['timeline']) == 1 and len(detail['lineups']) == 1
    assert detail['cached_statistics']['available'] is True
    assert 'unused_canary' not in str(detail)


def test_legacy_default_still_reads_every_archived_kind(detail_store, monkeypatch):
    path, _ident = detail_store
    seen = _observe_details(monkeypatch)
    result = history.cached_match_details(path, 'internal-s')
    assert {kind for kind, _size in seen} == history.DETAILS
    assert set(result) == history.DETAILS
    assert all(len(result[kind]) == 1 for kind in history.DETAILS)


@pytest.mark.parametrize('selected', [(), ('broadcasts',), ('events', 'statistics')])
def test_explicit_projection_reads_only_bound_kinds_and_retains_shape(detail_store, monkeypatch, selected):
    path, _ident = detail_store
    seen = _observe_details(monkeypatch)
    result = history.cached_match_details(path, 'internal-s', kinds=selected)
    assert {kind for kind, _size in seen} == set(selected)
    assert set(result) == history.DETAILS
    assert all(len(result[kind]) == (1 if kind in selected else 0) for kind in history.DETAILS)


@pytest.mark.parametrize('selected', [('unknown',), ("events') OR 1=1 --",)])
def test_projection_does_not_accept_unknown_or_sql_shaped_kinds(detail_store, selected):
    path, _ident = detail_store
    with pytest.raises(ValueError, match='Unknown detail kind'):
        history.cached_match_details(path, 'internal-s', kinds=selected)


def test_match_memory_preserves_facts_but_does_not_load_unused_details(detail_store, monkeypatch):
    path, _ident = detail_store
    complete = history.match_history(path, 'internal-s')
    seen = _observe_details(monkeypatch)
    projected = history.match_history(path, 'internal-s', detail_kinds=('broadcasts',))
    assert {kind for kind, _size in seen} == {'broadcasts'}
    assert {key:value for key,value in projected.items() if key != 'details'} == {
        key:value for key,value in complete.items() if key != 'details'}
    assert projected['details']['broadcasts'] == complete['details']['broadcasts']
    assert all(projected['details'][kind] == [] for kind in history.DETAILS-{'broadcasts'})


def test_actual_archived_match_page_reads_only_displayed_detail_types(app_module, detail_store, monkeypatch):
    a = app_module
    path, _ident = detail_store
    monkeypatch.setattr(a, 'DB_PATH', str(path))
    monkeypatch.setattr(a, '_SEEDED_DB_PATH', None)
    monkeypatch.setattr(a, '_SEEDING_DB_PATH', None)
    monkeypatch.setattr(a, 'APP_INITIALIZED', False)
    a.seed_core()
    seen = _observe_details(monkeypatch)
    response = a.app.test_client().get('/match/internal-s?return_to=%2Fdirecto', base_url='http://127.0.0.1')
    assert response.status_code == 200
    assert {kind for kind, _size in seen} == {'events', 'lineups', 'statistics', 'broadcasts'}
    assert len(seen) == 4
    body = response.get_data(as_text=True)
    assert 'Owned TV' in body and 'Memoria deportiva' in body
    assert 'unused_canary' not in body


def test_many_unused_details_do_not_consume_the_selected_read_work_budget(detail_store, monkeypatch):
    path, ident = detail_store
    with closing(sqlite3.connect(path)) as conn:
        for number in range(10000):
            history.persist_detail(conn, ident, 'picks', 'owned', 'bulk-'+str(number),
                                   {'unused_canary': 'x'*1024})
        conn.commit()
    original = history.read_connection
    ticks = []
    def bounded(path):
        conn = original(path)
        conn.set_progress_handler(lambda: ticks.append(1) or int(len(ticks) > 20), 1000)
        return conn
    monkeypatch.setattr(history, 'read_connection', bounded)
    detail = history.historical_match_detail(path, 'internal-s')
    attach_archived_sports_details(path, detail)
    assert len(detail['timeline']) == 1 and len(detail['lineups']) == 1
    assert detail['cached_statistics']['available'] is True
    assert len(ticks)*1000 <= 20000
