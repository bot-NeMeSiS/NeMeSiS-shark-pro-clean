"""V773 admin automation center helpers."""
from __future__ import annotations

import os
from engines.automation_domains import domain_summary
from datetime import datetime
from zoneinfo import ZoneInfo

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _bool_env(env: dict, key: str, default: bool = False) -> bool:
    value = env.get(key)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "si", "sí"}


def _present(env: dict, key: str) -> bool:
    return bool(str(env.get(key) or "").strip())


def _masked(value: str) -> str:
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:3]}…{value[-3:]}"


def _job(name, label, endpoint, command, enabled, configured, last=None, cadence=""):
    last = last or {}
    status = "READY" if enabled and configured else ("CONFIG_REVIEW" if enabled else "DISABLED")
    return {
        "name": name,
        "label": label,
        "endpoint": endpoint,
        "command": command,
        "cadence": cadence,
        "enabled": bool(enabled),
        "configured": bool(configured),
        "status": status,
        "last_run": last.get("time") or last.get("created_at") or last.get("madrid_time") or "",
        "last_result": ((last.get("result") or {}).get("status") if isinstance(last.get("result"), dict) else None) or last.get("status") or "",
        "safe_note": "Protegido por clave de automatización" if endpoint and "secret" in endpoint else "Solo Admin",
    }


def build_automation_center_summary(db_path: str, app_version: str = "", env: dict | None = None, state: dict | None = None) -> dict:
    """Canonical schedule: one Render cron owns every recurring production flow."""
    env = dict(env or os.environ)
    state = state or {}
    automation_secret = _present(env, "AUTOMATION_SECRET")
    public_base = _present(env, "PUBLIC_BASE_URL")
    db_ok = bool(db_path)
    telegram_ready = _present(env, "TELEGRAM_BOT_TOKEN") and _present(env, "TELEGRAM_CHAT_ID")
    backup_enabled = _bool_env(env, "DATA_BACKUP_ENABLED", False)

    master = _job(
        "master_tick",
        "NeMeSiS Master Automation",
        "/api/automation/telegram/tick + /api/automation/continuous-evolution/tick + backup diario",
        "python tools/render_cron_master_tick.py",
        True,
        automation_secret and public_base and db_ok,
        state.get("last_cron_telegram_call"),
        "cada 5 min",
    )
    master["observation_scope"] = "TELEGRAM"
    master["global_execution_verified"] = False
    master["global_execution_label"] = "No acreditada aquí"
    master["description"] = "Único propietario recurrente: datos deportivos, cuotas, evaluación de pronósticos, Telegram, evolución segura y backup diario."
    master["included_flows"] = ["sports_sync", "odds", "pick_grading", "highlights", "postmatch", "telegram", "continuous_evolution", "data_backup"]
    master["backup_window"] = "04:30–06:30 Europe/Madrid; el web service deduplica por día y bloquea solapes."

    jobs = [master]
    ready = len([job for job in jobs if job["status"] == "READY"])
    warnings = []
    if not automation_secret:
        warnings.append("Falta AUTOMATION_SECRET: el cron maestro protegido no debe ejecutarse.")
    if not public_base:
        warnings.append("PUBLIC_BASE_URL no está configurada para el runner de Render.")
    if not telegram_ready:
        warnings.append("Telegram no está completamente configurado; el cron maestro puede sincronizar datos, pero no debe afirmar entrega Telegram.")
    if not backup_enabled:
        warnings.append("Backup diario desactivado en el web service. DATA_BACKUP_ENABLED debe estar activo.")

    from engines.postmatch_store import Store
    from engines.highlight_read_model import read_highlights_summary
    postmatch = Store(db_path).snapshot()
    media = read_highlights_summary(db_path)
    from engines.highlight_coverage import Coverage
    coverage = Coverage(db_path).snapshot()
    used = sum(item.get('used', 0) for item in postmatch.get('budget') or [])
    configured_limit = (postmatch.get('config') or {}).get('daily_limit', 60)
    limit = min(configured_limit, 60)
    budget_verified = postmatch.get('state') in {'ACTIVE', 'PAUSED'}

    return {
        "version": app_version,
        "generated_at_madrid": datetime.now(MADRID_TZ).isoformat(timespec="seconds"),
        "enabled": _bool_env(env, "AUTOMATION_CENTER_ENABLED", True),
        "policy": "ONE_OPERATIONAL_MASTER",
        "scheduled_job_count": 1,
        "readiness_score": min(100, 82 + ready * 12 + (6 if not warnings else 0)),
        "jobs_ready": ready,
        "jobs_total": len(jobs),
        "jobs": jobs,
        "domains": domain_summary(state),
        "production_owner": "NeMeSiS Master Automation",
        "highlight_coverage": coverage,
        "qa_owner": "GitHub Actions / revisión bajo demanda",
        "postmatch": {'state': postmatch.get('state'), 'counts': postmatch.get('counts') or {},
                      'daily_limit': limit, 'daily_used': used if budget_verified else None,
                      'daily_remaining': max(0, limit-used) if budget_verified else None,
                      'jobs': postmatch.get('jobs') or [], 'circuits': postmatch.get('circuits') or [],
                      'kinds': postmatch.get('kinds') or [],'inventory_cursor':postmatch.get('inventory_cursor'),
                      'archive':postmatch.get('archive')},
        "media": {key: media.get(key) for key in ('read_state', 'stored_media_total', 'stored_linked_matches',
                  'authorized_highlights', 'rights_warnings', 'sample_truncated', 'visible_counts_scope')},
        "manual_only": [
            "Programador heredado (manual)",
            "Automatización diaria V818 (compatibilidad)",
            "Recuperación excepcional del catálogo de highlights",
            "Evaluación independiente de pronósticos",
            "Sincronización deportiva independiente",
            "Copia de seguridad independiente",
            "Revisiones de calidad / Sentinel",
            "Revisión visual y de navegador",
        ],
        "maintenance": {
            "data_backup": {
                "enabled": backup_enabled,
                "owner": "master_tick",
                "window": "04:30–06:30 Europe/Madrid",
                "last_run": (state.get("last_cron_data_backup_call") or {}).get("time") or "",
            }
        },
        "environment": {
            "automation_secret_configured": automation_secret,
            "public_base_url_configured": public_base,
            "public_base_url": env.get("PUBLIC_BASE_URL") or "",
            "db_path_configured": db_ok,
            "telegram_token_masked": _masked(env.get("TELEGRAM_BOT_TOKEN", "")),
            "telegram_chat_masked": _masked(env.get("TELEGRAM_CHAT_ID", "")),
            "timezone_ok": (env.get("TZ") == "Europe/Madrid" or env.get("APP_TIMEZONE") == "Europe/Madrid"),
            "legacy_scheduler_enabled": _bool_env(env, "SCHEDULER_ENABLED", False) or _bool_env(env, "ENABLE_AUTO_SYNC", False),
            "legacy_startup_sync_enabled": _bool_env(env, "AUTO_SYNC_ON_STARTUP", False),
            "legacy_daily_automation_enabled": _bool_env(env, "DAILY_AUTOMATION_ENABLED", False),
        },
        "warnings": warnings,
        "next_actions": [
            "Mantener un único servicio cron cada 5 minutos.",
            "El backup se intenta dentro de 04:30–06:30 Europe/Madrid y se deduplica en el web service.",
            "Highlights y postmatch pertenecen al Cron maestro; QA visual, navegador y control de despliegue son controles separados.",
        ],
    }



