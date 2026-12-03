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
    assert receipt["deep"]["due_observed_at"] is None
    assert receipt["deep"]["due_observation_scope"] == "CYCLE_INTERVAL"
    assert receipt["deep"]["due_observation_interval"] == {
        "called_at": detail["called_at"], "finished_at": detail["finished_at"]}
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
    assert deep["due_observed_at"] is None
    assert deep["due_observation_interval"] == {
        "called_at": detail["called_at"], "finished_at": detail["finished_at"]}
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
    def bounded(key, default=None, max_bytes=64 * 1024, *, read_state=None):
        if key == "sports_sync_last_detail":
            reads.append((max_bytes, _CURRENT.get().remaining()))
        return original(key, default, max_bytes, read_state=read_state)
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
    assert receipt["archive_read"]["state"] == "DECODED"
    assert 0 < receipt["archive_read"]["value_bytes"] <= 64 * 1024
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
    archive = receipt["archive_read"]
    assert archive["state"] == ("OVERSIZED" if oversized else "MISSING")
    assert (archive["value_bytes"] > 64 * 1024) if oversized else archive["value_bytes"] is None


@pytest.mark.parametrize("principal", ["anonymous", "client"])
def test_actual_non_admin_cannot_read_archived_sports_detail(owned_receipt, monkeypatch, principal):
    a, _database, users, password = owned_receipt
    client = a.app.test_client() if principal == "anonymous" else _login(a, users, password, "client")
    def no_read(*args, **kwargs):
        pytest.fail("Unauthorized principal reached provider evidence")
    monkeypatch.setattr(a, "v945_provider_health_snapshot", no_read)
    monkeypatch.setattr(a, "automation_get_bounded", no_read)
    assert client.get("/api/admin/provider-health").status_code == 403


# Review counterexamples use the canonical due wrapper, prediction producer and
# deep runner, then the actual existing persistence/Admin GET path.
from test_api_football_predictions import subject, sync, response as provider_response, NOW
from test_match_record_ingestion import db


def test_due_timing_retains_interval_when_actual_runner_precedes_tail(owned_receipt, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import sqlite3
    from engines import api_exploitation_engine as deep
    a, database, users, password = owned_receipt
    client = _login(a, users, password)
    started = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
    checked = started + timedelta(seconds=3)
    finished = started + timedelta(seconds=20)
    previous = checked - timedelta(hours=6) + timedelta(seconds=7)
    deep.ensure_api_exploitation_schema(str(database))
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO api_exploitation_runs(started_at,finished_at,status) VALUES(?,?,?)",
                     (previous.isoformat(), previous.isoformat(), "OK"))
    class CheckedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return checked if tz else checked.replace(tzinfo=None)
    monkeypatch.setattr(deep, "datetime", CheckedClock)
    tail = {"done": False}
    monkeypatch.setattr(a, "now_iso", lambda: (finished if tail["done"] else started).isoformat())
    def no_provider(*args, **kwargs):
        pytest.fail("Not-due history must not request the provider")
    monkeypatch.setattr(deep, "_api_get", no_provider)
    def runner(force=False):
        result = deep.run_api_exploitation_if_due(str(database), refresh_hours=6)
        assert result["status"] == "SKIPPED_NOT_DUE"
        assert result["next_due_in_seconds"] == 7
        tail["done"] = True
        return {"ok": True, "status": "PARTIAL", "deep_enrichment": result}
    with a.app.test_request_context("/api/automation/sports/sync", method="POST"):
        a.automation_cron_result("sports_sync", ["owned_due_clock_call"], runner)
    reply = client.get("/api/admin/provider-health")
    assert reply.status_code == 200
    receipt = reply.get_json()["sports_deep_receipt"]
    assert receipt["called_at"] == started.isoformat()
    assert receipt["finished_at"] == finished.isoformat()
    detail = receipt["deep"]
    assert detail["next_due_in_seconds_observed"] == 7
    assert detail["due_observed_at"] is None
    assert detail["due_observation_scope"] == "CYCLE_INTERVAL"
    assert detail["due_observation_interval"] == {"called_at": started.isoformat(), "finished_at": finished.isoformat()}
    assert "next_due_at" not in detail


