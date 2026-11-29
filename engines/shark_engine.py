import math

from engines.pick_analysis_experience_engine import pick_analysis_payload, recorded_analysis_values


def explain_pick_risk(pick):
    """Present recorded risk without estimating it from a UI score or price."""
    pick = dict(pick or {})
    recorded = recorded_analysis_values(pick)
    value = pick.get("odds")
    try:
        odds = None if value is None or isinstance(value, bool) else float(str(value).replace(",", "."))
    except (TypeError, ValueError, OverflowError):
        odds = None
    if odds is not None and (not math.isfinite(odds) or odds < 0):
        odds = None
    return {
        "risk": recorded["risk_level"].lower() if recorded["risk_level"] else None,
        "confidence": recorded["confidence"],
        "odds": odds,
        "explanation": pick_analysis_payload(pick)["analysis_summary"],
    }


def build_shark_context(
    match=None,
    league=None,
    favorites=None,
    picks=None,
    profile=None,
    match_intelligence=None,
):
    favorites = favorites or []
    picks = picks or []
    profile = profile or {}
    return {
        "match": match or {},
        "match_intelligence": dict(match_intelligence or {}),
        "league": league or ((match or {}).get("competition_name") if match else ""),
        "favorites": favorites[:20],
        "recent_picks": picks[:12],
        "profile": {
            "name": profile.get("name"),
            "plan": profile.get("membership_plan"),
            "focus": (profile.get("preferences") or {}).get("focus") if isinstance(profile.get("preferences"), dict) else "",
        },
        "context_ready": True,
    }
