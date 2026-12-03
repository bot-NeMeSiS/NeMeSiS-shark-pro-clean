"""Canonical startup generation: real cleanup, owned SQLite and actual lifecycle."""
import sqlite3

import pytest

from engines import startup_cleanup_generation as generation


SCHEMA = "CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,source TEXT,status TEXT,raw_json TEXT)"


@pytest.fixture
def owned(app_module):
    conn = sqlite3.connect(":memory:")
    conn.execute(SCHEMA)
    conn.execute("INSERT INTO matches VALUES('real','Real Norte','Real Sur','api_football','NS','{}')")
    conn.commit()
    conn.execute("BEGIN")
    try:
        yield conn, app_module
    finally:
        conn.close()


def run(conn, app, cursor=None):
    return generation.run_startup_cleanup(cursor or conn.cursor(), app.cleanup_fake_matches,
                                          app.normalized_label, app.FAKE_TEAM_NAMES)


def state(conn):
    return conn.execute(f"SELECT generation,validated_generation,policy_hash,schema_cookie FROM {generation.STATE}").fetchone()


def test_first_full_then_skip_and_status_noops_keep_certificate(owned):
    conn, app = owned
    sql = []
    conn.set_trace_callback(sql.append)
    assert run(conn, app) == 0
    before = state(conn)
    assert before[0] == before[1] == 0
    assert run(conn, app) == 0
    conn.execute("UPDATE matches SET status='1H',raw_json='new'")
    conn.execute("UPDATE matches SET id=id,home_team=home_team,away_team=away_team,source=source")
    assert state(conn) == before
    assert run(conn, app) == 0
    assert sql.count(generation.FULL_READ) == 1
    assert conn.in_transaction
    assert not any(s.strip().upper() in {'COMMIT', 'END', 'BEGIN'} for s in sql)


@pytest.mark.parametrize('field,value', [('id','b'), ('home_team','Equipo A'),
    ('away_team','Equipo B'), ('source',' SÃƒÆ’Ã†â€™ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â°ED\t ESTRUCTURAL '),
    ('home_team',None), ('source',sqlite3.Binary(b'api_football'))])
def test_predicate_fields_type_and_unicode_invalidate_real_cleanup(owned, field, value):
    conn, app = owned
    assert run(conn, app) == 0
    previous = state(conn)[0]
    conn.execute(f"UPDATE matches SET {field}=?", (value,))
    assert state(conn)[0] == previous + 1
    sql = []
    conn.set_trace_callback(sql.append)
    run(conn, app)
    assert sql.count(generation.FULL_READ) == 1


@pytest.mark.parametrize('recursive',[0,1])
def test_replace_and_candidate_deletion_need_another_empty_full(owned, recursive):
    conn, app = owned
    conn.execute(f'PRAGMA recursive_triggers={recursive}')
    assert run(conn, app) == 0
    conn.execute("INSERT OR REPLACE INTO matches VALUES('real','Equipo A','Sur','api_football','NS','{}')")
    assert state(conn)[0] > state(conn)[1]
    assert run(conn, app) == 1
    assert state(conn)[0] > state(conn)[1]
    assert run(conn, app) == 0
    assert state(conn)[0] == state(conn)[1]
    sql = []
    conn.set_trace_callback(sql.append)
    assert run(conn, app) == 0
    assert generation.FULL_READ not in sql


def test_caller_rollback_reverts_data_generation_and_mark(owned):
    conn, app = owned
    run(conn, app)
    conn.commit()
    original = state(conn)
    conn.execute('BEGIN')
    conn.execute("INSERT INTO matches VALUES('new','Norte','Sur','api_football','NS','{}')")
    run(conn, app)
    assert state(conn) != original
    conn.rollback()
    assert state(conn) == original
    assert conn.execute("SELECT id FROM matches").fetchall() == [('real',)]


def test_interleaved_fetch_write_cannot_certify_later_generation(owned):
    conn, app = owned
    class InsertDuringRead(sqlite3.Cursor):
        inserted = False
        def fetchmany(self, size):
            rows = super().fetchmany(size)
            if rows and not self.inserted:
                self.inserted = True
                self.connection.execute("INSERT INTO matches VALUES('late','Norte','Sur','api_football','NS','{}')")
            return rows
    assert run(conn, app, conn.cursor(factory=InsertDuringRead)) == 0
    assert state(conn)[1] is None
    assert run(conn, app) == 0
    assert state(conn)[0] == state(conn)[1]


