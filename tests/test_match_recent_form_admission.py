"""Recent-form admission uses real owned fixture persistence and App readers."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest
from flask import template_rendered
from engines import api_football_live_tracker_engine as live


@pytest.fixture
def form_store(app_module, monkeypatch, tmp_path):
    a = app_module
    database = tmp_path / 'owned-form-admission.sqlite'
    monkeypatch.setattr(a, 'DB_PATH', str(database))
    monkeypatch.setattr(a, '_SEEDED_DB_PATH', None)
    monkeypatch.setattr(a, '_SEEDING_DB_PATH', None)
    monkeypatch.setattr(a, 'APP_INITIALIZED', False)
    a.seed_core()
    live.ensure_live_tracker_schema(str(database))
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def persist(ident, kickoff, status='FT', league=143, season=None, score=(2, 1)):
        item = {
            'fixture': {'id': ident, 'date': kickoff.isoformat(),
                        'status': {'short': status, 'long': status, 'elapsed': None}},
            'league': {'id': league, 'name': 'Copa del Rey' if league == 143 else 'Other League',
                       'country': 'Spain', 'season': season or now.year, 'round': 'Round of 64'},
            'teams': {'home': {'id': 900002, 'name': 'Owned Home Club'},
                      'away': {'id': ident + 1000000, 'name': 'Owned Rival ' + str(ident)}},
            'goals': {'home': score[0], 'away': score[1]},
        }
        with closing(sqlite3.connect(database)) as conn:
            conn.row_factory = sqlite3.Row
            assert live._upsert_fixture(conn, item) == 1
            conn.commit()
    persist(900001, now + timedelta(hours=1), status='NS', score=(None, None))
    for i in range(5):
        persist(900010+i, now-timedelta(days=i+1))
    with closing(sqlite3.connect(database)) as conn:
        conn.row_factory = sqlite3.Row
        current = dict(conn.execute("SELECT * FROM matches WHERE id='af-900001'").fetchone())
    expected = a.canonical_competition_surface_contract(current)
    return a, database, now, persist, current, expected


@pytest.mark.parametrize('kind', ['future', 'wrong_competition', 'wrong_season', 'missing_score', 'elapsed_nonterminal'])
def test_ineligible_recent_rows_cannot_hide_five_confirmed_prior_results(form_store, kind):
    a, _database, now, persist, current, expected = form_store
    for i in range(65):
        kwargs = {}
        kickoff = now-timedelta(minutes=i+1)
        if kind == 'future':
            kickoff = now+timedelta(days=i+1)
            kwargs.update(status='NS', score=(None, None))
        elif kind == 'wrong_competition':
            kwargs['league'] = 999
        elif kind == 'wrong_season':
            kwargs['season'] = now.year-1
        elif kind == 'missing_score':
            kwargs['score'] = (None, None)
        else:
            kwargs.update(status='NS', score=(None, None))
        persist(910000+i, kickoff, **kwargs)
    result = a.recent_team_form('Owned Home Club', competition_identity=expected,
        season=str(now.year), exclude_match_id=current['id'], before_kickoff=current)
    assert [r['match_id'] for r in result['matches']] == ['af-'+str(900010+i) for i in range(5)]
    assert result['sample_size'] == 5 and result['form'] == ['W']*5
    assert result['external_calls'] == 0 and result['confirmed_results_only'] is True


def test_actual_match_page_keeps_form_after_future_fixture_cohort(form_store):
    a, _database, now, persist, _current, _expected = form_store
    for i in range(65):
        persist(920000+i, now+timedelta(days=i+1), status='NS', score=(None, None))
    captured = []
    def observe(sender, template, context, **extra):
        if template.name == 'match_detail.html':
            captured.append(context['detail']['recent_form'])
    template_rendered.connect(observe, a.app)
    try:
        response = a.app.test_client().get('/match/af-900001?return_to=%2Fdirecto', base_url='http://127.0.0.1')
    finally:
        template_rendered.disconnect(observe, a.app)
    assert response.status_code == 200
    assert len(captured) == 1
    assert captured[0]['home']['sample_size'] == 5
    assert captured[0]['away']['sample_size'] == 0
    assert captured[0]['external_calls'] == 0


@pytest.mark.parametrize('owns_connection', [False, True])
@pytest.mark.parametrize('end', ['early_stop', 'consumer_error', 'sql_interrupt'])
def test_form_cursor_and_connection_ownership_survive_all_exits(form_store, monkeypatch, owns_connection, end):
    a, database, _now, _persist, _current, _expected = form_store
    cursors = []
    class Cursor(sqlite3.Cursor):
        closed = False
        def close(self):
            self.closed = True
            return super().close()
    class Connection(sqlite3.Connection):
        closed = False
        def cursor(self):
            result = super().cursor(factory=Cursor)
            cursors.append(result)
            return result
        def close(self):
            self.closed = True
            return super().close()
    conn = sqlite3.connect(database, factory=Connection)
    conn.row_factory = sqlite3.Row
    monkeypatch.setattr(a, 'request_read_db', lambda: None if owns_connection else conn)
    monkeypatch.setattr(a, 'db', lambda: conn)
    class ConsumerError(Exception):
        pass
    if not owns_connection:
        conn.execute('BEGIN')
    if end == 'sql_interrupt':
        conn.set_progress_handler(lambda: 1, 1)
    try:
        if end == 'consumer_error':
            with pytest.raises(ConsumerError):
                with a._recent_team_form_candidates('Owned Home Club') as candidates:
                    assert next(candidates)['home_team'] == 'Owned Home Club'
                    raise ConsumerError()
        elif end == 'sql_interrupt':
            with pytest.raises(sqlite3.OperationalError, match='interrupted'):
                with a._recent_team_form_candidates('Owned Home Club') as candidates:
                    next(candidates)
        else:
            with a._recent_team_form_candidates('Owned Home Club') as candidates:
                assert next(candidates)['home_team'] == 'Owned Home Club'
        assert cursors and all(cursor.closed for cursor in cursors)
        assert conn.closed is owns_connection
        if not owns_connection:
            conn.set_progress_handler(None, 0)
            assert conn.in_transaction
            assert conn.execute('SELECT 1').fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize('definition, keys, values', [
    ('id TEXT PRIMARY KEY', 'id', [(None,), (None,)]),
    ('id TEXT PRIMARY KEY NOT NULL', 'id', [('a',), ('b',)]),
    ('id TEXT PRIMARY KEY', 'id', [('a',), ('b',)]),
    ('tenant TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(tenant,id)', 'tenant,id', [('one','same'), ('two','same')]),
])
def test_key_reader_preserves_nullable_and_without_rowid_records(app_module, monkeypatch, tmp_path, definition, keys, values):
    path = tmp_path / 'owned-form-keys.sqlite'
    without = ' WITHOUT ROWID' if 'NOT NULL' in definition else ''
    with closing(sqlite3.connect(path)) as setup:
        fields = 'home_team TEXT, away_team TEXT, match_date TEXT, kickoff_time TEXT, raw_json BLOB, '+definition
        setup.execute('CREATE TABLE matches ('+fields+')'+without)
        for number, row_keys in enumerate(values):
            names = 'home_team,away_team,match_date,kickoff_time,raw_json,'+keys
            row = ('Owned Home Club','Owned Away Club','2026-01-0'+str(number+1),'12:00',b'wide\x00'+b'x'*32768)+row_keys
            setup.execute('INSERT INTO matches ('+names+') VALUES ('+','.join('?' for _ in row)+')', row)
        setup.commit()
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    monkeypatch.setattr(app_module, 'request_read_db', lambda: conn)
    queries = []; conn.set_trace_callback(queries.append)
    try:
        with app_module._recent_team_form_candidates('Owned Home Club') as records:
            actual = list(records)
        assert len(actual) == 2
        assert [tuple(row[k] for k in keys.split(',')) for row in actual] == list(reversed(values))
        assert all(row['raw_json'] == b'wide\x00'+b'x'*32768 for row in actual)
        data_queries = [query for query in queries if query.startswith('SELECT')]
        assert len(data_queries) == 3
        assert not data_queries[0].startswith('SELECT *') and 'ORDER BY' in data_queries[0]
        assert all(query.startswith('SELECT * FROM matches WHERE') and 'ORDER BY' not in query for query in data_queries[1:])
    finally:
        conn.close()


@pytest.mark.parametrize('ownership', ['borrowed_idle', 'borrowed_transaction', 'owned'])
def test_key_to_payload_read_retains_one_snapshot_during_concurrent_replacement(app_module, monkeypatch, tmp_path, ownership):
    path = tmp_path / 'owned-form-snapshot.sqlite'
    with closing(sqlite3.connect(path)) as setup:
        setup.execute('PRAGMA journal_mode=WAL')
        setup.execute('CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,match_date TEXT,kickoff_time TEXT)')
        setup.execute("INSERT INTO matches VALUES ('original','Owned Home','Owned Away','2026-01-01','12:00')")
        setup.commit()
    reader = sqlite3.connect(path); reader.row_factory = sqlite3.Row
    writer = sqlite3.connect(path)
    if ownership == 'borrowed_transaction':
        reader.execute('BEGIN')
    monkeypatch.setattr(app_module, 'request_read_db', lambda: None if ownership == 'owned' else reader)
    monkeypatch.setattr(app_module, 'db', lambda: reader)
    changes = []
    def replace_before_payload(query):
        if query.startswith('SELECT * FROM matches WHERE') and not changes:
            writer.execute("DELETE FROM matches WHERE id='original'")
            writer.execute("INSERT INTO matches VALUES ('replacement','Owned Home','Owned Away','2026-01-02','12:00')")
            writer.commit()
            changes.append(True)
    reader.set_trace_callback(replace_before_payload)
    try:
        with app_module._recent_team_form_candidates('Owned Home') as rows:
            result = list(rows)
        assert changes == [True]
        assert [row['id'] for row in result] == ['original']
        assert writer.execute('SELECT id FROM matches').fetchone()[0] == 'replacement'
        if ownership != 'owned':
            assert reader.in_transaction is (ownership == 'borrowed_transaction')
    finally:
        reader.close(); writer.close()


@pytest.mark.parametrize('existing_caller_transaction', [False, True])
def test_late_payload_interrupt_cannot_leave_a_self_owned_snapshot_cached(app_module, monkeypatch, tmp_path, existing_caller_transaction):
    path = tmp_path / 'owned-late-form-interrupt.sqlite'
    with closing(sqlite3.connect(path)) as setup:
        setup.execute('CREATE TABLE matches(id TEXT PRIMARY KEY,home_team TEXT,away_team TEXT,match_date TEXT,kickoff_time TEXT)')
        setup.execute("INSERT INTO matches VALUES ('owned','Owned Home','Owned Away','2026-01-01','12:00')")
        setup.commit()
    monkeypatch.setattr(app_module, 'DB_PATH', str(path))
    with app_module.app.test_request_context('/match/owned'):
        conn = app_module.request_read_db()
        if existing_caller_transaction:
            conn.execute('BEGIN')
        reached = []
        def late_interrupt(query):
            if query.startswith('SELECT * FROM matches WHERE'):
                reached.append(True)
                conn.set_progress_handler(lambda: 1, 1)
        conn.set_trace_callback(late_interrupt)
        with pytest.raises(sqlite3.OperationalError, match='interrupted'):
            with app_module._recent_team_form_candidates('Owned Home') as rows:
                list(rows)
        assert reached == [True]
        # Never discard the request's guarded connection and silently open a
        # fresh unguarded one in the same failed request.
        assert app_module.request_read_db() is conn
        if existing_caller_transaction:
            assert conn.in_transaction is True
            with pytest.raises(sqlite3.OperationalError, match='interrupted'):
                conn.execute('SELECT 1')
            conn.set_progress_handler(None, 0)  # Test-owned callback, after proving it remains installed.
            assert conn.execute('SELECT 1').fetchone()[0] == 1
            assert conn.in_transaction is True
        else:
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                conn.execute('SELECT 1')
