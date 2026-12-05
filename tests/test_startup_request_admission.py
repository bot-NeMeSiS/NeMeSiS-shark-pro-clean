"""Owned HTTP-boundary admission; no provider, scheduler or production data."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from threading import Event

import pytest
from test_match_record_ingestion import no_network


def cold(a, monkeypatch):
    monkeypatch.setattr(a, '_SEEDED_DB_PATH', None)
    monkeypatch.setattr(a, '_SEEDING_DB_PATH', None)
    monkeypatch.setattr(a, 'APP_INITIALIZED', False)


def invoke(a, path='/admin-login', method='POST'):
    with a.app.test_request_context(path, method=method):
        return a.ensure_runtime_ready_for_request()


def test_competing_http_request_does_not_wait_on_the_real_seed_lock(app_module, monkeypatch):
    a = app_module
    cold(a, monkeypatch)
    entered, release = Event(), Event()
    calls = []
    def initialize():
        calls.append(True)
        entered.set()
        assert release.wait(3)
    monkeypatch.setattr(a, '_seed_core_unlocked', initialize)
    monkeypatch.setattr(a, '_telegram_sync_env_on_startup', lambda: None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(invoke, a)
        try:
            assert entered.wait(2)
            competitor = pool.submit(invoke, a)
            try:
                response = competitor.result(timeout=.5)
            except FutureTimeout:
                pytest.fail('A competing request occupied the second thread waiting on SEED_LOCK')
            assert response.status_code == 503
            assert 'no-store' in response.headers['Cache-Control']
            assert not owner.done() and a.APP_INITIALIZED is False
        finally:
            release.set()
        assert owner.result(timeout=3) is None
        competitor.result(timeout=3)
    assert calls == [True] and a.APP_INITIALIZED is True
    assert a._SEEDED_DB_PATH == a.DB_PATH and a._SEEDING_DB_PATH is None
    assert invoke(a) is None


@pytest.mark.parametrize('fault', ['exception', 'incomplete'])
def test_incomplete_owner_never_continues_to_the_http_handler(app_module, monkeypatch, fault):
    a = app_module
    cold(a, monkeypatch)
    def initialize():
        if fault == 'exception':
            raise RuntimeError('OWNED startup failure, never client content')
        return True
    monkeypatch.setattr(a, 'initialize_once', initialize)
    response = invoke(a)
    assert response.status_code == 503 and 'no-store' in response.headers['Cache-Control']
    assert 'OWNED' not in response.get_data(as_text=True)
    assert a.APP_INITIALIZED is False and a._SEEDED_DB_PATH is None
    acquired = []
    def other_thread():
        ok = a.SEED_LOCK.acquire(blocking=False)
        acquired.append(ok)
        if ok: a.SEED_LOCK.release()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(other_thread).result(timeout=2)
    assert acquired == [True]


@pytest.mark.parametrize('path,method', [('/api/health','GET'),('/api/health','HEAD'),('/admin-login','GET'),('/admin-login','HEAD')])
def test_existing_light_exemptions_stay_independent_of_pending_initialization(app_module, monkeypatch, path, method):
    a = app_module
    cold(a, monkeypatch)
    monkeypatch.setattr(a, 'initialize_once', lambda: pytest.fail('Light request must not initialize'))
    assert invoke(a, path, method) is None


@pytest.mark.parametrize('path,method', [('/owned-missing-route','GET'),('/api/sports-search','POST')])
def test_unmatched_request_never_initializes_before_router_error(app_module, monkeypatch, path, method):
    a = app_module
    cold(a, monkeypatch)
    monkeypatch.setattr(a, 'initialize_once', lambda: pytest.fail('A router error has no dependent handler to initialize'))
    with a.app.test_request_context(path, method=method):
        assert a.request.routing_exception is not None
        assert a.ensure_runtime_ready_for_request() is None
