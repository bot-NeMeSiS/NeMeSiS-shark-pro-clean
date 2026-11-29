from __future__ import annotations

import importlib
import os
import pathlib
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def app_module():
    os.environ.setdefault("SECRET_KEY", "test-secret-key-for-pytest")
    os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
    os.environ.setdefault("ADMIN_PASSWORD", "admin-password")
    os.environ.setdefault("AUTOMATION_SECRET", "pytest-automation-secret")
    os.environ.setdefault("BACKGROUND_JOBS_ENABLED", "false")
    os.environ.setdefault("AUTO_GENERATE_PICKS", "false")
    os.environ.setdefault("AUTO_SEND_TELEGRAM_PICKS", "false")
    os.environ.setdefault("DB_PATH", str(pathlib.Path(tempfile.gettempdir()) / "nemesis_pytest.db"))
    sys.path.insert(0, str(ROOT))
    module = importlib.import_module("app")
    module.app.config.update(TESTING=True)
    return module


@pytest.fixture()
def client(app_module):
    return app_module.app.test_client()


@pytest.fixture()
def owned_api_transport(tmp_path, monkeypatch):
    # Explicit opt-in for transport tests only. A fake is installed BEFORE
    # allowing the logical transport; the outer LOCAL_SAFE socket audit stays.
    import sqlite3
    from engines import api_football_account_control as account_guard
    ledger = tmp_path / "owned-account-transport.sqlite"
    sqlite3.connect(ledger).close()
    def reject(*args, **kwargs):
        pytest.fail("unconfigured fake API-Football transport")
    monkeypatch.setattr(account_guard, "_open_once", reject)
    monkeypatch.setenv("DB_PATH", str(ledger))
    monkeypatch.setenv("NEMESIS_OFFLINE_MODE", "0")
    monkeypatch.setenv("NEMESIS_LOCAL_SAFE_MODE", "0")
    return account_guard
