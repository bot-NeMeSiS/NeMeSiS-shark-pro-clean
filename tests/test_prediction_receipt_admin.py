"""Persisted sports detail to real Admin GET, using only owned state."""
from html.parser import HTMLParser
import pytest
from test_v1000_auth_layout_browser import auth_server


class _Fields(HTMLParser):
    def __init__(self):
        super().__init__(); self.values = {}
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name"):
            self.values[attrs["name"]] = attrs.get("value", "")


def _login(a, users, password, mode="admin"):
    client = a.app.test_client()
    route = "/admin-login" if mode == "admin" else "/cliente-login"
    form = client.get(route)
    fields = _Fields(); fields.feed(form.get_data(as_text=True))
    assert client.post(route, data={"csrf_token": fields.values["csrf_token"],
        "login": users[mode]["email"], "password": password}).status_code == 302
    with client.session_transaction() as state:
        assert state["user_id"] == users[mode]["id"] and state["auth_session_id"]
    return client


@pytest.fixture
def owned_receipt(app_module, auth_server):
    a, database, _origin, users, password, _responses = auth_server
    assert a is app_module
    return a, database, users, password


def _persist(a, deep, **extra):
    with a.app.test_request_context("/api/automation/sports/sync", method="POST"):
        a.automation_cron_result("sports_sync", ["owned_receipt_last_call"],
            lambda force=False: {"ok": True, "status": "PARTIAL", "deep_enrichment": deep, **extra})
    return a.automation_get("sports_sync_last_detail", {})


def test_persisted_not_due_survives_actual_admin_get(owned_receipt):
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    detail = _persist(a, {"ok": True, "status": "SKIPPED_NOT_DUE", "external_calls": 0,
        "last_run_at": "2026-12-01T10:00:00+00:00", "next_due_in_seconds": 7})
    response = client.get("/api/admin/provider-health")
    assert response.status_code == 200
    receipt = response.get_json()["sports_deep_receipt"]
    assert receipt["observation_scope"] == "ARCHIVED_CYCLE"
    assert receipt["called_at"] == detail["called_at"]
    assert receipt["finished_at"] == detail["finished_at"]
    assert receipt["deep"]["status"] == "SKIPPED_NOT_DUE"
    assert receipt["deep"]["external_calls"] == 0
    assert receipt["deep"]["last_run_at"] == "2026-12-01T10:00:00+00:00"
    assert receipt["deep"]["next_due_in_seconds_observed"] == 7
    assert receipt["deep"]["due_observed_at"] == detail["finished_at"]
    assert "next_due_at" not in receipt["deep"]
    assert receipt["deep"]["forecast"]["requested"] is None


@pytest.mark.parametrize("value", [None, True, False, -1, "0", 1.5, float("nan"), float("inf")])
def test_invalid_numbers_never_become_zero_or_an_attempt(value):
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    receipt = project_sports_deep_receipt({"result": {"deep_enrichment": {
        "status": "OK", "external_calls": value, "next_due_in_seconds": value,
        "capabilities": {"predictions": {"fixture_id": "123", "requested": True,
            "external_calls": value, "persisted": value}},
    }}})
    deep = receipt["deep"]
    assert deep["external_calls"] is None
    assert deep["next_due_in_seconds_observed"] is None
    assert deep["due_observed_at"] is None
    assert deep["forecast"]["persisted"] is None
    assert deep["forecast"]["external_calls"] is None
    assert deep["attempted_forecast_fixture_ids"] == []


def test_explicit_false_zero_and_archived_clocks_survive_without_current_due():
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    detail = {"called_at": "2026-01-01T10:00:00Z", "finished_at": "2026-01-01T10:01:00Z",
        "result": {"deep_enrichment": {"status": "SKIPPED_NOT_DUE", "external_calls": 0,
            "last_run_at": "2025-12-31T12:00:00Z", "next_due_in_seconds": 0,
            "capabilities": {"predictions": {"requested": False, "external_calls": 0,
                "persisted": 0, "reason": "not_due_or_leased"}}}}}
    result = project_sports_deep_receipt(detail)
    assert result["current_observation"] is False
    assert result["finished_at"] == detail["finished_at"]
    deep = result["deep"]
    assert deep["external_calls"] == 0
    assert deep["next_due_in_seconds_observed"] == 0
    assert deep["due_observed_at"] == detail["finished_at"]
    assert deep["last_run_at"] == "2025-12-31T12:00:00Z"
    assert deep["forecast"]["requested"] is False
    assert deep["forecast"]["persisted"] == 0
    assert "next_due_at" not in deep


