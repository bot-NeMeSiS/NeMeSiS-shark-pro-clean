"""Identity must be established by the actual fixture API before faster local polls."""
from copy import deepcopy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from engines import v934_realtime_sports_engine as rt
from engines.fixture_realtime_projection import verify_native_fixture_owner
from engines.v935_launch_trust_engine import match_status_truth
from engines.fixture_snapshot_read_model import prepare_fixture_snapshot
from engines.live_recovery_poll import local_recovery_poll_required

NOW=datetime(2026,12,3,20,0,tzinfo=ZoneInfo("Europe/Madrid"))
def row(**changes):
    start=NOW-timedelta(minutes=40)
    actual={"id":"af-707","external_id":"707","source":"api_football_live",
        "home_team":"Granada CF","away_team":"Real Valladolid","home_team_id":"11","away_team_id":"22",
        "competition_id":"140","competition_name":"LaLiga","country":"Spain","season":"2026","sport_key":"soccer",
        "kickoff_iso":start.isoformat(),"match_date":start.date().isoformat(),"kickoff_time":start.strftime("%H:%M"),
        "last_synced_at":(NOW-timedelta(seconds=121)).isoformat(),"status":"LIVE","minute":"40",
        "home_score":0,"away_score":1}
    actual["raw_json"]={"fixture":{"id":707,"date":start.isoformat(),"status":{"short":"1H","elapsed":40}},
        "league":{"id":140,"name":"LaLiga","country":"Spain","season":2026},
        "teams":{"home":{"id":11,"name":actual["home_team"]},"away":{"id":22,"name":actual["away_team"]}},
        "goals":{"home":0,"away":1}}
    actual.update(changes)
    return actual
def kickoff(subject):
    return datetime.fromisoformat(subject["kickoff_iso"])

def prepared(rows):
    return prepare_fixture_snapshot({"actual":rows},lambda _keys:(),kickoff_for=kickoff)

def selected_snapshot(rows,**summary):
    snapshot=prepared(rows)
    return rt.build_realtime_snapshot({"retained_live_observations":rows,**summary},NOW,fixture_snapshot=snapshot)

def test_changed_only_external_identity_does_not_authorize_recovery():
    legitimate=row();contradictory=dict(legitimate,external_id="808")
    assert verify_native_fixture_owner(legitimate,kickoff_for=kickoff)
    assert verify_native_fixture_owner(contradictory,kickoff_for=kickoff) is None
    assert match_status_truth(legitimate,NOW)["is_stale"] is True
    assert match_status_truth(contradictory,NOW)["is_stale"] is True
    good=selected_snapshot([legitimate])
    bad=selected_snapshot([contradictory])
    assert good["local_recovery_pending"] is True and good["poll_after_seconds"]==45
    assert bad["local_recovery_pending"] is False and bad["poll_after_seconds"]==180
    assert good["matches"]==bad["matches"]==[]

def test_native_proof_without_real_snapshot_is_not_authority():
    own=row()
    assert verify_native_fixture_owner(own,kickoff_for=kickoff)
    assert local_recovery_poll_required(own,now=NOW) is False
    result=rt.build_realtime_snapshot({"retained_live_observations":[own]},NOW)
    assert result["local_recovery_pending"] is False and result["poll_after_seconds"]==180

@pytest.mark.parametrize("pretend",[True,False,{"state":"RESOLVED"}])
def test_flags_and_plans_cannot_replace_the_prepared_snapshot(pretend):
    result=rt.build_realtime_snapshot({"retained_live_observations":[row()]},NOW,fixture_snapshot=pretend)
    assert result["local_recovery_pending"] is False and result["poll_after_seconds"]==180

def test_mutation_after_real_preparation_cannot_borrow_earlier_proof():
    own=row();snapshot=prepared([own]);own["external_id"]="808"
    result=rt.build_realtime_snapshot({"retained_live_observations":[own]},NOW,fixture_snapshot=snapshot)
    assert result["local_recovery_pending"] is False and result["poll_after_seconds"]==180

