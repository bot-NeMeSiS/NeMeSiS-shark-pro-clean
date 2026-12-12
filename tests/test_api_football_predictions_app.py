"""Actual owned App/auth/readers/templates; no production browser or network."""
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit
import mimetypes
import pytest
from engines import api_football_prediction_engine as prediction
from engines import api_exploitation_engine as deep
from engines import api_football_live_tracker_engine as live
from test_api_football_predictions import fixture,response,NOW
from test_shark_featured_pick_boundary import featured_probe,_client
from test_shark_selected_pick_boundary import shark_probe
from test_picks_navigation_truth import owned_admin
from test_app_navigation_browser import browser

ROOT=Path(__file__).resolve().parents[1]
ORIGIN='https://owned-forecast.invalid'
_loaded=sys.modules.get('app')
pytestmark=pytest.mark.skipif(_loaded is None or not _loaded.local_safe_mode_enabled(),
                            reason='Requires original isolated LOCAL SAFE supervisor')


@pytest.fixture
def forecast_probe(featured_probe,monkeypatch):
    p=featured_probe
    live.ensure_live_tracker_schema(p['path'])
    deep.ensure_api_exploitation_schema(p['path'])
    monkeypatch.setattr(prediction,'utc_now',lambda:NOW)
    payload=response();payload['response'][0]['predictions']['advice']='FORECAST_OWNED_CANARY <script>private_bad()</script>'
    with closing(sqlite3.connect(p['path'])) as conn:
        conn.row_factory=sqlite3.Row
        live._upsert_fixture(conn,fixture());conn.commit()
        row=dict(conn.execute("SELECT * FROM matches WHERE id='af-123'").fetchone())
        prediction.sync_prediction(conn,row,lambda *a,**k:payload,NOW);conn.commit()
    def forbidden(*a,**k):pytest.fail('A view must not fetch forecasts')
    monkeypatch.setattr(deep,'_api_get',forbidden)
    monkeypatch.setattr(live,'_api_get',forbidden)
    return p


@pytest.mark.parametrize('plan,visible',[('ANONYMOUS',False),('FREE',False),('PRO',True),('ELITE',True),('ADMIN',True)])
@pytest.mark.parametrize('path',['/picks','/match/af-123'])
def test_actual_pages_keep_forecast_paid_and_attributed_without_publishing(forecast_probe,plan,visible,path):
    p=forecast_probe;client=owned_admin(p) if plan=='ADMIN' else _client(p,plan)
    with sqlite3.connect(p['path']) as conn:
        before=conn.execute('SELECT COUNT(*) FROM picks').fetchone()[0]
    result=client.get(path,base_url='http://127.0.0.1');body=result.get_data(as_text=True)
    assert result.status_code==200
    assert ('data-api-football-prediction' in body) is visible
    assert ('FORECAST_OWNED_CANARY' in body) is visible
    if visible:
        assert 'Predicción de API-Football' in body and 'Hora de generación no facilitada' in body
        assert 'probabilidad calibrada de SHARK' in body
        assert '<script>private_bad()</script>' not in body and '&lt;script&gt;' in body
        assert NOW.isoformat() in body
    assert p['draft_canary'] not in body
    with sqlite3.connect(p['path']) as conn:
        assert conn.execute('SELECT COUNT(*) FROM picks').fetchone()[0]==before


def test_expired_membership_does_not_authorize_forecast(forecast_probe):
    p=forecast_probe;client=_client(p,'PRO')
    with sqlite3.connect(p['path']) as conn:
        conn.execute("UPDATE users SET membership_expires_at=? WHERE membership='PRO'",((NOW-timedelta(days=1)).isoformat(),))
    body=client.get('/picks',base_url='http://127.0.0.1').get_data(as_text=True)
    assert 'FORECAST_OWNED_CANARY' not in body


@pytest.mark.parametrize('width',[320,360,390,768,1440])
def test_forecast_actual_page_keyboard_no_script_no_overflow(forecast_probe,browser,width):
    p=forecast_probe;client=_client(p,'PRO')
    result=client.get('/picks',base_url='http://127.0.0.1');html=result.get_data(as_text=True)
    assert result.status_code==200 and 'FORECAST_OWNED_CANARY' in html
    context=browser.new_context(viewport={'width':width,'height':844},java_script_enabled=False,reduced_motion='reduce')
    blocked=[]
    def serve(route):
        u=urlsplit(route.request.url)
        if u.netloc=='owned-forecast.invalid' and u.path=='/picks':
            route.fulfill(status=200,content_type='text/html; charset=utf-8',body=html);return
        if u.netloc=='owned-forecast.invalid' and u.path.startswith('/static/'):
            asset=(ROOT/u.path.lstrip('/')).resolve()
            if asset.is_relative_to(ROOT/'static') and asset.is_file():
                route.fulfill(status=200,content_type=mimetypes.guess_type(str(asset))[0] or 'application/octet-stream',body=asset.read_bytes());return
        blocked.append(u.path);route.abort()
    page=context.new_page();page.route('**/*',serve)
    try:
        page.goto(ORIGIN+'/picks',wait_until='networkidle')
        card=page.locator('[data-api-football-prediction]')
        assert card.is_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        # The card now also has current-quote/constructor actions. This contract
        # exercises the original match heading link, including keyboard reach.
        link=card.locator('h3').get_by_role('link')
        assert link.get_attribute('href')=='/match/af-123'
        for _ in range(120):
            page.keyboard.press('Tab')
            if link.evaluate('(el)=>el===document.activeElement'):break
        else:pytest.fail('Forecast link must be keyboard reachable')
        assert not [path for path in blocked if path.startswith('/api/')]
    finally:context.close()
