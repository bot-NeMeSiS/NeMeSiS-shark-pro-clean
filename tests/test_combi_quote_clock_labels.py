"""SIMULATED_QA: original App/readers, disposable storage, no external calls."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import secrets
import sqlite3
import mimetypes
from urllib.parse import urlsplit

import pytest
from flask import render_template
from engines import client_combi_store as store
from engines.combi_advisor_engine import assess_pick
from engines.security_engine import generate_csrf_token
from test_combi_routes_and_browser import browser

ROOT = Path(__file__).resolve().parents[1]
LABELS = {
    "PROVIDER_QUOTE_TIME": "Hora de cuota confirmada por proveedor",
    "RECEIPT_ONLY": "Hora de recepción; hora de cuota no confirmada",
    "RECORDED_QUOTE_TIME": "Hora registrada; origen no confirmado",
}


@pytest.fixture
def clock_probe(app_module):
    a = app_module
    a.app.test_client().get("/combinadas")
    prefix = "owned-clock-" + secrets.token_hex(8)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    quote_at = now - timedelta(minutes=2)
    received_at = now - timedelta(minutes=1)
    ids = [prefix + "-" + str(i) for i in range(4)]
    users = {plan: prefix + "-" + plan for plan in ("FREE", "PRO", "ELITE", "ADMIN")}
    with sqlite3.connect(a.DB_PATH) as conn:
        for plan, ident in users.items():
            conn.execute("INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES(?,?,?,?,?,?)",
                         (ident, ident+"@example.invalid", "unused-owned-session", plan, plan, now.isoformat()))
        for i, ident in enumerate(ids):
            kickoff = now + timedelta(days=1, hours=i)
            conn.execute("INSERT INTO matches(id,sport_key,match_date,kickoff_iso,home_team,away_team,status,competition_name,source) VALUES(?,?,?,?,?,?,?,?,?)",
                         (ident, "soccer", kickoff.date().isoformat(), kickoff.isoformat(),
                          ident+" local", ident+" visitante", "NS", "Liga propia QA", "API-Football cache"))
            conn.execute("INSERT INTO picks(id,match_id,home_team,away_team,market,selection,odds,bookmaker,status,membership_required,source,raw_json,updated_at,reasoning) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (ident, ident, ident+" local", ident+" visitante", "1x2", "1", "1.80", "Casa propia QA",
                          "draft" if i==3 else "published", "ELITE" if i==2 else "PRO",
                          "The Odds API", json.dumps({"odds_updated_at": quote_at.isoformat()}),
                          now.isoformat(), "OWNED_PRIVATE_DRAFT" if i==3 else "Fundamento editorial propio QA"))
    p = dict(a=a, path=a.DB_PATH, ids=ids, users=users, now=now,
             quote_at=quote_at.isoformat(), received_at=received_at.isoformat())
    yield p
    with sqlite3.connect(a.DB_PATH) as conn:
        for table, col, values in (("odds_snapshots", "match_id", ids), ("picks", "id", ids),
                                   ("matches", "id", ids), ("users", "id", list(users.values()))):
            conn.executemany("DELETE FROM "+table+" WHERE "+col+"=?", [(v,) for v in values])
    a.invalidate_v934_realtime_cache("v934:sports:")


def set_clock(p, scope):
    with sqlite3.connect(p["path"]) as conn:
        conn.executemany("DELETE FROM odds_snapshots WHERE match_id=?", [(i,) for i in p["ids"]])
        if scope == "RECORDED_QUOTE_TIME":
            return
        payload = json.dumps({"last_update": p["quote_at"]}) if scope == "PROVIDER_QUOTE_TIME" else None
        for ident in p["ids"]:
            conn.execute("INSERT INTO odds_snapshots(id,match_id,source,bookmaker,market,home_team,away_team,home_price,draw_price,away_price,created_at,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (ident+"-q", ident, "The Odds API", "Casa propia QA", "h2h",
                          ident+" local", ident+" visitante", "1.80", "3.10", "4.20", p["received_at"], payload))


def client_for(p, plan):
    c = p["a"].app.test_client()
    with c.session_transaction() as sess:
        sess.update(user_id=p["users"][plan], user_role=plan, user_membership=plan, membership=plan)
        token = generate_csrf_token(sess)
    return c, token


def page_and_preview(p, plan="PRO"):
    c, token = client_for(p, plan)
    page = c.get("/combinadas")
    preview = c.post("/combinadas", data={"csrf_token": token, "pick_ids": p["ids"][:2], "stake": "0.10"})
    assert page.status_code == preview.status_code == 200
    return c, page.get_data(as_text=True), preview.get_data(as_text=True)


@pytest.mark.parametrize("scope", list(LABELS))
def test_actual_reader_and_both_combi_surfaces_preserve_quote_clock(clock_probe, scope):
    p = clock_probe
    set_clock(p, scope)
    before = Path(p["path"]).read_bytes()
    center = store.read_center(p["path"], p["users"]["PRO"])
    legs = {leg["id"]: leg for leg in center["candidates"]}
    expected_at = p["received_at"] if scope=="RECEIPT_ONLY" else p["quote_at"]
    assert all(legs[i]["quote_clock_scope"]==scope and legs[i]["observed_at"]==expected_at for i in p["ids"][:2])
    result = store.make_preview(p["path"], p["users"]["PRO"], {"pick_ids":p["ids"][:2], "stake":"0.10"})
    assert len(result["legs"])==2 and result["probability"] is None
    assert all(leg["quote_clock_scope"]==scope for leg in result["legs"])
    _, page, preview = page_and_preview(p)
    for body in (page, preview):
        assert LABELS[scope] in body
        assert p["a"].jinja_madrid_datetime_label(expected_at) in body
        assert "The Odds API" in body
        assert ('name="pick_ids" value="'+p["ids"][2]+'"') not in body
        assert "OWNED_PRIVATE_DRAFT" not in body
        assert "Hora de la cuota" not in body
        for other, label in LABELS.items():
            if other!=scope:
                assert label not in body
    assert "Producto de cuotas orientativo" in preview and "probabilidad conjunta no está calculada" in preview
    assert Path(p["path"]).read_bytes()==before


@pytest.mark.parametrize("plan", ["FREE", "PRO", "ELITE", "ADMIN"])
def test_clock_copy_does_not_change_roles_or_draft_privacy(clock_probe, plan):
    p=clock_probe
    set_clock(p, "RECEIPT_ONLY")
    c,_=client_for(p,plan)
    body=c.get("/combinadas").get_data(as_text=True)
    assert "OWNED_PRIVATE_DRAFT" not in body
    assert ('name="pick_ids" value="'+p["ids"][3]+'"') not in body
    if plan=="FREE":
        assert ('name="pick_ids" value="'+p["ids"][0]+'"') not in body and LABELS["RECEIPT_ONLY"] not in body
    else:
        assert ('name="pick_ids" value="'+p["ids"][0]+'"') in body and LABELS["RECEIPT_ONLY"] in body
        assert (('name="pick_ids" value="'+p["ids"][2]+'"') in body)==(plan in {"ELITE","ADMIN"})


@pytest.mark.parametrize("scope,stamp,label", [
    ("UNKNOWN", "2026-11-30T14:00:00+00:00", "Hora registrada; origen no confirmado"),
    ("PROVIDER_QUOTE_TIME", "", "Hora no disponible"),
    ("RECEIPT_ONLY", None, "Hora no disponible"),
])
def test_real_template_missing_or_unknown_clock_is_not_provider_evidence(app_module, scope, stamp, label):
    # Missing timestamps cannot be eligible. Exercise their defensive display
    # without modifying the actual engine's verdict or creating a usable preview.
    now=datetime.now(timezone.utc)
    match=dict(id="owned-missing",home_team="Local QA",away_team="Visitante QA",
               sport_key="soccer",status="NS",kickoff_iso=(now+timedelta(days=1)).isoformat())
    pick=dict(id="owned-pick",match_id=match["id"],market="1x2",selection="1",status="published")
    leg=assess_pick(pick,match,dict(observed_at=stamp,clock_scope=scope,source="QA <script>clock</script>",
                                  bookmaker="Casa QA",odds="1.8"),{"membership":"ELITE"},now=now)
    if not stamp:
        assert not leg["eligible"] and leg["observed_at"]==""
    # Reach the original preview surface with an explicit build capability.
    # This is a defensive display payload, not a route or an eligible preview.
    # A no-build context must withhold that surface, independently of its clocks.
    catalogue = dict(state="AVAILABLE", matches=[], total=0, page=1, pages=1,
                     date_mode="upcoming", q="", day="", league="")
    with app_module.app.test_request_context("/combinadas"):
        html=render_template("combis.html",data={},center={"capabilities":{"can_build":True,"can_suggest":False,"plan":"ELITE","max_legs":15},"candidates":[],"blocked":[],"saved":[],"signed_in":True,"catalogue":catalogue},
                             preview={"legs":[leg],"bookmaker":"Casa QA","total_odds":"1.8","stake":"0.10","potential_return":"0.18","warnings":[]},
                             form_state={},error="",review=None,request_id="owned")
        no_build=render_template("combis.html",data={},center={"capabilities":{"can_build":False,"can_suggest":False,"plan":"FREE"},"candidates":[],"blocked":[],"saved":[],"signed_in":False},
                                preview={"legs":[leg],"bookmaker":"Casa QA","total_odds":"1.8","stake":"0.10","potential_return":"0.18","warnings":[]},
                                form_state={},error="",review=None,request_id="owned")
    assert label in html and "Hora de la cuota" not in html
    assert "<script>clock</script>" not in html and "&lt;script&gt;clock&lt;/script&gt;" in html
    assert 'id="combi-preview"' not in no_build and "Guardar borrador privado" not in no_build


@pytest.mark.parametrize("width", [320,360,390,768,1440])
def test_actual_combi_clock_is_readable_without_js(clock_probe,browser,width,tmp_path):
    p=clock_probe;set_clock(p,"RECEIPT_ONLY")
    _,_,html=page_and_preview(p)
    context=browser.new_context(viewport={"width":width,"height":900},java_script_enabled=False,
                                reduced_motion="reduce",service_workers="block")
    page=context.new_page()
    blocked=[]
    def serve(route):
        u=urlsplit(route.request.url)
        if route.request.method!="GET" or u.netloc!="owned-combi.invalid":
            blocked.append(u.path);route.abort();return
        if u.path=="/combinadas":
            route.fulfill(status=200,content_type="text/html; charset=utf-8",body=html);return
        if u.path.startswith("/static/"):
            asset=(ROOT/u.path.lstrip("/")).resolve()
            if asset.is_relative_to(ROOT/"static") and asset.is_file():
                route.fulfill(status=200,content_type=mimetypes.guess_type(str(asset))[0] or "application/octet-stream",body=asset.read_bytes());return
        blocked.append(u.path);route.abort()
    page.route("**/*",serve)
    try:
        page.goto("https://owned-combi.invalid/combinadas",wait_until="networkidle")
        preview=page.locator("#combi-preview")
        legs=preview.locator("ol > li")
        assert legs.count()==2
        assert legs.get_by_text(LABELS["RECEIPT_ONLY"],exact=False).count()==2
        assert page.locator(".ns-editorial-options").get_by_text(LABELS["RECEIPT_ONLY"],exact=False).count()==2
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
        link=preview.get_by_role("link",name=p["ids"][0]+" local vs "+p["ids"][0]+" visitante",exact=True)
        for _ in range(160):
            page.keyboard.press("Tab")
            if link.evaluate("(e)=>e===document.activeElement"):
                break
        assert link.evaluate("(e)=>e===document.activeElement")
        copied=preview.locator("#combi-copy")
        summary=preview.locator("details:has(#combi-copy) > summary")
        summary.focus()
        page.keyboard.press("Enter")
        assert copied.is_visible()
        copy_value=copied.input_value()
        # Independent timezone expectation; keep the original receipt separately.
        from zoneinfo import ZoneInfo
        stamp=datetime.fromisoformat(p["received_at"]).astimezone(ZoneInfo("Europe/Madrid"))
        month=("ene","feb","mar","abr","may","jun","jul","ago","sep","oct","nov","dic")[stamp.month-1]
        human=f"{stamp.day:02d} {month} {stamp.year}, {stamp:%H:%M} · Madrid"
        assert copy_value.count(LABELS["RECEIPT_ONLY"]+": "+human)==2
        assert copy_value.count("Original: "+p["received_at"])==2
        assert copy_value.count("Fuente de cuota: The Odds API")==2
        assert "Hora de cuota confirmada por proveedor" not in copy_value
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not blocked
        if width in (320,1440):page.screenshot(path=str(tmp_path/("clock-"+str(width)+".png")),full_page=True)
    finally:
        context.close()
