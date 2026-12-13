"""Bounded, read-only fallback for a cache without a due prematch subject.

This is scheduling input only. Native identity, due state, leases and every
provider reservation remain with the existing readers/runner.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

from engines.api_football_prediction_engine import TABLE, clock, ident, receipt_store_full
from engines.cron_request_budget import CronRequestBudget, CronTimeBudget, exhausted, sqlite_busy_timeout
from engines.client_competition_order import competition_display_rank_sql


FIELDS = (
    'id','external_id','source','status','kickoff_iso','match_date','updated_at',
    'home_team_id','away_team_id','competition_id','league_id','season',
    'home_team','away_team','competition_name','league_name','competition_key',
    'calendar_competition','league_key','client_competition','safe_competition',
    'country','safe_country','league_country','competition_country',
    'sport_key','sport','bookmaker','odds_h2h_json','odds_updated_at','raw_json',
)


def prematch_candidates(path, now, start_date, end_date):
    """At most160 NS rows without known deferrals, same calendar/SQL budget.

    Unknown/missing/oversized evidence or interrupted reads yield no nomination,
    never permission or a claim that the global catalogue is empty. The SQL
    progress deadline is cooperative; it is not an OS wall-time guarantee.
    """
    at = clock(now)
    if at is None or exhausted():
        return []
    try:
        with CronRequestBudget(.5) as budget:
            if not Path(path).is_file():
                return []
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,
                                         timeout=sqlite_busy_timeout(500)/1000)) as conn:
                conn.row_factory=sqlite3.Row
                conn.execute('PRAGMA query_only=ON')
                conn.set_progress_handler(lambda: int(budget.remaining()<=0),500)
                columns={row[1] for row in conn.execute('PRAGMA table_info(matches)')}
                if not {'id','external_id','source','status','kickoff_iso','match_date','updated_at','raw_json'} <= columns:
                    return []
                # This is only exclusion before the bound. Native identity and
                # current due/lease state are still rechecked after this read.
                due_filter = ''
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
                    state_columns = {row[1] for row in conn.execute('PRAGMA table_info('+TABLE+')')}
                    if not {'fixture_id','next_due_at','lease_until'} <= state_columns:
                        return []
                    conn.create_function('nemesis_forecast_fixture_key',1,ident,deterministic=True)
                    conn.create_function('nemesis_forecast_deferred',2,
                        lambda due,lease: int(any((clock(value) or at)>at for value in (due,lease))),
                        deterministic=True)
                    # The producer's ISO clocks fit well inside128bytes. Unknown
                    # oversized legacy state is excluded, never copied into a
                    # Python callback or silently interpreted as no deferral.
                    state_fields = ('state.next_due_at','state.lease_until')
                    oversized = ' OR '.join('length(CAST('+field+' AS BLOB))>128' for field in state_fields)
                    clock_args = ','.join("CASE WHEN typeof("+field+")='text' AND length(CAST("+
                        field+' AS BLOB))<=128 THEN '+field+' END' for field in state_fields)
                    due_filter = ('AND NOT EXISTS (SELECT 1 FROM '+TABLE+' AS state '
                        'WHERE state.fixture_id=nemesis_forecast_fixture_key(matches.external_id) '
                        'AND ('+oversized+' OR nemesis_forecast_deferred('+clock_args+')=1)) ')
                    if receipt_store_full(conn):
                        # Existing subjects can renew without a new row. Do not
                        # fill the pool with subjects the writer cannot store.
                        due_filter += ('AND EXISTS (SELECT 1 FROM '+TABLE+' AS state '
                            'WHERE state.fixture_id=nemesis_forecast_fixture_key(matches.external_id)) ')
                projection=[];expressions={}
                # Preserve native nested types, boolean coverage and integer IDs.
                native="json_object('fixture',json_extract(raw_json,'$.fixture'),'teams',json_extract(raw_json,'$.teams'),'league',json_extract(raw_json,'$.league'))"
                for field in FIELDS:
                    if field not in columns:
                        continue
                    if field=='raw_json':
                        expression=("CASE WHEN typeof(raw_json)='text' AND length(CAST(raw_json AS BLOB))<=800000 "
                            "AND length(raw_json)<=200000 AND instr(raw_json,char(0))=0 AND json_valid(raw_json) "
                            "THEN CASE WHEN length(CAST("+native+" AS BLOB))<=8192 THEN "+native+" END END")
                    elif field in {'home_team','away_team'}:
                        expression='substr("'+field+'",1,161)'
                    else:
                        bound=5000 if field=='odds_h2h_json' else 200
                        expression=('CASE WHEN length(CAST("'+field+'" AS BLOB))<='+str(bound*4)
                            +' AND length("'+field+'")<='+str(bound)+' THEN "'+field+'" END')
                    expressions[field]=expression
                    projection.append(expression+' AS "'+field+'"')
                order='COALESCE('+','.join(expressions[field] for field in ('updated_at','kickoff_iso','match_date'))+')'
                audience_order=competition_display_rank_sql(conn,columns,name='ns_forecast_audience_order')
                result=[dict(row) for row in conn.execute(
                    'SELECT '+','.join(projection)+" FROM matches WHERE upper(COALESCE(status,''))='NS' "
                    "AND lower(replace(COALESCE(source,''),'-','_')) IN "
                    "('api_football','api_football_live','api_sports','api_sports_api_football') "
                    "AND COALESCE(external_id,'')<>'' "
                    "AND COALESCE(match_date,substr(kickoff_iso,1,10)) BETWEEN ? AND ? "
                    +due_filter+'ORDER BY '+audience_order+','+order+' DESC LIMIT 160',
                    (start_date,end_date))]
                return result if budget.remaining()>0 else []
    except (sqlite3.Error,OSError,ValueError,TypeError,CronTimeBudget):
        return []
