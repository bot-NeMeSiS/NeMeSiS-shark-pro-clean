"""SHARK read-path regressions through the original LOCAL SAFE supervisor.

Spies only observe calls to the real builders. Authentication, request validation,
prepared fixture ownership, SQLite, quotas, snapshots and Jinja stay in place.
Do not import App here or run this file against production storage.
"""
from functools import wraps
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import time

import pytest

from test_picks_read_path_efficiency import capture, business_state

from test_shark_functional_flow import (
    Form,
    prepared_probe as prepared_probe,
    snapshots,
)
from test_shark_selected_pick_boundary import shark_probe as shark_probe


def _observe_collector(a, monkeypatch):
    """Count work only while the actual SHARK collector is executing."""
    calls, active = [], []
    collector = a._v998_shark_collections
    live_context = a.v931_live_context
    get_metrics = a.get_sports_metrics_contract
    build_metrics = a.build_sports_metrics_contract
    prepare = a._v991_prepare_summary_operation
    import engines.live_recovery_poll as recovery
    recovery_rows = recovery.local_recovery_poll_rows
    retained = a._v1002_retained_directo_observations
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
    select_rows = PreparedFixtureSnapshot.select_rows

    @wraps(collector)
    def observed_collector(summary, user):
        call = {
            "summary": summary,
            "operation": a._v991_operation_for(summary),
            "get_metrics": [],
            "build_metrics": [],
            "prepare": [],
            "live": [],
            "inside_live": False,
            "recovery": [],
            "retained": [],
            "selections": 0,
        }
        calls.append(call)
        active.append(call)
        try:
            call["result"] = collector(summary, user)
            return call["result"]
        finally:
            active.pop()

    @wraps(live_context)
    def observed_live(summary, *args, **kwargs):
        if not active:
            return live_context(summary, *args, **kwargs)
        call = active[-1]
        call["inside_live"] = True
        try:
            result = live_context(summary, *args, **kwargs)
            call["live"].append({
                "summary": summary,
                "projection": kwargs.get("fixture_projection"),
                "result": result,
            })
            return result
        finally:
            call["inside_live"] = False

    @wraps(get_metrics)
    def observed_get_metrics(summary, *args, **kwargs):
        result = get_metrics(summary, *args, **kwargs)
        if active:
            active[-1]["get_metrics"].append({
                "summary": summary,
                "inside_live": active[-1]["inside_live"],
                "result": result,
            })
        return result

    @wraps(build_metrics)
    def observed_build_metrics(summary, *args, **kwargs):
        result = build_metrics(summary, *args, **kwargs)
        if active:
            active[-1]["build_metrics"].append({
                "summary": summary,
                "operation": a._v991_operation_for(summary),
                "result": result,
            })
        return result

    @wraps(prepare)
    def observed_prepare(*args, **kwargs):
        result = prepare(*args, **kwargs)
        if active:
            active[-1]["prepare"].append(result)
        return result

    @wraps(recovery_rows)
    def observed_recovery(*args, **kwargs):
        if active:
            active[-1]["recovery"].append(True)
        return recovery_rows(*args, **kwargs)

    @wraps(retained)
    def observed_retained(*args, **kwargs):
        if active:
            active[-1]["retained"].append(True)
        return retained(*args, **kwargs)

    @wraps(select_rows)
    def observed_selection(*args, **kwargs):
        if active:
            active[-1]["selections"] += 1
        return select_rows(*args, **kwargs)

    for name, observer in (
        ("_v998_shark_collections", observed_collector),
        ("v931_live_context", observed_live),
        ("get_sports_metrics_contract", observed_get_metrics),
        ("build_sports_metrics_contract", observed_build_metrics),
        ("_v991_prepare_summary_operation", observed_prepare),
        ("_v1002_retained_directo_observations", observed_retained),
    ):
        monkeypatch.setattr(a, name, observer)
    monkeypatch.setattr(recovery, "local_recovery_poll_rows", observed_recovery)
    monkeypatch.setattr(PreparedFixtureSnapshot, "select_rows", observed_selection)
    return calls


