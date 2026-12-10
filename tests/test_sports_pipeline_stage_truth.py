"""Truthful, secret-safe diagnostics for the current sports sync stages."""
import pytest



def _fallback_run():
    return {
        "ok": True,
        "status": "PARTIAL",
        "processed": 180,
        "external_calls": 1,
        "started_at": "2026-09-20T12:15:16+02:00",
        "finished_at": "2026-09-20T12:15:24+02:00",
        "trigger_type": "shared_telegram_cron",
        "fixtures": {
            "ok": False,
            "status": "ERROR",
            "configured": True,
            "enabled": True,
            "external_calls": 1,
            "fixtures_count": 0,
            "error": "provider-sensitive-detail-must-not-be-forwarded",
        },
        "fallback": {
            "ok": True,
            "status": "OK",
            "processed": 180,
        },
        "live": {
            "ok": True,
            "status": "SAFE_SKIP_NO_LIVE_WINDOW",
            "external_calls": 0,
            "fixtures_count": 0,
        },
        "odds": {
            "ok": True,
            "status": "OK",
            "processed": 0,
            "external_calls": 2,
        },
        "deep_enrichment": {
            "status": "SKIPPED_NO_API_FOOTBALL_FIXTURE",
            "external_calls": 0,
        },
        "deep_external_calls": 0,
    }


def test_diagnostics_identify_sportsdb_fallback_without_forwarding_provider_error(app_module):
    diagnostics = app_module._build_sports_pipeline_diagnostics(_fallback_run(), {})
    current = diagnostics["current_sync"]

    assert current["selected_source"] == "SPORTSDB_FALLBACK"
    assert current["api_football_primary"] == {
        "failure_categories": [],
        "failure_category": "",
        "provider_observed_at": "",
        "provider_observation_current": False,
        "observation_scope": "NOT_ESTABLISHED",
        "state": "ERROR",
        "reason_code": "PROVIDER_ERROR",
        "failure_class": "",
        "ok": False,
        "configured": True,
        "enabled": True,
        "external_calls": 1,
        "fixtures_count": 0,
        "error_present": True,
        "used": False,
        "data_contributed": False,
        "cache_reused": False,
    }
    assert current["sportsdb_fallback"]["ok"] is True
    assert current["sportsdb_fallback"]["used"] is True
    assert current["sportsdb_fallback"]["processed"] == 180
    assert "provider-sensitive-detail" not in str(diagnostics)


def test_diagnostics_prefer_api_football_when_primary_succeeds(app_module):
    payload = _fallback_run()
    payload["status"] = "OK"
    payload["processed"] = 12
    payload["fixtures"] = {
        "ok": True,
        "status": "OK",
        "configured": True,
        "enabled": True,
        "external_calls": 5,
        "fixtures_count": 12,
    }
    payload["fallback"] = {
        "ok": True,
        "status": "NOT_REQUIRED",
        "skipped": True,
        "processed": 0,
    }

    diagnostics = app_module._build_sports_pipeline_diagnostics(payload, {})
    current = diagnostics["current_sync"]
    assert current["selected_source"] == "API_FOOTBALL_PRIMARY"
    assert current["api_football_primary"]["fixtures_count"] == 12
    assert current["api_football_primary"]["reason_code"] == "NONE"
    assert current["sportsdb_fallback"]["used"] is False


def test_compact_cron_payload_preserves_only_stage_truth(app_module):
    diagnostics = app_module._build_sports_pipeline_diagnostics(_fallback_run(), {})
    compact = app_module._cron_compact_payload(
        "telegram_tick",
        {
            "ok": True,
            "status": "OLD_MATCH",
            "sports_pipeline": diagnostics,
            "sent": 0,
            "processed": 0,
        },
        "2026-09-20T12:15:16+02:00",
        "2026-09-20T12:15:24+02:00",
    )
    current = compact["sports_pipeline"]["current_sync"]
    assert current["selected_source"] == "SPORTSDB_FALLBACK"
    assert current["sportsdb_fallback"]["processed"] == 180
    assert current["api_football_primary"]["error_present"] is True
    assert "provider-sensitive-detail" not in str(compact)


