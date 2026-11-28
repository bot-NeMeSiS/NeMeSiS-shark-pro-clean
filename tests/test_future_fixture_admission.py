from datetime import datetime
import sqlite3
from engines import v935_launch_trust_engine
from engines.fixture_admission_order import scheduled_admission_order
import pytest


def test_future_fixture_survives_elapsed_ns_cohort(app_module, tmp_path, monkeypatch):
    clock = datetime(2026, 11, 28, 20, 0, tzinfo=v935_launch_trust_engine.MADRID_TZ)
    monkeypatch.setattr(app_module, 'today_iso', lambda offset=0: '2026-11-28')
    monkeypatch.setattr(v935_launch_trust_engine, 'madrid_now', lambda now=None: clock)
    database = tmp_path / 'own-synthetic-admission.sqlite3'
    connection = sqlite3.connect(database)
    connection.execute('''CREATE TABLE matches (
        id TEXT PRIMARY KEY, match_id TEXT, external_id TEXT,
        match_date TEXT, kickoff_iso TEXT, kickoff_time TEXT, match_time TEXT,
        home_team TEXT, away_team TEXT, competition_name TEXT, league_name TEXT,
        country TEXT, source TEXT, status TEXT, home_score INTEGER,
        away_score INTEGER, updated_at TEXT)''')
    def insert(match_id, kickoff):
        connection.execute('INSERT INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (match_id, match_id, match_id, '2026-11-28',
             '2026-11-28T' + kickoff + ':00+01:00', kickoff, kickoff,
             'Own Home ' + match_id, 'Own Away ' + match_id, 'Serie A', 'Serie A',
             'Italy', 'API_FOOTBALL', 'NS', None, None, '2026-11-28T19:30:58Z'))
    for index in range(850):
        insert('elapsed-%04d' % index, '01:00')
    insert('future-real-shape', '20:45')
    connection.commit()
    connection.close()
    monkeypatch.setattr(app_module, 'DB_PATH', str(database))
    rows, metadata = app_module._v931_read_table_rows('matches', 800)
    assert metadata['status'] == 'ok', metadata
    assert len(rows) == 800
    assert 'future-real-shape' in {row['id'] for row in rows}, {
        'read': len(rows), 'first': rows[0]['id'], 'last': rows[-1]['id'],
        'reason': 'Elapsed NS fixtures exhaust admission before future fixture'}
    summary=app_module._build_public_home_sports_summary()
    assert 'future-real-shape' in {row['id'] for row in summary['valid_upcoming_matches']}
    readiness,watchlist=app_module.client_pick_readiness(summary)
    assert readiness['upcoming_count']>=1
    assert readiness['active_count']==0
    assert readiness['fresh_odds_match_count']==0
    assert 'future-real-shape' in {row['id'] for row in watchlist}



