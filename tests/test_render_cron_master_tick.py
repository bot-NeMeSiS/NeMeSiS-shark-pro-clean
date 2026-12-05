from __future__ import annotations

import importlib.util
import io
import json
import socket
import urllib.error
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "tools" / "render_cron_master_tick.py"
SPEC = importlib.util.spec_from_file_location("render_cron_master_tick", MODULE_PATH)
master = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(master)


class MockResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.status = status
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def run_master(monkeypatch, capsys, outcomes, secret: str = "pytest-master-secret", backup_is_due: bool = False, postmatch_outcome=None, highlights_outcome=None):
    calls = []

    def fake_urlopen(request, timeout):
        if request.full_url.endswith((master.SPORTS_ENDPOINT, master.ODDS_ENDPOINT)):
            return MockResponse({"ok": True, "status": "OK"})
        if request.full_url.endswith(master.READINESS_ENDPOINT):
            return MockResponse({"ok": True, "version": "SIMULATED_QA"})
        if master.HIGHLIGHTS_ENDPOINT in request.full_url:
            if isinstance(highlights_outcome, BaseException):
                raise highlights_outcome
            return highlights_outcome or MockResponse({
                "ok": True,
                "highlights_sync": {
                    "ok": True,
                    "skipped": True,
                    "reason": "fresh_sync_window",
                    "external_calls": 0,
                },
            })
        calls.append({"request": request, "timeout": timeout})
        if request.full_url.endswith('/api/automation/postmatch/tick'):
            if isinstance(postmatch_outcome, BaseException):
                raise postmatch_outcome
            return postmatch_outcome or MockResponse({'ok': True, 'result': 'SKIPPED_DISABLED', 'processed': 0})
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("AUTOMATION_SECRET", secret)
    monkeypatch.setattr(master, "backup_due", lambda _utc_now: backup_is_due)
    monkeypatch.setattr(master.urllib.request, "urlopen", fake_urlopen)
    return_code = master.main()
    output = capsys.readouterr().out.strip()
    return return_code, json.loads(output), calls, output


def telegram_ok(status: str = "QUEUE_EMPTY") -> MockResponse:
    return MockResponse({"ok": True, "status": status, "sent": 0})


def evolution_ok(result: str = "PASS") -> MockResponse:
    return MockResponse({"ok": True, "result": result, "safe_mode": "PASS", "storage": "PASS"})


def backup_ok(status: str = "PASS", created: bool = True) -> MockResponse:
    return MockResponse({"ok": True, "status": status, "backup_created": created})


@pytest.mark.parametrize("saved,state,expected", [
    (True, "COMMITTED", {"saved": True, "state": "COMMITTED"}),
    (False, "NOT_COMMITTED", {"saved": False, "state": "NOT_COMMITTED"}),
    (None, "COMMIT_UNCERTAIN", {"saved": None, "state": "COMMIT_UNCERTAIN"}),
    (1, "COMMITTED", {"saved": None, "state": "UNKNOWN"}),
    (False, "PRIVATE_CANARY", {"saved": None, "state": "UNKNOWN"}),
])
def test_sports_archive_ack_preserves_unknown_and_strips_untrusted_data(monkeypatch, saved, state, expected):
    payload = {"ok": True, "status": "OK", "detail_pair_saved": saved,
        "detail_pair_state": state, "detail_pair_cycle_id": "a" * 32,
        "private": "PRIVATE_CANARY", "raw": {"token": "PRIVATE_CANARY"}}
    calls = []
    def response(request, timeout):
        calls.append(request.full_url)
        return MockResponse(payload)
    monkeypatch.setattr(master.urllib.request, "urlopen", response)
    result = master.provider_tick("https://example.invalid", "owned-secret", "sports", master.SPORTS_ENDPOINT)
    assert result["sports_detail_archive"] == {**expected, "cycle_id": "a" * 32}
    assert "PRIVATE_CANARY" not in json.dumps(result)
    assert len(calls) == 1


@pytest.mark.parametrize("cycle", [None, "PRIVATE_CANARY", "b" * 32])
def test_sports_archive_ack_cannot_echo_a_secret_or_identify_an_invalid_cycle(monkeypatch, cycle):
    secret = "b" * 32
    payload = {"ok": True, "status": "OK", "detail_pair_saved": True,
        "detail_pair_state": "COMMITTED", "detail_pair_cycle_id": cycle}
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *a, **k: MockResponse(payload))
    result = master.provider_tick("https://example.invalid", secret, "sports", master.SPORTS_ENDPOINT)
    assert result["sports_detail_archive"] == {"saved": None, "state": "UNKNOWN", "cycle_id": None}
    assert secret not in json.dumps(result) and "PRIVATE_CANARY" not in json.dumps(result)


@pytest.mark.parametrize("receipt,expected,created", [
    ({"ok": True, "status": "PASS", "backup_created": True}, "PASS", True),
    ({"ok": True, "result": "OK", "backup_created": True}, "PASS", True),
    # Actual create_sqlite_backup success has explicit flags, but no status.
    ({"ok": True, "backup_created": True, "manifest": "synthetic.json"}, "PASS", True),
    ({"ok": True, "status": "SKIPPED_ALREADY_DONE", "backup_created": False}, "PASS", False),
    ({"ok": True, "status": "SKIPPED_ALREADY_RUNNING", "backup_created": False}, "PARTIAL", False),
    ({"ok": False, "backup_created": True, "failure_stage": "CLEANUP"}, "FAIL", True),
    ({}, "FAIL", None),
    ({"ok": True, "status": "PASS", "backup_created": False}, "FAIL", False),
    ({"ok": True, "status": "PASS"}, "FAIL", None),
    ({"status": "PASS", "backup_created": True}, "FAIL", True),
    ({"ok": True, "status": "SKIPPED_ALREADY_DONE", "backup_created": True}, "FAIL", True),
    ({"ok": True, "status": "SKIPPED_ALREADY_RUNNING", "backup_created": True}, "FAIL", True),
    ({"ok": True, "status": None, "backup_created": True}, "FAIL", True),
    ({"ok": True, "status": "", "backup_created": True}, "FAIL", True),
    ({"ok": True, "status": "UNKNOWN", "backup_created": True}, "FAIL", True),
])
def test_backup_receipt_requires_explicit_consistent_creation(monkeypatch, receipt, expected, created):
    calls = []
    def respond(request, timeout):
        calls.append((request, timeout))
        return MockResponse(receipt)
    monkeypatch.setattr(master.urllib.request, "urlopen", respond)
    result = master.backup_tick("https://example.invalid", "synthetic-secret")
    assert result["backup_http"] == 200
    assert result["backup_status"] == expected
    assert result["backup_created"] is created
    assert len(calls) == 1 and calls[0][1] == master.BACKUP_TIMEOUT_SECONDS


