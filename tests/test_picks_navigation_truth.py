"""Actual owned Picks navigation; real reader, authorization, routes and templates."""
import json
import mimetypes
import re
import secrets
import sqlite3
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from werkzeug.security import generate_password_hash

from test_shark_featured_pick_boundary import featured_probe, _client
from test_shark_selected_pick_boundary import shark_probe
from test_app_navigation_browser import browser

_loaded = sys.modules.get("app")
_OWNED = bool(_loaded is not None and _loaded.local_safe_mode_enabled())
pytestmark = pytest.mark.skipif(not _OWNED, reason="Requires original isolated LOCAL SAFE supervisor")
ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://picks-navigation.invalid"


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []
        self.fake_panels = 0
    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "a":
            self.hrefs.append(values.get("href", ""))
        if "v933-filter-panel" in values.get("class", "").split():
            self.fake_panels += 1


def get_page(probe, client, path="/picks"):
    response = client.get(path, base_url="http://127.0.0.1")
    return response, response.get_data(as_text=True)


def ids(body):
    return re.findall(r'data-v934-pick-id="([^"]+)"', body)


def assert_honest_navigation(body):
    links = Links()
    links.feed(body)
    assert links.fake_panels == 0
    assert not [href for href in links.hrefs if href.startswith(("/picks?filter=", "/picks?filtro="))]
    for href in ("/picks", "/historico", "/combinadas", "/combinadas#combinadas-guardadas"):
        assert href in links.hrefs
    assert "+18" in body


@pytest.mark.parametrize("query", ["filter=closed", "filtro=closed"])
def test_closed_legacy_link_reaches_history_instead_of_active_cards(featured_probe, query):
    p = featured_probe
    client = _client(p, "ELITE")
    baseline, html = get_page(p, client)
    assert baseline.status_code == 200 and p["published_canary"] in html
    response, body = get_page(p, client, "/picks?" + query)
    assert response.status_code == 302
    assert response.headers["Location"] == "/historico"
    history, history_body = get_page(p, client, response.headers["Location"])
    assert history.status_code == 200 and "track-record" in history_body
    assert p["draft_canary"] not in history_body
    assert p["draft_canary"] not in body


def test_current_populated_page_offers_only_working_navigation(featured_probe):
    p = featured_probe
    response, body = get_page(p, _client(p, "ELITE"))
    assert response.status_code == 200 and p["published_canary"] in body
    assert ids(body) == [p["published_pick"]]
    assert_honest_navigation(body)
    assert "Otros pronósticos vigentes" in body
    assert p["draft_canary"] not in body


@pytest.mark.parametrize("query", [
    "filter=featured", "filter=active", "filter=conservative", "filter=value", "filter=blocked",
    "filtro=conservative", "filter=https://outside.invalid", "filtro=active&filter=closed",
])
def test_legacy_current_urls_keep_same_authorized_collection_without_fake_filter(featured_probe, query):
    p = featured_probe
    client = _client(p, "ELITE")
    baseline, original = get_page(p, client)
    response, body = get_page(p, client, "/picks?" + query)
    assert baseline.status_code == response.status_code == 200
    assert ids(body) == ids(original) == [p["published_pick"]]
    assert p["published_canary"] in body and p["draft_canary"] not in body
    assert_honest_navigation(body)


