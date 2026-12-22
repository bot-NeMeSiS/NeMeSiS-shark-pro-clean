"""Only the existing supervised local application and owned databases."""
from contextlib import closing
import sqlite3
import pytest
from test_v1000_auth_layout_browser import auth_server
from test_directo_render_context import owned_directo,client_for
from engines.api_exploitation_engine import ensure_api_exploitation_schema

MATCH={'id':'af-980000021','external_id':'980000021'}
GENERIC='SELECT * FROM api_football_fixture_index'
def is_lookup(sql):
    return GENERIC in sql and 'COALESCE(fixture_id' in sql
def setup_index(own):
    a,path,*_=own
    ensure_api_exploitation_schema(str(path))
    with closing(sqlite3.connect(path)) as c,c:
        c.execute("""INSERT INTO api_football_fixture_index(id,fixture_id,internal_match_id,league_id,home_team_id,away_team_id,last_seen_at)
          VALUES('z-first','980000021','af-980000021','140','541','529','2026-01-01')""")
        c.execute("""INSERT INTO api_football_fixture_index(id,fixture_id,internal_match_id,league_id,home_team_id,away_team_id,last_seen_at)
          VALUES('z-next','980000022','af-980000022','141','541','529','2026-01-02')""")
    return a,path

def test_real_match_page_one_generic_lookup_per_read(owned_directo, monkeypatch):
    a,path=setup_index(owned_directo)
    c=client_for(owned_directo,'anonymous')
    sql=[]
    original=a.request_read_db
    def read():
        db=original()
        if db is not None:db.set_trace_callback(sql.append)
        return db
    monkeypatch.setattr(a,'request_read_db',read)
    for route in ('/match/af-980000021','/partido/af-980000021'):
        sql.clear()
        resp=c.get(route)
        assert resp.status_code==200
        generic=[q for q in sql if is_lookup(q)]
        assert len(generic)==1, len(generic)
        assert len([q for q in sql if GENERIC in q and 'WHERE internal_match_id=' in q])==1
        assert 'Real Madrid' in resp.get_data(as_text=True)

def test_recheck_on_external_commit_replace_then_remove(owned_directo):
    a,path=setup_index(owned_directo)
    with a.app.test_request_context('/match/af-980000021'):
        first=a._cached_api_fixture_identity(MATCH)
        assert first['id']=='z-first'
        first['league_id']='poison'
        assert a._cached_api_fixture_identity(MATCH)['league_id']=='140'
        with closing(sqlite3.connect(path)) as writer,writer:
            writer.execute("UPDATE api_football_fixture_index SET internal_match_id='af-980000021' WHERE id='z-next'")
        assert a._cached_api_fixture_identity(MATCH)['id']=='z-next'
        assert a._cached_statistics_fixture_identity(MATCH)[1]==['980000022']
        with closing(sqlite3.connect(path)) as writer,writer:
            writer.execute("DELETE FROM api_football_fixture_index WHERE id LIKE 'z-%'")
        assert a._cached_api_fixture_identity(MATCH)=={}
        with closing(sqlite3.connect(path)) as writer,writer:
            writer.execute("INSERT INTO api_football_fixture_index(id,fixture_id,internal_match_id) VALUES('z-reappears','980000021','af-980000021')")
        assert a._cached_api_fixture_identity(MATCH)['id']=='z-reappears'

def test_subject_change_request_and_transaction_are_not_hits(owned_directo):
    a,path=setup_index(owned_directo)
    with a.app.test_request_context('/match/af-980000021'):
        assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
        assert a._cached_api_fixture_identity(dict(MATCH,external_id='980000022'))['id']=='z-next'
        assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
        db=a.request_read_db()
        sql=[]
        db.set_trace_callback(sql.append)
        db.execute('BEGIN')
        try:
            assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
            assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
            assert db.in_transaction
        finally:db.rollback()
        assert len(list(filter(is_lookup,sql)))==2
        a.close_request_read_db()
        replacement=a.request_read_db()
        assert replacement is not db
        sql.clear()
        replacement.set_trace_callback(sql.append)
        assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
        assert len(list(filter(is_lookup,sql)))==1

@pytest.mark.parametrize('url,method',[('/','GET'),('/match/af-980000021','HEAD')])
def test_other_paths_not_reduced(owned_directo,url,method):
    a,path=setup_index(owned_directo)
    with a.app.test_request_context(url,method=method):
        sql=[]
        a.request_read_db().set_trace_callback(sql.append)
        for _ in range(2):
            assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
        assert len(list(filter(is_lookup,sql)))==2