@pytest.mark.parametrize("field", ["ok", "backup_created"])
@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
def test_backup_receipt_rejects_truthy_and_falsey_non_booleans(monkeypatch, field, value):
    receipt = {"ok": True, "status": "PASS", "backup_created": True, field: value}
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_a, **_kw: MockResponse(receipt))
    result = master.backup_tick("https://example.invalid", "synthetic-secret")
    assert result["backup_status"] == "FAIL"
    assert result["backup_created"] is (receipt["backup_created"] if type(receipt["backup_created"]) is bool else None)


def test_backup_inflight_keeps_master_partial_without_technical_exit(monkeypatch, capsys):
    code, payload, calls, _ = run_master(
        monkeypatch, capsys,
        [telegram_ok(), evolution_ok(), backup_ok("SKIPPED_ALREADY_RUNNING", created=False)],
        backup_is_due=True,
    )
    assert code == 0 and payload["overall"] == "PARTIAL"
    assert payload["backup_status"] == "PARTIAL"
    assert payload["backup"]["backup_created"] is False
    assert len(calls) == 4
    assert master.overall_status({"telegram_status": "PASS"}, {"continuous_status": "PASS"},
                                 payload["backup"]) == "PARTIAL"


def test_backup_window_is_madrid_and_bounded_in_summer():
    assert master.backup_due("2026-09-26T02:30:00+00:00") is True
    assert master.backup_due("2026-09-26T04:29:59+00:00") is True
    assert master.backup_due("2026-09-26T02:29:59+00:00") is False
    assert master.backup_due("2026-09-26T04:30:00+00:00") is False


def test_master_calls_backup_only_when_due(monkeypatch, capsys):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [telegram_ok(), evolution_ok(), backup_ok()],
        backup_is_due=True,
    )
    assert return_code == 0
    assert payload["overall"] == "PASS"
    assert payload["backup_status"] == "PASS"
    assert payload["backup"]["backup_created"] is True
    assert payload["backup"]["backup_compact_candidate_state"] == "NOT_NEEDED"
    assert len(calls) == 4
    assert calls[2]["request"].get_method() == "POST"
    assert calls[2]["request"].full_url.endswith(master.BACKUP_ENDPOINT)
    assert calls[2]["request"].headers["X-automation-secret"] == "pytest-master-secret"


@pytest.mark.parametrize("evolution_result", ["PASS", "SKIPPED_NOT_DUE", "SKIPPED_ALREADY_RUNNING"])
def test_master_passes_for_telegram_and_valid_evolution_results(monkeypatch, capsys, evolution_result):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [telegram_ok(), evolution_ok(evolution_result)],
    )
    assert return_code == 0
    assert payload["overall"] == "PASS"
    assert payload["telegram_status"] == "PASS"
    assert payload["continuous_evolution_status"] == "PASS"
    assert payload["duration_ms"] >= 0
    assert payload["telegram"]["telegram_status"] == "PASS"
    assert payload["continuous_evolution"]["continuous_status"] == "PASS"
    assert payload["continuous_evolution"]["continuous_result"] == ("RUN" if evolution_result == "PASS" else evolution_result)
    assert len(calls) == 3
    assert len(_output.splitlines()) == 1


def test_master_partial_when_telegram_fails_and_evolution_still_runs(monkeypatch, capsys):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [urllib.error.URLError("telegram unavailable"), evolution_ok()],
    )
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert payload["telegram"]["telegram_status"] == "FAIL"
    assert payload["continuous_evolution"]["continuous_result"] == "RUN"
    assert len(calls) == 3


def test_master_partial_when_evolution_fails_and_telegram_is_preserved(monkeypatch, capsys):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [telegram_ok("NO_DUE_JOBS"), urllib.error.URLError("evolution unavailable")],
    )
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert payload["telegram"]["telegram_result"] == "NO_DUE_JOBS"
    assert payload["continuous_evolution"]["continuous_status"] == "FAIL"
    assert len(calls) == 3


def test_master_fails_when_both_calls_fail(monkeypatch, capsys):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [urllib.error.URLError("telegram unavailable"), urllib.error.URLError("evolution unavailable")],
    )
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert len(calls) == 3


@pytest.mark.parametrize(
    ("missing", "expected"),
    [("AUTOMATION_SECRET", "MISSING_AUTOMATION_SECRET"), ("PUBLIC_BASE_URL", "MISSING_PUBLIC_BASE_URL")],
)
def test_master_missing_configuration_fails_without_http(monkeypatch, capsys, missing, expected):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("AUTOMATION_SECRET", "pytest-master-secret")
    monkeypatch.delenv(missing, raising=False)
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_args, **_kwargs: pytest.fail("HTTP must not run"))
    return_code = master.main()
    payload = json.loads(capsys.readouterr().out)
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert payload["telegram_status"] == "NOT_EXECUTED"
    assert payload["continuous_evolution_status"] == "NOT_EXECUTED"
    assert payload["duration_ms"] >= 0
    assert payload["telegram"]["telegram_result"] == expected
    assert payload["continuous_evolution"]["continuous_result"] == expected


def test_telegram_timeout_does_not_block_evolution(monkeypatch, capsys):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [socket.timeout("telegram timeout"), evolution_ok()],
    )
    assert return_code == 2
    assert payload["telegram"]["telegram_result"] == "TIMEOUT"
    assert payload["continuous_evolution"]["continuous_result"] == "RUN"
    assert len(calls) == 3