def test_failed_read_returning_zero_does_not_certify(owned):
    conn, app = owned
    class FailedRead(sqlite3.Cursor):
        def fetchmany(self, size):
            raise sqlite3.OperationalError('owned read failure')
    assert run(conn, app, conn.cursor(factory=FailedRead)) == 0
    assert state(conn)[1] is None


def test_failed_delete_keeps_caller_work_and_no_mark(owned):
    conn, app = owned
    conn.execute("UPDATE matches SET home_team='Equipo A'")
    conn.set_authorizer(lambda action, table, *args:
        sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_DELETE and table == 'matches' else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError):
        run(conn, app)
    conn.set_authorizer(None)
    assert conn.in_transaction and state(conn)[1] is None
    assert conn.execute('SELECT home_team FROM matches').fetchone()[0] == 'Equipo A'


def test_null_candidate_id_keeps_legacy_count_and_never_certifies(owned):
    conn, app = owned
    conn.execute("INSERT INTO matches VALUES(NULL,'Equipo A','Sur','api_football','NS','{}')")
    assert run(conn, app) == 1
    assert state(conn)[1] is None
    assert conn.execute('SELECT count(*) FROM matches WHERE id IS NULL').fetchone()[0] == 1


@pytest.mark.parametrize('bad',[None,-1,'unknown',generation.MAX_GENERATION])
def test_unknown_overflow_counter_requires_full(owned, bad):
    conn, app = owned
    run(conn, app)
    conn.execute(f'UPDATE {generation.STATE} SET generation=?',(bad,))
    sql = []
    conn.set_trace_callback(sql.append)
    assert run(conn, app) == 0
    assert sql.count(generation.FULL_READ) == 1
    assert state(conn)[0] == bad


def test_policy_change_and_drop_recreate_require_full(owned, monkeypatch):
    conn, app = owned
    run(conn, app)
    for name in generation.TRIGGERS:
        conn.execute(f'DROP TRIGGER {name}')
    for statement in generation.TRIGGERS.values():
        conn.execute(statement)
    sql = []
    conn.set_trace_callback(sql.append)
    assert run(conn, app) == 0 and sql.count(generation.FULL_READ) == 1
    monkeypatch.setattr(app, 'FAKE_TEAM_NAMES', app.FAKE_TEAM_NAMES | {'real norte'})
    assert run(conn, app) == 1


@pytest.mark.parametrize('mode',['no_transaction','query_only','collation','unknown_trigger','partial_state'])
def test_unadmitted_schema_or_lifecycle_uses_full_without_install(owned, mode):
    conn, app = owned
    if mode == 'no_transaction':
        conn.commit()
    elif mode == 'query_only':
        conn.execute('PRAGMA query_only=ON')
    elif mode == 'collation':
        conn.execute('DROP TABLE matches')
        conn.execute(SCHEMA.replace('home_team TEXT','home_team TEXT COLLATE NOCASE'))
    elif mode == 'unknown_trigger':
        conn.execute('CREATE TRIGGER foreign_trigger AFTER INSERT ON matches BEGIN SELECT 1; END')
    else:
        conn.execute(f'CREATE TABLE {generation.STATE}(not_control TEXT)')
    sql=[]
    conn.set_trace_callback(sql.append)
    assert run(conn, app) == 0
    assert sql.count(generation.FULL_READ) == 1
    assert not any(s.startswith('CREATE ') for s in sql)


@pytest.mark.parametrize('old_snapshot',[False,True])
def test_complete_snapshot_carries_generation_or_requires_initial_full(owned, old_snapshot):
    conn, app = owned
    if not old_snapshot:
        run(conn, app)
    conn.execute("INSERT INTO matches VALUES('fake','Equipo A','Sur','api_football','NS','{}')")
    conn.commit()
    target=sqlite3.connect(':memory:')
    try:
        conn.backup(target)
        target.execute('BEGIN')
        assert run(target, app) == 1
        assert state(target)[1] is None if old_snapshot else state(target)[0] != state(target)[1]
    finally:
        target.close()


def test_progress_handler_is_never_replaced_and_fingerprint_stable(owned):
    conn, app = owned
    calls=[]
    conn.set_progress_handler(lambda: calls.append(1) or 0,1)
    before=generation._policy(app.cleanup_fake_matches,app.normalized_label,app.FAKE_TEAM_NAMES)
    assert run(conn,app)==0
    after=generation._policy(app.cleanup_fake_matches,app.normalized_label,app.FAKE_TEAM_NAMES)
    assert before==after and calls
    previous=len(calls)
    conn.execute('SELECT 1').fetchone()
    assert len(calls)>previous
    conn.set_progress_handler(None,0)


