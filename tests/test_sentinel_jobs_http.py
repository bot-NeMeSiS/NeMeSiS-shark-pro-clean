import uuid

import pytest
from test_v1000_auth_layout_browser import auth_server
from test_prediction_receipt_admin import _login


@pytest.fixture(scope="module")
def runtime():
    from tools.local_desktop.run_sentinel_local import prepare
    module, store, blocked = prepare(db_name="sentinel_http_" + uuid.uuid4().hex + ".sqlite", allow_browser=True)
    module.app.config["TESTING"] = True
    yield module, store, blocked
    assert blocked == []


def login(module, owner=None, role="ADMIN"):
    client = module.app.test_client()
    with client.session_transaction() as session:
        session["user_role"] = role
        session["user_id"] = owner or "sentinel-test-" + uuid.uuid4().hex
        session["csrf_token"] = "qa-csrf-token"
    return client


def post(client, **overrides):
    data = {"action":"product_surface_review", "parameters":{"scope":"client_templates"}, "request_key":uuid.uuid4().hex}
    data.update(overrides)
    with client.session_transaction() as session:
        token = session.get("csrf_token")
    return client.post("/api/admin/sentinel/jobs", json=data, headers={"X-CSRF-Token":token})


def test_real_handlers_and_result(runtime):
    from engines.sentinel_jobs import run_one
    module, store, _ = runtime
    client = login(module)
    response = post(client)
    assert response.status_code == 202
    job_id = response.json["job"]["id"]
    assert client.get("/api/admin/sentinel/jobs/"+job_id).json["job"]["state"] == "QUEUED"
    for _ in range(10):
        if not run_one(store, module.BASE_DIR):
            break
    result = client.get("/api/admin/sentinel/jobs/"+job_id)
    assert result.status_code == 200
    assert result.json["job"]["state"] == "COMPLETED", result.json
    assert result.json["job"]["attempt"] == 1
    assert post(client).json["job"]["id"] == job_id
    assert client.get("/api/admin/sentinel/jobs").headers["Cache-Control"] == "no-store"
    other = login(module)
    assert other.get("/api/admin/sentinel/jobs/"+job_id).status_code == 404


@pytest.mark.parametrize("role", [None, "FREE", "PRO", "ELITE"])
def test_no_client_or_visitor_access(runtime, role):
    module, _, _ = runtime
    client = module.app.test_client() if role is None else login(module, role=role)
    assert client.get("/api/admin/sentinel/jobs").status_code == 403
    assert client.get("/api/admin/sentinel/jobs/unknown").status_code == 403
    if role:
        assert post(client).status_code == 403
    assert client.get("/admin/sentinel-issues").status_code in (302, 403)


def test_bad_csrf_and_closed_parameters(runtime):
    module, _, _ = runtime
    client = login(module)
    assert client.post("/api/admin/sentinel/jobs", json={}, headers={"X-CSRF-Token":"incorrect"}).status_code == 403
    assert post(client, parameters={"scope":"../private"}).status_code == 400
    assert post(client, action="shell").status_code == 400
    assert post(client, url="https://example.com").status_code == 400
    with client.session_transaction() as session:
        token = session["csrf_token"]
    assert client.post("/api/admin/sentinel/jobs", json=[], headers={"X-CSRF-Token":token}).status_code == 400


def test_get_has_no_operational_writes_and_legacy_gets_do_not_scan(runtime, monkeypatch):
    module, store, _ = runtime
    client = login(module)
    with store.connection() as con:
        before = con.execute("SELECT count(*) FROM sentinel_jobs").fetchone()[0]
    assert client.get("/admin/sentinel-issues").status_code == 200
    assert client.get("/api/admin/sentinel/jobs").status_code == 200
    def forbidden(*args, **kwargs):
        pytest.fail("Action GET must not scan or read an issue with the action name")
    monkeypatch.setattr(module, "_v892_sentinel_issues_summary", forbidden)
    monkeypatch.setattr(module, "get_sentinel_issue", forbidden)
    for action in ("scan", "sync-autopilot", "sync-visual-worker"):
        for method in ("GET", "HEAD"):
            response = client.open("/api/admin/sentinel/issues/"+action, method=method)
            # LOCAL SAFE blocks sync actions before Flask dispatch. Scan reaches
            # the router, which must reject the action rather than read an ID.
            assert response.status_code == (405 if action == "scan" else 403)
            if action == "scan":
                assert response.headers["Allow"] == "POST"
            elif method == "GET":
                assert response.json["status"] == "LOCAL_SAFE_BLOCKED"
    with store.connection() as con:
        assert con.execute("SELECT count(*) FROM sentinel_jobs").fetchone()[0] == before


