"""Owned Admin route tests: recorded Telegram evidence is not global execution."""
import html
import re
from copy import deepcopy

import pytest

from engines.automation_orchestrator_engine import build_automation_center_summary
from engines.automation_domains import domain_summary

ENV = {"AUTOMATION_SECRET": "synthetic", "PUBLIC_BASE_URL": "https://example.invalid",
       "DATA_BACKUP_ENABLED": "1"}
STAMP = "2026-11-29T20:00:00+01:00"


def summary_for(app_module, receipt):
    state = {"last_cron_telegram_call": receipt} if receipt is not None else {}
    return build_automation_center_summary(app_module.DB_PATH, "SIMULATED_QA", env=ENV, state=state)


def recorded_table(markup):
    table = markup.split("<h2>Tareas recurrentes reales</h2>", 1)[1].split("</table>", 1)[0]
    return " ".join(html.unescape(re.sub("<[^>]*>", " ", table)).split())


def admin_markup(app_module, monkeypatch, summary):
    monkeypatch.setattr(app_module, "v773_automation_center_context", lambda: deepcopy(summary))
    with app_module.app.test_client() as client:
        with client.session_transaction() as state:
            state.update(user_id="observation-admin-qa", user_role="ADMIN", membership="ADMIN")
        response = client.get("/admin/automation-center")
    assert response.status_code == 200
    return response.get_data(as_text=True)

def admin_page(app_module, monkeypatch, summary):
    return recorded_table(admin_markup(app_module, monkeypatch, summary))


def test_fail_receipt_is_visible_even_when_ready(app_module, monkeypatch):
    receipt = {"time": STAMP, "result": {"status": "FAIL"}}
    summary = summary_for(app_module, receipt)
    assert summary["jobs"][0]["status"] == "READY"
    table = admin_page(app_module, monkeypatch, summary)
    assert "FAIL" in table
    assert "Última observación Telegram" in table
    assert "Requisitos presentes" in table
    assert "No acreditada aquí" in table


@pytest.mark.parametrize(("receipt", "result", "stamp"), [
    (None, "", ""),
    ({"time": STAMP}, "", STAMP),
    ({"time": STAMP, "result": {"status": "PASS"}}, "PASS", STAMP),
    ({"time": STAMP, "result": {"status": "FAIL"}}, "FAIL", STAMP),
    ({"time": STAMP, "status": "FAIL", "result": {}}, "FAIL", STAMP),
    ({"created_at": STAMP, "status": "PASS", "result": {"status": "ERROR"}}, "ERROR", STAMP),
])
def test_observation_scope_and_result_through_real_route(app_module, monkeypatch, receipt, result, stamp):
    summary = summary_for(app_module, receipt)
    master = summary["jobs"][0]
    assert master["name"] == "master_tick"
    assert master["label"] == "NeMeSiS Master Automation"
    assert master["last_run"] == stamp and master["last_result"] == result
    assert master["observation_scope"] == "TELEGRAM"
    assert master["global_execution_verified"] is False
    assert master["global_execution_label"] == "No acreditada aquí"
    assert summary["scheduled_job_count"] == 1 and summary["jobs_ready"] == 1
    state = {"last_cron_telegram_call": receipt} if receipt is not None else {}
    assert summary["domains"] == domain_summary(state)
    table = admin_page(app_module, monkeypatch, summary)
    assert result in table if result else "No verificado" in table
    assert stamp in table if stamp else "Sin observación registrada" in table
    assert "No acreditada aquí" in table and "Requisitos presentes" in table
    assert "Sin ejecución" not in table


@pytest.mark.parametrize(("status", "label"), [
    ("READY", "Requisitos presentes"), ("DISABLED", "Desactivado"), ("CONFIG_REVIEW", "Revisar"),
])
def test_configuration_status_does_not_hide_recorded_failure(app_module, monkeypatch, status, label):
    summary = summary_for(app_module, {"time": STAMP, "result": {"status": "FAIL"}})
    summary["jobs"][0]["status"] = status
    table = admin_page(app_module, monkeypatch, summary)
    assert label in table and "FAIL" in table and "No acreditada aquí" in table


@pytest.mark.parametrize("role", [None, "FREE", "PRO", "ELITE"])
def test_observation_stays_admin_only(app_module, monkeypatch, role):
    def forbidden():
        pytest.fail("Non-Admin must not load observation context")
    monkeypatch.setattr(app_module, "v773_automation_center_context", forbidden)
    with app_module.app.test_client() as client:
        if role:
            with client.session_transaction() as state:
                state.update(user_id="observation-customer-qa", user_role=role, membership=role)
        response = client.get("/admin/automation-center")
        assert response.status_code == 302 and "/admin-login" in response.headers["Location"]
        assert client.get("/api/admin/automation-center/summary").status_code == 403