def test_evolution_timeout_preserves_telegram(monkeypatch, capsys):
    return_code, payload, calls, _output = run_master(
        monkeypatch,
        capsys,
        [telegram_ok("QUEUE_EMPTY"), socket.timeout("evolution timeout")],
    )
    assert return_code == 2
    assert payload["telegram"]["telegram_result"] == "QUEUE_EMPTY"
    assert payload["continuous_evolution"]["continuous_result"] == "TIMEOUT"
    assert len(calls) == 3


def test_unexpected_telegram_exception_still_allows_evolution(monkeypatch, capsys):
    monkeypatch.setattr(
        master,
        "wait_for_web_ready",
        lambda _base_url: {
            "readiness_status": "PASS",
            "readiness_http": 200,
            "readiness_result": "WEB_READY",
            "readiness_attempts": 1,
            "readiness_duration_ms": 1,
        },
    )
    monkeypatch.setattr(master, "telegram_tick", lambda *_args: (_ for _ in ()).throw(RuntimeError("sensitive detail")))
    monkeypatch.setattr(
        master,
        "continuous_evolution_tick",
        lambda *_args: {
            "continuous_http": 200,
            "continuous_status": "PASS",
            "continuous_result": "RUN",
            "continuous_duration_ms": 1,
        },
    )
    monkeypatch.setattr(
        master,
        "highlights_tick",
        lambda *_args: {
            "highlights_http": 200,
            "highlights_status": "PASS",
            "highlights_result": "fresh_sync_window",
            "highlights_duration_ms": 1,
        },
    )
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("AUTOMATION_SECRET", "pytest-master-secret")
    return_code = master.main()
    payload = json.loads(capsys.readouterr().out)
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert payload["telegram"]["telegram_result"] == "RuntimeError"
    assert payload["continuous_evolution"]["continuous_result"] == "RUN"
    assert "sensitive detail" not in json.dumps(payload)


def test_secret_is_header_only_and_never_appears_in_output(monkeypatch, capsys):
    secret = "pytest-super-sensitive-master-secret"
    return_code, payload, calls, output = run_master(
        monkeypatch,
        capsys,
        [
            MockResponse({"ok": True, "status": secret}),
            MockResponse({"ok": True, "result": secret}),
        ],
        secret=secret,
    )
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert secret not in output
    assert secret not in json.dumps(payload)
    assert len(calls) == 3
    assert all(call["request"].headers["X-automation-secret"] == secret for call in calls)
    assert all(secret not in call["request"].full_url for call in calls)
    assert calls[0]["request"].get_method() == "POST"
    assert calls[0]["request"].full_url.endswith("/api/automation/telegram/tick")
    assert calls[0]["request"].data == b"{}"
    assert calls[0]["request"].headers["Content-type"] == "application/json"
    assert calls[1]["request"].get_method() == "POST"
    assert calls[1]["request"].full_url.endswith("/api/automation/continuous-evolution/tick")
    assert calls[0]["timeout"] == master.TELEGRAM_TIMEOUT_SECONDS
    assert calls[1]["timeout"] == master.CONTINUOUS_EVOLUTION_TIMEOUT_SECONDS


