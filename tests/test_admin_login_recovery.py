"""Owned App coverage of Admin and client login recovery."""
from html.parser import HTMLParser
import pytest
from test_v1000_auth_layout_browser import auth_server


class Form(HTMLParser):
    def __init__(self):
        super().__init__(); self.fields = {}; self.links = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and attrs.get('name'):
            self.fields[attrs['name']] = attrs.get('value', '')
        if tag == 'a': self.links.append(attrs.get('href'))


def inspect(response):
    result = Form(); result.feed(response.get_data(as_text=True)); return result


@pytest.mark.parametrize('method', ['get', 'head'])
def test_cold_admin_form_does_not_initialize_catalogue(auth_server, monkeypatch, method):
    a, *_ = auth_server
    calls = []
    def unavailable():
        calls.append(True)
        raise RuntimeError('Owned catalogue unavailable')
    monkeypatch.setattr(a, 'initialize_once', unavailable)
    monkeypatch.setattr(a, 'APP_INITIALIZED', False)
    client = a.app.test_client()
    response = getattr(client, method)('/admin-login?next=/admin/picks')
    assert response.status_code == 200
    assert calls == []
    assert 'no-store' in response.headers['Cache-Control']
    assert response.headers.getlist('Set-Cookie')
    if method == 'get':
        assert inspect(response).fields['csrf_token']
        assert 'name="password"' in response.get_data(as_text=True)


def test_admin_post_keeps_initialization_csrf_and_authentication(auth_server, monkeypatch):
    a, _db, _origin, users, password, _ = auth_server
    calls = []
    original = a.initialize_once
    def initialize():
        calls.append(True); return original()
    monkeypatch.setattr(a, 'initialize_once', initialize)
    first = a.app.test_client()
    stale = inspect(first.get('/admin-login')).fields['csrf_token']
    second = a.app.test_client()
    rejected = second.post('/admin-login', data={'csrf_token': stale})
    assert rejected.status_code == 403
    assert calls
    current = inspect(second.get('/admin-login')).fields['csrf_token']
    response = second.post('/admin-login?next=/admin/picks', data={
        'csrf_token': current, 'login': users['admin']['email'], 'password': password})
    assert response.status_code == 302
    assert response.headers['Location'] == '/admin/picks'
    with second.session_transaction() as state:
        assert state['user_id'] == users['admin']['id']
        assert state['auth_session_id']
    replay = second.post('/admin-login', data={'csrf_token': current})
    assert replay.status_code == 403
    assert second.get('/admin-login?next=https://outside.invalid/').headers['Location'].startswith('/admin')

@pytest.mark.parametrize('target', ['/admin/picks', 'https://outside.invalid/', '//outside.invalid/'])
def test_rejected_form_has_safe_get_recovery_without_replaying_values(auth_server, target):
    a, *_ = auth_server
    client = a.app.test_client()
    from urllib.parse import urlencode, urlsplit, parse_qs
    response = client.post('/admin-login?' + urlencode({'next': target}), data={
        'csrf_token': 'owned-stale-token', 'login': 'owned-private-login', 'password': 'owned-private-password'})
    assert response.status_code == 403
    html = response.get_data(as_text=True)
    assert 'Abrir acceso Admin' in html
    assert 'owned-private' not in html and 'owned-stale-token' not in html
    link = next(h for h in inspect(response).links if urlsplit(h).path == '/admin-login')
    assert parse_qs(urlsplit(link).query)['next'] == [target if target.startswith('/admin/') else '/admin/control-center']
    fresh = client.get(link)
    assert fresh.status_code == 200 and inspect(fresh).fields['csrf_token']
    assert 'no-store' in response.headers['Cache-Control']


def test_json_rejection_preserves_existing_contract(auth_server):
    a, *_ = auth_server
    response = a.app.test_client().post('/admin-login', json={'csrf_token': 'owned-invalid'})
    assert response.status_code == 403
    assert response.get_json()['error'] == 'csrf_required'


@pytest.mark.parametrize('width', [320, 360, 390, 768, 1440])
def test_recovery_keyboard_and_layout_on_real_owned_server(auth_server, width):
    import os
    from playwright.sync_api import sync_playwright
    _a, _db, origin, *_ = auth_server
    external = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('NEMESIS_QA_CHROMIUM') or pw.chromium.executable_path)
        context = browser.new_context(viewport={'width': width, 'height': 900}, reduced_motion='reduce')
        def boundary(route):
            if route.request.url.startswith(origin + '/'): route.continue_()
            else: external.append(route.request.url.split('?')[0]); route.abort()
        context.route('**/*', boundary)
        page = context.new_page()
        assert page.goto(origin + '/admin-login').status == 200
        page.locator('input[name=login]').fill('owned-browser')
        page.locator('input[name=password]').fill('owned-not-a-user')
        page.locator('input[name=csrf_token]').evaluate("el=>el.value='owned-invalid'")
        with page.expect_navigation() as navigation:
            page.locator('button[type=submit]').click()
        assert navigation.value.status == 403
        link = page.get_by_role('link', name='Abrir acceso Admin')
        link.focus()
        assert link.evaluate('el=>el===document.activeElement')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2')
        with page.expect_navigation() as recovery:
            page.keyboard.press('Enter')
        assert recovery.value.status == 200
        assert page.locator('input[name=csrf_token]').input_value() != 'owned-invalid'
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2')
        assert not external
        context.close(); browser.close()