@pytest.mark.parametrize('clock_fields,expected_future', [
    ({'kickoff_iso':'2026-11-28T19:45:00Z'},True),
    ({'kickoff_iso':'2026-11-28T20:45:00+01:00'},True),
    ({'kickoff_iso':'2026-11-28T20:45:00'},True),
    ({'kickoff_iso':'2026-11-28T20:00:00+01:00'},False),
    ({'kickoff_iso':'2026-11-28T19:59:59+01:00'},False),
    ({'kickoff_iso':'2026-11-28T18:30:00-02:00'},True),
    ({'kickoff_iso':'2026-11-28T20:30:00+03:00'},False),
    ({'kickoff_iso':'invalid','match_date':'2026-11-28','kickoff_time':'20:45'},True),
    ({'kickoff_iso':'2026-11-28T01:00:00+01:00','match_date':'2026-11-28','kickoff_time':'20:45'},False),
    ({'match_date':'2026-11-28','match_time':'20:45'},True),
    ({'match_date':'2026-11-29','kickoff_time':'00:00'},True),
    ({'match_date':'2026-11-28','kickoff_time':'99:99'},False),
    ({'kickoff_iso':None},False),
    ({},False),
])
@pytest.mark.parametrize('upcoming_only',[False,True])
def test_sql_hint_preserves_clock_meaning_and_never_changes_row(clock_fields, expected_future, upcoming_only):
    now=datetime(2026,11,28,20,0,tzinfo=v935_launch_trust_engine.MADRID_TZ)
    columns=set(clock_fields)|{'id','status'}
    conn=sqlite3.connect(':memory:')
    conn.row_factory=sqlite3.Row
    conn.execute('CREATE TABLE matches (' + ','.join('"'+name+'" TEXT' for name in sorted(columns)) + ')')
    names=sorted(columns)
    row={**clock_fields,'id':'own-synthetic','status':'NS'}
    conn.execute('INSERT INTO matches VALUES ('+','.join('?' for _ in names)+')',[row.get(name) for name in names])
    conn.commit()
    conn.execute('PRAGMA query_only=ON')
    clause,params=scheduled_admission_order(columns,now,"status='NS'",upcoming_only=upcoming_only)
    observed=conn.execute('SELECT *, '+clause+' AS admission FROM matches',params).fetchone()
    assert observed['admission']==(0 if expected_future else 1)
    assert {key:observed[key] for key in names}==row
    conn.close()


def test_upcoming_admin_reader_retains_future_after_dense_elapsed_and_finished_cohort(app_module,tmp_path,monkeypatch):
    now=datetime(2026,11,28,20,0,tzinfo=v935_launch_trust_engine.MADRID_TZ)
    fixed_clock=now
    monkeypatch.setattr(v935_launch_trust_engine,'madrid_now',lambda now=None: fixed_clock)
    monkeypatch.setattr(app_module,'today_iso',lambda offset=0:'2026-11-28')
    conn=sqlite3.connect(tmp_path/'own-admin.sqlite3')
    conn.row_factory=sqlite3.Row
    conn.execute('''CREATE TABLE matches (id TEXT,match_date TEXT,kickoff_iso TEXT,kickoff_time TEXT,match_time TEXT,status TEXT,
      priority INTEGER,competition_name TEXT,source TEXT,home_team TEXT,away_team TEXT)''')
    for index in range(900):
        conn.execute('INSERT INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?)',
          ('past-'+str(index),'2026-11-28','2026-11-28T01:00:00+01:00','01:00','01:00','NS' if index%2 else 'FT',50,'Competition','API_FOOTBALL','Home '+str(index),'Away '+str(index)))
    conn.execute('INSERT INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?)',
      ('future-own','2026-11-29','2026-11-29T00:45:00+01:00','00:45','00:45','NS',50,'Competition','API_FOOTBALL','Own Home','Own Away'))
    conn.commit()
    conn.execute('PRAGMA query_only=ON')
    reads=[]
    def local_rows(sql,params=()):
        reads.append((sql,params))
        return [dict(r) for r in conn.execute(sql,params)]
    monkeypatch.setattr(app_module,'rows',local_rows)
    monkeypatch.setattr(app_module,'_prefetch_home_timelines',lambda *_:None)
    monkeypatch.setattr(app_module,'resolve_team',lambda *_:{})
    monkeypatch.setattr(app_module,'apply_team_identities_to_match',lambda row:row)
    result=app_module.get_upcoming_matches('2026-11-28',days=21,limit=220)
    assert [r['id'] for r in result]==['future-own']
    assert len(reads)==2
    assert sum('FROM matches' in sql for sql,_ in reads)==1
    assert sum('PRAGMA table_info(matches)' in sql for sql,_ in reads)==1
    assert reads[-1][1][-1]==220
    assert all(app_module.canonical_match_status(r)['is_upcoming'] for r in result)
    conn.close()


@pytest.mark.parametrize('optional', [(),('status',),('kickoff_iso',),('match_time',),
    ('status','kickoff_iso'),('status','match_time'),('kickoff_iso','match_time'),('status','kickoff_iso','match_time')])
