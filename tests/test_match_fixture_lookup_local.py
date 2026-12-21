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