def test_equal_clone_is_not_owned_by_a_prepared_snapshot():
    own=row();snapshot=prepared([own])
    result=rt.build_realtime_snapshot({"retained_live_observations":[deepcopy(own)]},NOW,fixture_snapshot=snapshot)
    assert result["local_recovery_pending"] is False and result["poll_after_seconds"]==180

def test_two_individually_native_observations_with_conflicting_kickoffs_do_not_accelerate():
    first=row();second=deepcopy(first)
    later=kickoff(second)+timedelta(minutes=20)
    second.update(kickoff_iso=later.isoformat(),kickoff_time=later.strftime("%H:%M"))
    second["raw_json"]["fixture"]["date"]=later.isoformat()
    assert verify_native_fixture_owner(first,kickoff_for=kickoff)
    assert verify_native_fixture_owner(second,kickoff_for=kickoff)
    result=selected_snapshot([first,second])
    assert result["matches"]==result["live"]==[]
    assert result["local_recovery_pending"] is False and result["poll_after_seconds"]==180

def test_fresh_live_policy_is_unchanged_without_a_snapshot():
    own=row(last_synced_at=NOW.isoformat())
    result=rt.build_realtime_snapshot({"valid_live_events":[own]},NOW)
    assert result["counts"]["live"]==1 and result["poll_after_seconds"]==45
    assert result["local_recovery_pending"] is False

def test_canonical_legacy_without_native_owner_keeps_its_idle_policy():
    own=row(id="legacy-owned",external_id="",competition_key="laliga",raw_json={})
    reference={"key":"laliga","name":"LaLiga","country":"Spain","source":"API_FOOTBALL","external_id":"140"}
    snapshot=prepare_fixture_snapshot({"actual":[own]},lambda _keys:[reference],kickoff_for=kickoff)
    assert snapshot.context_for(own).state=="RESOLVED"
    assert verify_native_fixture_owner(own,kickoff_for=kickoff) is None
    result=rt.build_realtime_snapshot({"retained_live_observations":[own]},NOW,fixture_snapshot=snapshot)
    assert result["local_recovery_pending"] is False and result["poll_after_seconds"]==180

@pytest.mark.parametrize("contradictory",[False,True])
@pytest.mark.parametrize("consumer",["plain","directo-v2"])
def test_real_prepared_http_uses_identity_before_recovery(app_module,monkeypatch,contradictory,consumer):
    a=app_module;own=row(external_id="808" if contradictory else "707")
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    monkeypatch.setattr(rt,"_now",lambda now=None:now or NOW)
    for name in ("_CACHE","_CACHE_BUILD_LOCKS","_CACHE_GENERATIONS"):monkeypatch.setattr(rt,name,{})
    summary={"all_valid_matches":[own],"valid_matches_today":[own],"valid_upcoming_matches":[],
        "valid_live_events":[],"finished_matches":[],"valid_active_picks":[],"incomplete_matches":[],
        "retained_live_observations":[own],"stale_live_excluded":1,"raw_matches_count":1,
        "last_sync":own["last_synced_at"],"storage_status":"ok"}
    def source(*args,**kwargs):
        filtered=a._v937_live_summary_without_stale(summary,None)
        a._v991_prepare_summary_operation(filtered)
        return filtered
    monkeypatch.setattr(a,"get_public_home_sports_summary",source)
    monkeypatch.setattr(a,"live_tracker_summaries_for_matches",lambda *x,**k:pytest.fail("no stats/provider requested"))
    suffix="&consumer=directo-v2" if consumer=="directo-v2" else ""
    response=a.app.test_client().get("/api/realtime/sports?scope=matches"+suffix)
    assert response.status_code==200
    payload=response.get_json()
    assert payload["matches"]==[] and payload["counts"]["live"]==0
    assert payload["local_recovery_pending"] is (not contradictory)
    assert payload["poll_after_seconds"]==(180 if contradictory else 45)
    assert payload["no_external_calls"] is True