def test_upcoming_reader_keeps_legacy_optional_schema(app_module,tmp_path,monkeypatch,optional):
    fixed=datetime(2026,11,28,20,0,tzinfo=v935_launch_trust_engine.MADRID_TZ)
    monkeypatch.setattr(v935_launch_trust_engine,'madrid_now',lambda now=None:fixed)
    monkeypatch.setattr(app_module,'today_iso',lambda offset=0:'2026-11-28')
    path=tmp_path/'own-legacy.sqlite3'
    conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row
    names=['id','match_date','kickoff_time','priority','competition_name','home_team','away_team','source',*optional]
    conn.execute('CREATE TABLE matches ('+','.join('"'+name+'" TEXT' for name in names)+')')
    values={'id':'own-legacy','match_date':'2026-11-28','kickoff_time':'20:15','priority':50,'competition_name':'Own Competition','home_team':'Own Home','away_team':'Own Away','source':'API_FOOTBALL','status':'NS','kickoff_iso':'2026-11-28T20:15:00+01:00','match_time':'20:15'}
    conn.execute('INSERT INTO matches VALUES ('+','.join('?' for _ in names)+')',[values[name] for name in names]);conn.commit()
    before=path.read_bytes();conn.execute('PRAGMA query_only=ON')
    reads=[]
    def reader(sql,params=()):
        reads.append((sql,params))
        return [dict(row) for row in conn.execute(sql,params)]
    monkeypatch.setattr(app_module,'rows',reader)
    monkeypatch.setattr(app_module,'_prefetch_home_timelines',lambda *_:None)
    monkeypatch.setattr(app_module,'resolve_team',lambda *_:{})
    monkeypatch.setattr(app_module,'apply_team_identities_to_match',lambda row:row)
    result=app_module.get_upcoming_matches('2026-11-28',days=21,limit=220)
    assert [r['id'] for r in result]==['own-legacy']
    assert len(reads)==2 and reads[-1][1][-1]==220
    conn.close();assert path.read_bytes()==before


@pytest.mark.parametrize('status',[None,'PR\u00d3XIMO','proximo encuentro','NS'])
def test_clock_admission_does_not_demote_canonical_future_status(app_module,tmp_path,monkeypatch,status):
    fixed=datetime(2026,11,28,20,0,tzinfo=v935_launch_trust_engine.MADRID_TZ)
    monkeypatch.setattr(v935_launch_trust_engine,'madrid_now',lambda now=None:fixed)
    monkeypatch.setattr(app_module,'today_iso',lambda offset=0:'2026-11-28')
    path=tmp_path/'own-status.sqlite3';conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row
    conn.execute('CREATE TABLE matches (id TEXT,match_date TEXT,kickoff_time TEXT,status TEXT,priority INTEGER,competition_name TEXT,home_team TEXT,away_team TEXT,source TEXT)')
    conn.execute("INSERT INTO matches VALUES ('own-early','2026-11-28','20:15',?,50,'Own Competition','Own Home','Own Away','API_FOOTBALL')",(status,))
    conn.executemany('INSERT INTO matches VALUES (?,?,?,?,?,?,?,?,?)',
      [('later-'+str(i),'2026-11-28','22:45','NS',50,'Own Competition','Own Home'+str(i),'Own Away'+str(i),'API_FOOTBALL') for i in range(230)])
    conn.commit();conn.execute('PRAGMA query_only=ON')
    monkeypatch.setattr(app_module,'rows',lambda sql,params=():[dict(r) for r in conn.execute(sql,params)])
    monkeypatch.setattr(app_module,'_prefetch_home_timelines',lambda *_:None)
    monkeypatch.setattr(app_module,'resolve_team',lambda *_:{})
    monkeypatch.setattr(app_module,'apply_team_identities_to_match',lambda row:row)
    result=app_module.get_upcoming_matches('2026-11-28',days=21,limit=220)
    assert len(result)==220 and result[0]['id']=='own-early'
    assert all(app_module.canonical_match_status(r)['is_upcoming'] for r in result)
    conn.close()