def test_issue_reader_still_reads_ids_and_checks_admin(runtime, monkeypatch):
    module, _, _ = runtime
    calls = []
    def read(issue_id, root):
        calls.append(issue_id)
        return {"id": issue_id, "status": "OPEN"} if issue_id == "qa-issue" else None
    monkeypatch.setattr(module, "get_sentinel_issue", read)
    client = login(module)
    assert client.get("/api/admin/sentinel/issues/qa-issue").json["issue"]["id"] == "qa-issue"
    assert client.get("/api/admin/sentinel/issues/qa-missing").status_code == 404
    before = list(calls)
    for role in (None, "FREE", "PRO", "ELITE"):
        client = module.app.test_client() if role is None else login(module, role=role)
        for issue_id in ("qa-issue", "scan", "sync-autopilot", "sync-visual-worker"):
            assert client.get("/api/admin/sentinel/issues/"+issue_id).status_code == 403
    assert calls == before


def test_no_executor_means_unavailable_not_queued(runtime):
    module, store, _ = runtime
    client = login(module)
    with store.connection(write=True) as con:
        con.execute("UPDATE sentinel_executor SET seen=0")
    try:
        assert post(client).status_code == 503
        assert client.get("/api/admin/sentinel/jobs").json["executor_connected"] is False
    finally:
        store.recover_and_heartbeat()


def test_disabled_outside_local_safe(runtime, monkeypatch):
    module, _, _ = runtime
    client = login(module)
    monkeypatch.setitem(module.app.config, "SENTINEL_JOBS_ENABLED", False)
    assert client.get("/api/admin/sentinel/jobs").status_code == 503


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_actual_admin_latest_company_read_never_creates_directories(
        app_module, auth_server, monkeypatch, method):
    from pathlib import Path
    a, _database, _origin, users, password, _responses = auth_server
    assert a is app_module
    client = _login(a, users, password)
    def forbidden(*args, **kwargs):
        pytest.fail("Archived company reader attempted directory creation or a diagnostic")
    monkeypatch.setattr(Path, "mkdir", forbidden)
    monkeypatch.setattr(a, "run_continuous_sentinel_cycle", forbidden)
    monkeypatch.setattr(a, "_v894_run_company_sentinel", forbidden)
    response = client.open('/api/admin/autonomous-company-sentinel/latest-run', method=method)
    assert response.status_code == 200
    if method == 'GET':
        assert response.json['ok'] is True
        assert isinstance(response.json['latest_run'], dict)


def test_company_status_missing_root_is_a_read_not_initialization(tmp_path, monkeypatch):
    from pathlib import Path
    from engines.autonomous_company_sentinel_engine import build_company_sentinel_status
    root = tmp_path / 'not-initialized'
    assert not root.exists()
    def forbidden(*args, **kwargs):
        pytest.fail("Status read attempted initialization")
    monkeypatch.setattr(Path, 'mkdir', forbidden)
    result = build_company_sentinel_status('OWNED', root)
    assert result['latest_run'] == {}
    assert not root.exists()


