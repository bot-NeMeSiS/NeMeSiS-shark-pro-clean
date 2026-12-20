"""FREE comparison identity through the normal isolated App session."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import sqlite3

from flask import template_rendered
import pytest
from werkzeug.security import generate_password_hash
from test_combi_routes_and_browser import browser
from test_prediction_receipt_admin import _login
from test_tipster_customer_journey import open_owned_page


@pytest.mark.parametrize('role', ['ANON', 'FREE', 'PRO', 'ELITE', 'NULL'])
def test_membership_identity_comes_from_actual_session(browser, app_module, tmp_path, role):
    a = app_module
    assert a.local_safe_mode_enabled()
    assert Path(a.DB_PATH).resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    a.seed_core()
    at = datetime.now(timezone.utc)
    if role == 'ANON':
        c = a.app.test_client()
    else:
        prefix = 'owned-membership-' + secrets.token_hex(8)
        user = {'id': prefix, 'email': prefix + '@example.invalid'}
        password = secrets.token_urlsafe(24)
        with closing(sqlite3.connect(a.DB_PATH)) as conn, conn:
            conn.execute('INSERT INTO users(id,name,username,email,password_hash,role,membership,membership_source,membership_expires_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (user['id'], 'Cliente de prueba', user['id'], user['email'], generate_password_hash(password),
                 'FREE' if role == 'NULL' else role, None if role == 'NULL' else role,
                 'LOCAL_SAFE_QA', (at + timedelta(days=30)).isoformat(), at.isoformat()))
        c = _login(a, {'client': user}, password, 'client')
    captured = []
    def capture(sender, template, context, **kw):
        captured.append(context)
    template_rendered.connect(capture, a.app, weak=False)
    try:
        assert c.get('/membresias').status_code == 200
        current = captured[-1]['current_user']
        assert (current is None) is (role == 'ANON')
        if role == 'NULL':
            assert current['membership'] == 'FREE'
        p = {'a': a, 'clients': {'elite': c}, 'current': [at]}
        context, page, requests, errors = open_owned_page(browser, p, url='/membresias',
            width=390, height=844, javascript=False, assets_from_app=True)
        try:
            plans = page.locator('#v936-plan-comparison')
            free = plans.locator('article').first
            assert free.locator('.v933-status-chip').get_by_text('Plan actual', exact=True).count() == (1 if role in {'FREE','NULL'} else 0)
            assert free.get_by_role('link', name='Crear cuenta', exact=True).count() == (1 if role == 'ANON' else 0)
            if role in {'PRO','ELITE'}:
                action = free.get_by_role('link', name='Ir a mi cuenta', exact=True)
                assert action.get_attribute('href') == '/mi-cuenta'
            elif role == 'ANON':
                action = free.get_by_role('link', name='Crear cuenta', exact=True)
                assert action.get_attribute('href') == '/registro'
            else:
                action = free.get_by_role('button', name='Plan actual', exact=True)
                assert action.is_disabled()
            assert plans.locator('form').count() == 0
            assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
            if role not in {'FREE','NULL'}:
                action.focus()
                assert action.evaluate('e=>e===document.activeElement')
            page.screenshot(path=str(tmp_path/('membership-'+role+'.png')))
            (tmp_path/('membership-'+role+'.json')).write_text(json.dumps({
                'role':role,'actualSessionMembership':(current or {}).get('membership'),
                'checkoutForms':0,'viewport':{'width':390,'height':844},
                'productionAcceptance':False},indent=2),encoding='utf-8')
            assert not errors
        finally:
            context.close()
    finally:
        template_rendered.disconnect(capture, a.app)