def test_master_logs_only_sanitized_sports_pipeline_evidence(monkeypatch, capsys):
    secret = "pytest-super-sensitive-master-secret"
    telegram = MockResponse(
        {
            "ok": True,
            "status": "PASS",
            "sports_pipeline": {
                "status": "OK",
                "deep_status": "SKIPPED_NOT_DUE",
                "deep_external_calls": 0,
                "provider_authenticated": True,
                "provider_plan": "Free",
                "quota": {"daily_limit": 100, "daily_used": 7, "daily_remaining": 93},
                "capabilities": {
                    "lineups": {"requested": True, "received": 2, "persisted": 2},
                    secret: {"requested": True, "received": 1, "persisted": 1},
                },
                "last_sample": {
                    "status": "OK",
                    "finished_at": "2026-09-01T15:20:00+00:00",
                    "external_calls": 7,
                    "fixture_ids": ["9001", secret],
                    "source": "LAST_PERSISTED_DEEP_SAMPLE",
                    "scope": "DEEP_ENRICHMENT",
                    "is_current_job": False,
                    "freshness_state": "HISTORICAL_SAMPLE_AGE_UNASSESSED",
                },
                "job_execution": {
                    "state": "OK",
                    "ok": True,
                    "external_calls": 0,
                    "processed": 1,
                    "scope": "CURRENT_SPORTS_SYNC",
                },
                "current_sync": {
                    "statistics_refresh": {
                        "state": "DAILY_BUDGET",
                        "reason_code": "LOCAL_APPLICATION_BUDGET_EXHAUSTED",
                        "budget_scope": "LOCAL_APPLICATION_GUARD",
                        "budget_limit": 600,
                        "budget_used": 600,
                        "budget_remaining": 0,
                        "required_calls": 1,
                        "provider_quota_consulted": False,
                        "configured": True,
                        "enabled": True,
                        "transport": "batch",
                        "external_calls": 0,
                        "provider_api_key": secret,
                    }
                },
                "provider_access": {
                    "provider": "API-Football",
                    "state": "AUTHENTICATED",
                    "configured": True,
                    "authenticated": True,
                    "checked_at": "2026-09-01T15:20:00+00:00",
                    "source": "LAST_PERSISTED_DEEP_SAMPLE",
                },
                "quota_observation": {
                    "state": "OBSERVED",
                    "values": {"daily_remaining": 93},
                    "observed_at": "2026-09-01T15:20:00+00:00",
                    "source": "LAST_PERSISTED_DEEP_SAMPLE",
                    "freshness": "LAST_OBSERVED_NOT_CURRENT",
                },
                "coverage": {
                    "provider": "API-Football",
                    "source": "LAST_PERSISTED_DEEP_SAMPLE",
                    "observed_at": "2026-09-01T15:20:00+00:00",
                    "capabilities": {
                        "lineups": {
                            "state": "LAST_OBSERVED",
                            "requested": True,
                            "received": 2,
                            "persisted": 9,
                            "received_scope": "LAST_PERSISTED_DEEP_SAMPLE_RESPONSE",
                            "persisted_scope": "STORE_TOTAL",
                            "reason": secret,
                        }
                    },
                },
                "data_freshness": {
                    "state": "PARTIAL",
                    "entity_timestamps_evaluated": True,
                    "reason": "Existe evidencia stale.",
                    "stale_samples": [{
                        "fixture_id": "stale-9001",
                        "home_team": secret,
                        "away_team": "Visitante",
                        "competition": "Liga QA",
                        "provider": "SportsDB",
                        "provider_observed_at": "2026-09-20T09:00:00+00:00",
                        "freshness_seconds": 7200,
                        "stale_reason": "LIVE_OBSERVATION_TOO_OLD",
                        "status_canonical": "LIVE",
                    }],
                },
                "unexpected": secret,
            },
        }
    )

    return_code, payload, _calls, output = run_master(
        monkeypatch,
        capsys,
        [telegram, evolution_ok()],
        secret=secret,
    )
    pipeline = payload["telegram"]["sports_pipeline"]

    assert return_code == 0
    assert pipeline["provider_authenticated"] is True
    assert pipeline["quota"]["daily_remaining"] == 93
    assert pipeline["capabilities"]["lineups"]["persisted"] == 2
    assert pipeline["last_sample"]["fixture_ids"] == ["9001"]
    assert pipeline["last_sample"]["source"] == "LAST_PERSISTED_DEEP_SAMPLE"
    assert pipeline["job_execution"]["scope"] == "CURRENT_SPORTS_SYNC"
    statistics = pipeline["current_sync"]["statistics_refresh"]
    assert statistics["state"] == "DAILY_BUDGET"
    assert statistics["budget_scope"] == "LOCAL_APPLICATION_GUARD"
    assert statistics["budget_limit"] == statistics["budget_used"] == 600
    assert statistics["budget_remaining"] == 0 and statistics["required_calls"] == 1
    assert statistics["provider_quota_consulted"] is False
    assert statistics["external_calls"] == 0
    assert "provider_api_key" not in statistics
    assert pipeline["provider_access"]["state"] == "AUTHENTICATED"
    assert pipeline["quota_observation"]["freshness"] == "LAST_OBSERVED_NOT_CURRENT"
    assert pipeline["coverage"]["capabilities"]["lineups"]["persisted_scope"] == "STORE_TOTAL"
    assert pipeline["coverage"]["capabilities"]["lineups"]["reason"] == "REDACTED"
    assert pipeline["data_freshness"]["state"] == "PARTIAL"
    assert pipeline["data_freshness"]["stale_samples"][0]["fixture_id"] == "stale-9001"
    assert pipeline["data_freshness"]["stale_samples"][0]["home_team"] == "REDACTED"
    assert pipeline["data_freshness"]["stale_samples"][0]["freshness_seconds"] == 7200
    assert "unexpected" not in pipeline
    assert secret not in output


def test_invalid_base_url_is_rejected_before_http(monkeypatch, capsys):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid?secret=must-not-travel")
    monkeypatch.setenv("AUTOMATION_SECRET", "pytest-master-secret")
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_args, **_kwargs: pytest.fail("HTTP must not run"))
    return_code = master.main()
    payload = json.loads(capsys.readouterr().out)
    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert payload["telegram"]["telegram_result"] == "INVALID_PUBLIC_BASE_URL"


def test_master_runner_is_stateless_and_uses_only_approved_configuration():
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert source.count("os.environ.get(") == 3
    assert 'os.environ.get("PUBLIC_BASE_URL")' in source
    assert 'os.environ.get("AUTOMATION_SECRET")' in source
    assert 'os.environ.get("LIVE_MINUTE_TICKS_ENABLED")' in source
    for forbidden in (
        "sqlite3",
        "DB_PATH",
        "TELEGRAM_BOT_TOKEN",
        "STRIPE",
        "subprocess",
        "pathlib",
        "requests.",
        "RENDER_API",
    ):
        assert forbidden not in source