def owned_admin(p):
    ident = "qa-picks-admin-" + secrets.token_hex(5)
    password = secrets.token_urlsafe(30)
    with sqlite3.connect(p["path"]) as conn:
        conn.execute("""INSERT INTO users
            (id,name,username,email,password_hash,role,membership,membership_source,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (ident, "Owned QA admin", ident, ident+"@example.invalid",
             generate_password_hash(password), "ADMIN", "ADMIN", "admin_manual", "2026-01-01T00:00:00Z"))
    client = p["a"].app.test_client()
    assert client.get("/admin-login", base_url="http://127.0.0.1").status_code == 200
    with client.session_transaction(base_url="http://127.0.0.1") as session:
        token = session["csrf_token"]
    result = client.post("/admin-login", base_url="http://127.0.0.1",
                         data={"login":ident, "password":password, "csrf_token":token})
    assert result.status_code in (302,303)
    with client.session_transaction(base_url="http://127.0.0.1") as session:
        assert session.get("user_id") == ident and session.get("auth_session_id")
    return client


@pytest.mark.parametrize("plan", ["ANONYMOUS", "FREE", "PRO", "ELITE", "ADMIN"])
@pytest.mark.parametrize("required", ["PRO", "ELITE"])
def test_real_roles_and_private_draft_are_preserved(featured_probe, plan, required):
    p = featured_probe
    with sqlite3.connect(p["path"]) as conn:
        conn.execute("UPDATE picks SET membership_required=? WHERE id=?", (required,p["published_pick"]))
    client = owned_admin(p) if plan == "ADMIN" else _client(p,plan)
    response, body = get_page(p, client, "/picks?filter=value")
    assert response.status_code == 200
    allowed = plan in ("ELITE","ADMIN") or (plan == "PRO" and required == "PRO")
    assert (p["published_canary"] in body) is allowed
    assert (p["published_pick"] in ids(body)) is allowed
    assert p["draft_canary"] not in body and p["draft_pick"] not in ids(body)
    assert_honest_navigation(body)


def test_empty_page_and_legacy_closed_redirect_do_not_expand_advice(featured_probe):
    p = featured_probe
    with sqlite3.connect(p["path"]) as conn:
        conn.execute("UPDATE picks SET status='draft' WHERE id=?", (p["published_pick"],))
    client = _client(p,"ELITE")
    response, body = get_page(p, client)
    assert response.status_code == 200 and not ids(body)
    assert "No hay pronósticos SHARK disponibles en esta vista" in body
    assert p["published_canary"] not in body
    assert_honest_navigation(body)


def test_closed_redirect_does_not_load_active_pick_collection(featured_probe,monkeypatch):
    p = featured_probe
    called = []
    actual = p["a"].v932_safe_dashboard_data
    def observed(*args,**kwargs):
        called.append(1)
        return actual(*args,**kwargs)
    monkeypatch.setattr(p["a"],"v932_safe_dashboard_data",observed)
    response, _ = get_page(p,_client(p,"ELITE"),"/picks?filtro=%20CLOSED%20")
    assert response.status_code == 302 and response.headers["Location"] == "/historico"
    assert called == []


def navigation_html(html):
    html = re.sub(r"<script\b([^>]*)>.*?</script>",
                  lambda m:m.group(0) if "application/json" in m[1] or any(
                      s in m[1] for s in ("ui-localization.js","v930-icons.js")) else "",
                  html,flags=re.S|re.I)
    return html


@pytest.mark.parametrize("width", [320,360,390,768,1440])
@pytest.mark.parametrize("javascript", [False,True])
def test_actual_page_keyboard_history_and_layout_at_all_widths(featured_probe,browser,width,javascript,tmp_path):
    p = featured_probe
    client = _client(p,"ELITE")
    response, html = get_page(p,client)
    assert response.status_code == 200 and p["published_canary"] in html
    # Keep navigation independent of unrelated polling, PWA and telemetry.
    # Full actual HTML, CSS, icon/localization scripts remain; scripts under this
    # unchanged navigation are not needed to activate its native anchors.
    html = navigation_html(html)
    context=browser.new_context(viewport={"width":width,"height":1000},java_script_enabled=javascript,
                                reduced_motion="reduce",locale="es-ES",timezone_id="Europe/Madrid",
                                service_workers="block")
    errors=[]; blocked=[]
    def serve(route):
        url=urlsplit(route.request.url)
        if url.netloc != "picks-navigation.invalid" or route.request.method!="GET":
            blocked.append((route.request.method,url.netloc,url.path));route.abort();return
        if url.path=="/picks":
            route.fulfill(status=200,content_type="text/html; charset=utf-8",body=html);return
        if url.path=="/historico":
            result, text=get_page(p,client,"/historico")
            assert result.status_code==200
            route.fulfill(status=200,content_type="text/html; charset=utf-8",body=navigation_html(text));return
        if url.path.startswith("/static/"):
            asset=(ROOT/url.path.lstrip("/")).resolve()
            if asset.is_relative_to(ROOT/"static") and asset.is_file():
                route.fulfill(status=200,content_type=mimetypes.guess_type(str(asset))[0] or "application/octet-stream",
                              body=asset.read_bytes());return
        blocked.append((route.request.method,url.netloc,url.path));route.abort()
    page=context.new_page();page.on("pageerror",lambda e:errors.append(str(e)));page.route("**/*",serve)
    try:
        page.goto(ORIGIN+"/picks",wait_until="networkidle")
        nav=page.locator("[data-picks-workspace-nav]")
        assert nav.count()==1
        assert nav.locator('[aria-current="page"]').inner_text()=="Pronósticos"
        assert page.locator(".v933-filter-panel").count()==0
        assert page.locator('a[href="/picks?filter=blocked"]').count()==0
        assert page.get_by_text("Otros pronósticos vigentes",exact=True).is_visible()
        assert page.locator("[data-v934-pick-card]").count()==1
        assert page.locator('article.v933-kpi').filter(has_text="Bloqueados").count()==1
        assert page.locator("[data-picks-workspace-nav] a").evaluate_all(
            "(items)=>items.every(el=>el.getBoundingClientRect().width>0 && el.getBoundingClientRect().height>0)")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if width in (320,1440) and not javascript:
            page.screenshot(path=str(tmp_path/("picks-"+str(width)+".png")),full_page=True)
        history=nav.get_by_role("link",name="Historial",exact=True)
        page.keyboard.press("Tab")
        reached=False
        for _ in range(100):
            if history.evaluate("(el)=>el===document.activeElement"):
                reached=True;break
            page.keyboard.press("Tab")
        assert reached,"Native keyboard tab order must reach history"
        history.press("Enter")
        page.wait_for_url(ORIGIN+"/historico")
        assert page.locator("body").inner_text()
        assert p["draft_canary"] not in page.content()
        assert not errors
        assert not [c for c in blocked if c[0]!="GET"]
    finally:
        context.close()

def test_navigation_preserves_owned_pick_and_fixture_rows(featured_probe):
    p=featured_probe
    client=_client(p,"ELITE")
    def snapshot():
        with sqlite3.connect(p["path"]) as conn:
            return {table:conn.execute("SELECT * FROM "+table+" ORDER BY id").fetchall()
                    for table in ("picks","matches")}
    before=snapshot()
    for path in ("/picks","/picks?filter=conservative","/picks?filter=blocked","/picks?filter=closed","/historico"):
        response,_=get_page(p,client,path)
        assert response.status_code in (200,302)
        assert snapshot()==before


def membership_empty_dashboard(body):
    start=body.index('<section class="ns-video-empty-dashboard ns-video-picks-empty"')
    end=body.index('<section class="v933-panel v933-pick-readiness"',start)
    return body[start:end]


class MembershipActionLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links=[];self.href=None;self.parts=[]
    def handle_starttag(self,tag,attrs):
        if tag=="a":
            self.href=dict(attrs).get("href");self.parts=[]
    def handle_data(self,data):
        if self.href is not None:self.parts.append(data)
    def handle_endtag(self,tag):
        if tag=="a" and self.href is not None:
            self.links.append((self.href," ".join("".join(self.parts).split())))
            self.href=None;self.parts=[]


@pytest.mark.parametrize("plan",["ANONYMOUS","FREE","PRO"])
def test_membership_locked_empty_state_uses_canonical_reason(featured_probe,plan):
    p=featured_probe
    response,body=get_page(p,_client(p,plan))
    assert response.status_code==200
    assert 'data-pick-readiness="membership_locked"' in body
    empty=membership_empty_dashboard(body)
    assert "Acceso a pronósticos restringido" in empty
    assert "Puedes seguir el calendario y los resultados deportivos disponibles." in empty
    assert "No hay pronósticos SHARK disponibles en esta vista" not in empty
    actions=MembershipActionLinks();actions.feed(empty)
    assert actions.links==[("/calendario","Ver calendario")]
    board=body.partition('data-v933-template="picks"')[2].partition("</main>")[0]
    links=MembershipActionLinks();links.feed(board)
    assert links.links.count(("/membresias","Ver membresías"))==0
    assert p["published_canary"] not in body and p["draft_canary"] not in body
    assert not ids(body)
    assert "+18" in body


def test_membership_ordinary_empty_remains_a_data_readiness_state(featured_probe):
    p=featured_probe
    with sqlite3.connect(p["path"]) as conn:
        conn.execute("UPDATE picks SET status='draft' WHERE id=?",(p["published_pick"],))
    response,body=get_page(p,_client(p,"ELITE"))
    assert response.status_code==200 and not ids(body)
    empty=membership_empty_dashboard(body)
    assert "No hay pronósticos SHARK disponibles en esta vista" in empty
    assert "Acceso a pronósticos restringido" not in empty
    links=MembershipActionLinks();links.feed(empty)
    assert links.links==[("/oportunidades","Ver lectura del mercado")]
    assert p["published_canary"] not in body and p["draft_canary"] not in body


def test_membership_active_pick_has_priority_over_a_locked_pick(featured_probe,monkeypatch):
    p=featured_probe;a=p["a"];private="SIMULATED_QA_OTHER_PLAN_HIDDEN"
    with sqlite3.connect(p["path"]) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("UPDATE picks SET membership_required='PRO' WHERE id=?",(p["published_pick"],))
        other=dict(conn.execute("SELECT * FROM picks WHERE id=?",(p["published_pick"],)).fetchone())
        other.update(id=p["published_pick"]+"-locked",match_id=p["draft_match"],
                     membership_required="ELITE",reasoning=private,raw_json=json.dumps({"qa_private_marker":private}))
        conn.execute("INSERT INTO picks("+",".join(other)+") VALUES("+",".join("?" for _ in other)+")",tuple(other.values()))
    original=a.client_pick_readiness;seen=[]
    def observed(*args,**kwargs):
        value=original(*args,**kwargs);seen.append(value[0]);return value
    monkeypatch.setattr(a,"client_pick_readiness",observed)
    response,body=get_page(p,_client(p,"PRO"))
    assert response.status_code==200 and ids(body)==[p["published_pick"]]
    assert seen[-1]["active_count"]==1 and seen[-1]["locked_count"]==1
    assert seen[-1]["state"]=="available"
    assert p["published_canary"] in body and private not in body and p["draft_canary"] not in body
    assert "Acceso a pronósticos restringido" not in body
    assert "ns-video-picks-empty" not in body


@pytest.mark.parametrize("plan",["ELITE","ADMIN"])
def test_membership_unknown_required_tier_stays_closed(featured_probe,plan):
    p=featured_probe
    with sqlite3.connect(p["path"]) as conn:
        conn.execute("UPDATE picks SET membership_required='UNKNOWN_OWNED_TIER' WHERE id=?",(p["published_pick"],))
    client=owned_admin(p) if plan=="ADMIN" else _client(p,plan)
    response,body=get_page(p,client)
    assert response.status_code==200 and not ids(body)
    assert p["published_canary"] not in body and p["draft_canary"] not in body
    assert p["a"]._client_pick_membership_allows(plan,{"membership_required":"UNKNOWN_OWNED_TIER"}) is False


def membership_owned_editorial_row(p,condition):
    """Owned bound editorial display record; never a productive publication."""
    from datetime import datetime,timedelta,timezone
    from engines.editorial_quote_publication import CONTRACT,SOURCE
    at=datetime.now(timezone.utc)-timedelta(hours=25 if condition=="expired" else 0)
    with sqlite3.connect(p["path"]) as conn:
        conn.row_factory=sqlite3.Row
        row=dict(conn.execute("SELECT * FROM picks WHERE id=?",(p["published_pick"],)).fetchone())
        row.update(source=SOURCE,membership_required="PRO",bookmaker="Casa editorial QA",
                   status="draft" if condition=="draft" else "published",
                   reasoning="SIMULATED_QA_EDITORIAL_REASON_DOCUMENTED",confidence=None,
                   stake_units=None,stake_euros_example=None,risk_level=None)
        evidence={**row,"contract":CONTRACT,"prediction_method":"Revisión editorial",
                  "odds_source":"API-Football","odds_updated_at":at.isoformat(),"observed_at":at.isoformat(),
                  "quote_clock_scope":"PROVIDER_QUOTE_TIME","quote_id":"owned-quote",
                  "review_revision":"a"*64,"reviewer_id":"OWNED_PRIVATE_STAFF"}
        row["raw_json"]=json.dumps(evidence,ensure_ascii=False)
        fields=("source","membership_required","bookmaker","status","reasoning","confidence",
                "stake_units","stake_euros_example","risk_level","raw_json")
        conn.execute("UPDATE picks SET "+",".join(k+"=?" for k in fields)+" WHERE id=?",
                     tuple(row[k] for k in fields)+(row["id"],))
    from engines.editorial_quote_publication import presentation
    verified=presentation(row)
    assert verified["odds_updated_at"]==at.isoformat()
    assert verified["prediction_method"]=="Revisi\u00f3n editorial"
    return at.isoformat()


@pytest.mark.parametrize("condition",["valid","expired","draft"])
def test_membership_editorial_values_and_existing_quality_gates(featured_probe,condition):
    p=featured_probe
    stamp=membership_owned_editorial_row(p,condition)
    client=_client(p,"PRO")
    def rows():
        with sqlite3.connect(p["path"]) as conn:
            return {table:conn.execute("SELECT * FROM "+table+" ORDER BY id").fetchall()
                    for table in ("picks","matches")}
    before=rows()
    from flask import template_rendered
    observed=[]
    def capture(sender,template,context,**kwargs):observed.append(context.get("data",{}))
    template_rendered.connect(capture,p["a"].app,weak=False)
    try:response,body=get_page(p,client)
    finally:template_rendered.disconnect(capture,p["a"].app)
    shown=(observed[-1].get("v925_picks",{}).get("picks") or [{}])[0]
    assert response.status_code==200 and rows()==before
    assert p["draft_canary"] not in body and "OWNED_PRIVATE_STAFF" not in body
    if condition=="valid":
        assert shown["odds_updated_at"]==stamp
        assert shown["prediction_method"]=="Revisi\u00f3n editorial"
        assert "reviewer_id" not in json.loads(shown["raw_json"])
        assert ids(body)==[p["published_pick"]]
        assert "SIMULATED_QA_EDITORIAL_REASON_DOCUMENTED" in body
        assert "Casa editorial QA" in body and "API-Football" in body
        assert "Revisión editorial" in body and ('datetime="'+stamp+'"') in body
        assert re.search(r'data-v934-odds[^>]*>\s*1[.,]8',body)
        assert "Acceso a pronósticos restringido" not in body
    else:
        assert not ids(body)
        assert "SIMULATED_QA_EDITORIAL_REASON_DOCUMENTED" not in body
        assert "No hay pronósticos SHARK disponibles en esta vista" in membership_empty_dashboard(body)


def test_membership_canonical_message_remains_escaped(featured_probe,monkeypatch):
    p=featured_probe;a=p["a"];original=a.client_pick_readiness
    marker='<script id="owned-escape">alert(1)</script>'
    def observed(*args,**kwargs):
        state,watch=original(*args,**kwargs)
        assert state["state"]=="membership_locked"
        return {**state,"message":marker},watch
    monkeypatch.setattr(a,"client_pick_readiness",observed)
    response,body=get_page(p,_client(p,"FREE"))
    assert response.status_code==200
    empty=membership_empty_dashboard(body)
    assert marker not in empty and "&lt;script" in empty


@pytest.mark.parametrize("width",[320,360,390,768,1440])
@pytest.mark.parametrize("mode",["membership_locked","ordinary_empty"])
def test_membership_empty_actual_page_layout_and_keyboard_without_js(featured_probe,browser,width,mode,tmp_path):
    p=featured_probe
    if mode=="ordinary_empty":
        with sqlite3.connect(p["path"]) as conn:
            conn.execute("UPDATE picks SET status='draft' WHERE id=?",(p["published_pick"],))
    client=_client(p,"FREE" if mode=="membership_locked" else "ELITE")
    response,html=get_page(p,client)
    assert response.status_code==200
    html=navigation_html(html)
    context=browser.new_context(viewport={"width":width,"height":900},java_script_enabled=False,
                                reduced_motion="reduce",locale="es-ES",timezone_id="Europe/Madrid",
                                service_workers="block")
    errors=[];calls=[];blocked=[]
    def serve(route):
        u=urlsplit(route.request.url);calls.append((route.request.method,u.netloc,u.path))
        if route.request.method!="GET" or u.netloc!="picks-navigation.invalid":
            blocked.append((route.request.method,u.netloc,u.path));route.abort();return
        if u.path=="/picks":
            route.fulfill(status=200,content_type="text/html; charset=utf-8",body=html);return
        if u.path in ("/membresias","/oportunidades","/calendario"):
            result,text=get_page(p,client,u.path)
            assert result.status_code==200
            route.fulfill(status=200,content_type="text/html; charset=utf-8",body=navigation_html(text));return
        if u.path.startswith("/static/"):
            asset=(ROOT/u.path.lstrip("/")).resolve()
            if asset.is_relative_to(ROOT/"static") and asset.is_file():
                route.fulfill(status=200,content_type=mimetypes.guess_type(str(asset))[0] or "application/octet-stream",
                              body=asset.read_bytes());return
        blocked.append((route.request.method,u.netloc,u.path));route.abort()
    page=context.new_page();page.on("pageerror",lambda e:errors.append(str(e)));page.route("**/*",serve)
    try:
        page.goto(ORIGIN+"/picks",wait_until="networkidle")
        section=page.locator(".ns-video-picks-empty")
        title="Acceso a pronósticos restringido" if mode=="membership_locked" else "No hay pronósticos SHARK disponibles en esta vista"
        label="Ver calendario" if mode=="membership_locked" else "Ver lectura del mercado"
        target="/calendario" if mode=="membership_locked" else "/oportunidades"
        if mode=="ordinary_empty":
            assert page.get_by_text("No hay predicciones del proveedor disponibles para esta consulta.",exact=False).is_visible()
        assert section.is_visible()
        readiness=page.locator('[data-pick-readiness]')
        assert readiness.is_visible() is (mode=="membership_locked")
        summary=page.get_by_text("Pronósticos editoriales SHARK · estado de esta consulta",exact=True)
        assert section.get_by_text(title,exact=True).is_visible()
        link=section.get_by_role("link",name=label,exact=True)
        assert link.is_visible() and link.get_attribute("href")==target
        assert page.locator(".v933-picks-board").get_by_role("link",name="Ver membresías",exact=True).count()==0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
        if width in (320,1440):
            page.screenshot(path=str(tmp_path/("membership-"+mode+"-"+str(width)+".png")),full_page=True)
        for _ in range(100):
            page.keyboard.press("Tab")
            if link.evaluate("(el)=>el===document.activeElement"):break
        else:pytest.fail("Native keyboard focus must reach the primary empty-state action")
        page.keyboard.press("Tab")
        assert summary.evaluate("(el)=>el===document.activeElement")
        summary.press("Enter")
        assert readiness.is_visible() is (mode=="ordinary_empty")
        if mode=="membership_locked":
            summary.press("Enter")
        assert readiness.is_visible()
        page.keyboard.press("Shift+Tab")
        assert link.evaluate("(el)=>el===document.activeElement")
        link.press("Enter");page.wait_for_url(ORIGIN+target)
        assert page.locator("body").inner_text()
        assert p["published_canary"] not in page.content() and p["draft_canary"] not in page.content()
        assert not errors
        assert not [c for c in calls if c[0]!="GET" or c[2].startswith("/api/")]
    finally:
        context.close()


@pytest.mark.parametrize("field,value",[("market","different"),("bookmaker","different"),("odds_updated_at",None)])
def test_membership_editorial_invalid_evidence_cannot_borrow_current_match(featured_probe,field,value):
    p=featured_probe
    stamp=membership_owned_editorial_row(p,"valid")
    with sqlite3.connect(p["path"]) as conn:
        raw=json.loads(conn.execute("SELECT raw_json FROM picks WHERE id=?",(p["published_pick"],)).fetchone()[0])
        raw[field]=value
        conn.execute("UPDATE picks SET raw_json=? WHERE id=?",(json.dumps(raw),p["published_pick"]))
        conn.execute("UPDATE matches SET bookmaker=?,odds_updated_at=? WHERE id=?",("QA fresh unrelated house",stamp,p["published_match"]))
    response,body=get_page(p,_client(p,"PRO"))
    assert response.status_code==200 and not ids(body)
    assert "SIMULATED_QA_EDITORIAL_REASON_DOCUMENTED" not in body
    assert "OWNED_PRIVATE_STAFF" not in body
    assert "No hay pronósticos SHARK disponibles en esta vista" in membership_empty_dashboard(body)


@pytest.mark.parametrize("plan,record",[
    ("ANONYMOUS","absent"),("FREE","absent"),("FREE","age_false"),
])
def test_restricted_empty_has_no_betting_upsell_without_admitted_signal(featured_probe,plan,record):
    p=featured_probe;a=p["a"]
    a.ensure_legal_compliance_schema()
    ident=p["users"][plan][0] if plan!="ANONYMOUS" else None
    with sqlite3.connect(p["path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_legal_acceptances WHERE user_id=?",(ident,)).fetchone()[0]==0
        if record=="age_false":
            conn.execute("INSERT INTO user_legal_acceptances(id,user_id,context,plan,legal_version,accepted_age) VALUES(?,?,?,?,?,?)",
                         ("owned-age-"+p["published_pick"],ident,"stripe_checkout","PRO",a.LEGAL_COMPLIANCE_VERSION,0))
    # Real eligible record and real stored-role control; no claim of age verification.
    authorized,allowed=get_page(p,_client(p,"ELITE"))
    assert authorized.status_code==200 and ids(allowed)==[p["published_pick"]]
    client=_client(p,plan)
    response,body=get_page(p,client)
    assert response.status_code==200
    assert 'data-pick-readiness="membership_locked"' in body
    assert not ids(body) and p["published_canary"] not in body and p["draft_canary"] not in body
    # The destination is genuinely mixed, not an assumed marketing classification.
    destination,membership=get_page(p,client,"/membresias")
    assert destination.status_code==200
    assert "Pronósticos PRO cuando estén publicados" in membership
    assert "Pronósticos y combinadas ELITE" in membership
    empty=membership_empty_dashboard(body)
    actions=MembershipActionLinks();actions.feed(empty)
    assert actions.links==[("/calendario","Ver calendario")]
    assert "Acceso a pronósticos restringido" in empty
    assert "opciones de membresía" not in empty
    assert "/membresias" not in empty
    branch_links=MembershipActionLinks();branch_links.feed(membership_restricted_branch(body))
    assert set(href for href,_ in branch_links.links)=={"/calendario","/resultados"}
    # Informational sports remain reachable; neither plan nor acceptance is age.
    calendar,_=get_page(p,client,"/calendario")
    assert calendar.status_code==200


def test_recorded_complete_checkout_declaration_does_not_grant_promotion_authority(featured_probe):
    p=featured_probe;a=p["a"];ident,email=p["users"]["PRO"]
    client=_client(p,"PRO")
    acceptance={"plan":"PRO","legal_version":a.LEGAL_COMPLIANCE_VERSION,
                "accepted_age":True,"accepted_terms":True,"accepted_privacy":True,
                "accepted_no_guarantee":True,"accepted_not_betting_operator":True}
    result=a.record_legal_checkout_acceptance({"id":ident,"email":email},acceptance)
    assert result["ok"] is True and a.legal_acceptance_complete(acceptance)
    with sqlite3.connect(p["path"]) as conn:
        assert conn.execute("SELECT accepted_age FROM user_legal_acceptances WHERE user_id=?",(ident,)).fetchone()==(1,)
    response,body=get_page(p,client)
    assert response.status_code==200 and not ids(body)
    assert p["published_canary"] not in body and p["draft_canary"] not in body
    actions=MembershipActionLinks();actions.feed(membership_empty_dashboard(body))
    assert actions.links==[("/calendario","Ver calendario")]


def membership_restricted_branch(body):
    start=body.index('<section class="ns-video-empty-dashboard ns-video-picks-empty"')
    nav=body.index('<nav class="v933-quick-actions ns-video-empty-actions"',start)
    return body[start:body.index("</nav>",nav)+len("</nav>")]


def test_restricted_branch_continuations_stay_sports_only(featured_probe):
    p=featured_probe;client=_client(p,"FREE")
    response,body=get_page(p,client)
    assert response.status_code==200 and not ids(body)
    branch=membership_restricted_branch(body)
    links=MembershipActionLinks();links.feed(branch)
    assert set(href for href,_ in links.links)=={"/calendario","/resultados"}
    assert "/membresias" not in branch and "/oportunidades" not in branch and "/shark" not in branch
    results,text=get_page(p,client,"/resultados")
    assert results.status_code==200 and p["published_canary"] not in text and p["draft_canary"] not in text