def test_master_cron_sanitizer_preserves_stage_truth_and_redacts_secret(app_module):
    from tools.render_cron_master_tick import sanitized_sports_pipeline

    diagnostics = app_module._build_sports_pipeline_diagnostics(_fallback_run(), {})
    sanitized = sanitized_sports_pipeline({"sports_pipeline": diagnostics}, "super-secret-value")
    current = sanitized["current_sync"]
    assert current["selected_source"] == "SPORTSDB_FALLBACK"
    assert current["sportsdb_fallback"]["processed"] == 180
    assert current["api_football_primary"]["external_calls"] == 1
    assert "provider-sensitive-detail" not in str(sanitized)
    assert "super-secret-value" not in str(sanitized)


def test_reason_code_classifies_auth_without_exposing_message(app_module):
    stage = {
        "ok": False,
        "status": "PARTIAL",
        "configured": True,
        "enabled": True,
        "errors": {"token": "Invalid API key: SECRET-CANARY"},
    }
    assert app_module._sports_stage_reason_code(stage) == "AUTH_OR_ACCESS"
    diagnostics = app_module._build_sports_pipeline_diagnostics(
        {
            **_fallback_run(),
            "fixtures": stage,
        },
        {},
    )
    text = str(diagnostics)
    assert diagnostics["current_sync"]["api_football_primary"]["reason_code"] == "AUTH_OR_ACCESS"
    assert "SECRET-CANARY" not in text


def test_reason_code_classifies_quota_and_network(app_module):
    assert app_module._sports_stage_reason_code(
        {"ok": False, "configured": True, "enabled": True, "error": "HTTP 429 rate limit"}
    ) == "RATE_OR_QUOTA"
    assert app_module._sports_stage_reason_code(
        {"ok": False, "configured": True, "enabled": True, "error": "connection timed out"}
    ) == "NETWORK_OR_TIMEOUT"


def test_diagnostics_mark_mixed_source_when_partial_primary_also_persisted(app_module):
    payload = _fallback_run()
    payload["fixtures"] = {
        "ok": False,
        "status": "PARTIAL",
        "configured": True,
        "enabled": True,
        "external_calls": 5,
        "fixtures_count": 3,
        "errors": {"provider": "partial response"},
    }
    diagnostics = app_module._build_sports_pipeline_diagnostics(payload, {})
    current = diagnostics["current_sync"]
    assert current["selected_source"] == "MIXED_PRIMARY_AND_FALLBACK"
    assert current["api_football_primary"]["fixtures_count"] == 3
    assert current["sportsdb_fallback"]["processed"] == 180


def test_current_sync_declares_match_window_scope_and_odds_calls(app_module):
    current = app_module._build_sports_pipeline_diagnostics(_fallback_run(), {})["current_sync"]
    assert current["source_scope"] == "MATCH_WINDOW_PRIMARY_FALLBACK"
    assert current["selected_source"] == "SPORTSDB_FALLBACK"
    assert current["odds_refresh"]["external_calls"] == 2

    compact = app_module._cron_compact_payload(
        "telegram_tick",
        {"ok": True, "status": "OLD_MATCH", "sports_pipeline": app_module._build_sports_pipeline_diagnostics(_fallback_run(), {})},
        "2026-09-20T12:15:16+02:00",
        "2026-09-20T12:15:24+02:00",
    )["sports_pipeline"]["current_sync"]
    assert compact["source_scope"] == "MATCH_WINDOW_PRIMARY_FALLBACK"
    assert compact["odds_refresh"]["external_calls"] == 2