def test_readiness_probe_retries_transient_502_then_recovers(monkeypatch):
    outcomes = [
        urllib.error.HTTPError("https://example.invalid/api/runtime-version", 502, "bad gateway", {}, None),
        urllib.error.HTTPError("https://example.invalid/api/runtime-version", 503, "unavailable", {}, None),
        MockResponse({"ok": True}, 200),
    ]
    calls = []
    sleeps = []

    def fake_urlopen(request, timeout):
        calls.append((request.full_url, timeout))
        if request.full_url.endswith('/api/automation/postmatch/tick'):
            return MockResponse({'ok': True, 'result': 'SKIPPED_DISABLED', 'processed': 0})
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(master.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(master.time, "sleep", lambda seconds: sleeps.append(seconds))

    result = master.wait_for_web_ready("https://example.invalid")

    assert result["readiness_status"] == "PASS"
    assert result["readiness_http"] == 200
    assert result["readiness_result"] == "WEB_READY"
    assert result["readiness_attempts"] == 3
    assert sleeps == [master.READINESS_BACKOFF_SECONDS, master.READINESS_BACKOFF_SECONDS]
    assert all(url.endswith(master.READINESS_ENDPOINT) for url, _ in calls)
    assert all(timeout == master.READINESS_TIMEOUT_SECONDS for _, timeout in calls)


def test_readiness_failure_does_not_run_side_effecting_ticks(monkeypatch, capsys):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("AUTOMATION_SECRET", "pytest-master-secret")
    monkeypatch.setattr(
        master,
        "wait_for_web_ready",
        lambda _base_url: {
            "readiness_status": "FAIL",
            "readiness_http": 502,
            "readiness_result": "HTTP_502",
            "readiness_attempts": master.READINESS_ATTEMPTS,
            "readiness_duration_ms": 25000,
        },
    )
    monkeypatch.setattr(master, "telegram_tick", lambda *_args: pytest.fail("telegram must not run"))
    monkeypatch.setattr(master, "continuous_evolution_tick", lambda *_args: pytest.fail("evolution must not run"))

    return_code = master.main()
    payload = json.loads(capsys.readouterr().out)

    assert return_code == 2
    assert payload["overall"] == "FAIL"
    assert payload["web_readiness"]["readiness_result"] == "HTTP_502"
    assert payload["telegram_status"] == "NOT_EXECUTED"
    assert payload["continuous_evolution_status"] == "NOT_EXECUTED"


def test_readiness_probe_never_sends_automation_secret(monkeypatch):
    seen = []
    secret = "pytest-readiness-secret-must-not-travel"
    monkeypatch.setenv("AUTOMATION_SECRET", secret)

    def fake_urlopen(request, timeout):
        seen.append(request)
        return MockResponse({"ok": True}, 200)

    monkeypatch.setattr(master.urllib.request, "urlopen", fake_urlopen)
    result = master.wait_for_web_ready("https://example.invalid")

    assert result["readiness_status"] == "PASS"
    assert len(seen) == 1
    assert seen[0].get_method() == "GET"
    assert seen[0].full_url == "https://example.invalid/api/runtime-version?compact=1"
    assert seen[0].data is None
    headers = {name.lower(): value for name, value in seen[0].header_items()}
    assert "x-automation-secret" not in headers
    assert "authorization" not in headers
    assert secret not in seen[0].full_url
    assert secret not in json.dumps(headers)


@pytest.mark.parametrize("reason", ["DAILY_BUDGET", "TICK_BUDGET", "SOURCE_COOLDOWN"])
def test_controlled_postmatch_partial_succeeds(monkeypatch, capsys, reason):
    code, payload, _, _ = run_master(
        monkeypatch, capsys, [telegram_ok(), evolution_ok(), backup_ok()],
        backup_is_due=True,
        postmatch_outcome=MockResponse({"ok": True, "result": "PARTIAL", "jobs": [
            {"state": "COMPLETE", "reason": "COMPLETE"},
            {"state": "RETRY", "reason": reason},
        ]}),
    )
    assert code == 0
    assert payload["overall"] == "PARTIAL"
    assert payload["postmatch"]["postmatch_status"] == "PARTIAL"
    assert payload["postmatch"]["postmatch_result"] == "PARTIAL"


@pytest.mark.parametrize("job", [
    {"state": "RETRY", "reason": "INTERNAL_ERROR"},
    {"state": "RETRY", "reason": "STORAGE_UNAVAILABLE"},
    {"state": "RETRY", "reason": "NETWORK"},
    {"state": "FAILED", "reason": "DAILY_BUDGET"},
    {"state": "RETRY", "reason": "UNKNOWN"},
    None,
])
def test_uncontrolled_postmatch_partial_fails(monkeypatch, capsys, job):
    code, payload, _, _ = run_master(
        monkeypatch, capsys, [telegram_ok(), evolution_ok()],
        postmatch_outcome=MockResponse({"ok": True, "result": "PARTIAL", "jobs": [job]}),
    )
    assert code != 0
    assert payload["postmatch"]["postmatch_status"] == "FAIL"


@pytest.mark.parametrize("failed", [0, 1, 2])
def test_controlled_partial_does_not_hide_other_failures(monkeypatch, capsys, failed):
    outcomes = [telegram_ok(), evolution_ok(), backup_ok()]
    outcomes[failed] = urllib.error.URLError("unavailable")
    code, payload, _, _ = run_master(
        monkeypatch, capsys, outcomes, backup_is_due=True,
        postmatch_outcome=MockResponse({"ok": True, "result": "PARTIAL", "jobs": [
            {"state": "RETRY", "reason": "DAILY_BUDGET"},
        ]}),
    )
    assert code != 0
    assert payload["postmatch"]["postmatch_status"] == "PARTIAL"


@pytest.mark.parametrize("outcome", [
    MockResponse({"ok": False, "result": "PARTIAL", "jobs": [{"state": "RETRY", "reason": "DAILY_BUDGET"}]}),
    MockResponse({"ok": True, "result": "PARTIAL"}),
    MockResponse({"ok": True, "result": "PARTIAL", "jobs": []}),
    MockResponse({"ok": True, "result": "PARTIAL", "jobs": "invalid"}),
    MockResponse({"ok": True, "result": "STORAGE_UNAVAILABLE"}),
    MockResponse({"ok": True, "result": "IDLE"}, status=201),
    urllib.error.URLError("postmatch unavailable"),
    socket.timeout("postmatch timeout"),
])
def test_invalid_or_failed_postmatch_response_still_fails(monkeypatch, capsys, outcome):
    code, payload, _, _ = run_master(
        monkeypatch, capsys, [telegram_ok(), evolution_ok()], postmatch_outcome=outcome,
    )
    assert code != 0
    assert payload["postmatch"]["postmatch_status"] == "FAIL"


def test_postmatch_timeout_uses_extended_budget_and_is_diagnostic(monkeypatch, capsys):
    code, payload, calls, output = run_master(
        monkeypatch,
        capsys,
        [telegram_ok(), evolution_ok()],
        postmatch_outcome=socket.timeout("late but healthy response"),
    )

    assert code != 0
    assert payload["postmatch"]["postmatch_status"] == "FAIL"
    assert payload["postmatch"]["postmatch_result"] == "TIMEOUT"
    assert payload["postmatch"]["postmatch_http"] is None
    postmatch_call = next(
        call for call in calls
        if call["request"].full_url.endswith("/api/automation/postmatch/tick")
    )
    assert postmatch_call["timeout"] == master.POSTMATCH_TIMEOUT_SECONDS
    assert master.POSTMATCH_TIMEOUT_SECONDS == 45
    assert "late but healthy response" not in output


def test_postmatch_http_503_keeps_only_closed_domain_diagnostics(monkeypatch):
    body = json.dumps({
        "ok": False,
        "result": "STORAGE_UNAVAILABLE",
        "failure_stage": "PROCESS",
        "storage_code": "SQLITE_BUSY",
        "processed": 1,
        "external_calls": 0,
        "jobs": [{
            "reason": "NETWORK",
            "technical_errors": ["ACCESS_DENIED", "raw provider response"],
            "diagnostics": {"source_failures": [
                {"provider": "thesportsdb", "endpoint": "lookupeventstats.php",
                 "stage": "RESPONSE_FIELD_SHAPE", "reason": "MALFORMED"},
                {"provider": "thesportsdb", "endpoint": "lookupeventstats.php",
                 "stage": "RESPONSE_FIELD_SHAPE", "reason": "raw provider response"},
                {"provider": "https://secret.example", "endpoint": "lookupeventstats.php",
                 "stage": "RESPONSE_FIELD_SHAPE", "reason": "MALFORMED"},
            ]},
        }],
        "message": "private/path and provider payload",
    }).encode()
    error = urllib.error.HTTPError(
        "https://app.example.invalid/api/automation/postmatch/tick",
        503,
        "Service Unavailable",
        {"Server": "gunicorn"},
        io.BytesIO(body),
    )
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_a, **_k: (_ for _ in ()).throw(error))

    result = master.postmatch_tick("https://app.example.invalid", "test-secret")

    assert result["postmatch_status"] == "FAIL"
    assert result["postmatch_http"] == 503
    assert result["postmatch_result"] == "HTTP_503"
    assert result["postmatch_domain_result"] == "STORAGE_UNAVAILABLE"
    assert result["postmatch_failure_stage"] == "PROCESS"
    assert result["postmatch_storage_code"] == "SQLITE_BUSY"
    assert result["postmatch_failure_reasons"] == ["ACCESS_DENIED", "NETWORK"]
    assert result["postmatch_source_failures"] == [{
        "provider": "thesportsdb",
        "endpoint": "lookupeventstats.php",
        "stage": "RESPONSE_FIELD_SHAPE",
        "reason": "MALFORMED",
    }]
    assert result["postmatch_processed"] == 1
    assert result["postmatch_external_calls"] == 0
    assert "private/path" not in json.dumps(result)
    assert "provider payload" not in json.dumps(result)