def test_company_status_preserves_archived_receipt_and_explicit_writer_paths(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from engines.autonomous_company_sentinel_engine import (
        build_company_sentinel_status, ensure_company_sentinel_dirs,
    )
    root = tmp_path / 'owned-project'
    dirs = ensure_company_sentinel_dirs(root)
    assert dirs['base'] == root / 'data/runtime/autonomous_company_sentinel'
    assert all(path.is_dir() for path in dirs.values())
    latest = {'run_id':'ACS-OWNED', 'timestamp_madrid':'2026-12-10T12:34:56+01:00',
              'status':'completed_diagnostic_only'}
    archive = dirs['base'] / 'latest_run.json'
    archive.write_text(json.dumps(latest), encoding='utf-8')
    before = {str(path.relative_to(root)):path.read_bytes() for path in root.rglob('*') if path.is_file()}
    def forbidden(*args, **kwargs):
        pytest.fail("Read changed the archived filesystem")
    monkeypatch.setattr(Path, 'mkdir', forbidden)
    monkeypatch.setattr(Path, 'write_text', forbidden)
    result = build_company_sentinel_status('OWNED', root)
    assert result['latest_run'] == latest
    assert {str(path.relative_to(root)):path.read_bytes() for path in root.rglob('*') if path.is_file()} == before


_WORKFLOW_READS = [
    pytest.param(path, method, id=name + '-' + method.lower())
    for name, path in (
        ('summary', '/api/admin/sentinel-workflow/summary'),
        ('tasks', '/api/admin/sentinel-workflow/tasks'),
        ('prompt', '/api/admin/sentinel-workflow/generate-prompt'),
        ('page', '/admin/sentinel-workflow'),
        ('issue-alias', '/admin/issue-to-improvement'),
        ('fix-alias', '/admin/fix-pipeline'),
    )
    for method in ('GET', 'HEAD')
]


@pytest.mark.parametrize('path,method', _WORKFLOW_READS)
def test_actual_workflow_reads_do_not_dispatch_diagnostics(
        app_module, auth_server, monkeypatch, path, method):
    from pathlib import Path
    a, _database, _origin, users, password, _responses = auth_server
    assert a is app_module
    client = _login(a, users, password)
    calls = []
    def scan(*args, **kwargs):
        calls.append(kwargs)
        return {'issues': [], 'workflow': a.build_workflow_summary(a.APP_VERSION)}
    def forbidden(*args, **kwargs):
        pytest.fail('Workflow read attempted filesystem initialization or company scan')
    monkeypatch.setattr(a, 'run_continuous_sentinel_cycle', scan)
    monkeypatch.setattr(a, '_v894_run_company_sentinel', forbidden)
    monkeypatch.setattr(Path, 'mkdir', forbidden)
    response = client.open(path, method=method)
    assert calls == [], 'A read dispatched a new diagnostic'
    assert response.status_code == 200
    if method == 'GET':
        if path.startswith('/api/'):
            data = response.get_json()
            assert data['ok'] is True
            assert data['workflow_status'] == 'unavailable'
            assert data['observation'] == {
                'state': 'UNKNOWN', 'source': None, 'run_id': None,
                'timestamp_madrid': None, 'current_observation': False,
                'reason': 'NO_ADMITTED_WORKFLOW_RECEIPT',
            }
            if path.endswith('/summary'):
                assert all(value is None for value in data['summary'].values())
                assert data['suggested_next_version'] is None
            elif path.endswith('/tasks'):
                assert data['tasks'] == [] and data['tasks_count'] is None
            else:
                assert data['prompt'] == '' and data['prompts'] == []
        else:
            html = response.get_data(as_text=True)
            assert 'Sin lectura archivada del workflow' in html
            assert 'Sin incidencias abiertas' not in html
            assert 'El ciclo actual no generó' not in html
            assert 'data-sentinel-run="workflow"' in html


def test_workflow_read_does_not_invent_receipt_or_observed_zero():
    from engines.sentinel_improvement_workflow_engine import build_workflow_read_summary
    result = build_workflow_read_summary('OWNED')
    assert result['workflow_status'] == 'unavailable'
    assert result['summary']['issues_total'] is None
    assert result['summary']['tasks_total'] is None
    assert result['observation']['run_id'] is None
    assert result['observation']['timestamp_madrid'] is None
    assert result['observation']['current_observation'] is False
    assert result['open_issues'] == [] and result['improvement_tasks'] == []


@pytest.mark.parametrize('mode', [None, 'client'])
def test_workflow_read_authorization_precedes_projection(
        app_module, auth_server, monkeypatch, mode):
    a, _database, _origin, users, password, _responses = auth_server
    client = _login(a, users, password, mode) if mode else a.app.test_client()
    def forbidden(*args, **kwargs):
        pytest.fail('Unauthorized reader reached projection or scan')
    monkeypatch.setattr(a, 'build_workflow_read_summary', forbidden)
    monkeypatch.setattr(a, 'run_continuous_sentinel_cycle', forbidden)
    for path, method in [(case.values[0], case.values[1]) for case in _WORKFLOW_READS]:
        response = client.open(path, method=method)
        assert response.status_code == (403 if path.startswith('/api/') else 302)


def test_explicit_workflow_prompt_post_keeps_real_auth_csrf_and_single_dispatch(
        app_module, auth_server, monkeypatch):
    a, _database, _origin, users, password, _responses = auth_server
    client = _login(a, users, password)
    calls = []
    def scan(*args, **kwargs):
        calls.append(kwargs)
        return {'workflow': {'codex_prompts': ['OWNED_POST_RESULT']}}
    monkeypatch.setattr(a, 'run_continuous_sentinel_cycle', scan)
    path = '/api/admin/sentinel-workflow/generate-prompt'
    assert client.post(path, json={}).status_code == 403
    assert calls == []
    with client.session_transaction() as state:
        csrf = state['csrf_token']
    response = client.post(path, json={}, headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200
    assert response.get_json()['prompts'] == ['OWNED_POST_RESULT']
    assert calls == [{'mode': 'workflow', 'dry_run': True}]
