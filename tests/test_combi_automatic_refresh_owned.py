"""Owned automatic catalogue journey, real odds runner and local Flask reader."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

import pytest
from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from blueprints.client_combis import create_client_combi_blueprint
from engines import api_football_odds_engine as odds, client_combi_store as client_store
from test_api_football_odds_refresh import store, ENV, payload
from test_odds_identity_candidate_bound import native_client_fixture

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 10, 24, 21, 59, 50, tzinfo=timezone.utc)  # Madrid23:59:50, before DST change.


@pytest.fixture
def automatic_cohort(store, monkeypatch):
    native_client_fixture(store)
    clock = {"now": T0}
    monkeypatch.setattr(odds, "_now", lambda: clock["now"])
    for name in ('read_center','make_preview','save_draft'):
        original = getattr(client_store,name)
        monkeypatch.setattr(client_store,name,
            lambda *a,_f=original,**k: _f(*a,**{**k,'now':clock['now']}))
    with sqlite3.connect(store) as conn:
        conn.row_factory = sqlite3.Row
        first = dict(conn.execute("SELECT * FROM matches WHERE id='af-501'").fetchone())
        for fixture, kickoff in [(501, T0 + timedelta(seconds=15)), (502, T0 + timedelta(hours=8))]:
            row = dict(first, id="af-" + str(fixture), external_id=str(fixture),
                home_team="Owned home " + str(fixture), away_team="Owned away " + str(fixture),
                home_team_id=str(fixture * 2), away_team_id=str(fixture * 2 + 1),
                match_date=kickoff.date().isoformat(), kickoff_iso=kickoff.isoformat())
            row["raw_json"] = json.dumps({"fixture": {"id":fixture,"date":kickoff.isoformat(),"status":{"short":"NS"}},
                "league":{"id":99,"name":"LaLiga QA","country":"Spain","season":2026},
                "teams":{"home":{"id":fixture * 2,"name":row["home_team"]},
                         "away":{"id":fixture * 2 + 1,"name":row["away_team"]}}})
            conn.execute("INSERT OR REPLACE INTO matches (" + ",".join(row) + ") VALUES (" + ",".join("?" for _ in row) + ")", list(row.values()))
    calls = []

    def transport(endpoint, params, timeout):
        calls.append((endpoint, params, timeout))
        value = payload(int(params["fixture"]), update=(clock["now"] - timedelta(minutes=2)).isoformat())
        value['response'][0]['bookmakers'][0]['bets'][0]['values'][0]['odd'] = clock.get('home_price','2.10')
        value["response"][0]["bookmakers"][0]["bets"].append({"name":"Double Chance", "values":[
            {"value":"Home/Draw","odd":"1.30"}, {"value":"Draw/Away","odd":"1.90"}, {"value":"Home/Away","odd":"1.25"}]})
        return value

    receipt = odds.refresh_api_football_odds_if_due(store, env=ENV, transport=transport)
    assert receipt["external_calls"] == 2 and receipt["snapshots_inserted"] == 4
    assert {call[1]["fixture"] for call in calls} == {"501", "502"}
    app = Flask(__name__)
    app.secret_key = "owned-automatic-combi-test-only"
    app.testing = True
    app.jinja_loader = ChoiceLoader([DictLoader({"base.html":"{% block content %}{% endblock %}",
        "components/v933_ui.html":"{% macro page_header(a,b,c) %}<h1>{{a}}</h1>{% endmacro %}{% macro empty_state(a,b) %}{{a}}{% endmacro %}"}), FileSystemLoader(ROOT / "templates")])
    from engines.madrid_time_engine import format_madrid_sync_label
    app.jinja_env.filters["madrid_datetime_label"] = format_madrid_sync_label
    from engines.security_engine import generate_csrf_token
    app.jinja_env.globals["csrf_token"] = lambda: generate_csrf_token(session)
    app.register_blueprint(create_client_combi_blueprint(store, lambda: {"id":session.get("user_id")} if session.get("user_id") else None))
    client = app.test_client()
    with client.session_transaction() as state:
        state["user_id"] = "client"
    return {"client":client,"path":store,"clock":clock,"calls":calls,"transport":transport}


def test_scheduled_odds_reach_the_same_local_catalogue_refresh_reader(automatic_cohort):
    p = automatic_cohort
    response = p["client"].get("/api/client/combinadas?view=catalogue&date_mode=today")
    assert response.status_code == 200 and response.json["external_calls"] == 0
    catalogue = response.json["catalogue"]
    assert catalogue["day"] == "2026-10-24" and catalogue["date_mode"] == "today"
    assert catalogue["total"] == 0  # Both kickoffs belong to Madrid25Oct, not UTC24Oct.
    assert len(p["calls"]) == 2  # A browser GET never obtains another quote.


def test_actual_review_form_uses_the_owned_clock_and_rejects_started_original(automatic_cohort):
    from engines.security_engine import generate_csrf_token
    p=automatic_cohort
    center=client_store.read_center(p['path'],'client',catalogue_filters={})
    ids=[m['groups'][0]['choices'][0]['id'] for m in center['catalogue']['matches']]
    with p['client'].session_transaction() as state:
        token=generate_csrf_token(state)
    data={'pick_ids':ids,'stake':'3.21','csrf_token':token}
    ready=p['client'].post('/combinadas',data=data)
    assert ready.status_code==200 and b'id="combi-preview"' in ready.data
    p['clock']['now']=T0+timedelta(seconds=30)
    expired=p['client'].post('/combinadas',data=data)
    assert expired.status_code==409 and b'id="combi-preview"' not in expired.data
    assert len(p['calls'])==2


def read(p, query='', selected=()):
    return p['client'].get('/api/client/combinadas?view=catalogue' + query,
        headers={'X-Combi-Selections':json.dumps(list(selected))})


def test_midnight_and_started_fixture_recompute_without_rewriting_saved_draft(automatic_cohort):
    p = automatic_cohort
    center = client_store.read_center(p['path'],'client',catalogue_filters={},now=T0)
    ids = [m['groups'][0]['choices'][0]['id'] for m in center['catalogue']['matches']]
    assert len(ids) == 2
    values = {'pick_ids':ids,'stake':'0.10'}
    preview = client_store.make_preview(p['path'],'client',values,now=T0)
    saved = client_store.save_draft(p['path'],'client',dict(values,
        revision=preview['revision'],request_id='a'*32),now=T0)
    with sqlite3.connect(p['path']) as conn:
        original = conn.execute('SELECT payload_json FROM client_combi_drafts').fetchone()[0]
    p['clock']['now'] = T0 + timedelta(seconds=30)
    with sqlite3.connect(p['path']) as conn:
        row = conn.execute("SELECT raw_json FROM matches WHERE id='af-501'").fetchone()[0]
        raw = json.loads(row); raw['fixture']['status']['short'] = '1H'
        conn.execute("UPDATE matches SET status='1H',raw_json=? WHERE id='af-501'", (json.dumps(raw),))
    response = read(p,'&date_mode=today',ids)
    assert response.status_code == 200 and response.json['catalogue']['day'] == '2026-10-25'
    assert response.json['catalogue']['total'] == 1
    assert 'Owned home 502' in response.json['html']
    assert response.json['selections'][ids[0]]['eligible'] is False
    assert response.json['selections'][ids[1]]['eligible'] is True
    from engines.combi_advisor_engine import CombiError
    with pytest.raises(CombiError):
        client_store.save_draft(p['path'],'client',dict(values,
            revision=preview['revision'],request_id='b'*32),now=p['clock']['now'])
    with sqlite3.connect(p['path']) as conn:
        assert conn.execute('SELECT payload_json FROM client_combi_drafts').fetchall() == [(original,)]
    assert saved and len(p['calls']) == 2


@pytest.mark.parametrize('day', ['2026-10-24','2026-10-25'])
def test_explicit_date_remains_fixed_over_madrid_midnight(automatic_cohort,day):
    p = automatic_cohort
    for now in (T0,T0 + timedelta(seconds=30)):
        p['clock']['now'] = now
        result = read(p,'&date_mode=today&day=' + day)
        assert result.status_code == 200
        assert result.json['catalogue']['date_mode'] == 'explicit'
        assert result.json['catalogue']['day'] == day


def test_natural_due_runner_renews_a_price_without_get_acquisition(automatic_cohort):
    p = automatic_cohort
    before = read(p).json
    center = client_store.read_center(p['path'],'client',catalogue_filters={},now=T0)
    leg = center['catalogue']['matches'][1]['groups'][0]['choices'][0]
    with sqlite3.connect(p['path']) as conn:
        due = conn.execute('SELECT next_due_at FROM '+odds.STATE_TABLE+' WHERE fixture_id=?',('502',)).fetchone()[0]
    p['clock'].update(now=datetime.fromisoformat(due.replace('Z','+00:00')),home_price='2.70')
    receipt = odds.refresh_api_football_odds_if_due(p['path'],env=ENV,transport=p['transport'])
    assert receipt['external_calls'] == 1 and p['calls'][-1][1] == {'fixture':'502'}
    updated = read(p,selected=[leg['id']])
    assert updated.status_code == 200 and updated.json['external_calls'] == 0
    assert '2.7' in updated.json['html'] and '2.7' not in before['html']
    assert updated.json['selections'][leg['id']]['eligible'] is True
    from engines.combi_refresh_contract import evidence
    assert updated.json['selections'][leg['id']]['evidence'] != evidence(leg)
    assert len(p['calls']) == 3


def test_expired_price_is_blocked_by_local_reader_with_original_clock(automatic_cohort,monkeypatch):
    p = automatic_cohort
    monkeypatch.setenv('API_FOOTBALL_ODDS_FRESH_SECONDS','900')
    p['clock']['now'] = T0 + timedelta(minutes=14)
    response = read(p)
    assert response.status_code == 200
    from html.parser import HTMLParser
    class Inputs(HTMLParser):
        def __init__(self): super().__init__(); self.choices=[]
        def handle_starttag(self,tag,attrs):
            data=dict(attrs)
            if tag=='input' and 'data-market-choice' in data:self.choices.append(data)
    parser=Inputs();parser.feed(response.json['html'])
    assert parser.choices and all('disabled' in node for node in parser.choices)
    assert (T0-timedelta(minutes=2)).isoformat() in response.json['html']
    assert len(p['calls']) == 2


@pytest.mark.parametrize('value', ['null','{}','[true]','["x","x"]',json.dumps(['x']*16),'x'*4097])
def test_refresh_rejects_malformed_selection_before_read(automatic_cohort,monkeypatch,value):
    p = automatic_cohort
    monkeypatch.setattr(client_store,'read_center',lambda *a,**k:pytest.fail('invalid selection reached read'))
    response = p['client'].get('/api/client/combinadas?view=catalogue',headers={'X-Combi-Selections':value})
    assert response.status_code == 400 and response.json['error'] == 'INVALID_SELECTION'


def test_refresh_preserves_auth_plan_and_invalid_filter_errors(automatic_cohort):
    p = automatic_cohort
    response = read(p,'&day=2026-99-99')
    assert response.status_code == 400 and response.json['error'] == 'INVALID_DATE'
    with sqlite3.connect(p['path']) as conn:
        conn.execute("UPDATE users SET membership='FREE',role='FREE' WHERE id='client'")
    denied = read(p)
    assert denied.status_code == 403 and 'html' not in denied.json
    with p['client'].session_transaction() as state:
        state.clear()
    assert read(p).status_code == 401


def test_actual_app_refresh_uses_real_session_and_existing_local_snapshot(
        app_module,automatic_cohort,monkeypatch):
    a,p=app_module,automatic_cohort
    assert a.local_safe_mode_enabled()
    assert Path(a.DB_PATH).resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    client=a.app.test_client()
    assert client.get('/combinadas').status_code==200
    user='owned-refresh-client'
    with sqlite3.connect(p['path']) as source, sqlite3.connect(a.DB_PATH) as destination:
        source.row_factory=sqlite3.Row
        destination.execute('INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES(?,?,?,?,?,?)',
            (user,user+'@example.invalid','unused-owned-session','ELITE','ELITE',T0.isoformat()))
        for table in ('matches','odds_snapshots'):
            allowed={r[1] for r in destination.execute('PRAGMA table_info('+table+')')}
            for record in source.execute('SELECT * FROM '+table):
                row={k:v for k,v in dict(record).items() if k in allowed}
                destination.execute('INSERT INTO '+table+' ('+','.join(row)+') VALUES ('+','.join('?' for _ in row)+')',list(row.values()))
    try:
        with client.session_transaction() as state:
            state.update(user_id=user,user_role='ELITE',membership='ELITE',user_membership='ELITE')
        def forbidden(*args,**kwargs):pytest.fail('GET attempted acquisition')
        monkeypatch.setattr(odds,'refresh_api_football_odds_if_due',forbidden)
        monkeypatch.setattr(a,'run_sports_sync_cycle',forbidden)
        result=client.get('/api/client/combinadas?view=catalogue&q=Owned')
        assert result.status_code==200 and result.json['external_calls']==0
        assert result.json['contract']=='COMBI-CATALOGUE-REFRESH-V1'
        assert result.json['catalogue']['total']==2
        assert 'data-combi-valid-until="2026-' in result.json['html']
        assert len(p['calls'])==2
    finally:
        with sqlite3.connect(a.DB_PATH) as conn:
            conn.execute("DELETE FROM odds_snapshots WHERE match_id IN ('af-501','af-502')")
            conn.execute("DELETE FROM matches WHERE id IN ('af-501','af-502')")
            conn.execute('DELETE FROM users WHERE id=?',(user,))


@pytest.mark.parametrize('instant', ['2026-10-25T00:59:50+00:00','2026-10-25T01:00:20+00:00',
                                   '2026-03-29T00:59:50+00:00','2026-03-29T01:00:20+00:00'])
def test_today_uses_madrid_date_at_both_dst_transitions(automatic_cohort,instant):
    p=automatic_cohort;p['clock']['now']=datetime.fromisoformat(instant)
    response=read(p,'&date_mode=today')
    assert response.status_code==200
    assert response.json['catalogue']['day']==instant[:10]


def test_display_expiry_is_a_veto_and_does_not_change_preview_revision(automatic_cohort,monkeypatch):
    from copy import deepcopy
    from engines.combi_refresh_contract import evidence,valid_until
    p=automatic_cohort
    center=client_store.read_center(p['path'],'client',catalogue_filters={},now=T0)
    legs=[m['groups'][0]['choices'][0] for m in center['catalogue']['matches']]
    before=deepcopy(legs)
    from engines.combi_advisor_engine import preview
    original=preview(legs,'0.10',user={'membership':'PRO'},now=T0)
    assert valid_until(legs[0])==(T0+timedelta(seconds=15)).isoformat()
    for leg in legs:assert len(evidence(leg))==64
    assert legs==before and preview(legs,'0.10',user={'membership':'PRO'},now=T0)['revision']==original['revision']
    monkeypatch.setenv('API_FOOTBALL_ODDS_FRESH_SECONDS','900')
    assert valid_until(legs[1])==(T0+timedelta(seconds=781)).isoformat()
    assert valid_until(dict(legs[1],eligible=False))==''
    assert valid_until(dict(legs[1],observed_at='2026-10-24T21:59:50'))==''


def test_refresh_rejects_oversize_fragment_with_no_partial_html(automatic_cohort,monkeypatch):
    from blueprints import client_combis
    monkeypatch.setattr(client_combis,'render_template',lambda *a,**k:'x'*1000001)
    response=read(automatic_cohort)
    assert response.status_code==503 and response.json['error']=='CATALOGUE_VIEW_LIMIT'
    assert 'html' not in response.json and response.json['external_calls']==0


def test_refresh_response_is_private_and_does_not_replace_classic_collection(automatic_cohort):
    p=automatic_cohort
    response=read(p)
    assert response.headers['Cache-Control']=='private, no-store' and 'Cookie' in response.headers['Vary']
    classic=p['client'].get('/api/client/combinadas')
    assert classic.status_code==200 and 'html' not in classic.json and 'catalogue' not in classic.json


def test_persisted_closure_reaches_refresh_without_reopening_either_market(automatic_cohort):
    p=automatic_cohort
    center=client_store.read_center(p['path'],'client',catalogue_filters={},now=T0)
    legs=[leg for match in center['catalogue']['matches'] if match['id']=='af-502'
          for group in match['groups'] for leg in group['choices']]
    assert len(legs)==6 and all(leg['eligible'] for leg in legs)
    p['clock']['now']=T0+timedelta(minutes=1)
    stamp=p['clock']['now'].isoformat()
    with sqlite3.connect(p['path']) as conn:
        conn.row_factory=sqlite3.Row
        for record in list(conn.execute("SELECT * FROM odds_snapshots WHERE match_id='af-502'")):
            row=dict(record)
            previous=json.loads(row['payload_json'])
            body={'market_closed':True,'odds_updated_at':stamp,'market':row['market']}
            if row['market']=='double_chance':body['prices']=previous['prices']
            row.update(id='closed-'+row['id'],created_at=stamp,payload_json=json.dumps(body))
            conn.execute('INSERT INTO odds_snapshots ('+','.join(row)+') VALUES ('+','.join('?' for _ in row)+')',list(row.values()))
    response=read(p,selected=[legs[0]['id'],legs[3]['id']])
    assert response.status_code==200
    assert all(state['eligible'] is False for state in response.json['selections'].values())
    assert response.json['selections'] and 'Cuotas no utilizables ahora' in response.json['html']
    assert len(p['calls'])==2
def test_actual_app_delivers_new_combi_script_instead_of_immutable_old_url(app_module):
    from html.parser import HTMLParser
    from urllib.parse import urlsplit, parse_qs
    import hashlib
    class Scripts(HTMLParser):
        def __init__(self):super().__init__();self.urls=[]
        def handle_starttag(self,tag,attrs):
            if tag=='script':
                src=dict(attrs).get('src','')
                if urlsplit(src).path=='/static/combinadas.js':self.urls.append(src)
    client=app_module.app.test_client()
    page=client.get('/combinadas');assert page.status_code==200
    parser=Scripts();parser.feed(page.get_data(as_text=True))
    assert len(parser.urls)==1
    url=parser.urls[0]
    assert parse_qs(urlsplit(url).query).get('v') not in (None,['automatic-catalogue-1']), 'old script URL is immutable for one year'
    script=client.get(url);assert script.status_code==200
    assert 'immutable' in script.headers.get('Cache-Control','')
    expected=Path(app_module.app.static_folder)/'combinadas.js'
    assert hashlib.sha256(script.data).digest()==hashlib.sha256(expected.read_bytes()).digest()