def test_real_seed_lifecycle_preserves_commits_and_eventually_omits_full_read(app_module,tmp_path,monkeypatch):
    app=app_module
    monkeypatch.setattr(app,'DB_PATH',str(tmp_path/'actual-startup.sqlite'))
    original_db=app.db
    sql=[]
    def opened():
        conn=original_db()
        conn.set_trace_callback(sql.append)
        return conn
    monkeypatch.setattr(app,'db',opened)
    commits=[]; reads=[]
    for _ in range(3):
        monkeypatch.setattr(app,'_SEEDED_DB_PATH',None)
        monkeypatch.setattr(app,'_SEEDING_DB_PATH',None)
        monkeypatch.setattr(app,'APP_INITIALIZED',False)
        old_commits=sum(s.strip().upper()=='COMMIT' for s in sql)
        old_reads=sql.count(generation.FULL_READ)
        app.seed_core()
        commits.append(sum(s.strip().upper()=='COMMIT' for s in sql)-old_commits)
        reads.append(sql.count(generation.FULL_READ)-old_reads)
    assert commits==[3,2,2]
    assert reads[0]==1 and reads[-1]==0,reads
    assert not any(s.strip().upper()=='END' for s in sql)
    assert [s for s in sql if s.startswith('SAVEPOINT')] == ['SAVEPOINT nemesis_cleanup_generation_install']


def test_real_importer_replace_invalidates_actual_startup_state(app_module,tmp_path,monkeypatch):
    from datetime import datetime,timedelta,timezone
    app=app_module
    path=tmp_path/'actual-importer.sqlite'
    monkeypatch.setattr(app,'DB_PATH',str(path))
    monkeypatch.setattr(app,'_SEEDED_DB_PATH',None)
    monkeypatch.setattr(app,'_SEEDING_DB_PATH',None)
    app.seed_core()
    app.init_db()
    app.init_db()
    with sqlite3.connect(path) as conn:
        original=state(conn)
        assert original[0]==original[1]
    tick={'n':0}
    origin=datetime(2026,12,3,1,tzinfo=timezone.utc)
    def now():
        tick['n']+=1
        return (origin+timedelta(seconds=tick['n'])).isoformat()
    monkeypatch.setattr(app,'now_iso',now)
    row={'id':'OWNED_CANONICAL_IMPORT','home_team':'Real Norte','away_team':'Real Sur',
         'competition_name':'Liga OWNED','kickoff_iso':'2026-12-04T19:00:00+00:00','status':'NS'}
    assert app.import_matches([row],source_name='OWNED_SQL_IMPORT')['imported']==1
    with sqlite3.connect(path) as conn:
        first=state(conn)
    assert first[0]>original[0] and first[1]==original[1]
    assert app.import_matches([row],source_name='OWNED_SQL_IMPORT')['imported']==1
    with sqlite3.connect(path) as conn:
        assert state(conn)[0]>first[0]

def test_failed_install_rolls_back_only_its_schema_and_preserves_caller_work(owned):
    conn, app = owned
    conn.execute("CREATE TABLE caller_work(value INTEGER)")
    conn.execute("INSERT INTO caller_work VALUES(7)")
    conn.set_authorizer(lambda action, name, *args:
        sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_CREATE_TRIGGER and name=='startup_cleanup_delete'
        else sqlite3.SQLITE_OK)
    assert run(conn,app)==0
    conn.set_authorizer(None)
    assert conn.in_transaction
    assert conn.execute('SELECT value FROM caller_work').fetchone()==(7,)
    assert conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'startup_cleanup_%'").fetchall()==[]


def test_read_only_metadata_interrupt_remains_unknown_without_replacing_handler(owned):
    conn,app=owned
    # An interrupted SELECT need not abort the outer transaction. It cannot
    # certify a successful empty read, and the handler is still the caller's.
    calls=[]
    conn.set_progress_handler(lambda:calls.append(1) or 1,1)
    assert run(conn,app)==0
    conn.set_progress_handler(None,0)
    assert calls and conn.in_transaction
    assert conn.execute("SELECT name FROM sqlite_master WHERE name=?",(generation.STATE,)).fetchone() is None


