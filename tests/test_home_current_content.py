"""Canonical actual-App Home order and first useful action; own data/assets only."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3

import pytest
from flask import template_rendered
from engines import api_football_prediction_engine as prediction
from test_tipster_customer_journey import customer_cohort, _newer_unquoted_receipts, open_owned_page, browser
from test_statistics_refresh_integration import fixture_payload
from test_realtime_request_read_efficiency import _freeze
from engines import api_football_live_tracker_engine as live

TEMPLATES = ('client_app_center.html','home.html')


def current_sports(p):
    _newer_unquoted_receipts(p,count=6)
    now=p["current"][0]
    with closing(sqlite3.connect(p["db"])) as conn,conn:
        conn.execute("DELETE FROM odds_snapshots")
        conn.execute("UPDATE matches SET bookmaker=NULL,odds_h2h_json=NULL,odds_updated_at=NULL")
        for index in range(9):
            value=fixture_payload(p["fids"][0]+900+index,status="2H")
            value["fixture"]["date"]=(now-timedelta(hours=1)).isoformat()
            value["fixture"]["status"]["elapsed"]=72
            value["league"]["season"]=now.year
            value["goals"]={"home":1,"away":0}
            value["teams"]["home"].update(id=770000+index*2,name="OWNED Actual Home "+str(index))
            value["teams"]["away"].update(id=770001+index*2,name="OWNED Actual Away "+str(index))
            assert live._upsert_fixture(conn,value)==1
    p["a"].invalidate_v934_realtime_cache("v934:sports:")


@pytest.mark.parametrize("path",["/app","/"])
@pytest.mark.parametrize("width,height,javascript",[(390,700,True),(1345,537,False)])
def test_current_sport_and_action_before_unquoted_forecasts(customer_cohort,browser,monkeypatch,tmp_path,path,width,height,javascript):
    p=customer_cohort
    current_sports(p);_freeze(p["a"],monkeypatch,p["current"][0])
    before=(len(p["odds_attempts"]),len(p["prediction_attempts"]))
    context,page,requests,errors=open_owned_page(browser,p,url=path,width=width,height=height,
        javascript=javascript,assets_from_app=True)
    try:
        if javascript:page.clock.run_for(250)
        provider=page.locator('[data-combi-view="provider"]')
        assert provider.count()==1 and page.locator('[data-provider-match]').count()==6
        assert page.locator('script[src*="combinadas.js"]').count()==1
        bounds=page.evaluate("""() => {
          const rect=s=>{const e=document.querySelector(s);if(!e)return null;const r=e.getBoundingClientRect();return r.width&&r.height?{top:r.top,bottom:r.bottom,width:r.width}:null;};
          const card=document.querySelector('[data-home-featured-slide]:not([hidden]) [data-v934-match-id]');
          const fixture=card&&card.querySelector('a[href^="/match/"]');
          const link=location.pathname==='/app'?fixture:document.querySelector('[data-home-primary-action] a[href]');
          const r=link&&link.getBoundingClientRect();
          return {featured:rect('[data-home-featured]'),provider:rect('[data-combi-view="provider"]'),
            live:rect('[data-sports-priority="live-now"]'),nav:rect('[data-nav-zone="client-bottom"]'),
            action:r?{top:r.top,bottom:r.bottom,href:link.getAttribute('href'),hit:link.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}:null,
            width:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth};
        }""")
        assert bounds["featured"]["top"]<bounds["provider"]["top"]
        assert bounds["live"]["top"]<bounds["provider"]["top"]
        assert bounds["scroll"]<=width and bounds["action"] is not None
        usable_bottom=min(height,bounds["nav"]["top"] if bounds["nav"] else height)
        assert 0<=bounds["action"]["top"]<bounds["action"]["bottom"]<=usable_bottom, bounds
        assert bounds["action"]["hit"],bounds
        assert not errors and not p.get("unexpected_browser_requests")
        (tmp_path/("home-current-"+str(width)+("-client" if path=="/app" else "-public")+".json")).write_text(json.dumps(bounds,indent=2),encoding="utf-8")
        page.screenshot(path=str(tmp_path/("home-current-"+str(width)+("-client" if path=="/app" else "-public")+".png")),animations="disabled")
    finally:context.close()
    assert (len(p["odds_attempts"]),len(p["prediction_attempts"]))==before


@pytest.mark.parametrize("kind",["quoted","unquoted_no_live","empty","free"])
def test_complete_canonical_app_keeps_data_access_and_single_component(customer_cohort,monkeypatch,kind):
    p=customer_cohort
    if kind in ("unquoted_no_live","empty"):
        with closing(sqlite3.connect(p["db"])) as conn,conn:
            conn.execute("DELETE FROM odds_snapshots")
            conn.execute("UPDATE matches SET bookmaker=NULL,odds_h2h_json=NULL,odds_updated_at=NULL")
            if kind=="empty":conn.execute("DELETE FROM "+prediction.TABLE)
    _freeze(p["a"],monkeypatch,p["current"][0])
    calls=len(p["odds_attempts"]),len(p["prediction_attempts"])
    captured=[]
    def observe(sender,template,context,**kwargs):
        if template.name in TEMPLATES:captured.append(context["data"])
    template_rendered.connect(observe,p["a"].app,weak=False)
    try:
        for path in ("/app","/"):
            client=p["clients"]["free" if kind=="free" else "elite"]
            baseline=client.get(path);assert baseline.status_code==200
            data=captured[-1]
            current=client.get(path)
            assert current.status_code==200
            newer=captured[-1]
            assert data.get("provider_opportunities")==newer.get("provider_opportunities")
            assert data.get("provider_read_state")==newer.get("provider_read_state")
            old=baseline.get_data(as_text=True);body=current.get_data(as_text=True)
            assert body.count('data-combi-view="provider"')==old.count('data-combi-view="provider"')
            assert body.count('script src="/static/combinadas.js')==old.count('script src="/static/combinadas.js')
            if kind=="quoted":
                assert any(row["quotes"] for row in newer["provider_opportunities"])
                for anchor in ('data-sports-priority="live-now"','data-home-featured '):
                    assert (old.find(anchor)>=0)==(body.find(anchor)>=0)
                    if anchor in old:
                        assert (old.find('data-combi-view="provider"')<old.find(anchor))==(
                            body.find('data-combi-view="provider"')<body.find(anchor))
            elif kind in ("unquoted_no_live","empty"):
                assert not any(row["quotes"] for row in newer["provider_opportunities"])
                assert newer["home_matchday"]["live"]["total"]==0
            elif kind=="free":assert not newer.get("provider_opportunities")
        anon=p["a"].app.test_client().get("/app")
        assert anon.status_code==302 and anon.headers["Location"]=="/cliente-login?next=/app"
    finally:template_rendered.disconnect(observe,p["a"].app)
    assert (len(p["odds_attempts"]),len(p["prediction_attempts"]))==calls
