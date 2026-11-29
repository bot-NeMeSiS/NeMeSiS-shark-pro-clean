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
    assert "No hay pronósticos SHARK aprobados" in body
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