def test_real_write_interrupt_is_not_hidden_by_install_savepoint(owned):
    conn,app=owned
    conn.execute('CREATE TABLE caller_work(value INTEGER)')
    conn.execute('INSERT INTO caller_work VALUES(7)')
    writing={'active':False}
    conn.set_trace_callback(lambda sql: writing.update(active=sql.startswith('INSERT INTO '+generation.STATE)))
    conn.set_progress_handler(lambda:int(writing['active']),1)
    with pytest.raises(sqlite3.OperationalError):
        run(conn,app)
    conn.set_progress_handler(None,0)
    conn.set_trace_callback(None)
    assert not conn.in_transaction
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='caller_work'").fetchone() is None


def test_legacy_and_generation_startups_read_same_data_with_same_commits(app_module,tmp_path,monkeypatch):
    app=app_module
    original_db=app.db
    helper=app._startup_cleanup_with_generation
    results=[]
    for use_generation in (False,True):
        path=tmp_path/('generation.sqlite' if use_generation else 'legacy.sqlite')
        monkeypatch.setattr(app,'DB_PATH',str(path))
        monkeypatch.setattr(app,'_startup_cleanup_with_generation',helper if use_generation else app.cleanup_fake_matches)
        sql=[]
        def opened():
            conn=original_db()
            conn.set_trace_callback(sql.append)
            return conn
        monkeypatch.setattr(app,'db',opened)
        commits=[];reads=[]
        for _ in range(3):
            monkeypatch.setattr(app,'_SEEDED_DB_PATH',None)
            monkeypatch.setattr(app,'_SEEDING_DB_PATH',None)
            monkeypatch.setattr(app,'APP_INITIALIZED',False)
            old_commits=sum(s.strip().upper()=='COMMIT' for s in sql)
            old_reads=sql.count(generation.FULL_READ)
            app.seed_core()
            commits.append(sum(s.strip().upper()=='COMMIT' for s in sql)-old_commits)
            reads.append(sql.count(generation.FULL_READ)-old_reads)
        with sqlite3.connect(path) as conn:
            rows=conn.execute(generation.FULL_READ+' ORDER BY id').fetchall()
        results.append((commits,reads,rows))
    assert results[0][0]==results[1][0]==[3,2,2]
    assert results[0][1]==[1,1,1]
    assert results[1][1]==[1,1,0]
    assert results[0][2]==results[1][2]


def test_temporary_shadow_cannot_borrow_main_cleanup_certificate(owned):
    conn,app=owned
    assert run(conn,app)==0
    conn.execute(SCHEMA.replace('CREATE TABLE','CREATE TEMP TABLE'))
    conn.execute("INSERT INTO temp.matches VALUES('fake','Equipo A','Sur','api_football','NS','{}')")
    assert run(conn,app)==1
    assert conn.execute('SELECT count(*) FROM temp.matches').fetchone()[0]==0

def test_attached_schema_keeps_unknown_scope_on_full_path(owned):
    conn,app=owned
    conn.execute("ATTACH ':memory:' AS unrelated")
    sql=[]
    conn.set_trace_callback(sql.append)
    assert run(conn,app)==0
    assert sql.count(generation.FULL_READ)==1
    assert conn.execute("SELECT name FROM main.sqlite_master WHERE name=?",(generation.STATE,)).fetchone() is None


def test_readonly_uri_with_query_only_off_does_not_borrow_certificate(app_module,tmp_path):
    path=tmp_path/'readonly-generation.sqlite'
    writable=sqlite3.connect(path)
    try:
        writable.execute(SCHEMA)
        writable.execute("INSERT INTO matches VALUES('real','Norte','Sur','api_football','NS','{}')")
        assert run(writable,app_module)==0
        assert state(writable)[0]==state(writable)[1]
        writable.commit()
    finally:
        writable.close()
    readonly=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        readonly.execute('BEGIN')
        assert readonly.execute('PRAGMA query_only').fetchone()[0]==0
        sql=[]
        readonly.set_trace_callback(sql.append)
        assert run(readonly,app_module)==0
        assert generation.FULL_READ in sql
        assert readonly.in_transaction
    finally:
        readonly.close()

def test_native_zero_row_admission_changes_neither_rows_nor_total_changes(owned):
    conn,app=owned
    run(conn,app)
    conn.commit()
    conn.execute('BEGIN')
    before=conn.total_changes
    previous=state(conn)
    assert run(conn,app)==0
    assert conn.total_changes==before and state(conn)==previous
    assert conn.execute('SELECT id FROM matches').fetchall()==[('real',)]
