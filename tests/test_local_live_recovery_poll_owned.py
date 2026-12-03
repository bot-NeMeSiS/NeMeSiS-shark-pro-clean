"""Expired live evidence polls local data promptly without gaining a LIVE lease."""
from copy import deepcopy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from engines import v934_realtime_sports_engine as rt
from engines.fixture_snapshot_read_model import prepare_fixture_snapshot

NOW=datetime(2026,12,3,20,0,tzinfo=ZoneInfo("Europe/Madrid"))
def row(**changes):
    kickoff=NOW-timedelta(minutes=40)
    actual={"id":"af-707","external_id":"707","home_team":"Owned Home","away_team":"Owned Away",
            "competition_name":"Owned League","source":"api_football_live","status":"LIVE",
            "match_date":kickoff.date().isoformat(),"kickoff_time":kickoff.strftime("%H:%M"),
            "kickoff_iso":kickoff.isoformat(),"last_synced_at":(NOW-timedelta(seconds=121)).isoformat(),
            "home_score":0,"away_score":1,"minute":"40",
            "competition_id":"140","country":"Spain","season":"2026","home_team_id":"11","away_team_id":"22",
            "sport_key":"soccer",**changes}
    actual["raw_json"]={"fixture":{"id":707,"date":kickoff.isoformat(),"status":{"short":{"LIVE":"1H","FT":"FT","NS":"NS"}.get(actual["status"],actual["status"]),"elapsed":40 if actual["status"]=="LIVE" else None}},
        "league":{"id":140,"name":actual["competition_name"],"country":"Spain","season":2026},
        "teams":{"home":{"id":11,"name":actual["home_team"]},"away":{"id":22,"name":actual["away_team"]}},
        "goals":{"home":0,"away":1}}
    return actual

def owned_snapshot(summary,now):
    rows=[row for key in ("valid_matches_today","valid_upcoming_matches","finished_matches",
                         "valid_live_events","retained_live_observations") for row in summary.get(key,())]
    snapshot=prepare_fixture_snapshot({"actual":rows},lambda _keys:(),
        kickoff_for=lambda subject:datetime.fromisoformat(subject["kickoff_iso"]) if subject.get("kickoff_iso") not in ("","bad") else None)
    return rt.build_realtime_snapshot(summary,now,fixture_snapshot=snapshot)

def test_stale_live_in_real_window_keeps_local_poll_fast():
    own=row();before=deepcopy(own)
    snap=owned_snapshot({"valid_live_events":[own]},NOW)
    assert snap["matches"] == snap["live"] == []
    assert snap["counts"]["live"] == 0 and snap["counts"]["stale_live"] == 1
    assert snap["poll_after_seconds"] == 45
    assert snap["local_recovery_pending"] is True
    assert snap["stale_live"][0]["is_stale"] is True
    assert snap["stale_live"][0]["minute"] is None
    assert snap["stale_live"][0]["last_synced_at"] == own["last_synced_at"]
    assert snap["no_external_calls"] is True and own==before

@pytest.mark.parametrize("changes",[
    {"kickoff_iso":(NOW-timedelta(hours=3,seconds=1)).isoformat()},
    {"kickoff_iso":(NOW+timedelta(minutes=1)).isoformat()},
    {"kickoff_iso":""},
    {"kickoff_iso":"bad"},
    {"kickoff_iso":NOW.replace(tzinfo=None).isoformat()},
    {"last_synced_at":""},
    {"last_synced_at":"bad"},
    {"last_synced_at":(NOW-timedelta(seconds=121)).replace(tzinfo=None).isoformat()},
    {"provider_updated_at":"bad","last_synced_at":NOW.isoformat()},
    {"last_synced_at":(NOW+timedelta(minutes=20)).isoformat()},
    {"status":"FT","home_score":0,"away_score":1,"minute":""},
    {"status":"LIVE","provider_status":"FT","home_score":0,"away_score":1},
    {"status":"NS"},
    {"source":""},
])
def test_unproven_or_ended_subject_does_not_accelerate_poll(changes):
    snap=owned_snapshot({"valid_live_events":[row(**changes)]},NOW)
    assert snap["poll_after_seconds"] == 180
    assert snap["local_recovery_pending"] is False
    assert snap["counts"]["live"] == 0

