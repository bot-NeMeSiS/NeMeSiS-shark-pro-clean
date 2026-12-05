"""Static publisher ownership only; real cold App guards, no advertising calls."""
from html.parser import HTMLParser
from pathlib import Path
import sqlite3

import pytest


PUBLISHER = 'ca-pub-2263390940434062'
SELLER = b'google.com, pub-2263390940434062, DIRECT, f08c47fec0942fa0\n'


@pytest.fixture
def cold(app_module, monkeypatch):
    a = app_module
    assert a.local_safe_mode_enabled()
    monkeypatch.setattr(a, 'APP_INITIALIZED', False)
    monkeypatch.setattr(a, '_SEEDED_DB_PATH', '')
    def forbidden(*args, **kwargs):
        pytest.fail('static ownership request touched initialization or SQLite')
    for name in ('initialize_once', 'init_db', 'seed_core', 'db', 'request_read_db'):
        monkeypatch.setattr(a, name, forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    return a


@pytest.mark.parametrize('method', ['GET', 'HEAD'])
@pytest.mark.parametrize('session_role', [None, 'FREE', 'PRO', 'ELITE', 'ADMIN'])
def test_root_seller_record_is_public_and_cold_without_database(cold, method, session_role):
    a = cold
    client = a.app.test_client()
    if session_role:
        # A signed role value is not proof of membership; this public file must
        # have no dependency on either role values or user database lookups.
        with client.session_transaction() as session:
            session.update(user_id='owned-static-reader', user_role=session_role,
                           membership=session_role)
    response = client.open('/ads.txt', method=method)
    assert response.status_code == 200
    assert response.mimetype == 'text/plain'
    assert response.headers['Content-Length'] == str(len(SELLER))
    assert response.data == (SELLER if method == 'GET' else b'')
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert not a.APP_INITIALIZED and a._SEEDED_DB_PATH == ''


class Head(HTMLParser):
    def __init__(self):
        super().__init__()
        self.publishers = []
        self.scripts = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'meta' and attrs.get('name') == 'google-adsense-account':
            self.publishers.append(attrs)
        if tag == 'script':
            self.scripts.append(attrs.get('src', ''))


@pytest.mark.parametrize('path,role', [('/', None), ('/picks', 'FREE'),
    ('/combinadas', 'PRO'), ('/picks', 'ELITE'), ('/admin', 'ADMIN')])
def test_shared_head_renders_only_public_ownership_meta(app_module, path, role):
    a = app_module
    assert a.local_safe_mode_enabled()
    source = (Path(a.app.template_folder) / 'base.html')
    if not source.is_absolute():
        source = Path(a.app.root_path) / source
    source = source.read_text(encoding='utf-8')
    head = source.split('<head>', 1)[1].split('</head>', 1)[0]
    with a.app.test_request_context(path):
        rendered = a.app.jinja_env.from_string(head).render(
            current_user={'membership': role} if role else None,
            csrf_token=lambda: 'owned-head-token')
    parsed = Head()
    parsed.feed(rendered)
    assert parsed.publishers == [{'name': 'google-adsense-account', 'content': PUBLISHER}]
    assert not any('googlesyndication' in value or 'adsbygoogle' in value for value in parsed.scripts)
    assert 'adsbygoogle' not in source and 'data-ad-slot' not in source


def test_static_route_does_not_exempt_post_csrf_or_private_admin(app_module):
    assert app_module.local_safe_mode_enabled()
    client = app_module.app.test_client()
    post = client.post('/ads.txt')
    assert post.status_code == 403 and post.data != SELLER
    admin = client.get('/api/admin/provider-health')
    assert admin.status_code in {401, 403}