def workforce_visual_evidence_view(record):
    """Present one existing projection, never merge revisions or certify a run.

    This is numeric consistency only: the source exposes no common generation,
    timestamp or artifact binding. Even consistent counts remain unverified.
    No I/O, clock, query, mutation or automatic action is performed here.
    """
    source = record if isinstance(record, dict) else {}
    fields = {
        "queue_total": "v921_visual_queue_total",
        "queue_blocked": "v921_visual_queue_blocked",
        "queue_ready": "v921_visual_queue_ready",
        "screenshots": "v921_valid_screenshots_count",
    }
    values = {
        name: source.get(key) if type(source.get(key)) is int and source[key] >= 0 else None
        for name, key in fields.items()
    }
    availability = source.get("v921_count_availability")
    availability = availability if isinstance(availability, dict) else {}
    if availability.get("queue") is not True:
        for name in ("queue_total", "queue_blocked", "queue_ready"):
            values[name] = None
    if availability.get("screenshots") is not True:
        values["screenshots"] = None
    state = "UNKNOWN" if any(value is None for value in values.values()) else "RECORDED"
    if state == "RECORDED":
        total, blocked, ready, shots = (values[name] for name in fields)
        if blocked > total or ready > total or blocked + ready > total or (ready > 0 and shots == 0):
            state = "INCONSISTENT"
            values = {name: None for name in fields}
    status = source.get("v921_browser_qa_environment_status")
    return dict(
        values, state=state, cohort_verified=False, freshness="UNKNOWN",
        observed_at=None, source="V921_DERIVED_PROJECTION",
        browser_status=status if isinstance(status, str) and status.strip() else None,
    )