def test_postmatch_http_200_partial_keeps_safe_deferral_and_source_diagnostics(monkeypatch):
    payload = {
        "ok": True,
        "result": "PARTIAL",
        "processed": 2,
        "external_calls": 0,
        "pending_jobs": 44832,
        "jobs": [{
            "reason": "DAILY_BUDGET",
            "state": "RETRY",
            "technical_errors": [],
            "diagnostics": {
                "source_failures": [{
                    "provider": "api_football",
                    "endpoint": "fixtures/statistics",
                    "stage": "PROVIDER_ERROR",
                    "reason": "ACCESS_DENIED",
                    "message": "secret provider payload",
                },
                {"provider": [], "endpoint": "fixtures", "stage": "TRANSPORT", "reason": "NETWORK"}],
            },
        }],
        "message": "raw response is not part of the cron contract",
    }
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_a, **_k: MockResponse(payload))

    result = master.postmatch_tick("https://app.example.invalid", "test-secret")

    assert result["postmatch_status"] == "PARTIAL"
    assert result["postmatch_failure_reasons"] == ["DAILY_BUDGET"]
    assert result["postmatch_pending_jobs"] == 44832
    assert result["postmatch_source_failures"] == [{
        "provider": "api_football",
        "endpoint": "fixtures/statistics",
        "stage": "PROVIDER_ERROR",
        "reason": "ACCESS_DENIED",
    }]
    assert "secret provider payload" not in json.dumps(result)
    assert "raw response" not in json.dumps(result)
    assert "postmatch_pending_jobs" not in master.postmatch_payload_details({"pending_jobs": True})
    assert "postmatch_pending_jobs" not in master.postmatch_payload_details({"pending_jobs": -1})
    assert "postmatch_pending_jobs" not in master.postmatch_payload_details({"pending_jobs": 1000001})


def test_highlights_tick_is_separate_bounded_and_header_authenticated(monkeypatch):
    seen = {}
    secret = "pytest-highlights-secret"

    def fake_urlopen(request, timeout):
        seen["request"] = request
        seen["timeout"] = timeout
        return MockResponse({
            "ok": True,
            "highlights_sync": {
                "ok": True,
                "status": "OK",
                "external_calls": 2,
                "persistent_cache_hits": 1,
                "profile_links_reused": 1,
                "v2_event_lookups": 1,
                "v2_cache_hits": 0,
                "v2_highlights_found": 1,
                "highlights_found": 3,
                "linked_matches": 2,
                "next_check_seconds": 540,
                "errors": [],
            },
        })

    monkeypatch.setattr(master.urllib.request, "urlopen", fake_urlopen)
    result = master.highlights_tick("https://example.invalid", secret)

    assert result["highlights_status"] == "PASS"
    assert result["external_calls"] == 2
    assert result["retry_after_seconds"] == 540
    assert result["v2_event_lookups"] == 1
    assert result["v2_highlights_found"] == 1
    assert seen["timeout"] == master.HIGHLIGHTS_TIMEOUT_SECONDS == 24
    request = seen["request"]
    assert request.get_method() == "POST"
    assert request.full_url.startswith("https://example.invalid" + master.HIGHLIGHTS_ENDPOINT + "?")
    assert "days_back=7" in request.full_url
    assert "limit=250" in request.full_url
    assert secret not in request.full_url
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["x-automation-secret"] == secret


