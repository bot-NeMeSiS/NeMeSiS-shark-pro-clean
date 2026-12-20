"""Actual isolated App, normal login/CSRF, own quotes and private drafts only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sqlite3

from flask import template_rendered
import pytest
from werkzeug.security import generate_password_hash

from engines import api_football_live_tracker_engine as live
from engines import api_football_odds_engine as odds
from engines import client_combi_store as store
from engines import combi_draft_review
from engines import madrid_time_engine
from engines.combi_advisor_engine import CombiError
from test_prediction_receipt_admin import _login
from test_statistics_refresh_integration import fixture_payload
from test_tipster_customer_journey import Forms, fields, open_owned_page, browser


@pytest.fixture
def clarity(app_module, monkeypatch):
    a = app_module
    assert a.local_safe_mode_enabled()
    db = Path(a.DB_PATH).resolve()
    assert db.is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    a.seed_core()
    live.ensure_live_tracker_schema(str(db))
    at = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    native = datetime

    class Clock(native):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return at.replace(tzinfo=None)

    for module in (a, store, combi_draft_review):
        monkeypatch.setattr(module, 'datetime', Clock)
    monkeypatch.setattr(madrid_time_engine, 'madrid_now', lambda: at.astimezone(madrid_time_engine.MADRID_TZ))
    users = {}
    password = secrets.token_urlsafe(24)
    prefix = 'owned-clarity-' + secrets.token_hex(6)
    mids = ['af-' + str(991020001 + i) for i in range(15)]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute('DELETE FROM picks')
        conn.execute('DELETE FROM matches')
        conn.executemany('DELETE FROM odds_snapshots WHERE match_id=?', [(mid,) for mid in mids])
        for role in ('FREE', 'PRO', 'ELITE', 'NULL'):
            user = {'id': prefix + '-' + role, 'email': prefix + '-' + role.lower() + '@example.invalid'}
            users[role] = user
            conn.execute('INSERT INTO users(id,name,username,email,password_hash,role,membership,membership_source,membership_expires_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (user['id'], 'Cliente de prueba ' + role, user['id'], user['email'], generate_password_hash(password),
                 'FREE' if role == 'NULL' else role, None if role == 'NULL' else role,
                 'LOCAL_SAFE_QA', (at + timedelta(days=30)).isoformat(), at.isoformat()))
        for i, mid in enumerate(mids):
            fid = int(mid[3:])
            raw = fixture_payload(fid, status='NS')
            raw['league'].update(id=140, name='La Liga', country='Spain', season=2026)
            raw['fixture']['date'] = (at + timedelta(days=1, minutes=i)).isoformat()
            raw['fixture']['status'] = {'short': 'NS', 'long': 'Not Started', 'elapsed': None}
            raw['goals'] = {'home': None, 'away': None}
            raw['teams']['home'].update(id=80100 + i * 2, name='Club Atlético de la Jornada del Norte ' + str(i))
            raw['teams']['away'].update(id=80101 + i * 2, name='Real Unión Deportiva de la Costa del Sur ' + str(i))
            assert live._upsert_fixture(conn, raw) == 1
            match = dict(conn.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone())
            match['fixture_id'] = str(fid)
            quote = {'fixture': {'id': fid}, 'update': (at - timedelta(minutes=2)).isoformat(),
                'bookmakers': [{'id': 991, 'name': 'Casa propia de prueba', 'bets': [{'id': 1, 'name': 'Match Winner',
                    'values': [{'value': 'Home', 'odd': '1.80'}, {'value': 'Draw', 'odd': '3.10'}, {'value': 'Away', 'odd': '4.20'}]}]}]}
            assert odds._persist_fixture(conn, match, quote, at)['inserted'] == 1
    a.invalidate_v934_realtime_cache('v934:sports:')
    clients = {role: _login(a, {'client': user}, password, 'client') for role, user in users.items()}
    clients['ANON'] = a.app.test_client()
    captured = []

    def capture(sender, template, context, **kw):
        captured.append((template.name, context))

    template_rendered.connect(capture, a.app, weak=False)
    attempts = []

    def no_provider(*args, **kwargs):
        attempts.append(True)
        raise AssertionError('No provider call is allowed in this presentation acceptance')

    monkeypatch.setattr(odds, 'refresh_api_football_odds_if_due', no_provider)
    p = dict(a=a, db=db, current=[at], clients=clients, users=users, mids=mids,
             captured=captured, attempts=attempts, originals={})
    try:
        yield p
        assert not attempts
    finally:
        template_rendered.disconnect(capture, a.app)


def create_draft(p, size, blocked=False):
    c = p['clients']['ELITE']
    response = c.get('/combinadas')
    assert response.status_code == 200
    inputs = Forms(response.get_data(as_text=True))
    values = fields(inputs.manual())
    values['pick_ids'] = [next(x['value'] for x in inputs.choices if x['match_id'] == mid and 'disabled' not in x)
                          for mid in p['mids'][:size]]
    reviewed = c.post('/combinadas', data=values)
    assert reviewed.status_code == 200
    saving = Forms(reviewed.get_data(as_text=True)).save()
    saved = c.post('/combinadas', data=fields(saving))
    assert saved.status_code == 303
    with closing(sqlite3.connect(p['db'])) as conn:
        draft_id, original = conn.execute('SELECT id,payload_json FROM client_combi_drafts WHERE user_id=? ORDER BY created_at DESC LIMIT 1',
                                         (p['users']['ELITE']['id'],)).fetchone()
        if blocked:
            # The actual fixture/lifecycle reader must veto these selections.
            conn.execute('UPDATE matches SET status=? WHERE id IN (' + ','.join('?' for _ in p['mids'][:size]) + ')',
                         ('FT', *p['mids'][:size]))
            conn.commit()
    p['originals'][draft_id] = original
    url = '/combinadas?borrador=' + draft_id
    response = c.get(url)
    assert response.status_code == 200
    review = p['captured'][-1][1]['review']
    assert len(review['comparisons']) == size
    assert review['can_prepare'] is (not blocked)
    assert review['blocked_count'] == (size if blocked else 0)
    assert p['clients']['PRO'].get(url).status_code == 404
    assert p['clients']['FREE'].get(url).status_code == 404
    assert p['clients']['ANON'].get(url).status_code == 401
    return url, review


def open_page(browser, p, url, *, role='ELITE', width=390, height=844, javascript=False):
    owned = {**p, 'clients': {'elite': p['clients'][role]}}
    return open_owned_page(browser, owned, url=url, width=width, height=height,
                           javascript=javascript, assets_from_app=True)


def record(page, tmp_path, name, extra=None):
    observed = page.evaluate('''() => {
      const box = e => {if(!e)return null;const r=e.getBoundingClientRect();return {top:r.top,bottom:r.bottom,height:r.height};};
      const review=document.querySelector('[data-combi-review]');
      const status=review&&[...review.querySelectorAll(':scope>p')].find(e=>/No se prepara una combinada válida|La vista previa siguiente/.test(e.textContent));
      return {viewport:{width:innerWidth,height:innerHeight},scrollY,documentHeight:document.documentElement.scrollHeight,
        overflow:document.documentElement.scrollWidth>innerWidth,
        review:box(review),status:box(status),firstComparison:box(review&&review.querySelector('article')),
        comparisons:review?review.querySelectorAll('article').length:0,
        statusBeforeComparisons:!!(status&&(status.compareDocumentPosition(review.querySelector('article'))&Node.DOCUMENT_POSITION_FOLLOWING)),
        statusText:status&&status.textContent,outcomeAction:box(review&&review.querySelector(':scope>p>a')),
        emptyVisible:!!document.querySelector('[data-empty-dashboard]')&&!!document.querySelector('[data-empty-dashboard]').getClientRects().length};
    }''')
    observed.update(extra or {})
    (tmp_path/(name+'.json')).write_text(json.dumps(observed, ensure_ascii=False, indent=2), encoding='utf-8')
    page.screenshot(path=str(tmp_path/(name+'.png')))
    return observed


@pytest.mark.parametrize('role', ['ELITE', 'FREE', 'ANON'])
def test_empty_picks_explains_current_reader_before_details(browser, clarity, tmp_path, role):
    p = clarity
    c = p['clients'][role]
    assert c.get('/picks').status_code == 200
    ctx = p['captured'][-1][1]
    assert not ctx['data']['v925_picks']['picks']
    message = ctx['data']['pick_readiness']['message']
    context, page, requests, errors = open_page(browser, p, '/picks', role=role, width=390)
    try:
        observed = record(page, tmp_path, 'picks-'+role, {'readerMessage': message})
        empty = page.locator('[data-empty-dashboard]')
        assert empty.is_visible(), observed
        assert empty.get_by_text(message, exact=True).is_visible()
        link = empty.get_by_role('link')
        assert link.count() == 1
        link.focus()
        assert link.evaluate('e=>e===document.activeElement')
        href = link.get_attribute('href')
        assert href in {'/calendario', '/oportunidades'}
        with page.expect_navigation(wait_until='networkidle'):
            page.keyboard.press('Enter')
        assert page.url.endswith(href)
        assert not observed['overflow'] and not errors
    finally:
        context.close()


@pytest.mark.parametrize('blocked', [False, True])
@pytest.mark.parametrize('reopened', [False, True])
def test_reopened_draft_read_failure_withholds_unconfirmed_actions(browser, clarity, monkeypatch, tmp_path, blocked, reopened):
    p = clarity
    url, original = create_draft(p, 2, blocked)
    original_url = url
    if not reopened:
        from urllib.parse import urlencode
        first_leg = json.loads(p['originals'][original['draft_id']])['legs'][0]['id']
        url = '/combinadas?' + urlencode({'guardado':'1','pick':first_leg,'evidence':'not-current-evidence'})
    reads = []
    healthy_reader = store.read_center

    def unavailable(*args, **kwargs):
        reads.append(True)
        raise CombiError('STORAGE_UNAVAILABLE', 'No se pudo leer la información guardada.', 503)

    monkeypatch.setattr(store, 'read_center', unavailable)
    response = p['clients']['ELITE'].get(url)
    body = response.get_data(as_text=True)
    assert response.status_code == 503 and reads == [True]
    assert 'No se pudo leer la información guardada.' in body
    assert 'id="combi-manual-builder"' not in body
    assert 'href="#combi-manual-builder"' not in body
    assert 'id="combi-preview"' not in body
    assert 'href="#combi-preview"' not in body
    assert 'Guardar borrador privado' not in body
    assert 'Todavía no hay borradores privados guardados.' not in body
    assert 'Con el plan FREE' not in body
    assert 'Iniciar sesión' not in body
    assert 'Consulta tus borradores guardados abajo.' not in body
    assert 'La selección ha cambiado o ya no está disponible.' not in body
    context = browser.new_context(viewport={'width':390,'height':844},java_script_enabled=False)
    page = context.new_page()
    def serve(route):
        from urllib.parse import urlsplit
        target = urlsplit(route.request.url)
        assert target.hostname == 'clarity-unavailable.test' and route.request.method == 'GET'
        if target.path == '/combinadas':
            return route.fulfill(status=503,content_type='text/html; charset=utf-8',body=response.data)
        assert target.path.startswith('/static/')
        asset = p['clients']['ELITE'].get(target.path + ('?'+target.query if target.query else ''))
        return route.fulfill(status=asset.status_code,body=asset.data,content_type=asset.content_type)
    page.route('**/*',serve)
    try:
        assert page.goto('http://clarity-unavailable.test'+url,wait_until='networkidle').status == 503
        panel = page.locator('[data-combi-review]')
        assert panel.locator(':scope>article').count() == (2 if reopened else 0)
        assert panel.get_by_role('link').count() == 0
        if reopened:
            assert panel.get_by_text('No se han podido confirmar las opciones actuales para preparar este borrador.',exact=False).is_visible()
        else:
            assert page.get_by_text('La información de tu cuenta y tus borradores no se ha podido confirmar en esta lectura.',exact=False).is_visible()
        for i,leg in enumerate(original['comparisons'] if reopened else []):
            article = panel.locator(':scope>article').nth(i)
            assert article.locator('h3').inner_text() == leg['match']
            for reason in leg['reasons']:
                assert reason in article.inner_text()
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        page.screenshot(path=str(tmp_path/('read-unavailable-'+str(blocked)+'.png')))
        with closing(sqlite3.connect(p['db'])) as conn:
            assert conn.execute('SELECT payload_json FROM client_combi_drafts WHERE id=?',(original['draft_id'],)).fetchone()[0] == p['originals'][original['draft_id']]
        monkeypatch.setattr(store, 'read_center', healthy_reader)
        restored = p['clients']['ELITE'].get(original_url)
        assert restored.status_code == 200
        assert p['captured'][-1][1]['review'] == original
        assert ('Guardar borrador privado' in restored.get_data(as_text=True)) is (not blocked)
    finally:
        context.close()


@pytest.mark.parametrize('size,blocked', [(2,False),(15,False),(2,True),(15,True)])
@pytest.mark.parametrize('width,javascript', [(320,False),(390,True),(1440,False)])
def test_reopened_draft_outcome_precedes_every_selection(browser, clarity, tmp_path, size, blocked, width, javascript):
    p = clarity
    url, review = create_draft(p, size, blocked)
    context, page, requests, errors = open_page(browser, p, url+'#revision-borrador', width=width,
                                              height=844 if width<1000 else 900, javascript=javascript)
    try:
        observed = record(page, tmp_path, 'review-'+str(size)+'-'+str(blocked)+'-'+str(width)+'-'+str(javascript))
        panel = page.locator('[data-combi-review]')
        assert observed['statusBeforeComparisons'], observed
        assert not observed['overflow']
        assert panel.locator(':scope>article').count() == size
        if blocked:
            reasons = list(dict.fromkeys(reason for leg in review['comparisons'] for reason in leg['reasons']))
            summary = panel.get_by_role('list', name='Motivos que impiden preparar este borrador', exact=True)
            assert summary.locator('li').all_inner_texts() == reasons
            assert summary.evaluate('e=>!!(e.compareDocumentPosition(e.parentElement.querySelector("article"))&Node.DOCUMENT_POSITION_FOLLOWING)')
        for i, leg in enumerate(review['comparisons']):
            article = panel.locator(':scope>article').nth(i)
            assert article.locator('h3').inner_text() == leg['match']
            for reason in leg['reasons']:
                assert reason in article.inner_text()
        action = panel.get_by_role('link', name='Revisar selecciones' if blocked else 'Ir a la vista previa', exact=True)
        assert action.count() == 1
        nav = page.locator('.v933-mobile-bottom-nav')
        usable_bottom = nav.bounding_box()['y'] if nav.is_visible() else page.viewport_size['height']
        rect = action.bounding_box()
        assert rect['height'] >= 44 and rect['y'] + rect['height'] < usable_bottom
        action.focus()
        assert action.evaluate('e=>e===document.activeElement')
        with page.expect_event('framenavigated'):
            page.keyboard.press('Enter')
        assert page.url.endswith('#combi-manual-builder' if blocked else '#combi-preview')
        assert page.get_by_role('button', name='Guardar borrador privado', exact=True).count() == (0 if blocked else 1)
        with closing(sqlite3.connect(p['db'])) as conn:
            original = conn.execute('SELECT payload_json FROM client_combi_drafts WHERE id=?',(review['draft_id'],)).fetchone()[0]
        assert original == p['originals'][review['draft_id']]
        assert not errors
    finally:
        context.close()


