"""Owned historical rows only; no real dataset, provider request or model release."""
from datetime import date, timedelta
from copy import deepcopy
import hashlib
import json
import sqlite3

import pytest
from tests.test_shark_walk_forward_validation_engine import _database
from engines.shark_walk_forward_validation_engine import evaluate_shark_walk_forward


def history(path, rows):
    _database(path, rows)
    with sqlite3.connect(path) as conn:
        for column in ('source','raw_json'):
            conn.execute('ALTER TABLE matches ADD COLUMN '+column+' TEXT')


def bind_api_period(path, identifier, status='AET', fulltime=(1,1), native=77101):
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        row=dict(conn.execute('SELECT * FROM matches WHERE id=?',(identifier,)).fetchone())
        kickoff=row['match_date']+'T18:00:00+00:00'
        payload={'fixture':{'id':native,'date':kickoff,'status':{'short':status}},
            'league':{'id':140,'name':row['competition_name']},
            'teams':{'home':{'id':11,'name':row['home_team']},'away':{'id':22,'name':row['away_team']}},
            'score':{'halftime':{'home':0,'away':0},'fulltime':{'home':fulltime[0],'away':fulltime[1]},
                     'extratime':{'home':3,'away':2},'penalty':{'home':5,'away':4}}}
        conn.execute('UPDATE matches SET external_id=?,source=?,competition_id=?,home_team_id=?,away_team_id=?,kickoff_iso=?,raw_json=? WHERE id=?',
            (str(native),'API-Football','140','11','22',kickoff,json.dumps(payload),identifier))
    return payload


@pytest.mark.parametrize('status',['AET','PEN','after extra time','after penalties'])
def test_ambiguous_totals_cannot_train_a_90_minute_model(tmp_path,status):
    path=tmp_path/'owned.sqlite'
    history(path,[('ambiguous','2025-01-01','Liga','A','B',status,3,2)])
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    result=evaluate_shark_walk_forward(str(path),min_history_matches_per_team=1)
    assert result['dated_unique_matches']==0
    assert result['regulation_result_unverified_rows']==1
    assert result['exclusion_reasons']=={'REGULATION_RESULT_UNVERIFIED':1}
    assert result['temporal_calibration']['state']!='TEMPORAL_CANDIDATE_EVALUATED'
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


@pytest.mark.parametrize('status',['AET','PEN'])
def test_bound_original_fulltime_is_used_instead_of_total_or_shootout(tmp_path,status):
    path=tmp_path/'owned.sqlite'
    history(path,[('warmup','2025-01-01','Liga','A','B','FT',0,0),
                  ('cup','2025-01-02','Liga','A','B',status,3,2)])
    bind_api_period(path,'warmup','FT',fulltime=(0,0),native=77100)
    bind_api_period(path,'cup',status,fulltime=(1,1))
    result=evaluate_shark_walk_forward(str(path),min_history_matches_per_team=1,min_review_sample=1)
    assert result['dated_unique_matches']==2 and result['eligible_model_evaluations']==1
    # One earlier draw -> baseline P(draw)=2/4. AET total would label a home win.
    assert result['competition_frequency_baseline']['log_loss']==pytest.approx(0.693147)
    assert result['regulation_result_unverified_rows']==0
    assert result['validated_for_customer'] is False


def test_verified_period_is_not_lost_when_aggregate_total_is_missing(tmp_path):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','AET',None,None)])
    bind_api_period(path,'cup',fulltime=(0,0))
    result=evaluate_shark_walk_forward(str(path))
    assert result['dated_unique_matches']==1
    assert result['regulation_result_unverified_rows']==0


@pytest.mark.parametrize('status',['FT','Full Time','fulltime'])
def test_regular_time_nil_draw_is_preserved(tmp_path,status):
    path=tmp_path/'owned.sqlite'
    history(path,[('nil','2025-01-01','Liga','A','B',status,0,0)])
    result=evaluate_shark_walk_forward(str(path))
    assert result['dated_unique_matches']==1
    assert result['result_scope']=='REGULATION_90_PLUS_STOPPAGE'