@pytest.mark.parametrize("mode,expected", [
    ("unavailable", "PROVIDER_UNAVAILABLE"),
    ("deferred_zero", "PROVIDER_UNAVAILABLE"),
    ("wrong_identity", "INVALID_IDENTITY"),
    ("invalid_response", "INVALID_RESPONSE"),
    ("no_data", "NO_DATA"),
    ("available", "AVAILABLE"),
])
def test_actual_producer_failure_states_survive_persistence_and_get(owned_receipt, subject, mode, expected):
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    payload = provider_response()
    if mode in {"unavailable", "deferred_zero"}:
        payload = {"ok": False, "external_calls": int(mode != "deferred_zero")}
    elif mode == "wrong_identity":
        payload["raw"]["parameters"]["fixture"] = "999"
    elif mode == "invalid_response":
        payload["response"][0]["predictions"]["win_or_draw"] = "true"
    elif mode == "no_data":
        payload["response"] = []; payload["raw"]["response"] = []
    inserted, error, trace = sync(subject, lambda *args, **kwargs: payload)
    assert trace["state"] == expected and error is None
    _persist(a, {"status": "OK", "metrics": {"external_calls": trace["external_calls"]},
        "capabilities": {"predictions": trace}})
    reply = client.get("/api/admin/provider-health")
    assert reply.status_code == 200
    receipt = reply.get_json()["sports_deep_receipt"]
    forecast = receipt["deep"]["forecast"]
    assert forecast["state"] == expected
    assert forecast["persisted"] == inserted
    assert receipt["current_observation"] is False
    if mode == "deferred_zero":
        assert forecast["requested"] is False and forecast["external_calls"] == 0
        assert forecast["received_at"] is None
        assert receipt["deep"]["attempted_forecast_fixture_ids"] == []


@pytest.mark.parametrize("missing_primary", [False, True])
def test_actual_producer_deferrals_survive_persistence_and_get(owned_receipt, subject, monkeypatch, missing_primary):
    from engines import api_exploitation_engine as deep
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    path, _row = subject
    def no_transport(*args, **kwargs):
        pytest.fail("A local deferral must not issue transport")
    monkeypatch.setattr(deep, "_api_get", no_transport)
    monkeypatch.setattr(deep, "_api_football_enabled", lambda: True)
    monkeypatch.setattr(deep, "probe_api_football_account", lambda: {
        "ok": False, "external_calls": 0, "reason_code": "LOCAL_ACCOUNT_DAILY_BUDGET"})
    roles = {"primary": {"match_id": "af-999", "fixture_id": "999"}} if missing_primary else None
    result = deep.run_api_exploitation_cycle(str(path), fixture_ids=["999" if missing_primary else "123"],
        selection_roles=roles, deep_limit=1, max_external_calls=7)
    expected = "SKIPPED_NO_BOUND_PRIMARY" if missing_primary else "LOCAL_ACCOUNT_DEFERRED"
    assert result["status"] == expected and result["metrics"]["external_calls"] == 0
    _persist(a, result)
    reply = client.get("/api/admin/provider-health")
    assert reply.status_code == 200
    receipt = reply.get_json()["sports_deep_receipt"]
    assert receipt["deep"]["status"] == expected
    assert receipt["deep"]["external_calls"] == 0
    assert receipt["deep"]["forecast"]["requested"] is None
    assert receipt["current_observation"] is False


@pytest.mark.parametrize("fixture_id", ["0", "0001", "01"])
def test_native_fixture_zero_and_leading_zero_never_become_attempts(fixture_id):
    from engines import api_football_prediction_engine as producer
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    assert producer.ident(fixture_id) is None
    result = project_sports_deep_receipt({"result": {"deep_enrichment": {"status": "OK",
        "selected_fixture_ids": [fixture_id], "capabilities": {"predictions": {
            "fixture_id": fixture_id, "requested": True, "external_calls": 1}}}}})
    assert result["deep"]["forecast"]["fixture_id"] is None
    assert result["deep"]["planned_detail_fixture_ids"] == []
    assert result["deep"]["attempted_forecast_fixture_ids"] == []


def test_foreign_producer_state_is_not_promoted():
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    result = project_sports_deep_receipt({"result": {"deep_enrichment": {"status": "OK",
        "capabilities": {"predictions": {"state": "PROVIDER_FAILURE"}}}}})
    assert result["deep"]["forecast"]["state"] == "UNKNOWN"