def test_current_sync_keeps_closed_odds_and_highlights_deferral_reasons(app_module):
    payload = _fallback_run()
    payload["odds"] = {
        "ok": True,
        "status": "PARTIAL",
        "reason": "provider_failure_cooldown",
        "skipped": True,
        "provider_failure_backoff": True,
        "retry_after": "2026-10-19T16:30:00Z",
        "external_calls": 0,
    }
    payload["highlights"] = {
        "ok": False,
        "status": "PARTIAL",
        "reason": "retry_cooldown",
        "skipped": True,
        "next_check_seconds": 420,
        "errors": ["RETRY_COOLDOWN", "PRIVATE-PROVIDER-CANARY"],
        "last": {"errors": ["ACCESS_DENIED", "PRIVATE-PROVIDER-CANARY"]},
        "external_calls": 0,
    }
    diagnostics = app_module._build_sports_pipeline_diagnostics(payload, {})
    current = diagnostics["current_sync"]
    assert current["odds_refresh"]["reason"] == "PROVIDER_FAILURE_COOLDOWN"
    assert current["odds_refresh"]["provider_observation_current"] is False
    assert current["odds_refresh"]["provider_failure_backoff"] is True
    assert current["odds_refresh"]["retry_after"] == "2026-10-19T16:30:00+00:00"
    assert current["highlights_refresh"]["reason"] == "retry_cooldown"
    assert current["highlights_refresh"]["next_check_seconds"] == 420
    assert current["highlights_refresh"]["error_codes"] == ["RETRY_COOLDOWN"]
    assert current["highlights_refresh"]["last_attempt_error_codes"] == ["ACCESS_DENIED"]

    compact = app_module._cron_compact_payload(
        "sports_sync",
        {**payload, "sports_pipeline": diagnostics},
        "2026-10-19T16:20:00+00:00",
        "2026-10-19T16:20:05+00:00",
    )["sports_pipeline"]
    from tools.render_cron_master_tick import sanitized_sports_pipeline

    sanitized = sanitized_sports_pipeline({"sports_pipeline": compact}, "synthetic-cron-secret")
    assert sanitized["current_sync"]["odds_refresh"]["reason"] == "PROVIDER_FAILURE_COOLDOWN"
    assert sanitized["current_sync"]["odds_refresh"]["provider_observation_current"] is False
    assert sanitized["current_sync"]["highlights_refresh"]["reason"] == "retry_cooldown"
    assert sanitized["current_sync"]["highlights_refresh"]["next_check_seconds"] == 420
    assert sanitized["current_sync"]["highlights_refresh"]["error_codes"] == ["RETRY_COOLDOWN"]
    assert sanitized["current_sync"]["highlights_refresh"]["last_attempt_error_codes"] == ["ACCESS_DENIED"]
    assert "PRIVATE-PROVIDER-CANARY" not in str(sanitized)

    payload["odds"]["reason"] = "PRIVATE-PROVIDER-CANARY"
    payload["highlights"]["reason"] = "PRIVATE-PROVIDER-CANARY"
    unknown = app_module._build_sports_pipeline_diagnostics(payload, {})
    assert unknown["current_sync"]["odds_refresh"]["reason"] == ""
    assert unknown["current_sync"]["highlights_refresh"]["reason"] == ""
    assert "PRIVATE-PROVIDER-CANARY" not in str(unknown)


def test_partial_primary_with_persisted_rows_is_still_primary_source(app_module):
    payload = _fallback_run()
    payload["fixtures"] = {
        "ok": False,
        "status": "PARTIAL",
        "configured": True,
        "enabled": True,
        "external_calls": 5,
        "fixtures_count": 3,
        "errors": {"provider": "partial response"},
    }
    payload["fallback"] = {"ok": True, "status": "NOT_REQUIRED", "skipped": True, "processed": 0}
    current = app_module._build_sports_pipeline_diagnostics(payload, {})["current_sync"]
    assert current["selected_source"] == "API_FOOTBALL_PRIMARY"
    assert current["api_football_primary"]["fixtures_count"] == 3


def test_partial_fallback_with_persisted_rows_is_still_fallback_source(app_module):
    payload = _fallback_run()
    payload["fallback"] = {
        "ok": False,
        "status": "PARTIAL",
        "processed": 75,
        "errors": ["one league unavailable"],
    }
    current = app_module._build_sports_pipeline_diagnostics(payload, {})["current_sync"]
    assert current["selected_source"] == "SPORTSDB_FALLBACK"
    assert current["sportsdb_fallback"]["processed"] == 75
    assert current["sportsdb_fallback"]["error_present"] is True


