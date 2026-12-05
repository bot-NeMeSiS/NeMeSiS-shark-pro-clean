"""Bounded, read-only fallback for a recent cache saturated by non-NS rows.

This is scheduling input only. Native identity, due state, leases and every
provider reservation remain with the existing readers/runner.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

from engines.api_football_prediction_engine import clock
from engines.cron_request_budget import CronRequestBudget, CronTimeBudget, exhausted, sqlite_busy_timeout


FIELDS = (
    'id','external_id','source','status','kickoff_iso','match_date','updated_at',
    'home_team_id','away_team_id','competition_id','league_id','season',
    'home_team','away_team','competition_name','league_name','competition_key',
    'calendar_competition','league_key','client_competition','safe_competition',
    'country','safe_country','league_country','competition_country',
    'sport_key','sport','bookmaker','odds_h2h_json','odds_updated_at','raw_json',
)


def prematch_candidates(path, now, start_date, end_date):
    """At most160 NS rows, same calendar window, half-second nested SQL scope.

    Unknown/missing/oversized evidence or interrupted reads yield no nomination,
    never permission or a claim that the global catalogue is empty. The SQL
    progress deadline is cooperative; it is not an OS wall-time guarantee.
    """
    if clock(now) is None or exhausted():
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
                result=[dict(row) for row in conn.execute(
                    'SELECT '+','.join(projection)+" FROM matches WHERE upper(COALESCE(status,''))='NS' "
                    "AND lower(replace(COALESCE(source,''),'-','_')) IN "
                    "('api_football','api_football_live','api_sports','api_sports_api_football') "
                    "AND COALESCE(external_id,'')<>'' "
                    "AND COALESCE(match_date,substr(kickoff_iso,1,10)) BETWEEN ? AND ? "
                    'ORDER BY '+order+' DESC LIMIT 160',
                    (start_date,end_date))]
                return result if budget.remaining()>0 else []
    except (sqlite3.Error,OSError,ValueError,TypeError,CronTimeBudget):
        return []
