"""Client-facing pick analysis helpers for NeMeSiS SHARK PRO.

This module preserves optional recorded values and explains stored reasons and
risks without treating interface scores, prices or selection labels as evidence
of a calibrated prediction model or a new stake recommendation.
"""
from __future__ import annotations

import re
import math
from typing import Any


def _text(value: Any, default: str = "") -> str:
    return str(value if value is not None else default).strip()


def _recorded_number(value: Any, maximum: float | None = None) -> float | None:
    """Read a finite recorded number; missing is different from explicit zero."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace(",", ".").strip())
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or (maximum is not None and number > maximum):
        return None
    return number


def recorded_analysis_values(pick: dict[str, Any]) -> dict[str, Any]:
    """Optional read projection, without deriving confidence, units or money."""
    risks = {"LOW": "BAJO", "BAJO": "BAJO", "CONTROLADO": "BAJO", "SEGURO": "BAJO",
             "MEDIUM": "MEDIO", "MEDIO": "MEDIO", "MEDIA": "MEDIO",
             "HIGH": "ALTO", "ALTO": "ALTO", "AGRESIVO": "ALTO"}
    return {
        "confidence": _recorded_number(pick.get("confidence"), 100),
        "stake_units": _recorded_number(pick.get("stake_units")),
        "stake_euros_example": _recorded_number(pick.get("stake_euros_example")),
        "risk_level": risks.get(_text(pick.get("risk_level")).upper()),
    }


def recorded_pick_write_values(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Project explicit input; omitted fields retain an existing raw record."""
    aliases = {"confidence": "confianza", "stake_units": "stake",
               "stake_euros_example": "stake_euros", "risk_level": "riesgo"}
    selected = {}
    for field, alias in aliases.items():
        if field in payload:
            selected[field] = payload[field]
        elif alias in payload:
            selected[field] = payload[alias]
    parsed = recorded_analysis_values(selected)
    existing = existing or {}
    return {field: parsed[field] if field in selected else existing.get(field)
            for field in aliases}


def _clean_sentence(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)
    if text[-1:] not in ".!?":
        text += "."
    return text


def detect_selection_team(pick: dict[str, Any]) -> str:
    """Return the team explicitly favoured by the selection when it is clear."""
    home = _text(pick.get("home_team"), "Equipo local")
    away = _text(pick.get("away_team"), "Equipo visitante")
    selection = _text(pick.get("selection_display") or pick.get("selection") or pick.get("_raw_selection"))
    selection_norm = selection.lower()
    for team in (home, away):
        if team and team.lower() in selection_norm:
            return team
    if selection_norm.startswith("gana "):
        return selection[5:].strip()
    if selection_norm in {"local", "home", "1"}:
        return home
    if selection_norm in {"visitante", "away", "2"}:
        return away
    return ""


def pick_analysis_payload(pick: dict[str, Any]) -> dict[str, Any]:
    pick = dict(pick or {})
    home = _text(pick.get("home_team"), "Equipo local")
    away = _text(pick.get("away_team"), "Equipo visitante")
    competition = _text(pick.get("competition_name") or pick.get("league_name"), "Competición")
    market = _text(pick.get("market") or pick.get("pick_type"), "Mercado principal")
    if pick.get("prediction_method") == "Revisión editorial":
        reason = _clean_sentence(pick.get("reasoning"))
        return {
            "favoured_team": detect_selection_team(pick),
            "analysis_headline": "Pronóstico revisado editorialmente",
            "analysis_summary": reason,
            "analysis_reasons": [reason] if reason else [],
            "analysis_risks": ["La cuota puede cambiar. No hay probabilidad calibrada ni stake publicados."],
            "analysis_conclusion": "Revisa el fundamento, la hora original de la cuota y los cambios del partido antes de decidir.",
            "analysis_badge": "Revisión editorial",
            "analysis_context": f"{competition} · {home} vs {away} · {market}",
        }
    # A UI score, selection, price or stored model name is not a validated
    # model prediction. Explain only recorded text, without issuing new advice.
    reason = _clean_sentence(pick.get("reasoning") or pick.get("reason") or pick.get("analysis_reason"))
    warning = _clean_sentence(pick.get("warning_reason") or pick.get("risk_reason"))
    return {
        "favoured_team": detect_selection_team(pick),
        "analysis_headline": "Análisis registrado",
        "analysis_summary": reason or "Este registro no aporta un fundamento documentado.",
        "analysis_reasons": [reason] if reason else [],
        "analysis_risks": [warning] if warning else [],
        "analysis_conclusion": (
            "Esta explicación no acredita una probabilidad calibrada ni una recomendación de unidades. "
            "Revisa el fundamento, la vigencia de la cuota y los cambios del partido."
        ),
        "analysis_badge": "Análisis registrado",
        "analysis_context": f"{competition} · {home} vs {away} · {market}",
    }


def enrich_pick_analysis(pick: dict[str, Any]) -> dict[str, Any]:
    item = dict(pick or {})
    item.update(pick_analysis_payload(item))
    return item