def test_reason_code_distinguishes_missing_and_disabled_configuration(app_module):
    assert app_module._sports_stage_reason_code(
        {"ok": False, "sin_key": True, "errors": ["Falta THE_ODDS_API_KEY."]}
    ) == "NOT_CONFIGURED"
    assert app_module._sports_stage_reason_code(
        {"ok": False, "disabled": True, "skipped": True}
    ) == "DISABLED"


def test_api_football_cache_reuse_is_not_claimed_as_new_data(app_module):
    payload = _fallback_run()
    payload["fixtures"] = {
        "ok": True,
        "status": "cache",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
    }
    payload["fallback"] = {"ok": True, "status": "NOT_REQUIRED", "skipped": True, "processed": 0}
    current = app_module._build_sports_pipeline_diagnostics(payload, {})["current_sync"]
    primary = current["api_football_primary"]
    assert current["selected_source"] == "API_FOOTBALL_PRIMARY"
    assert primary["used"] is True
    assert primary["data_contributed"] is False
    assert primary["cache_reused"] is True
    assert primary["external_calls"] == 0


def test_fallback_contribution_survives_compact_and_sanitized_contract(app_module):
    from tools.render_cron_master_tick import sanitized_sports_pipeline
    payload = _fallback_run()
    payload["fallback"].update({
        "external_calls": 2,
        "stale_reconciliation_candidates": 3,
        "stale_reconciliation_observed": 2,
    })
    diagnostics = app_module._build_sports_pipeline_diagnostics(payload, {})
    fallback = diagnostics["current_sync"]["sportsdb_fallback"]
    assert fallback["data_contributed"] is True
    assert fallback["external_calls"] == 2
    assert fallback["stale_reconciliation_candidates"] == 3
    assert fallback["stale_reconciliation_observed"] == 2

    compact = app_module._cron_compact_payload(
        "telegram_tick",
        {"ok": True, "status": "OLD_MATCH", "sports_pipeline": diagnostics},
        "2026-09-20T12:15:16+02:00",
        "2026-09-20T12:15:24+02:00",
    )["sports_pipeline"]
    compact_fallback = compact["current_sync"]["sportsdb_fallback"]
    assert compact_fallback["data_contributed"] is True
    assert compact_fallback["external_calls"] == 2
    assert compact_fallback["stale_reconciliation_candidates"] == 3
    assert compact_fallback["stale_reconciliation_observed"] == 2

    sanitized = sanitized_sports_pipeline({"sports_pipeline": compact}, "secret-canary")
    sanitized_fallback = sanitized["current_sync"]["sportsdb_fallback"]
    assert sanitized_fallback["data_contributed"] is True
    assert sanitized_fallback["external_calls"] == 2
    assert sanitized_fallback["stale_reconciliation_candidates"] == 3
    assert sanitized_fallback["stale_reconciliation_observed"] == 2


def test_ok_true_with_errors_keeps_specific_stage_reason(app_module):
    assert app_module._sports_stage_reason_code({
        "ok": True,
        "status": "partial",
        "errors": ["HTTP 429 rate limit after partial data"],
    }) == "RATE_OR_QUOTA"
    assert app_module._sports_stage_reason_code({
        "ok": True,
        "status": "partial",
        "error": "connection timed out after partial data",
    }) == "NETWORK_OR_TIMEOUT"
    assert app_module._sports_stage_reason_code({
        "ok": True,
        "status": "partial",
        "errors": ["one provider subrequest failed"],
    }) == "PROVIDER_ERROR"
    assert app_module._sports_stage_reason_code({
        "ok": True,
        "status": "OK",
        "errors": [],
    }) == "NONE"