def test_highlights_retry_reports_last_closed_failure_without_free_text(monkeypatch):
    def fake_urlopen(_request, timeout):
        assert timeout == master.HIGHLIGHTS_TIMEOUT_SECONDS
        return MockResponse({
            "ok": True,
            "highlights_sync": {
                "ok": False,
                "status": "PARTIAL",
                "reason": "retry_cooldown",
                "skipped": True,
                "next_check_seconds": 300,
                "external_calls": 0,
                "errors": ["RETRY_COOLDOWN", "PRIVATE-PROVIDER-CANARY"],
                "last": {"errors": ["ACCESS_DENIED", "PRIVATE-PROVIDER-CANARY"]},
            },
        })

    monkeypatch.setattr(master.urllib.request, "urlopen", fake_urlopen)
    result = master.highlights_tick("https://example.invalid", "secret")

    assert result["highlights_status"] == "PARTIAL"
    assert result["highlights_result"] == "retry_cooldown"
    assert result["retry_after_seconds"] == 300
    assert result["error_codes"] == ["RETRY_COOLDOWN"]
    assert result["last_attempt_error_codes"] == ["ACCESS_DENIED"]
    assert "PRIVATE-PROVIDER-CANARY" not in str(result)


def test_highlights_failure_is_reported_without_stopping_other_lanes(monkeypatch, capsys):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("AUTOMATION_SECRET", "pytest-master-secret")
    monkeypatch.setattr(master, "wait_for_web_ready", lambda _url: {
        "readiness_status": "PASS",
        "readiness_http": 200,
        "readiness_result": "WEB_READY",
        "readiness_attempts": 1,
        "readiness_duration_ms": 1,
    })
    monkeypatch.setattr(master, "sports_tick", lambda *_a: {"sports_status": "PASS"})
    monkeypatch.setattr(master, "odds_tick", lambda *_a: {"odds_status": "PASS"})
    monkeypatch.setattr(master, "telegram_tick", lambda *_a: {
        "telegram_status": "PASS", "telegram_result": "QUEUE_EMPTY", "telegram_duration_ms": 1,
    })
    monkeypatch.setattr(master, "highlights_tick", lambda *_a: {
        "highlights_status": "FAIL", "highlights_result": "TIMEOUT", "highlights_duration_ms": 24000,
    })
    monkeypatch.setattr(master, "continuous_evolution_tick", lambda *_a: {
        "continuous_status": "PASS", "continuous_result": "RUN", "continuous_duration_ms": 1,
    })
    monkeypatch.setattr(master, "backup_due", lambda _utc: False)
    monkeypatch.setattr(master, "postmatch_tick", lambda *_a: {
        "postmatch_status": "PASS", "postmatch_result": "IDLE", "duration_ms": 1,
    })

    code = master.main()
    payload = json.loads(capsys.readouterr().out)

    assert code == 2
    assert payload["overall"] == "FAIL"
    assert payload["telegram_status"] == "PASS"
    assert payload["highlights_status"] == "FAIL"
    assert payload["highlights"]["highlights_result"] == "TIMEOUT"
    assert payload["continuous_evolution_status"] == "PASS"


def test_backup_storage_failure_is_sanitized_and_capacity_is_visible(monkeypatch, capsys):
    failure = MockResponse({
        "ok": False,
        "backup_created": False,
        "error": "database or disk is full",
        "storage": {
            "required_bytes": 900,
            "free_before": 500,
            "free_after": 700,
            "removed": ["old-a.db", "old-b.db"],
            "compact_candidate": {
                "ok": False,
                "reason_code": "INSUFFICIENT_SPACE",
                "compact_snapshot_bytes": 600,
                "reusable_page_bytes": 120,
                "required_bytes": 660,
                "free_bytes": 500,
                "method": "vacuum_into",
                "path": "/must-not-be-logged/private.db",
            },
        },
    })
    code, payload, _calls, output = run_master(
        monkeypatch,
        capsys,
        [telegram_ok(), evolution_ok(), failure],
        backup_is_due=True,
    )
    assert code != 0
    assert payload["backup"]["backup_status"] == "FAIL"
    assert payload["backup"]["backup_error_code"] == "STORAGE_CAPACITY"
    assert payload["backup"]["backup_storage_required_bytes"] == 900
    assert payload["backup"]["backup_storage_free_before"] == 500
    assert payload["backup"]["backup_storage_free_after"] == 700
    assert payload["backup"]["backup_storage_removed_count"] == 2
    assert payload["backup"]["backup_compact_candidate_state"] == "INSUFFICIENT_SPACE"
    assert payload["backup"]["backup_compact_snapshot_bytes"] == 600
    assert payload["backup"]["backup_compact_reusable_page_bytes"] == 120
    assert payload["backup"]["backup_compact_required_bytes"] == 660
    assert payload["backup"]["backup_compact_free_bytes"] == 500
    assert "database or disk is full" not in output
    assert "must-not-be-logged" not in output


def test_backup_error_classifier_never_echoes_secret():
    secret = "super-sensitive-backup-secret"
    assert master.backup_error_code(secret, secret) == "BACKUP_FAILED"
    assert master.backup_error_code("backup_storage_insufficient", secret) == "STORAGE_CAPACITY"
    assert master.backup_error_code("database is locked", secret) == "DATABASE_BUSY"
    assert master.backup_error_code("backup_snapshot_timeout", secret) == "BACKUP_TIMEOUT"
    assert master.backup_error_code("interrupted", secret) == "BACKUP_TIMEOUT"
    assert master.backup_error_code("SQLITE_INTERRUPT", secret) == "BACKUP_TIMEOUT"
    assert master.backup_error_code("backup_temporary_recovery_failed", secret) == "BACKUP_CLEANUP"