@pytest.mark.parametrize('field', ['fixture','teams','kickoff','league','source','fulltime','malformed'])
def test_foreign_or_invalid_period_cannot_authorize_a_result(tmp_path,field):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','PEN',3,2)])
    payload=bind_api_period(path,'cup','PEN')
    if field=='fixture':payload['fixture']['id']=888
    elif field=='teams':payload['teams']['home']['id']=22
    elif field=='kickoff':payload['fixture']['date']='2025-01-02T18:00:00Z'
    elif field=='league':payload['league']['id']=999
    elif field=='fulltime':payload['score']['fulltime']['home']=None
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE matches SET raw_json=?',('{' if field=='malformed' else json.dumps(payload),))
        if field=='source':conn.execute("UPDATE matches SET source='Other provider'")
    result=evaluate_shark_walk_forward(str(path))
    assert result['dated_unique_matches']==0
    assert result['regulation_result_unverified_rows']==1


def test_excluded_rows_cannot_change_elo_baseline_calibration_or_forecast(tmp_path):
    path=tmp_path/'owned.sqlite'
    rows=[]
    for i in range(240):
        day=(date(2025,1,1)+timedelta(days=i)).isoformat()
        a,b=((2,0),(1,1),(0,1))[i%3]
        rows.append(('history-'+str(i),day,'Liga','A','B','FT',a,b))
    rows.append(('target','2026-01-01','Liga','A','B','NS',None,None))
    history(path,rows)
    before=evaluate_shark_walk_forward(str(path),forecast_match_id='target',as_of_day=date(2026,1,1))
    with sqlite3.connect(path) as conn:
        for i in range(20):
            conn.execute('INSERT INTO matches(id,match_date,competition_name,home_team,away_team,status,home_score,away_score) VALUES (?,?,?,?,?,?,?,?)',
                ('excluded-'+str(i),'2024-12-'+str(i+1).zfill(2),'Liga','A','B','PEN' if i%2 else 'AET',50,0))
    after=evaluate_shark_walk_forward(str(path),forecast_match_id='target',as_of_day=date(2026,1,1))
    for field in ('dated_unique_matches','eligible_model_evaluations','model_reference',
                  'competition_frequency_baseline','temporal_calibration','forecast_candidate'):
        assert after[field]==before[field],field
    assert after['regulation_result_unverified_rows']==20
    assert after['forecast_candidate']['can_publish'] is False


@pytest.mark.parametrize('value',[None,True,-1,1.5,'NaN','inf','',{},[]])
def test_invalid_explicit_period_is_not_repaired_from_the_total(tmp_path,value):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','AET',3,2)])
    bind_api_period(path,'cup',fulltime=(value,1))
    report=evaluate_shark_walk_forward(str(path))
    assert report['state']=='NO_REGULATION_RESULTS'
    assert report['regulation_result_unverified_rows']==1
    assert report['eligible_model_evaluations']==0


@pytest.mark.parametrize('payload',['{','[]','{"score":{},"score":{}}','{"x":"'+'x'*262144+'"}'])
def test_unreadable_or_ambiguous_payload_has_no_period_authority(tmp_path,payload):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','PEN',5,4)])
    with sqlite3.connect(path) as conn: conn.execute('UPDATE matches SET raw_json=?',(payload,))
    report=evaluate_shark_walk_forward(str(path))
    assert report['regulation_result_unverified_rows']==1
    assert report['exclusion_reasons']=={'REGULATION_RESULT_UNVERIFIED':1}


@pytest.mark.parametrize('status',['Finished','Match Finished','Finalizado','Archived'])
def test_generic_finality_without_period_does_not_establish_90_minutes(tmp_path,status):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B',status,3,2)])
    report=evaluate_shark_walk_forward(str(path))
    assert report['dated_unique_matches']==0
    assert report['regulation_result_unverified_rows']==1


def test_period_labels_are_a_versioned_contract_including_empty_reports(tmp_path):
    report=evaluate_shark_walk_forward(str(tmp_path/'missing.sqlite'))
    assert report['contract']=='SHARK_WALK_FORWARD_DIAGNOSTIC_V2'
    assert report['result_label_contract']=='SHARK_REGULATION_1X2_RESULTS_V1'
    assert report['terminal_candidates_read'] is None
    assert report['regulation_result_unverified_rows'] is None
    assert not (tmp_path/'missing.sqlite').exists()


def test_shared_reader_still_retains_its_original_terminal_totals(tmp_path):
    from engines.shark_prediction_engine import _finished_matches
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','AET',3,2)])
    with sqlite3.connect(path) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        rows=_finished_matches(conn,10)
    assert len(rows)==1 and (rows[0]['_home_score'],rows[0]['_away_score'])==(3,2)
    assert evaluate_shark_walk_forward(str(path))['dated_unique_matches']==0


def test_unverified_primary_is_not_resurrected_through_warehouse_fallback(tmp_path):
    path=tmp_path/'owned.sqlite'
    history(path,[('ambiguous','2025-01-01','Liga','A','B','AET',3,2)])
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE warehouse_match_facts AS SELECT * FROM matches')
        conn.execute("UPDATE warehouse_match_facts SET id='warehouse-copy',status='FT'")
    report=evaluate_shark_walk_forward(str(path))
    assert report['source_table']=='matches'
    assert report['dated_unique_matches']==0 and report['terminal_candidates_read']==1
    with sqlite3.connect(path) as conn: conn.execute('DELETE FROM matches')
    fallback=evaluate_shark_walk_forward(str(path))
    assert fallback['source_table']=='warehouse_match_facts'
    assert fallback['dated_unique_matches']==1 and fallback['regulation_result_unverified_rows']==0


def test_ambiguous_duplicate_cannot_remove_a_verified_ft_result(tmp_path):
    path=tmp_path/'owned.sqlite'
    history(path,[('regular','2025-01-01','Liga','A','B','FT',1,1),
                  ('aggregate','2025-01-01','Liga','A','B','PEN',5,4)])
    report=evaluate_shark_walk_forward(str(path))
    assert report['dated_unique_matches']==1
    assert report['incomplete_or_conflicting_rows_excluded']==0
    assert report['regulation_result_unverified_rows']==1


def test_regular_time_raw_extended_status_does_not_borrow_the_total(tmp_path):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','FT',3,2)])
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE matches SET raw_json=?',(json.dumps({'strStatus':'AET'}),))
    assert evaluate_shark_walk_forward(str(path))['dated_unique_matches']==0


def test_verified_original_period_resolves_ft_aet_duplicate_on_90_minutes(tmp_path):
    path=tmp_path/'owned.sqlite'
    history(path,[('regular','2025-01-01','Liga','A','B','FT',1,1),
                  ('cup','2025-01-01','Liga','A','B','AET',3,2)])
    bind_api_period(path,'cup','AET',(1,1))
    # Both copies share the same canonical app context as well as 90-minute score.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE matches SET competition_id='140',home_team_id='11',away_team_id='22' WHERE id='regular'")
    report=evaluate_shark_walk_forward(str(path))
    assert report['dated_unique_matches']==1 and report['duplicate_rows_collapsed']==1
    assert report['regulation_result_unverified_rows']==0


@pytest.mark.parametrize('source',['api_football_live','API_FOOTBALL','api_sports'])
def test_existing_provider_aliases_keep_their_bound_period_evidence(tmp_path,source):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','PEN',5,4)])
    bind_api_period(path,'cup','PEN',(0,0))
    with sqlite3.connect(path) as conn: conn.execute('UPDATE matches SET source=?',(source,))
    assert evaluate_shark_walk_forward(str(path))['dated_unique_matches']==1



def test_absent_history_tables_do_not_report_a_measured_empty_cohort(tmp_path):
    path=tmp_path/'owned.sqlite'
    with sqlite3.connect(path) as conn: conn.execute('CREATE TABLE unrelated(id TEXT)')
    report=evaluate_shark_walk_forward(str(path))
    assert report['state']=='HISTORY_SOURCE_NOT_FOUND'
    assert report['terminal_candidates_read'] is None
    assert report['regulation_result_unverified_rows'] is None


@pytest.mark.parametrize('sport',['basketball','tennis','hockey'])
def test_another_sport_cannot_claim_a_football_regulation_period(tmp_path,sport):
    path=tmp_path/'owned.sqlite'
    history(path,[('other','2025-01-01','Liga','A','B','FT',10,5)])
    with sqlite3.connect(path) as conn:conn.execute('UPDATE matches SET sport_key=?',(sport,))
    report=evaluate_shark_walk_forward(str(path))
    assert report['dated_unique_matches']==0
    assert report['regulation_result_unverified_rows']==1


def test_local_numeric_fixture_conflict_cannot_borrow_a_period(tmp_path):
    path=tmp_path/'owned.sqlite'
    history(path,[('cup','2025-01-01','Liga','A','B','AET',3,2)])
    bind_api_period(path,'cup','AET',(1,1))
    with sqlite3.connect(path) as conn:conn.execute("UPDATE matches SET id='af-999'")
    report=evaluate_shark_walk_forward(str(path))
    assert report['dated_unique_matches']==0
    assert report['regulation_result_unverified_rows']==1