def test_sports_cycle_totals_all_external_provider_calls(app_module, monkeypatch):
    stages = {
        "api_football_match_window": {
            "ok": False,
            "status": "ERROR",
            "external_calls": 2,
            "processed": 0,
        },
        "sportsdb_calendar": {
            "ok": True,
            "status": "OK",
            "external_calls": 1,
            "processed": 180,
        },
        "api_football_live_tracker": {
            "ok": True,
            "status": "partial",
            "external_calls": 1,
            "fixtures_count": 0,
            "errors": ["partial live response"],
        },
        "api_football_statistics": {
            "ok": True,
            "status": "AVAILABLE",
            "external_calls": 1,
            "processed": 2,
        },
        "api_football_odds": {
            "ok": True,
            "status": "AVAILABLE",
            "external_calls": 2,
            "processed": 2,
            "fixtures_count": 2,
            "snapshots_inserted": 2,
        },
        "api_football_deep_enrichment": {
            "ok": True,
            "status": "OK",
            "external_calls": 3,
            "processed": 1,
        },
        "odds": {
            "ok": True,
            "status": "PARTIAL",
            "external_calls": 14,
            "processed": 0,
            "errors": ["some odds requests failed"],
        },
        "pick_grading": {
            "ok": True,
            "status": "OK",
            "processed": 0,
        },
    }

    monkeypatch.setattr(
        app_module,
        "_safe_sports_sync_call",
        lambda label, *_args, **_kwargs: dict(stages[label]),
    )
    monkeypatch.setattr(
        app_module,
        "sports_sync_window_state",
        lambda: {"live_refresh_required": True},
    )
    monkeypatch.setattr(app_module, "_api_football_deep_enrichment_candidates", lambda limit=1, with_prediction_roles=False: {} if with_prediction_roles else [])
    monkeypatch.setattr(app_module, "invalidate_v934_realtime_cache", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(app_module, "automation_safe_set", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(app_module, "has_request_context", lambda: False)
    monkeypatch.setattr(app_module, "odds_enabled", lambda: True)

    result = app_module.run_sports_sync_cycle(force=False, trigger_type="pytest")

    assert result["ok"] is True
    assert result["status"] == "PARTIAL"
    assert result["external_calls"] == 24
    assert any(str(item).startswith("odds_PARTIAL") for item in result["errors"])
    assert any(str(item).startswith("live_partial") for item in result["errors"])


def test_zero_call_configured_failure_is_local_not_provider(app_module):
    stage = {
        "ok": False,
        "status": "ERROR",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
        "error": "api_football_match_window_OperationalError",
    }
    assert app_module._sports_stage_reason_code(stage) == "LOCAL_DB_OR_SCHEMA"


def test_zero_call_unknown_failure_is_pre_call_runtime(app_module):
    stage = {
        "ok": False,
        "status": "ERROR",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
        "error": "api_football_match_window_RuntimeError",
    }
    assert app_module._sports_stage_reason_code(stage) == "LOCAL_PRECALL_ERROR"


def test_provider_failure_after_real_call_keeps_provider_reason(app_module):
    stage = {
        "ok": False,
        "status": "PARTIAL",
        "configured": True,
        "enabled": True,
        "external_calls": 1,
        "errors": ["provider response rejected"],
    }
    assert app_module._sports_stage_reason_code(stage) == "PROVIDER_ERROR"


def test_pre_call_failure_class_exposes_only_internal_exception_label(app_module):
    stage = {
        "ok": False,
        "status": "ERROR",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
        "error": "api_football_match_window_RuntimeError",
    }
    diagnostics = app_module._build_sports_pipeline_diagnostics({"fixtures": stage}, {})
    primary = diagnostics["current_sync"]["api_football_primary"]
    assert primary["reason_code"] == "LOCAL_PRECALL_ERROR"
    assert primary["failure_class"] == "RuntimeError"


def test_provider_error_text_is_never_exposed_as_failure_class(app_module):
    stage = {
        "ok": False,
        "status": "PARTIAL",
        "configured": True,
        "enabled": True,
        "external_calls": 1,
        "error": "provider says secret=CANARY",
    }
    diagnostics = app_module._build_sports_pipeline_diagnostics({"fixtures": stage}, {})
    primary = diagnostics["current_sync"]["api_football_primary"]
    assert primary["reason_code"] == "PROVIDER_ERROR"
    assert primary["failure_class"] == ""


def test_wrong_internal_prefix_is_not_exposed(app_module):
    stage = {
        "ok": False,
        "status": "ERROR",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
        "error": "different_stage_RuntimeError",
    }
    diagnostics = app_module._build_sports_pipeline_diagnostics({"fixtures": stage}, {})
    primary = diagnostics["current_sync"]["api_football_primary"]
    assert primary["failure_class"] == ""


def test_safe_failure_class_survives_compact_and_master_cron_sanitizer(app_module):
    from tools.render_cron_master_tick import sanitized_sports_pipeline

    payload = _fallback_run()
    payload["fixtures"] = {
        "ok": False,
        "status": "ERROR",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
        "fixtures_count": 0,
        "error": "api_football_match_window_RuntimeError",
    }
    diagnostics = app_module._build_sports_pipeline_diagnostics(payload, {})
    compact = app_module._cron_compact_payload(
        "telegram_tick",
        {"ok": True, "status": "OLD_MATCH", "sports_pipeline": diagnostics},
        "2026-09-20T14:55:21+02:00",
        "2026-09-20T14:55:27+02:00",
    )["sports_pipeline"]
    assert compact["current_sync"]["api_football_primary"]["reason_code"] == "LOCAL_PRECALL_ERROR"
    assert compact["current_sync"]["api_football_primary"]["failure_class"] == "RuntimeError"

    sanitized = sanitized_sports_pipeline({"sports_pipeline": compact}, "secret-canary")
    primary = sanitized["current_sync"]["api_football_primary"]
    assert primary["reason_code"] == "LOCAL_PRECALL_ERROR"
    assert primary["failure_class"] == "RuntimeError"
    assert "api_football_match_window_RuntimeError" not in str(sanitized)
    assert "secret-canary" not in str(sanitized)

def test_cached_provider_failure_is_not_reclassified_as_local_precall(app_module):
    stage = {
        "ok": False,
        "status": "CACHE_PROVIDER_FAILURE",
        "configured": True,
        "enabled": True,
        "external_calls": 0,
        "cached_provider_failure": True,
        "cached_from_status": "PARTIAL",
        "error": "cached_provider_failure",
    }
    assert app_module._sports_stage_reason_code(stage) == "CACHED_PROVIDER_ERROR"
    diagnostics = app_module._build_sports_pipeline_diagnostics({"fixtures": stage}, {})
    primary = diagnostics["current_sync"]["api_football_primary"]
    assert primary["reason_code"] == "CACHED_PROVIDER_ERROR"
    assert primary["failure_class"] == ""



@pytest.mark.parametrize("statistics,expected_eligible,expected_due,observed", [
    ({"candidate_scan_performed": False, "eligible_count": None, "due_count": None}, None, None, False),
    ({"candidate_scan_performed": False, "eligible_count": 77, "due_count": 66}, None, None, False),
    ({"candidate_scan_performed": True, "eligible_count": 3, "due_count": 1}, 3, 1, True),
    ({"eligible_count": 3, "due_count": 1}, 3, 1, None),
    ({"eligible_count": 0, "due_count": 0}, 0, 0, None),
    ({"candidate_scan_performed": "sanitizer-canary", "eligible_count": 3, "due_count": 1}, 3, 1, None),
])
def test_statistics_observation_counts_survive_app_compact_and_master_sanitizer(
    app_module, statistics, expected_eligible, expected_due, observed,
):
    from tools.render_cron_master_tick import sanitized_sports_pipeline
    diagnostics = app_module._build_sports_pipeline_diagnostics({
        **_fallback_run(),
        "statistics": {"status": "PROVIDER_FAILURE_BACKOFF_AUTH_OR_ACCESS", "external_calls": 0,
                       "provider_observation_current": False, **statistics},
    }, {})
    compact = app_module._cron_compact_payload(
        "sports_sync", {"sports_pipeline": diagnostics},
        "2026-11-27T15:35:42+00:00", "2026-11-27T15:36:26+00:00",
    )
    receipt = sanitized_sports_pipeline(compact, "sanitizer-canary")["current_sync"]["statistics_refresh"]
    assert receipt["eligible_count"] == expected_eligible
    assert receipt["due_count"] == expected_due
    assert receipt.get("candidate_scan_performed") is observed
    assert receipt["external_calls"] == 0
    assert receipt["provider_observation_current"] is False
    assert "sanitizer-canary" not in str(receipt)

# The producer already emits a native subject and receipt clock. Keep that
# binding through the existing App -> compact -> Cron chain, without a new read.
from test_statistics_refresh_integration import statistics_db, offline
from test_prediction_admission_roles import seed as seed_prediction, transport as prediction_transport


def test_actual_prediction_subject_survives_app_compact_and_cron(
        statistics_db, app_module, monkeypatch):
    from contextlib import closing
    import sqlite3
    from engines import api_football_prediction_engine as prediction
    from engines.api_usage_guard_engine import ensure_api_usage_guard_schema
    from engines import api_exploitation_engine as deep
    from tools.render_cron_master_tick import sanitized_sports_pipeline

    at = seed_prediction(statistics_db, include_live=False)
    monkeypatch.setenv("API_FOOTBALL_DAILY_CALL_BUDGET", "120")
    monkeypatch.setattr(prediction, "utc_now", lambda: at)
    attempts = prediction_transport(monkeypatch)
    with closing(sqlite3.connect(statistics_db)) as conn:
        conn.row_factory = sqlite3.Row
        prediction.ensure_schema(conn)
        ensure_api_usage_guard_schema(conn)
        conn.commit()
        match = dict(conn.execute("SELECT * FROM matches WHERE id='af-99002'").fetchone())
        persisted, error, trace = prediction.sync_prediction(conn, match, deep._api_get, at)
        conn.commit()
        assert persisted == 1 and error is None
        stored = dict(conn.execute("SELECT * FROM "+prediction.TABLE+" WHERE fixture_id='99002'").fetchone())
    assert attempts == [("predictions", {"fixture": "99002"})]
    assert trace["fixture_id"] == stored["fixture_id"] == "99002"
    assert trace["received_at"] == stored["received_at"] == at.isoformat()
    visible = prediction.read_predictions(statistics_db, now=at)
    assert len(visible) == 1 and visible[0]["fixture_id"] == "99002"
    assert visible[0]["market"] == "1X2" and visible[0]["selection"] == "2"
    raw = {"ok": True, "status": "PARTIAL", "started_at": at.isoformat(),
           "finished_at": at.isoformat(), "deep_enrichment": {
               "status": "OK", "finished_at": at.isoformat(), "external_calls": 1,
               "account": {"checked": True, "ok": True},
               "capabilities": {"predictions": {**trace, "private_raw": "OWNED_PRIVATE_CANARY"}}}}
    expected = {"fixture_id": "99002", "received_at": at.isoformat(),
                "clock_scope": "RECEIPT_ONLY"}
    diagnostics = app_module._build_sports_pipeline_diagnostics(raw, {})
    projected = diagnostics["coverage"]["capabilities"]["predictions"]
    assert projected["receipt_binding"] == expected
    compact = app_module._cron_compact_payload(
        "sports_sync", {**raw, "sports_pipeline": diagnostics}, at.isoformat(), at.isoformat())
    assert compact["sports_pipeline"]["coverage"]["capabilities"]["predictions"]["receipt_binding"] == expected
    final = sanitized_sports_pipeline(compact, "OWNED_PRIVATE_CANARY")
    assert final["coverage"]["capabilities"]["predictions"]["receipt_binding"] == expected
    assert "OWNED_PRIVATE_CANARY" not in str(final)
    assert final["coverage"]["capabilities"]["predictions"]["persisted"] == 1


def _binding_roundtrip(a, trace):
    from tools.render_cron_master_tick import sanitized_sports_pipeline
    at = "2026-12-10T19:30:38.123456+00:00"
    raw = {"ok": True, "status": "PARTIAL", "finished_at": at,
           "deep_enrichment": {"status": "OK", "finished_at": at,
               "account": {"checked": True, "ok": True},
               "capabilities": {"predictions": trace}}}
    diagnostics = a._build_sports_pipeline_diagnostics(raw, {})
    compact = a._cron_compact_payload(
        "sports_sync", {**raw, "sports_pipeline": diagnostics}, at, at)
    return diagnostics, compact, sanitized_sports_pipeline(compact, "OWNED_SECRET_CANARY")


@pytest.mark.parametrize("field,value", [
    ("fixture_id", "0"), ("fixture_id", "099002"), ("fixture_id", 99002),
    ("fixture_id", True), ("fixture_id", "９９００２"),
    ("fixture_id", "9"*25), ("received_at", "2026-12-10T19:30:38"),
    ("received_at", None), ("received_at", "x"*41),
    ("requested", False), ("requested", 1),
    ("external_calls", 0), ("external_calls", None), ("external_calls", True),
    ("clock_scope", "PROVIDER_GENERATION"),
])
def test_forecast_binding_never_promotes_invalid_or_uncalled_subject(app_module, field, value):
    trace = {"fixture_id": "99002", "received_at": "2026-12-10T19:30:38.123456+00:00",
             "clock_scope": "RECEIPT_ONLY", "requested": True, "external_calls": 1,
             "received": 1, "persisted": 1, "state": "AVAILABLE", field: value}
    diagnostics, compact, final = _binding_roundtrip(app_module, trace)
    for pipeline in (diagnostics, compact["sports_pipeline"], final):
        assert pipeline["coverage"]["capabilities"]["predictions"]["receipt_binding"] is None


def test_received_binding_is_not_a_persistence_or_generation_claim(app_module):
    trace = {"fixture_id": "99002", "received_at": "2026-12-10T19:30:38.123456+00:00",
             "clock_scope": "RECEIPT_ONLY", "requested": True, "external_calls": 1,
             "received": 1, "persisted": 0, "state": "AVAILABLE",
             "private_raw": "OWNED_SECRET_CANARY", "generated_at": "invented"}
    _, _, final = _binding_roundtrip(app_module, trace)
    coverage = final["coverage"]["capabilities"]["predictions"]
    assert coverage["receipt_binding"] == {key:trace[key] for key in (
        "fixture_id", "received_at", "clock_scope")}
    assert coverage["persisted"] == 0 and coverage["state"] == "UNKNOWN"
    assert "OWNED_SECRET_CANARY" not in str(final) and "invented" not in str(final)


@pytest.mark.parametrize("change", ["history", "scope", "other_capability", "secret", "uncalled", "truthy_requested"])
def test_later_compactors_reject_stale_mislabeled_or_secret_binding(app_module, change):
    from copy import deepcopy
    from tools.render_cron_master_tick import sanitized_sports_pipeline
    at = "2026-12-10T19:30:38.123456+00:00"
    trace = {"fixture_id": "99002", "received_at": at, "clock_scope": "RECEIPT_ONLY",
             "requested": True, "external_calls": 1, "received": 1,
             "persisted": 1, "state": "AVAILABLE"}
    original, _, _ = _binding_roundtrip(app_module, trace)
    pipeline = deepcopy(original)
    if change == "history": pipeline["coverage"]["source"] = "LAST_PERSISTED_DEEP_SAMPLE"
    elif change == "scope": pipeline["coverage"]["capabilities"]["predictions"]["received_scope"] = "STORE_TOTAL"
    elif change == "other_capability":
        pipeline["coverage"]["capabilities"]["lineups"] = pipeline["coverage"]["capabilities"].pop("predictions")
    elif change in {"uncalled", "truthy_requested"}:
        pipeline["coverage"]["capabilities"]["predictions"]["requested"] = False if change == "uncalled" else 1
    compact = app_module._cron_compact_payload("sports_sync", {"sports_pipeline": pipeline}, at, at)
    if change in {"history", "scope", "uncalled", "truthy_requested"}:
        assert compact["sports_pipeline"]["coverage"]["capabilities"]["predictions"]["receipt_binding"] is None
    # Also test the final runner independently, rather than relying on App to strip it.
    for candidate in (pipeline, compact["sports_pipeline"]):
        final = sanitized_sports_pipeline({"sports_pipeline": candidate}, "99002" if change == "secret" else "OWNED_SECRET_CANARY")
        capabilities = final["coverage"]["capabilities"]
        if change == "other_capability": assert "receipt_binding" not in capabilities["lineups"]
        else: assert capabilities["predictions"]["receipt_binding"] is None