def test_local_poll_recovers_fresh_data_then_returns_to_idle_after_real_window():
    own=row()
    stale=owned_snapshot({"valid_live_events":[own]},NOW)
    fresh=owned_snapshot({"valid_live_events":[dict(own,last_synced_at=NOW.isoformat())]},NOW)
    ended=owned_snapshot({"finished_matches":[dict(own,status="FT",minute="")]},NOW)
    assert [stale["poll_after_seconds"],fresh["poll_after_seconds"],ended["poll_after_seconds"]]==[45,45,180]
    assert [stale["counts"]["live"],fresh["counts"]["live"],ended["counts"]["live"]]==[0,1,0]
    assert stale["local_recovery_pending"] is True
    assert fresh["local_recovery_pending"] is ended["local_recovery_pending"] is False

def _summary(own):
    return {"all_valid_matches":[own],"valid_matches_today":[own],"valid_upcoming_matches":[],
            "valid_live_events":[],"finished_matches":[],"valid_active_picks":[],
            "incomplete_matches":[],"retained_live_observations":[own],"stale_live_excluded":1,
            "raw_matches_count":1,"last_sync":own["last_synced_at"],"storage_status":"ok"}

@pytest.mark.parametrize("consumer",["plain","directo-v2"])
def test_real_http_renderer_keeps_stale_excluded_with_fast_local_poll(app_module,monkeypatch,consumer):
    a=app_module;own=row();summary=_summary(own)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    monkeypatch.setattr(rt,"_now",lambda now=None:now or NOW)
    # Exercise the real TTL finalizer: expired rows leave public cohorts and
    # survive only in retained_live_observations before either renderer runs.
    def prepared_summary(*args,**kwargs):
        filtered=a._v937_live_summary_without_stale(summary,None)
        a._v991_prepare_summary_operation(filtered)
        return filtered
    monkeypatch.setattr(a,"get_public_home_sports_summary",prepared_summary)
    monkeypatch.setattr(a,"live_tracker_summaries_for_matches",lambda *x,**k:pytest.fail("no stats/provider requested"))
    monkeypatch.setattr(rt,"_CACHE",{});monkeypatch.setattr(rt,"_CACHE_BUILD_LOCKS",{})
    monkeypatch.setattr(rt,"_CACHE_GENERATIONS",{})
    url="/api/realtime/sports?scope=matches"+("&consumer=directo-v2" if consumer=="directo-v2" else "")
    response=a.app.test_client().get(url)
    assert response.status_code==200
    payload=response.get_json()
    assert payload["matches"]==[]
    assert payload["counts"]["live"]==0
    assert payload["poll_after_seconds"]==45 and payload["local_recovery_pending"] is True
    assert payload["no_external_calls"] is True


def test_retained_only_subject_recovers_without_reentering_public_cohorts():
    own=row()
    snapshot=owned_snapshot({"retained_live_observations":[own]},NOW)
    assert snapshot["matches"]==snapshot["live"]==[]
    assert snapshot["poll_after_seconds"]==45
    assert snapshot["local_recovery_pending"] is True
    assert snapshot["counts"]["stale_live"]==1


def test_unprepared_retained_projection_does_not_acquire_an_owner(app_module,monkeypatch):
    a=app_module
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    source={"retained_live_observations":[row()],"storage_status":"ok","stale_live_excluded":1}
    with a.app.test_request_context("/directo"):
        snapshot=a._v991_realtime_projection(source)
    assert snapshot["counts"]["live"] is None
    assert snapshot["local_recovery_pending"] is False
    assert snapshot["poll_after_seconds"]==180


@pytest.mark.parametrize("kickoff_age,expected_poll",[(40,45),(241,180)])
def test_real_live_template_renders_local_poll_without_a_live_card(app_module,kickoff_age,expected_poll):
    a=app_module
    own=row(kickoff_iso=(NOW-timedelta(minutes=kickoff_age)).isoformat())
    snapshot=owned_snapshot({"valid_live_events":[own]},NOW)
    surface={"contract":"NEMESIS-DIRECTO-LIVE-ONLY-V1","lane":"live","matches":[],"historical":False}
    data={"v934_realtime":snapshot,"live_experience":{"fixture_surface":surface,
          "counts":{"live":0,"today":0,"halftime":0,"finished":0,"picks":0},
          "retained_observations":[]}}
    with a.app.test_request_context("/directo"):
        html=a.render_template("live.html",data=data)
    assert 'data-v934-poll="'+str(expected_poll)+'"' in html
    assert 'data-directo-delayed="true"' in html
    assert 'data-v933-template="live"' in html
    assert 'data-realtime-match-id="af-707"' not in html