def test_backup_snapshot_diagnostics_preserve_failure_and_separate_request_time(monkeypatch):
    from types import SimpleNamespace

    request_times = iter((100.0, 100.007))
    monkeypatch.setattr(master, "time", SimpleNamespace(perf_counter=lambda: next(request_times)))
    secret = "PRIVATE-progress-secret"
    response = {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
                "failure_stage": "SNAPSHOT", "diagnostic_stages": [
                    {"stage": "CAPACITY_PREFLIGHT", "status": "finished", "duration_ms": 123},
                    {"stage": "SNAPSHOT", "status": "failed", "duration_ms": 15214,
                     "snapshot_progress": {"callbacks": 17, "sqlite_ok": 16, "sqlite_busy": 1,
                                           "last_status": "SQLITE_BUSY", "total_pages": 461604,
                                           "last_remaining_pages": 120000, "remaining_increases": 0,
                                           "source_wal": True, "wal_snapshot_pinned_for_copy": True,
                                           "pin_fallback": "NONE", "path": "/" + secret}},
                    {"stage": "CLEANUP", "status": "finished", "duration_ms": 1},
                ]}
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_a, **_k: MockResponse(response))
    result = master.backup_tick("https://example.invalid", secret)
    assert result["backup_status"] == "FAIL" and result["backup_created"] is False
    assert result["backup_error_code"] == "BACKUP_TIMEOUT" and result["backup_failure_stage"] == "SNAPSHOT"
    assert result["backup_snapshot_duration_ms"] == 15214
    assert result["backup_snapshot_stage_status"] == "failed"
    assert result["backup_duration_ms"] == 7
    assert result["backup_snapshot_progress"]["last_remaining_pages"] == 120000
    assert result["backup_snapshot_progress"]["wal_snapshot_pinned_for_copy"] is True
    assert secret not in json.dumps(result) and "path" not in result["backup_snapshot_progress"]
    assert "restarts" not in result["backup_snapshot_progress"]


def test_backup_snapshot_diagnostics_do_not_mix_two_terminal_events():
    payload = {"diagnostic_stages": [
        {"stage": "SNAPSHOT", "status": "finished", "duration_ms": 8,
         "snapshot_progress": {"callbacks": 4, "sqlite_done": 1, "last_remaining_pages": 0}},
        {"stage": "SNAPSHOT", "status": "failed", "duration_ms": None},
    ]}
    assert master.backup_snapshot_diagnostics(payload, "PRIVATE-canary") == {
        "backup_snapshot_stage_status": "failed",
    }


@pytest.mark.parametrize("bad", [None, {}, True, "PRIVATE-canary", [None, True, [], {"stage": "SNAPSHOT", "status": {"private": "PRIVATE-canary"}}]])
def test_malformed_backup_diagnostics_do_not_reclassify_the_backup(monkeypatch, bad):
    payload = {"ok": False, "backup_created": False, "error": "backup_snapshot_timeout",
               "failure_stage": "SNAPSHOT", "diagnostic_stages": bad}
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_a, **_k: MockResponse(payload))
    result = master.backup_tick("https://example.invalid", "PRIVATE-canary")
    assert result["backup_http"] == 200 and result["backup_status"] == "FAIL"
    assert result["backup_error_code"] == "BACKUP_TIMEOUT" and result["backup_failure_stage"] == "SNAPSHOT"
    assert not any(key.startswith("backup_snapshot_") for key in result)
    assert "PRIVATE-canary" not in json.dumps(result)


def test_backup_snapshot_diagnostics_discard_unknown_or_invalid_metadata(monkeypatch):
    secret = "PRIVATE-canary"
    payload = {"ok": False, "backup_created": True, "failure_stage": "CLEANUP",
               "error": "backup_temporary_cleanup_failed", "diagnostic_stages": [
                   {"stage": "SNAPSHOT", "status": "finished", "duration_ms": True,
                    "snapshot_progress": {"callbacks": 2, "sqlite_busy": -1, "total_pages": 1 << 80,
                                          "last_remaining_pages": "123", "source_wal": True,
                                          "wal_snapshot_pinned_for_copy": secret, "last_status": [secret],
                                          "pin_fallback": {"private": secret}, "sql": secret}},
                   {"stage": "INTEGRITY", "status": "failed", "duration_ms": 987, "path": secret},
               ]}
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *_a, **_k: MockResponse(payload))
    result = master.backup_tick("https://example.invalid", secret)
    assert result["backup_status"] == "FAIL" and result["backup_created"] is True
    assert result["backup_failure_stage"] == "CLEANUP" and result["backup_error_code"] == "BACKUP_CLEANUP"
    assert "backup_snapshot_duration_ms" not in result
    assert result["backup_snapshot_stage_status"] == "finished"
    assert result["backup_snapshot_progress"] == {"callbacks": 2, "source_wal": True}
    assert secret not in json.dumps(result)


def test_backup_recovery_telemetry_preserves_failure_and_excludes_paths(monkeypatch):
    secret = "private-qa-secret"
    payload = {"ok": False, "backup_created": True, "error": "backup_temporary_cleanup_failed",
               "failure_stage": "CLEANUP", "storage": {
                   "temporary_cleanup_ok": False, "temporary_recovery": {
                       "recovered_count": 2, "recovered_bytes": 123456, "skipped_count": 1,
                       "failed_count": 0, "paths": ["/private/" + secret]}}}
    monkeypatch.setattr(master.urllib.request, "urlopen", lambda *a, **k: MockResponse(payload))
    result = master.backup_tick("https://example.invalid", secret)
    assert result["backup_status"] == "FAIL" and result["backup_created"] is True
    assert result["backup_failure_stage"] == "CLEANUP"
    assert result["backup_error_code"] == "BACKUP_CLEANUP"
    assert result["backup_temporary_recovered_count"] == 2
    assert result["backup_temporary_recovered_bytes"] == 123456
    assert result["backup_temporary_skipped_count"] == 1
    assert result["backup_temporary_cleanup_ok"] is False
    assert "private" not in json.dumps(result)
    payload["failure_stage"] = secret
    payload["storage"]["temporary_cleanup_ok"] = secret
    result = master.backup_tick("https://example.invalid", secret)
    assert result["backup_failure_stage"] == ""
    assert result["backup_temporary_cleanup_ok"] is None


def test_unknown_publication_remains_unknown_in_the_real_master_consumer(monkeypatch):
    monkeypatch.setattr(master.urllib.request,"urlopen",lambda *a,**k:MockResponse(
        {"ok":False,"backup_created":None,"publication_state":"UNKNOWN","failure_stage":"PUBLICATION",
         "error":"backup_snapshot_timeout"}))
    result=master.backup_tick("https://owned.invalid","owned-secret")
    assert result["backup_status"]=="FAIL"
    assert result["backup_created"] is None
    assert result["backup_failure_stage"]=="PUBLICATION"
