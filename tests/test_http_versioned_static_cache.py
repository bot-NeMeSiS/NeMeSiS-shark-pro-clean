"""Regression coverage for safe HTTP caching of versioned public static assets."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_service_worker_keeps_private_navigation_out_of_cache_storage():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    start = source.index("def service_worker():")
    end = source.index("def pwa_install_guide_page():", start)
    route = source[start:end]
    assert "req.mode==='navigate'" in route
    assert "cache:'no-store'" in route
    assert "caches.open" not in route
    assert "cache.put" not in route
    assert "cache.match" not in route
    assert "url.pathname.startsWith('/static/')" in route
    assert "url.searchParams.has('v')" in route
    assert "cache:'force-cache'" in route


def test_versioned_css_gets_long_lived_immutable_http_cache(app_module):
    client = app_module.app.test_client()
    response = client.get("/static/app.css?v=qa-performance")
    assert response.status_code == 200
    cache_control = response.headers.get("Cache-Control", "")
    assert "public" in cache_control
    assert "max-age=31536000" in cache_control
    assert "immutable" in cache_control


def test_unversioned_css_is_not_promoted_to_immutable(app_module):
    client = app_module.app.test_client()
    response = client.get("/static/app.css")
    assert response.status_code == 200
    assert "immutable" not in response.headers.get("Cache-Control", "")


def test_private_html_and_api_cache_contract_remains_no_store(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "current_session_user", lambda: {"id": "qa", "role": "CLIENT", "membership": "FREE"})
    with app_module.app.test_request_context("/api/client/success"):
        app_module.session["user_id"] = "qa"
        response = app_module.app.make_response(("{}", 200, {"Content-Type": "application/json"}))
        response = app_module.apply_security_headers_and_csrf(response)
        assert "no-store" in response.headers.get("Cache-Control", "")



def _realtime_script_src(app_module):
    import re
    from html import unescape
    from flask import render_template
    with app_module.app.test_request_context('/directo'):
        body=render_template('base.html', data={})
    sources=re.findall(r'<script[^>]+src="([^"]*v934-realtime\.js[^"]*)"', body)
    assert len(sources)==1
    return unescape(sources[0])


def test_realtime_script_url_changes_with_the_served_bytes(app_module, monkeypatch, tmp_path):
    from hashlib import sha256
    from urllib.parse import parse_qs, urlsplit
    static=tmp_path/'static';static.mkdir()
    asset=static/'v934-realtime.js'
    monkeypatch.setattr(app_module.app,'static_folder',str(static))
    client=app_module.app.test_client()
    seen=[]
    for content in (b'window.ownedRealtimeRevision=1;', b'window.ownedRealtimeRevision=2;'):
        asset.write_bytes(content)
        src=_realtime_script_src(app_module)
        response=client.get(src)
        assert response.status_code==200 and response.data==content
        assert 'immutable' in response.headers['Cache-Control']
        seen.append((src,sha256(content).hexdigest()))
    assert seen[0][0]!=seen[1][0], 'Changed updater bytes reused one year-long immutable URL'
    for src,digest in seen:
        assert parse_qs(urlsplit(src).query)=={'v':[digest]}



def test_realtime_script_missing_or_oversized_omits_immutable_version(app_module, monkeypatch, tmp_path):
    from urllib.parse import urlsplit
    static=tmp_path/'static';static.mkdir()
    monkeypatch.setattr(app_module.app,'static_folder',str(static))
    asset=static/'v934-realtime.js'
    for content in (None,b'',b'x'*(1024*1024+1)):
        if content is not None:
            asset.write_bytes(content)
        src=_realtime_script_src(app_module)
        assert not urlsplit(src).query
        if content is not None:
            response=app_module.app.test_client().get(src)
            assert 'immutable' not in response.headers.get('Cache-Control','')


def test_realtime_script_read_failure_does_not_reuse_fixed_version(app_module, monkeypatch, tmp_path):
    import builtins
    from urllib.parse import urlsplit
    static=tmp_path/'static';static.mkdir()
    asset=static/'v934-realtime.js';asset.write_bytes(b'window.owned=1;')
    monkeypatch.setattr(app_module.app,'static_folder',str(static))
    original=builtins.open
    def fail_asset(path,*args,**kwargs):
        if str(path)==str(asset):
            raise OSError('OWNED_READ_DENIED')
        return original(path,*args,**kwargs)
    monkeypatch.setattr(builtins,'open',fail_asset)
    assert not urlsplit(_realtime_script_src(app_module)).query


def test_realtime_script_unchanged_asset_reuses_bounded_digest(app_module, monkeypatch, tmp_path):
    import builtins
    static=tmp_path/'static';static.mkdir()
    asset=static/'v934-realtime.js';asset.write_bytes(b'window.owned=1;')
    monkeypatch.setattr(app_module.app,'static_folder',str(static))
    app_module._realtime_script_digest.cache_clear()
    original=builtins.open;reads=[]
    def count_asset(path,*args,**kwargs):
        if str(path)==str(asset):
            reads.append(path)
        return original(path,*args,**kwargs)
    monkeypatch.setattr(builtins,'open',count_asset)
    first=_realtime_script_src(app_module)
    assert _realtime_script_src(app_module)==first
    assert len(reads)==1
