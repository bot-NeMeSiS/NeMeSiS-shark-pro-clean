"""Only the new whole-preparation/subset authority counterexample."""
from copy import deepcopy
from datetime import datetime, timedelta
import pytest
from engines.fixture_snapshot_read_model import prepare_fixture_snapshot
from test_local_recovery_identity_owned import row, NOW, kickoff, prepared
from engines.fixture_realtime_projection import verify_native_fixture_owner
from engines.live_recovery_poll import local_recovery_poll_rows
from engines import v934_realtime_sports_engine as rt


def final_observation(stale):
    final = deepcopy(stale)
    final.update(status="FT", minute="", last_synced_at=NOW.isoformat())
    final["raw_json"]["fixture"]["status"] = {"short":"FT", "elapsed":90}
    return final


def test_legitimate_single_native_stale_owner_is_the_control():
    stale = row()
    snapshot = prepared([stale])
    assert verify_native_fixture_owner(stale, kickoff_for=kickoff)
    assert local_recovery_poll_rows([stale], now=NOW, fixture_snapshot=snapshot) == (stale,)


def test_partial_input_cannot_hide_a_newer_final_in_the_same_real_preparation():
    stale = row()
    final = final_observation(stale)
    snapshot = prepared([stale, final])
    assert verify_native_fixture_owner(stale, kickoff_for=kickoff)
    assert verify_native_fixture_owner(final, kickoff_for=kickoff)
    assert snapshot.select_rows([stale, final]).rows == (final,)
    assert local_recovery_poll_rows([stale, final], now=NOW, fixture_snapshot=snapshot) == ()
    # Object membership alone must not make an older discarded owner current.
    assert local_recovery_poll_rows([stale], now=NOW, fixture_snapshot=snapshot) == ()


def test_plain_builder_deduplication_cannot_drop_the_prepared_final_winner():
    stale = row()
    final = final_observation(stale)
    snapshot = prepared([stale, final])
    assert snapshot.select_rows([stale, final]).rows == (final,)
    result = rt.build_realtime_snapshot({
        "valid_matches_today":[stale],
        "finished_matches":[final],
    }, NOW, fixture_snapshot=snapshot)
    assert result["counts"]["live"] == 0
    assert result["local_recovery_pending"] is False
    assert result["poll_after_seconds"] == 180


def test_newer_final_in_another_prepared_cohort_still_owns_the_fixture():
    stale = row()
    final = final_observation(stale)
    snapshot = prepare_fixture_snapshot({"current":[final],"observations":[stale]},
                                        lambda _keys:(),kickoff_for=kickoff)
    assert local_recovery_poll_rows([stale], now=NOW, fixture_snapshot=snapshot) == ()


def test_partial_input_cannot_hide_a_contradictory_prepared_native_kickoff():
    first = row()
    second = deepcopy(first)
    later = kickoff(second)+timedelta(minutes=20)
    second.update(kickoff_iso=later.isoformat(),kickoff_time=later.strftime("%H:%M"))
    second["raw_json"]["fixture"]["date"] = later.isoformat()
    snapshot = prepared([first,second])
    assert verify_native_fixture_owner(first,kickoff_for=kickoff)
    assert verify_native_fixture_owner(second,kickoff_for=kickoff)
    assert all(basis=="CONFLICT_NATIVE_OBSERVATIONS"
               for basis in snapshot.select_rows([first,second]).identity_basis)
    assert local_recovery_poll_rows([first],now=NOW,fixture_snapshot=snapshot) == ()


def test_unrelated_native_final_does_not_veto_the_owned_stale_fixture():
    stale = row()
    other = row(id="af-808",external_id="808")
    other["raw_json"]["fixture"]["id"] = 808
    other = final_observation(other)
    snapshot = prepared([stale,other])
    assert verify_native_fixture_owner(other,kickoff_for=kickoff)
    assert local_recovery_poll_rows([stale],now=NOW,fixture_snapshot=snapshot) == (stale,)


@pytest.mark.parametrize("consumer",["plain","directo-v2"])
def test_real_prepared_http_keeps_the_final_winner_without_recovery(app_module,monkeypatch,consumer):
    a=app_module
    stale=row()
    final=final_observation(stale)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(a,"datetime",Clock)
    monkeypatch.setattr(rt,"_now",lambda now=None:now or NOW)
    for name in ("_CACHE","_CACHE_BUILD_LOCKS","_CACHE_GENERATIONS"):
        monkeypatch.setattr(rt,name,{})
    summary={"all_valid_matches":[stale,final],"valid_matches_today":[stale,final],
             "valid_upcoming_matches":[],"valid_live_events":[],"finished_matches":[final],
             "valid_active_picks":[],"incomplete_matches":[],
             "retained_live_observations":[],"stale_live_excluded":0,"raw_matches_count":2,
             "last_sync":final["last_synced_at"],"storage_status":"ok"}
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
    assert payload["counts"]["live"]==0
    assert payload["local_recovery_pending"] is False
    assert payload["poll_after_seconds"]==180
    assert payload["no_external_calls"] is True