def _assert_single_live_metrics_read(call):
    # v931_live_context already builds these metrics once. A second collector
    # getter would repeat the real grouped selections over the same operation.
    assert len(call["live"]) == 1
    assert len(call["get_metrics"]) == 1
    assert len(call["build_metrics"]) == 1
    assert call["prepare"] == []
    assert call["recovery"] == []
    assert call["retained"] == []
    live, getter, builder = (
        call["live"][0], call["get_metrics"][0], call["build_metrics"][0]
    )
    assert live["summary"] is getter["summary"] is builder["summary"] is call["summary"]
    assert getter["inside_live"] is True
    assert getter["result"] is builder["result"] is live["result"]["sports_metrics"]
    assert builder["operation"] is call["operation"]
    assert live["projection"] is not None
    return live["result"]["sports_metrics"]


def _ask_live(client, csrf):
    response = client.post(
        "/api/shark/ask", base_url="http://127.0.0.1",
        headers={"X-CSRF-Token": csrf}, json={"q": "directo"},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    result = response.get_json()["shark"]
    assert result["execution_source"] == "LOCAL" and result["external_calls"] == 0
    return result["context"]["collections"]


def test_collector_reuses_metrics_from_its_real_prepared_live_context(prepared_probe, monkeypatch):
    client, csrf = prepared_probe["login"]("ELITE")
    calls = _observe_collector(prepared_probe["a"], monkeypatch)
    collections = _ask_live(client, csrf)

    assert len(calls) == 1
    call = calls[0]
    metrics = _assert_single_live_metrics_read(call)
    assert call["operation"] is not None
    assert metrics["identity_coverage"]["state"] == "PREPARED"
    assert metrics["identity_coverage"]["generation"] == call["operation"].generation
    assert collections["live"]["state"] == "AVAILABLE"
    assert collections["live"]["total"] == metrics["live_confirmed"]
    assert collections["live"]["matches"]
    assert collections == call["result"]


@pytest.mark.parametrize("plan", ["FREE", "PRO", "ELITE"])
def test_collections_match_full_directo_derivations_without_building_unused_fields(
    prepared_probe, monkeypatch, plan,
):
    from test_context_subphase_timing import _freeze_app_evaluation_clock
    a = prepared_probe["a"]
    _freeze_app_evaluation_clock(a, monkeypatch)
    calls = _observe_collector(a, monkeypatch)
    projection, live_context = a._v991_realtime_projection, a.v931_live_context
    with a.app.test_request_context("/shark"):
        summary = a.get_public_home_sports_summary()
        user = dict(a.one("SELECT * FROM users WHERE id=?", (prepared_probe["users"][plan][0],)))
        current = a._v998_shark_collections(summary, user)
        with monkeypatch.context() as full:
            def full_projection(*args, **kwargs):
                kwargs["_include_recovery_poll"] = True
                return projection(*args, **kwargs)
            def full_live(*args, **kwargs):
                kwargs["_include_retained_observations"] = True
                return live_context(*args, **kwargs)
            full.setattr(a, "_v991_realtime_projection", full_projection)
            full.setattr(a, "v931_live_context", full_live)
            reference = a._v998_shark_collections(summary, user)
        assert current == reference
        assert len(calls) == 2
        assert calls[0]["recovery"] == calls[0]["retained"] == []
        assert calls[1]["recovery"] == calls[1]["retained"] == [True]
        assert calls[1]["selections"] - calls[0]["selections"] == 2
        assert calls[0]["get_metrics"][0]["result"] == calls[1]["get_metrics"][0]["result"]
        assert len(calls[0]["build_metrics"]) == len(calls[1]["build_metrics"]) == 1
        compact = calls[0]["live"][0]
        full = calls[1]["live"][0]
        assert "local_recovery_pending" not in compact["projection"]
        assert "poll_after_seconds" not in compact["projection"]
        assert "retained_observations" not in compact["result"]
        assert full["projection"]["poll_after_seconds"] == 45
        assert type(full["projection"]["local_recovery_pending"]) is bool
        assert full["result"]["retained_observations"]
        # Ordinary Directo callers use the unchanged defaults, without a flag.
        default_projection = projection(summary, lane="live", query="")
        default_live = live_context(summary, fixture_projection=default_projection)
        assert default_projection["poll_after_seconds"] == full["projection"]["poll_after_seconds"]
        assert default_projection["local_recovery_pending"] == full["projection"]["local_recovery_pending"]
        assert default_live["retained_observations"] == full["result"]["retained_observations"]


def test_mutation_after_projection_still_invalidates_shark_collection_authority(prepared_probe, monkeypatch):
    a = prepared_probe["a"]
    client, csrf = prepared_probe["login"]("ELITE")
    calls = _observe_collector(a, monkeypatch)
    projection = a._v991_realtime_projection
    def mutate_after_projection(summary, **kwargs):
        result = projection(summary, **kwargs)
        if kwargs.get("_include_recovery_poll") is False:
            assert a._v991_operation_for(summary) is not None
            summary["all_valid_matches"].append(dict(summary["all_valid_matches"][0]))
        return result
    monkeypatch.setattr(a, "_v991_realtime_projection", mutate_after_projection)
    collections = _ask_live(client, csrf)
    assert len(calls) == 1 and calls[0]["operation"] is not None
    call = calls[0]
    assert call["prepare"] == call["recovery"] == call["retained"] == []
    assert len(call["get_metrics"]) == len(call["build_metrics"]) == 1
    assert call["build_metrics"][0]["operation"] is None
    assert call["get_metrics"][0]["result"]["identity_coverage"]["state"] == "UNPREPARED"
    for collection in ("live", "agenda"):
        assert collections[collection] == {"state": "UNAVAILABLE", "matches": [], "total": None}
    assert collections["favorites"] == {"state": "EMPTY", "matches": [], "total": 0, "saved_count": 0}


@pytest.mark.parametrize("fault", ["mutated_cohort", "legacy_clone"])
def test_metrics_reuse_does_not_reuse_proof_after_owner_or_cohort_changes(
    prepared_probe, monkeypatch, fault,
):
    a = prepared_probe["a"]
    client, csrf = prepared_probe["login"]("ELITE")
    calls = _observe_collector(a, monkeypatch)
    established = _ask_live(client, csrf)
    assert established["live"]["state"] == "AVAILABLE"
    assert _assert_single_live_metrics_read(calls[0])["identity_coverage"]["state"] == "PREPARED"

    public_summary = a.get_public_home_sports_summary
    origins = []

    def changed_summary():
        summary = public_summary()
        for original, supplied in origins:
            if original is summary:
                return supplied
        assert a._v991_operation_for(summary) is not None
        assert summary["sports_metrics"]["identity_coverage"]["state"] == "PREPARED"
        if fault == "legacy_clone":
            # A copied metrics marker is not ownership of the prepared snapshot.
            supplied = dict(summary)
            assert supplied["sports_metrics"] is summary["sports_metrics"]
        else:
            supplied = summary
            supplied["all_valid_matches"].append(dict(supplied["all_valid_matches"][0]))
        origins.append((summary, supplied))
        return supplied

    monkeypatch.setattr(a, "get_public_home_sports_summary", changed_summary)
    unknown = _ask_live(client, csrf)

    assert len(calls) == 2 and origins
    changed = calls[-1]
    metrics = _assert_single_live_metrics_read(changed)
    assert changed["operation"] is None
    assert metrics["identity_coverage"]["state"] == "UNPREPARED"
    assert metrics is not calls[0]["get_metrics"][0]["result"]
    for collection in ("live", "agenda"):
        assert unknown[collection] == {"state": "UNAVAILABLE", "matches": [], "total": None}
    assert unknown["favorites"] == {"state": "EMPTY", "matches": [], "total": 0, "saved_count": 0}


def _observe_page_builders(a, monkeypatch):
    observed = {"compact": [], "render": [], "trust": []}
    compact = a.v932_safe_dashboard_data
    render = a.render_template
    trust = a.get_v935_customer_trust_context
    prepared_keys = ("v925_picks", "v925_odds", "sports_metrics")

    @wraps(compact)
    def observed_compact(*args, **kwargs):
        data, summary = compact(*args, **kwargs)
        assert "v925_calendar" not in data  # No SHARK/base consumer exists.
        observed["compact"].append({
            "data": data, "prepared": {key: data[key] for key in prepared_keys},
        })
        return data, summary

    @wraps(render)
    def observed_render(template, *args, **kwargs):
        if template == "shark.html":
            data = kwargs["data"]
            assert "v925_calendar" not in data
            observed["render"].append({
                "data": data, "prepared": {key: data[key] for key in prepared_keys},
            })
        return render(template, *args, **kwargs)

    @wraps(trust)
    def observed_trust(*args, **kwargs):
        observed["trust"].append((args, kwargs))
        return trust(*args, **kwargs)

    monkeypatch.setattr(a, "v932_safe_dashboard_data", observed_compact)
    monkeypatch.setattr(a, "render_template", observed_render)
    monkeypatch.setattr(a, "get_v935_customer_trust_context", observed_trust)
    return observed

@pytest.mark.parametrize("plan",["FREE","PRO","ELITE"])
def test_real_page_briefing_builds_only_what_the_assistant_consumes(prepared_probe,monkeypatch,plan):
    a=prepared_probe["a"];client,_=prepared_probe["login"](plan)
    original=a.shark_briefing;active=[];calls=[]
    stamp=a.now_iso();monkeypatch.setattr(a,"now_iso",lambda:stamp)
    def observe(name):
        target=getattr(a,name)
        @wraps(target)
        def wrapped(*args,**kwargs):
            if active:active[-1][name]+=1
            return target(*args,**kwargs)
        monkeypatch.setattr(a,name,wrapped)
    names=("get_favorites","build_shark_context","normalize_pick_row","explain_pick_risk",
           "build_sports_metrics_contract","_v999_snapshot_pick_permissions")
    for name in names:observe(name)
    @wraps(original)
    def briefing(*args,**kwargs):
        call={name:0 for name in names};active.append(call);calls.append(call)
        try:
            call["input"]=args[0] if args else None
            call["result"]=original(*args,**kwargs)
            return call["result"]
        finally:active.pop()
    monkeypatch.setattr(a,"shark_briefing",briefing)
    rendered=_observe_page_builders(a,monkeypatch)
    before=prepared_probe["quota_count"](prepared_probe["users"][plan][0])
    with client:
        response=client.get("/shark",base_url="http://127.0.0.1",query_string={"q":"favoritos"})
        assert response.status_code==200
        assert len(calls)==1
        page=calls[0]
        assert page["get_favorites"]==page["build_shark_context"]==0
        assert page["normalize_pick_row"]==page["explain_pick_risk"]==0
        assert page["build_sports_metrics_contract"]==page["_v999_snapshot_pick_permissions"]==1
        assert set(page["result"])=={"summary","time"}
        # Compare with the real default builder under the same retained request,
        # prepared snapshot, session authority and owned fixed receipt clock.
        full=briefing(page["input"])
        assert {key:full[key] for key in ("summary","time")}==page["result"]
        assert {"context","explained_picks","picks","risk","profile"}<=set(full)
        assert calls[-1]["get_favorites"]==2 and calls[-1]["build_shark_context"]==1
        assistant=rendered["render"][0]["data"]["shark_assistant"]
        assert assistant["context"]["briefing"]==page["result"]
        assert assistant["execution_source"]=="LOCAL" and assistant["generation_enabled"] is False
        assert assistant["context"]["collections"]["favorites"]["state"] in {"AVAILABLE","EMPTY"}
        api=client.get("/api/shark/briefing",base_url="http://127.0.0.1",
            query_string={"_assistant_summary_only":"true"})
        assert api.status_code==200
        assert {"context","explained_picks","picks","risk","profile"}<=set(api.get_json()["briefing"])
        # The default API also builds its own summary, including that summary's
        # existing favorites read; a query argument cannot select the fast path.
        assert calls[-1]["get_favorites"]==3 and calls[-1]["build_shark_context"]==1
        assert calls[-1]["build_sports_metrics_contract"]==2
        assert calls[-1]["_v999_snapshot_pick_permissions"]==1
    assert prepared_probe["quota_count"](prepared_probe["users"][plan][0])==before


def _assert_page_reuses_compact_values(observed, count):
    assert len(observed["compact"]) == len(observed["render"]) == count
    # The actual SHARK/base templates have no customer-trust consumer. Every
    # remaining presentation value was already prepared by compact context.
    assert observed["trust"] == []
    for compact, rendered in zip(observed["compact"], observed["render"]):
        assert rendered["data"] is compact["data"]
        for key, value in compact["prepared"].items():
            assert rendered["prepared"][key] is value, key


def _assert_closed_timing(response, a):
    header = response.headers["Server-Timing"]
    phases = {name: float(duration) for name, duration in
              re.findall(r"(?:^|, )shark_([a-z_]+);dur=([0-9.]+)", header)}
    assert set(phases) == a._V999_SHARK_PHASES
    assert all(duration >= 0 for duration in phases.values())
    # Parent view and nested assistant phases intentionally overlap. Never add
    # children to their parents when assessing the latency contribution.
    parents = ("input", "sports_context", "admission", "briefing", "provider_state",
               "assistant_context", "assistant_answer", "template")
    assert phases["view_total"] + 1 >= sum(phases[name] for name in parents)
    assert phases["assistant_context"] + 1 >= sum(value for name, value in phases.items()
                                                              if name.startswith("nested_"))
    assert response.headers["X-Nemesis-Shark-Data"] == "db-cache-only"


@pytest.mark.parametrize("path", ["/shark", "/shark-ai"])
def test_full_page_reuses_prepared_values_without_changing_selection_or_admission(
    shark_probe, monkeypatch, path,
):
    client, _ = shark_probe["login"]("ELITE")
    user_id = shark_probe["users"]["ELITE"][0]
    before, saved = shark_probe["quota_count"](user_id), len(snapshots(shark_probe))
    observed = _observe_page_builders(shark_probe["a"], monkeypatch)

    page = client.get(path, base_url="http://127.0.0.1", query_string={
        "q": "pick", "pick": shark_probe["published_pick"],
    })
    assert page.status_code == 200
    _assert_closed_timing(page, shark_probe["a"])
    html = page.get_data(as_text=True)
    form = Form(); form.feed(html)
    assert form.fields["pick_id"] == shark_probe["published_pick"]
    assert form.fields["match_id"] == shark_probe["published_match"]
    assert form.fields["csrf_token"]
    assert shark_probe["published_canary"] in html
    assert shark_probe["draft_canary"] not in html
    assert shark_probe["quota_count"](user_id) == before
    assert len(snapshots(shark_probe)) == saved
    _assert_page_reuses_compact_values(observed, 1)
    assistant = observed["render"][-1]["data"]["shark_assistant"]
    assert set(assistant) == {
        "context", "answer", "openai_configured", "fallback_mode",
        "execution_source", "generation_enabled", "external_verification",
    }
    assert assistant["execution_source"] == "LOCAL" and assistant["generation_enabled"] is False
    assert assistant["context"]["pick"]["odds"] == 1.8
    assert "raw_json" not in assistant["context"]["pick"]
    for marker in ('data-v933-template="shark"', 'data-shark-question-entry="existing-answer-v1"',
                   'data-shark-safe-mode="local-response"', 'data-sports-snapshot='):
        assert marker in html

    denied = client.post(path, base_url="http://127.0.0.1", data={
        **form.fields, "q": "Explica el pronóstico", "csrf_token": "invalid-owned-probe-token",
    })
    assert denied.status_code == 403
    assert shark_probe["quota_count"](user_id) == before
    assert len(snapshots(shark_probe)) == saved
    _assert_page_reuses_compact_values(observed, 1)

    submitted = client.post(path, base_url="http://127.0.0.1", data={
        **form.fields, "q": "Explica el pronóstico",
    })
    assert submitted.status_code == 200, submitted.get_data(as_text=True)
    _assert_closed_timing(submitted, shark_probe["a"])
    assert shark_probe["published_canary"] in submitted.get_data(as_text=True)
    assert shark_probe["quota_count"](user_id) == before + 1
    assert len(snapshots(shark_probe)) == saved + 1
    context = snapshots(shark_probe)[-1]
    assert context["match"]["id"] == shark_probe["published_match"]
    assert context["pick"]["id"] == shark_probe["published_pick"]
    posted_context = observed["render"][-1]["data"]["shark_assistant"]["context"]
    assert posted_context["pick"]["odds"] == 1.8
    if not context.get("truncated"):
        assert context["pick"]["odds"] == 1.8
    _assert_page_reuses_compact_values(observed, 2)

    question = "Mi pregunta <segura> & conservada"
    rejected = client.post(path, base_url="http://127.0.0.1", data={
        **form.fields, "q": question, "match_id": shark_probe["draft_match"],
    })
    assert rejected.status_code == 400
    _assert_closed_timing(rejected, shark_probe["a"])
    recovered = Form(); recovered.feed(rejected.get_data(as_text=True))
    assert recovered.question == question
    assert "match_id" not in recovered.fields and "pick_id" not in recovered.fields
    assert "No se ha descontado" in rejected.get_data(as_text=True)
    assert shark_probe["quota_count"](user_id) == before + 1
    assert len(snapshots(shark_probe)) == saved + 1
    _assert_page_reuses_compact_values(observed, 3)


def test_empty_public_page_omits_only_unrendered_assistant_work(prepared_probe, monkeypatch, tmp_path):
    """Same real App/cohort/clock: render consumption and actual server work."""
    p=prepared_probe; a=p['a']; now=datetime.now(timezone.utc)
    native=datetime
    class ClockMeta(type):
        def __instancecheck__(cls,value):return isinstance(value,native)
    class EvaluationClock(native,metaclass=ClockMeta):
        @classmethod
        def now(cls,tz=None):return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(a,'datetime',EvaluationClock)
    monkeypatch.setattr(a,'now_iso',lambda:now.isoformat())
    # Native, internally consistent own observations; no transport or producer.
    with closing(sqlite3.connect(p['path'])) as conn,conn:
        conn.row_factory=sqlite3.Row
        base=dict(conn.execute("SELECT * FROM matches WHERE id='af-99990002'").fetchone())
        for i in range(800):
            fid=98800000+i; state='NS' if i<750 else '2H'
            kickoff=now+timedelta(hours=3) if state=='NS' else now-timedelta(minutes=55)
            seen=now-timedelta(hours=2) if i>=775 else now
            local=kickoff.astimezone(a.MADRID_TZ)
            row={**base,'id':'af-'+str(fid),'external_id':str(fid),
                 'home_team':'Owned Norte '+str(i),'away_team':'Owned Sur '+str(i),
                 'home_team_id':str(880000+i*2),'away_team_id':str(880001+i*2),
                 'match_date':local.date().isoformat(),'kickoff_iso':kickoff.isoformat(),
                 'kickoff_time':local.strftime('%H:%M'),'status':state,
                 'minute':'55' if state=='2H' else '', 'score':'0-0' if state=='2H' else '',
                 'home_score':0 if state=='2H' else None,'away_score':0 if state=='2H' else None,
                 'updated_at':seen.isoformat(),'last_synced_at':seen.isoformat()}
            row['raw_json']=json.dumps({'fixture':{'id':fid,'date':kickoff.isoformat(),
                'status':{'short':state,'elapsed':55 if state=='2H' else None}},
                'league':{'id':140,'name':'LaLiga','country':'Spain','season':local.year},
                'teams':{'home':{'id':int(row['home_team_id']),'name':row['home_team']},
                         'away':{'id':int(row['away_team_id']),'name':row['away_team']}},
                'goals':{'home':0,'away':0},'qa_origin':'OWNED_SYNTHETIC'})
            conn.execute('INSERT INTO matches('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))
    a.invalidate_v934_realtime_cache()
    from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot
    events={'collector':0,'metrics':0,'permissions':0,'subjects':set()}
    for symbol,key in (('_v998_shark_collections','collector'),('build_sports_metrics_contract','metrics'),
                       ('_v999_snapshot_pick_permissions','permissions')):
        original=getattr(a,symbol)
        def observe(*args,_original=original,_key=key,**kwargs):
            events[_key]+=1; return _original(*args,**kwargs)
        monkeypatch.setattr(a,symbol,observe)
    check=PreparedFixtureSnapshot._checked_identity
    def checked(self,row):
        events['subjects'].add(str(row.get('id') or ''));return check(self,row)
    monkeypatch.setattr(PreparedFixtureSnapshot,'_checked_identity',checked)
    client=a.app.test_client(); observations=[]
    compact={'selection':{'match_id':'','pick_id':''},'data_state':{}}
    before=business_state(p['path'])
    def read(label):
        events.update(collector=0,metrics=0,permissions=0,subjects=set())
        with capture(a) as contexts:
            started=time.perf_counter(); response=client.get('/shark',base_url='http://127.0.0.1')
            elapsed=time.perf_counter()-started
        assert response.status_code==200
        data=contexts[-1]
        assert not data['v925_picks']['picks'] and not data['shark_question_active']
        observations.append({'label':label,'seconds':elapsed,'server_timing':response.headers.get('Server-Timing'),
            'collector':events['collector'],'metrics':events['metrics'],'permissions':events['permissions'],
            'checked_subjects':len(events['subjects'])})
        return response.get_data(),data
    # This control forces the unchanged complete builder, never a fake summary,
    # user, permission or identity result. Hashes/fields of real rows stay intact.
    with monkeypatch.context() as control:
        control.setattr(a,'_shark_empty_public_entry',lambda *args,**kwargs:False,raising=False)
        full,full_data=read('full_first')
        reference,_=read('full_repeat')
        render=a.render_template
        def render_consumption(template,*args,**kwargs):
            if template=='shark.html':
                assistant=kwargs['data']['shark_assistant']
                assistant['context']=deepcopy(compact)
                assistant['answer']={'answer':'','focus':'summary','context':assistant['context']}
            return render(template,*args,**kwargs)
        control.setattr(a,'render_template',render_consumption)
        elided,_=read('full_work_render_consumption_control')
    current,current_data=read('current_first')
    repeat,_=read('current_repeat')
    assert full==reference==elided==current==repeat
    assert observations[1]['collector']==1
    assert {row['permissions'] for row in observations}=={observations[1]['permissions']}
    assert all(row['checked_subjects']>=800 for row in observations)
    assert business_state(p['path'])==before
    (tmp_path/'empty-public-server-cost.json').write_text(json.dumps({
        'scope':'OWNED actual App only; 800 extra observations; fixed evaluation clock; elapsed real; no profiler',
        'same_HTML':True,'same_business_state':True,'observations':observations},indent=2),encoding='utf-8')
    assert observations[-1]['collector']==observations[-2]['collector']==0,observations
    assert current_data['shark_assistant']['context']==compact
    assert observations[-1]['metrics']==observations[1]['metrics']-1