def test_version_read_unavailable_keeps_real_lookup(owned_directo):
    a,path=setup_index(owned_directo)
    with a.app.test_request_context('/match/af-980000021'):
        connection=a.request_read_db()
        sql=[]
        connection.set_trace_callback(sql.append)
        def policy(operation, name, *args):
            if operation==sqlite3.SQLITE_PRAGMA and name=='data_version':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        connection.set_authorizer(policy)
        try:
            for _ in range(2):
                assert a._cached_api_fixture_identity(MATCH)['id']=='z-first'
            assert len(list(filter(is_lookup,sql)))==2
        finally:
            connection.set_authorizer(None)

def test_commit_between_lineups_and_standings_real_route(owned_directo,monkeypatch):
    a,path=setup_index(owned_directo)
    client=client_for(owned_directo,'anonymous')
    old=a._cached_lineups_for_match
    original=a._cached_api_fixture_identity
    calls=[]
    def lineup(m,*args,**kw):
        result=old(m,*args,**kw)
        with closing(sqlite3.connect(path)) as writer,writer:
            writer.execute("UPDATE api_football_fixture_index SET league_id='88' WHERE id='z-first'")
        return result
    def capture(m):
        identity=original(m)
        calls.append(identity.get('league_id'))
        return identity
    monkeypatch.setattr(a,'_cached_api_fixture_identity',capture)
    monkeypatch.setattr(a,'_cached_lineups_for_match',lineup)
    assert client.get('/partido/af-980000021').status_code==200
    assert calls==['140','88','88']


@pytest.mark.parametrize('missing,width', [('home',320),('away',1360)])
def test_missing_team_never_takes_customer_to_calendar_or_placeholder(owned_directo, missing, width):
    from flask import template_rendered
    from test_picks_read_path_efficiency import business_state
    from playwright.sync_api import sync_playwright
    from browser_http_server import owned_http_server
    import os
    from urllib.parse import urlsplit

    app, path, *_ = owned_directo
    known = 'away' if missing == 'home' else 'home'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE matches SET {missing}_team='', {missing}_team_id=NULL, raw_json='{{}}' WHERE id=?",
                   (MATCH['id'],))
    before = business_state(path)
    rendered = []
    def observe(sender, template, context, **kw):
        if template.name == 'match_detail.html':
            rendered.append(context['match_context'])
    with template_rendered.connected_to(observe,app.app):
        response = app.app.test_client().get('/match/'+MATCH['id'])
    assert response.status_code == 200 and len(rendered) == 1
    teams = rendered[0]['teams']
    assert teams[known]['href'] == ('/team/Barcelona' if known == 'away' else '/team/Real%20Madrid')
    assert teams[missing]['name'] and not teams[missing]['href'], (teams[missing], rendered[0]['match'].get('_raw_'+missing+'_team'))
    assert b'data-entity-contract="team"' in response.data
    with owned_http_server(app.app) as server, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get('NEMESIS_QA_CHROMIUM'))
        origin = 'http://127.0.0.1:'+str(server.server_port)
        try:
            page = browser.new_page(viewport={'width':width,'height':844},java_script_enabled=False)
            blocked = []
            def restrict(route):
                if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                    blocked.append(route.request.resource_type)
                    return route.abort()
                return route.continue_()
            page.route('**/*',restrict)
            assert page.goto(origin+'/partido/'+MATCH['id']).status == 200
            unknown = page.locator('[data-match-side="'+missing+'"]')
            assert unknown.count() == 1 and unknown.locator('strong').inner_text() == teams[missing]['name']
            assert unknown.evaluate("node=>node.tabIndex===-1 && !node.closest('a') && !node.hasAttribute('data-entity-contract')")
            other = page.locator('[data-match-side="'+known+'"]')
            assert other.get_attribute('href') == teams[known]['href']
            assert other.get_attribute('data-entity-contract') == 'team'
            related = page.locator('[data-match-region="related-teams"]')
            assert related.locator('a').count() == 1
            assert related.locator('a').get_attribute('href') == teams[known]['href']
            assert teams[missing]['name'] in related.inner_text()
            assert page.locator('.v944-back-link').get_attribute('href') == '/calendar'
            page.locator('.v944-back-link').focus()
            for _ in range(3):
                page.keyboard.press('Tab')
                if other.evaluate('node=>document.activeElement===node'):
                    break
            assert other.evaluate('node=>document.activeElement===node')
            assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
            assert not blocked
        finally:
            browser.close()
    assert before == business_state(path)


@pytest.mark.parametrize('team_id, name, target', [
    ('541', '', '/team/api_football:team:541'),
    (None, '', ''),
    (None, 'Real Madrid', '/team/Real%20Madrid'),
])
def test_match_team_destination_requires_own_name_or_scoped_id(team_id, name, target):
    from engines.match_context_engine import build_match_context
    match = dict(MATCH, source='api_football', home_team_id=team_id, away_team_id='529',
                 home_team=name or 'Equipo local', _raw_home_team=name, away_team='Barcelona')
    context = build_match_context({'match': match})
    assert context['teams']['home']['href'] == target
    assert context['teams']['away']['href'] == '/team/api_football:team:529'
