"""Actual Admin authentication and owned SQLite at inherited startup ingresses."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from threading import Event
import sqlite3

import pytest
from test_v1000_auth_layout_browser import auth_server
from test_prediction_receipt_admin import _login


@pytest.fixture
def runtime(app_module, auth_server):
    a, database, _origin, users, password, _responses = auth_server
    assert a is app_module
    return a, database, users, password


def pending(a, monkeypatch):
    monkeypatch.setattr(a, '_SEEDED_DB_PATH', None)
    monkeypatch.setattr(a, '_SEEDING_DB_PATH', None)
    monkeypatch.setattr(a, 'APP_INITIALIZED', False)


def test_authenticated_startup_check_does_not_wait_behind_the_real_owner(runtime, monkeypatch):
    a, _database, users, password = runtime
    client = _login(a, users, password)
    pending(a, monkeypatch)
    entered, release = Event(), Event()
    cleanup = a.cleanup_fake_matches
    seeds = []
    original_seed = a._seed_core_unlocked
    def seed():
        seeds.append(True)
        return original_seed()
    def blocked_cleanup(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return cleanup(*args, **kwargs)
    monkeypatch.setattr(a, '_seed_core_unlocked', seed)
    monkeypatch.setattr(a, 'cleanup_fake_matches', blocked_cleanup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(a.initialize_once)
        other = None
        try:
            assert entered.wait(3)
            other = pool.submit(client.get, '/api/startup-check')
            try:
                response = other.result(timeout=.75)
            except FutureTimeout:
                pytest.fail('Authenticated startup-check waited on the pending owner')
            assert response.status_code == 503
            assert response.get_json()['error'] == 'startup_not_ready'
            assert 'no-store' in response.headers['Cache-Control']
            assert not owner.done() and a.APP_INITIALIZED is False
            assert a.app.test_client().get('/api/health').status_code == 200
            assert a.app.test_client().get('/admin-login').status_code == 200
        finally:
            release.set()
            owner.result(timeout=8)
            if other is not None:
                other.result(timeout=8)
    assert len(seeds) == 1 and a.APP_INITIALIZED and a._SEEDED_DB_PATH == a.DB_PATH
    response = client.get('/api/startup-check')
    assert response.status_code == 200
    assert response.get_json()['initialized'] is True
    assert response.get_json()['seeded_db_path'] is True
    assert response.get_json()['db']['ok'] is True
    assert len(seeds) == 1


@pytest.mark.parametrize('mode', ['anonymous', 'client'])
def test_non_admin_startup_check_stays_a_light_diagnostic(runtime, monkeypatch, mode):
    a, _database, users, password = runtime
    client = a.app.test_client() if mode == 'anonymous' else _login(a, users, password, mode='client')
    pending(a, monkeypatch)
    monkeypatch.setattr(a, 'initialize_once', lambda: pytest.fail('Non-Admin must not initialize'))
    response = client.get('/api/startup-check')
    assert response.status_code == 200
    assert response.get_json()['diagnostics'] == 'admin_required'
    assert response.get_json()['initialized'] is False


@pytest.mark.parametrize('readiness', ['pending', 'wrong_database', 'ready'])
def test_locked_preflight_cannot_admit_an_incomplete_admin_post(runtime, monkeypatch, readiness):
    a, database, users, password = runtime
    client = _login(a, users, password)
    # Keep the actual masked issue recorder inside this owned fixture as well.
    monkeypatch.setattr(a, 'BASE_DIR', database.parent)
    with client.session_transaction() as state:
        csrf = a.generate_csrf_token(state)
    # Copy the complete synthetic account/session fixture into an independently
    # owned rollback-journal database; fixture-held WAL readers cannot block its
    # journal setup, and authentication still checks the original signed session.
    locked_database = database.with_name('owned-read-lock.sqlite')
    source, writer = sqlite3.connect(database), sqlite3.connect(locked_database, timeout=0)
    try:
        source.backup(writer)
    finally:
        source.close()
    assert writer.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'
    monkeypatch.setattr(a, 'DB_PATH', str(locked_database))
    monkeypatch.setattr(a, '_SEEDED_DB_PATH', str(locked_database))
    if readiness != 'ready':
        pending(a, monkeypatch)
        if readiness == 'wrong_database':
            monkeypatch.setattr(a, 'APP_INITIALIZED', True)
            monkeypatch.setattr(a, '_SEEDED_DB_PATH', str(database) + '.other')
    observed, handler = [], []
    writer.execute('BEGIN EXCLUSIVE')
    original_preflight = a.v932_authenticated_request_preflight
    def preflight_then_release():
        try:
            result = original_preflight()
            observed.append(result)
            return result
        finally:
            writer.rollback()
            writer.close()
    monkeypatch.setattr(a, 'v932_authenticated_request_preflight', preflight_then_release)
    def observe_handler():
        assert a.is_admin_session() and a.current_user_id() == users['admin']['id']
        handler.append(True)
        return a.Response('OWNED handler reached', status=200)
    monkeypatch.setitem(a.app.view_functions, 'admin_picks_page', observe_handler)
    monkeypatch.setattr(a, 'initialize_once', lambda: pytest.fail('Known locked preflight must not initialize'))
    response = client.post('/admin/picks', data={'csrf_token': csrf, 'action': 'archive', 'pick_id': 'OWNED_MISSING'})
    assert observed == ['database_locked']
    assert response.status_code == (200 if readiness == 'ready' else 503)
    assert len(handler) == (1 if readiness == 'ready' else 0)
    if readiness != 'ready':
        assert 'no-store' in response.headers['Cache-Control']
    with sqlite3.connect(locked_database) as conn:
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


@pytest.mark.parametrize('fault', ['exception', 'incomplete'])
def test_admin_startup_check_never_counts_a_partial_runtime(runtime, monkeypatch, fault):
    a, _database, users, password = runtime
    client = _login(a, users, password)
    pending(a, monkeypatch)
    def initialize():
        if fault == 'exception':
            raise RuntimeError('OWNED_PRIVATE_STARTUP_ERROR')
        return True
    monkeypatch.setattr(a, 'initialize_once', initialize)
    original_one = a.one
    def read(query, *args, **kwargs):
        if 'COUNT(*) AS total FROM users' in query:
            pytest.fail('Partial runtime must not run diagnostic counts')
        return original_one(query, *args, **kwargs)
    monkeypatch.setattr(a, 'one', read)
    response = client.get('/api/startup-check')
    assert response.status_code == 503
    assert response.get_json()['error'] == 'startup_not_ready'
    assert 'OWNED_PRIVATE' not in response.get_data(as_text=True)
    assert not a.APP_INITIALIZED and a._SEEDED_DB_PATH is None