@pytest.mark.parametrize("fixture_id", ["1", "9" * 24])
def test_native_fixture_positive_boundaries_remain_supported(fixture_id):
    from engines import api_football_prediction_engine as producer
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    assert producer.ident(fixture_id) == fixture_id
    result = project_sports_deep_receipt({"result": {"deep_enrichment": {"status": "OK",
        "selected_fixture_ids": [fixture_id], "capabilities": {"predictions": {
            "fixture_id": fixture_id, "requested": True, "external_calls": 1}}}}})
    assert result["deep"]["forecast"]["fixture_id"] == fixture_id
    assert result["deep"]["planned_detail_fixture_ids"] == [fixture_id]
    assert result["deep"]["attempted_forecast_fixture_ids"] == [fixture_id]


@pytest.mark.parametrize("called,finished", [(None, "2026-12-02T10:00:20Z"),
    ("2026-12-02T10:00:20Z", "2026-12-02T10:00:00Z")])
def test_missing_or_inverted_cycle_clock_cannot_anchor_archived_duration(called, finished):
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    result = project_sports_deep_receipt({"called_at": called, "finished_at": finished,
        "result": {"deep_enrichment": {"status": "SKIPPED_NOT_DUE", "next_due_in_seconds": 7}}})
    deep = result["deep"]
    assert deep["next_due_in_seconds_observed"] == 7
    assert deep["due_observed_at"] is None
    assert deep["due_observation_scope"] == "UNKNOWN"
    assert deep["due_observation_interval"] is None
    assert "next_due_at" not in deep


@pytest.mark.parametrize("raw,expected", [("{", "INVALID_JSON"), ("null", "DECODED"),
                                           ("[]", "DECODED"), ("", "EMPTY_VALUE")])
def test_owned_archive_decode_outcome_keeps_unknown_distinct(owned_receipt, raw, expected):
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    connection = a.db()
    try:
        connection.execute("INSERT OR REPLACE INTO automation_state(key,value_json,updated_at) VALUES (?,?,?)",
                           ("sports_sync_last_detail", raw, a.now_iso()))
        connection.commit()
    finally:
        connection.close()
    response = client.get("/api/admin/provider-health")
    assert response.status_code == 200
    receipt = response.get_json()["sports_deep_receipt"]
    assert receipt["archive_read"] == {"state": expected, "value_bytes": len(raw.encode("utf-8"))}
    assert receipt["state"] == "UNKNOWN" and receipt["current_observation"] is False
    assert receipt["deep"]["external_calls"] is None


def test_owned_archive_sqlite_read_denial_stays_unknown(owned_receipt, monkeypatch):
    import sqlite3
    a, _database, users, password = owned_receipt
    client = _login(a, users, password)
    _persist(a, {"status": "OK", "external_calls": 0})
    original = a.one
    queries = []
    def denied(query, params=()):
        if ("length(CAST(value_json AS BLOB))" not in query
                or params != (64 * 1024, "sports_sync_last_detail")):
            return original(query, params)
        queries.append((query, params))
        connection = a.request_read_db()
        connection.set_authorizer(lambda action, table, column, *_:
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == "automation_state"
            else sqlite3.SQLITE_OK)
        try:
            return original(query, params)
        finally:
            connection.set_authorizer(None)
    monkeypatch.setattr(a, "one", denied)
    response = client.get("/api/admin/provider-health")
    assert response.status_code == 200 and len(queries) == 1
    receipt = response.get_json()["sports_deep_receipt"]
    assert receipt["archive_read"] == {"state": "READ_UNAVAILABLE", "value_bytes": None}
    assert receipt["state"] == "UNKNOWN" and receipt["deep"]["external_calls"] is None


def test_archive_metadata_cannot_echo_private_values_or_false_counts():
    import json
    from engines.prediction_receipt_projection import project_sports_deep_receipt
    receipt = project_sports_deep_receipt(None, read_state={"state": "PRIVATE_CANARY",
        "value_bytes": True, "error": "PRIVATE_CANARY", "raw": "PRIVATE_CANARY"})
    assert receipt["archive_read"] == {"state": "UNKNOWN", "value_bytes": None}
    assert "PRIVATE_CANARY" not in json.dumps(receipt)