def test_projection_rejects_untrusted_text_identities_and_naive_clocks():
    import json
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    result = project_sports_deep_receipt({"called_at": "2026-12-02T10:00:00",
        "finished_at": "PRIVATE_CANARY", "raw": "PRIVATE_CANARY", "result": {"deep_enrichment": {
            "status": "PRIVATE_CANARY", "selected_fixture_ids": ["123", "PRIVATE_CANARY", "456"],
            "raw_payload": "PRIVATE_CANARY", "capabilities": {"predictions": {
                "state": "PRIVATE_CANARY", "reason": "PRIVATE_CANARY", "fixture_id": "PRIVATE_CANARY",
                "requested": 1, "received_at": "PRIVATE_CANARY", "credential_hash": "PRIVATE_CANARY"}}}}})
    assert result["state"] == "UNKNOWN"
    assert result["called_at"] is None and result["finished_at"] is None
    assert result["deep"]["planned_detail_fixture_ids"] == []
    assert result["deep"]["forecast"]["requested"] is None
    assert "PRIVATE_CANARY" not in json.dumps(result)


def test_actual_persisted_forecast_trace_stays_separate_from_planned_detail(owned_receipt, monkeypatch):
    import json
    from engines.cron_request_budget import _CURRENT
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    _persist(a, {"status": "OK", "selected_fixture_ids": ["111"],
        "metrics": {"external_calls": 7}, "capabilities": {"predictions": {
            "state": "AVAILABLE", "fixture_id": "222", "requested": True, "external_calls": 1,
            "persisted": 1, "received_at": "2026-12-02T20:00:00+00:00",
            "clock_scope": "RECEIPT_ONLY", "raw": "PRIVATE_CANARY"}}}, raw="PRIVATE_CANARY")
    original = a.automation_get_bounded
    reads = []
    def bounded(key, default=None, max_bytes=64 * 1024):
        if key == "sports_sync_last_detail":
            reads.append((max_bytes, _CURRENT.get().remaining()))
        return original(key, default, max_bytes)
    monkeypatch.setattr(a, "automation_get_bounded", bounded)
    def no_provider(*args, **kwargs):
        pytest.fail("A receipt read attempted acquisition or unbounded summary")
    for name in ("run_sports_sync_cycle", "api_exploitation_summary", "v945_provider_direct_check"):
        monkeypatch.setattr(a, name, no_provider)
    response = client.get("/api/admin/provider-health")
    assert response.status_code == 200
    receipt = response.get_json()["sports_deep_receipt"]
    assert receipt["deep"]["planned_detail_fixture_ids"] == ["111"]
    assert receipt["deep"]["attempted_forecast_fixture_ids"] == ["222"]
    assert receipt["deep"]["external_calls"] == 7
    assert receipt["deep"]["forecast"]["persisted"] == 1
    assert receipt["deep"]["forecast"]["clock_scope"] == "RECEIPT_ONLY"
    assert "PRIVATE_CANARY" not in json.dumps(response.get_json())
    assert len(reads) == 1 and reads[0][0] == 64 * 1024
    assert 0 < reads[0][1] <= .5


@pytest.mark.parametrize("oversized", [False, True])
def test_missing_or_oversized_existing_detail_stays_unknown(owned_receipt, oversized):
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    if oversized:
        _persist(a, {"status": "OK", "external_calls": 1}, padding="x" * (64 * 1024))
    response = client.get("/api/admin/provider-health")
    assert response.status_code == 200
    receipt = response.get_json()["sports_deep_receipt"]
    assert receipt["state"] == "UNKNOWN"
    assert receipt["deep"]["status"] == "UNKNOWN"
    assert receipt["deep"]["external_calls"] is None
    assert receipt["deep"]["forecast"]["requested"] is None


@pytest.mark.parametrize("principal", ["anonymous", "client"])
def test_actual_non_admin_cannot_read_archived_sports_detail(owned_receipt, monkeypatch, principal):
    a, _database, users, password = owned_receipt
    client = a.app.test_client() if principal == "anonymous" else _login(a, users, password, "client")
    def no_read(*args, **kwargs):
        pytest.fail("Unauthorized principal reached provider evidence")
    monkeypatch.setattr(a, "v945_provider_health_snapshot", no_read)
    monkeypatch.setattr(a, "automation_get_bounded", no_read)
    assert client.get("/api/admin/provider-health").status_code == 403
