"""Actual owned Admin routes: vault read evidence, without backup or restore."""
from html.parser import HTMLParser
import sqlite3

import pytest
from engines import data_vault_engine as vault
from test_v1000_auth_layout_browser import auth_server


class _Fields(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name"):
            self.values[attrs["name"]] = attrs.get("value", "")


def _login(a, users, password, mode):
    client = a.app.test_client()
    route = "/admin-login" if mode == "admin" else "/cliente-login"
    form = client.get(route)
    assert form.status_code == 200
    fields = _Fields()
    fields.feed(form.get_data(as_text=True))
    response = client.post(route, data={
        "csrf_token": fields.values["csrf_token"],
        "login": users[mode]["email"], "password": password,
    })
    assert response.status_code == 302
    with client.session_transaction() as state:
        assert state["user_id"] == users[mode]["id"]
        assert state["auth_session_id"]
    return client


@pytest.fixture
def owned_vault_admin(app_module, auth_server, monkeypatch, tmp_path):
    a, database, _origin, users, password, _responses = auth_server
    assert a is app_module
    backups = tmp_path / "vault-backups-not-created"
    monkeypatch.setenv("DATA_BACKUP_DIR", str(backups))
    def forbidden(*args, **kwargs):
        pytest.fail("A vault read attempted backup or restore")
    for module in (a, vault):
        for name in ("create_sqlite_backup", "restore_sqlite_backup"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, forbidden)
    return a, database, users, password, backups


@pytest.mark.parametrize("failure", ["none", "count", "metadata"])
def test_actual_admin_json_and_template_preserve_read_truth(owned_vault_admin, monkeypatch, failure):
    a, database, users, password, backups = owned_vault_admin
    client = _login(a, users, password, "admin")
    original = vault.connect_readonly
    statements = []

    def owned_readonly(path):
        assert str(path) == str(database)
        conn = original(path)
        conn.set_trace_callback(statements.append)
        if failure != "none":
            target = "users" if failure == "count" else "sqlite_master"
            conn.set_authorizer(lambda action, table, *rest:
                sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == target
                else sqlite3.SQLITE_OK)
        return conn

    monkeypatch.setattr(vault, "connect_readonly", owned_readonly)
    response = client.get("/api/admin/data-vault")
    assert response.status_code == 200
    payload = response.get_json()
    # The envelope acknowledges the HTTP operation, not a successful data read.
    assert payload["ok"] is True
    evidence = payload["data_vault"]
    if failure == "none":
        assert evidence["ok"] is True
        assert evidence["counts"]["matches"] == 0
        assert "matches" in evidence["critical_empty"]
        assert evidence["critical_unknown"] == []
    elif failure == "count":
        assert evidence["ok"] is False
        assert evidence["counts"]["users"] is None
        assert "users" in evidence["critical_unknown"]
        assert "users" not in evidence["critical_empty"]
        assert evidence["counts"]["matches"] == 0
        assert "matches" in evidence["critical_empty"]
    else:
        assert evidence["ok"] is False
        assert evidence["tables"] is None
        assert evidence["critical_unknown"]
        assert evidence["critical_missing"] == []
        assert evidence["critical_empty"] == []

    page = client.get("/admin/data-vault")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "registros protegidos" not in html
    if failure == "none":
        assert "0 registros leídos." in html
    else:
        assert "DB · lectura pendiente" in html
        assert "Recuento no disponible." in html
    if failure == "count":
        assert "0 registros leídos." in html
    if failure == "metadata":
        # SQLite authorization rejects preparation before the trace callback.
        assert statements == []
    else:
        assert statements
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    assert not backups.exists()


@pytest.mark.parametrize("principal", ["anonymous", "client"])
def test_actual_vault_routes_reject_non_admin_before_evidence_read(owned_vault_admin, monkeypatch, principal):
    a, _database, users, password, backups = owned_vault_admin
    client = (a.app.test_client() if principal == "anonymous"
              else _login(a, users, password, "client"))
    def forbidden_read(*args, **kwargs):
        pytest.fail("Non-Admin reached vault evidence")
    monkeypatch.setattr(vault, "connect_readonly", forbidden_read)
    assert client.get("/api/admin/data-vault").status_code == 403
    response = client.get("/admin/data-vault")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/admin-login")
    assert not backups.exists()
