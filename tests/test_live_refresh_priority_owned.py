"""Actual sports runner ordering under its original LOCAL SAFE supervisor."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from engines.cron_request_budget import CronRequestBudget

NOW = datetime(2026, 12, 3, 20, 0, tzinfo=ZoneInfo("Europe/Madrid"))

def _runner(a, monkeypatch, *, priority=True, after=True, calendar_spends=False,
            live_spends=False, live_fails=False):
    clock = [0.0]
    calls = []
    windows = iter(({"live_refresh_required": True, "live_refresh_priority": priority},
                    {"live_refresh_required": after, "live_refresh_priority": after}))
    monkeypatch.setattr(a, "sports_sync_window_state", lambda: next(windows))
    monkeypatch.setattr(a, "has_request_context", lambda: False)
    monkeypatch.setattr(a, "now_iso", lambda: NOW.isoformat())
    def calendar(*args, **kwargs):
        calls.append("calendar")
        if calendar_spends: clock[0] = 16.0
        return {"ok": True, "status": "OK", "external_calls": 1, "fixtures_count": 1}
    def live(*args, **kwargs):
        calls.append("live")
        if live_spends: clock[0] = 16.0
        return {"ok": not live_fails, "status": "ERROR" if live_fails else "OK",
                "external_calls": 1, "fixtures_count": 1, **({"error": "owned_failure"} if live_fails else {})}
    monkeypatch.setattr(a, "sync_api_football_match_window", calendar)
    monkeypatch.setattr(a, "sync_api_football_live_tracker", live)
    monkeypatch.setattr(a, "refresh_api_football_statistics_if_due",
                        lambda *x, **k: {"ok": True, "status": "NOT_DUE", "external_calls": 0})
    monkeypatch.setattr(a, "run_api_exploitation_if_due",
                        lambda *x, **k: {"ok": True, "status": "NOT_DUE", "external_calls": 0})
    monkeypatch.setattr(a, "_api_football_deep_enrichment_candidates", lambda **k: {})
    monkeypatch.setattr(a, "run_pick_grading", lambda *x, **k: {"ok": True, "status": "NOT_DUE"})
    monkeypatch.setattr(a, "invalidate_v934_realtime_cache", lambda *x: None)
    monkeypatch.setattr(a, "automation_safe_set", lambda *x: {"ok": True})
    with CronRequestBudget(clock=lambda: clock[0]):
        result = a.run_sports_sync_cycle(include_odds=False)
    return result, calls

def test_live_precedes_exhausting_calendar(app_module, monkeypatch):
    result, calls = _runner(app_module, monkeypatch, calendar_spends=True)
    assert calls[:2] == ["live", "calendar"]
    assert calls.count("live") == 1
    assert result["live"]["fixtures_count"] == 1
    assert result["status"] == "PARTIAL"
    assert result["external_calls"] == 2

def test_live_can_use_budget_before_calendar_is_deferred(app_module, monkeypatch):
    result, calls = _runner(app_module, monkeypatch, live_spends=True)
    assert calls == ["live"]
    assert result["fixtures"]["status"] == "TIME_BUDGET"
    assert result["live"]["status"] == "OK"
    assert result["matches_synced"] == 0 and result["live_synced"] == 1
    assert result["status"] == "PARTIAL"

@pytest.mark.parametrize("priority", [False, None, "true", 1])
def test_unproven_priority_keeps_discovery_first(app_module, monkeypatch, priority):
    result, calls = _runner(app_module, monkeypatch, priority=priority)
    assert calls == ["calendar", "live"]
    assert result["live"]["status"] == "OK"

@pytest.mark.parametrize("after", [False, True])
def test_early_tracker_never_runs_twice(app_module, monkeypatch, after):
    result, calls = _runner(app_module, monkeypatch, after=after)
    assert calls == ["live", "calendar"] and result["live"]["external_calls"] == 1

def test_discovery_without_live_window_does_not_add_tracker(app_module, monkeypatch):
    result, calls = _runner(app_module, monkeypatch, priority=False, after=False)
    assert calls == ["calendar"]
    assert result["live"]["status"] == "SAFE_SKIP_NO_LIVE_WINDOW"

def test_tracker_failure_is_preserved_without_retry(app_module, monkeypatch):
    result, calls = _runner(app_module, monkeypatch, live_fails=True)
    assert calls == ["live", "calendar"]
    assert result["live"]["ok"] is False
    assert "owned_failure" in result["errors"]

def _match(**changes):
    return {"id": "af-707", "external_id": "707", "home_team": "Owned Home",
            "away_team": "Owned Away", "competition_name": "Owned League",
            "match_date": NOW.date().isoformat(), "match_time": "19:20",
            "kickoff_iso": (NOW-timedelta(minutes=40)).isoformat(),
            "source": "api_football_live", "status": "LIVE",
            "last_synced_at": (NOW-timedelta(seconds=121)).isoformat(), **changes}

@pytest.mark.parametrize("changes, expected", [
    ({}, True),
    ({"kickoff_iso": (NOW-timedelta(hours=3)).isoformat()}, True),
    ({"kickoff_iso": (NOW-timedelta(hours=3, seconds=1)).isoformat()}, False),
    ({"kickoff_iso": ""}, False),
    ({"kickoff_iso": "bad"}, False),
    ({"kickoff_iso": NOW.replace(tzinfo=None).isoformat()}, False),
    ({"status": "NS", "kickoff_iso": (NOW+timedelta(hours=1)).isoformat()}, True),
    ({"status": "LIVE", "kickoff_iso": (NOW+timedelta(hours=1)).isoformat()}, False),
    ({"status": "LIVE", "provider_status": "FT", "home_score": 1, "away_score": 0}, False),
    ({"source": ""}, False),
])
def test_priority_is_derived_from_existing_rows_and_own_clock(app_module, monkeypatch, changes, expected):
    a=app_module
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(a, "datetime", Clock)
    calls=[]
    def rows(query, params=()):
        calls.append(query)
        return [_match(**changes)]
    monkeypatch.setattr(a, "rows", rows)
    state=a.sports_sync_window_state()
    assert len(calls) == 2
    assert state["live_refresh_priority"] is expected
    assert state["no_external_calls"] is True