@pytest.mark.parametrize('path, target, wanted', [
    ('/cliente-login', '/picks', '/picks'),
    ('/entrar', '/calendario', '/calendario'),
    ('/login', '/combinadas', '/combinadas'),
    ('/cliente-login', '//outside.invalid', '/app'),
    ('/cliente-login', '/admin/users', '/app'),
    ('/cliente-login', '/picks?private=owned-private', '/app'),
    ('/cliente-login', '/logout', '/app'),
])
def test_client_html_recovery_preserves_only_an_internal_destination(auth_server, path, target, wanted):
    from urllib.parse import urlsplit, parse_qs
    a, _, _, users, password, _ = auth_server
    first = a.app.test_client()
    stale = inspect(first.get('/cliente-login')).fields['csrf_token']
    client = a.app.test_client()
    rejected = client.post(path, data={'csrf_token':stale, 'login':'owned-private',
        'password': password, 'next':target, 'remember_device':'1'}, headers={'Accept':'text/html'})
    assert rejected.status_code == 403 and rejected.mimetype == 'text/html'
    assert 'no-store' in rejected.headers['Cache-Control']
    html = rejected.get_data(as_text=True)
    assert 'Abrir un nuevo formulario' in html
    assert all(value not in html for value in (stale,'owned-private',password,'outside.invalid'))
    doc = inspect(rejected)
    assert not {'login','password','remember_device','next'} & doc.fields.keys()
    link, = [h for h in doc.links if h and h.startswith('/cliente-login?next=')]
    assert parse_qs(urlsplit(link).query) == {'next':[wanted]}
    with client.session_transaction() as state:
        assert not state.get('user_id') and not state.get('auth_session_id')
    opened = client.get(link)
    # The independent language form also has a next field. Only inspect the login submission.
    class LoginFields(Form):
        in_login = False

        def handle_starttag(self, tag, attrs):
            if tag == 'form':
                self.in_login = dict(attrs).get('action') == '/cliente-login'
            elif self.in_login:
                super().handle_starttag(tag, attrs)

        def handle_endtag(self, tag):
            if tag == 'form':
                self.in_login = False

    form = LoginFields()
    form.feed(opened.get_data(as_text=True))
    assert opened.status_code == 200 and form.fields['csrf_token'] != stale
    assert form.fields['next'] == wanted and not form.fields['login'] and not form.fields['password']
    if target == '/picks':
        response = client.post('/cliente-login', data={'login': users['client']['email'],
            'password':password, 'csrf_token': form.fields['csrf_token'], 'next':form.fields['next']})
        assert response.status_code == 302 and response.headers['Location'] == wanted
        with client.session_transaction() as state:
            assert state['user_id'] == users['client']['id']


def test_client_recovery_keeps_json_api_and_other_forms(auth_server):
    a, *_ = auth_server
    client = a.app.test_client()
    for path in ('/cliente-login', '/api/unknown-client-recovery'):
        response = client.post(path, json={'csrf_token':'owned-invalid'})
        assert response.status_code == 403 and response.get_json()['error']=='csrf_required'
    for path,accept in (('/registro','text/html'),('/cliente-login','application/json')):
        response = client.post(path, data={'csrf_token':'owned-invalid'},headers={'Accept':accept})
        assert response.status_code == 403 and response.mimetype=='text/plain'
        assert 'Abrir un nuevo formulario' not in response.get_data(as_text=True)


@pytest.mark.parametrize('width,height,js,locale,label', [
    (320, 640, False, 'es-ES', 'Abrir un nuevo formulario'),
    (390, 844, True, 'en-US', 'Open a new form'),
    (1360, 638, True, 'fr-FR', 'Ouvrir un nouveau formulaire'),
])
def test_client_recovery_keyboard_single_fresh_get(auth_server, tmp_path, width, height, js, locale, label):
    import os
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    _a, _db, origin, *_ = auth_server
    external, documents = [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('NEMESIS_QA_CHROMIUM') or pw.chromium.executable_path)
        context = browser.new_context(viewport={'width': width, 'height': height},
                                      locale=locale, java_script_enabled=js, reduced_motion='reduce', service_workers='block')
        def boundary(route):
            request = route.request
            if request.url.startswith(origin + '/'):
                if request.resource_type=='document':
                    documents.append((request.method,urlsplit(request.url).path))
                return route.continue_()
            external.append(request.method)
            return route.abort()
        context.route('**/*', boundary)
        try:
            page = context.new_page()
            assert page.goto(origin+'/cliente-login?next=/picks').status == 200
            form = page.locator('form[action="/cliente-login"]')
            form.locator('input[name=login]').fill('owned-private')
            form.locator('input[name=password]').fill('owned-password')
            context.clear_cookies()
            with page.expect_navigation() as denied:
                form.locator('button[type=submit]').click()
            assert denied.value.status == 403
            assert denied.value.headers['content-language'] == locale[:2]
            link = page.get_by_role('link', name=label, exact=True)
            link.focus()
            assert link.evaluate('el=>el===document.activeElement')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert link.bounding_box()['y']+link.bounding_box()['height'] < height-60
            page.screenshot(path=str(tmp_path/'recovery.png'))
            with page.expect_navigation() as fresh:
                page.keyboard.press('Enter')
            assert fresh.value.status == 200
            assert form.locator('input[name=csrf_token]').input_value()
            assert form.locator('input[name=next]').input_value() == '/picks'
            assert not form.locator('input[name=login]').input_value()
            assert not form.locator('input[name=password]').input_value()
            assert documents==[('GET','/cliente-login'),('POST','/cliente-login'),('GET','/cliente-login')]
            assert not external
        finally:
            context.close()
            browser.close()