@pytest.mark.parametrize("principal,mode", [
    ("ANONYMOUS", "alias"), ("FREE", "ordinary"),
    ("PRO", "ordinary"), ("ELITE", "ordinary"),
    ("ANONYMOUS", "match"), ("ANONYMOUS", "denied_pick"), ("ANONYMOUS", "quick"),
    ("ANONYMOUS", "legacy"), ("ANONYMOUS", "post"),
    ("ANONYMOUS", "locked"),
])
def test_empty_public_elision_preserves_full_consumers_and_unknown_reads(
    prepared_probe, monkeypatch, principal, mode,
):
    p = prepared_probe; a = p["a"]
    client = a.app.test_client() if principal == "ANONYMOUS" else p["login"](principal)[0]
    decisions = []
    original = a._shark_empty_public_entry
    def observe(*args):
        value = original(*args); decisions.append(value); return value
    monkeypatch.setattr(a, "_shark_empty_public_entry", observe)
    if mode == "locked":
        # Keep the actual fallback/issue writers, but confine the fault's
        # diagnostic file to this fixture, as the existing locked-read tests do.
        for name in ("v931_record_client_route_issue", "v932_record_authenticated_issue"):
            writer = getattr(a, name)
            def owned_writer(*args, _writer=writer, **kwargs):
                with monkeypatch.context() as owned:
                    owned.setattr(a, "BASE_DIR", p["path"].parent)
                    return _writer(*args, **kwargs)
            monkeypatch.setattr(a, name, owned_writer)
    # Obtain the real middleware's CSRF token; never bypass authentication or
    # session revocation, source preparation, selection, quota or permissions.
    first = client.get("/shark", base_url="http://127.0.0.1")
    assert first.status_code == 200
    form = Form(); form.feed(first.get_data(as_text=True))
    assert form.fields["csrf_token"]
    decisions.clear()
    before = business_state(p["path"])
    kwargs = {"query_string": {"_shark_empty_public_entry": "true"}}
    if mode == "match": kwargs["query_string"]["match_id"] = "af-99990002"
    if mode == "denied_pick": kwargs["query_string"]["pick_id"] = p["published_pick"]
    if mode == "quick": kwargs["query_string"]["q"] = "directo"
    if mode == "legacy": kwargs["query_string"]["q"] = "Pregunta libre ignorada por GET"
    if mode == "locked":
        kwargs["environ_overrides"] = {"nemesis.v932.database_locked": True}
    path = "/shark-ai" if mode == "alias" else "/shark"
    with capture(a) as contexts:
        if mode == "post":
            response = client.post(path, base_url="http://127.0.0.1",
                data={"q": "directo", "csrf_token": form.fields["csrf_token"]}, **kwargs)
        else:
            response = client.get(path, base_url="http://127.0.0.1", **kwargs)
    assert response.status_code == 200
    assert decisions == [mode == "alias"]
    assistant = contexts[-1]["shark_assistant"]
    context = assistant["context"]
    if mode == "alias":
        assert context == {"selection": {"match_id": "", "pick_id": ""}, "data_state": {}}
    elif mode == "locked":
        assert context == {"data_state": {}}
        assert contexts[-1]["sports_metrics"]["scope"] == "unprepared_observations"
        issues = json.loads((p["path"].parent / "data/runtime/sentinel_client_route_issues.json").read_text(encoding="utf-8"))
        assert any(row["route"] == "/shark" and row["count"] >= 1 for row in issues["issues"])
    else:
        assert "collections" in context and "briefing" in context
        if mode == "match": assert context["match"]["id"] == "af-99990002"
        if mode in {"quick", "post"}: assert assistant["answer"]["focus"] == "membership"
    assert assistant["execution_source"] == "LOCAL" and assistant["generation_enabled"] is False
    assert p["draft_canary"] not in response.get_data(as_text=True)
    if principal != "ELITE": assert p["published_canary"] not in response.get_data(as_text=True)
    assert business_state(p["path"]) == before
