"""Synthetic algorithm/lineage proof, never a real-football release certificate."""
from copy import deepcopy
from datetime import date, timedelta
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest
from engines.shark_temporal_calibration_engine import evaluate_temporal_calibration, scale_probabilities
from engines.shark_walk_forward_validation_engine import evaluate_shark_walk_forward
from tests.test_shark_walk_forward_validation_engine import _database


def predictions():
    outcomes = [0] * 50 + [1] * 25 + [2] * 25
    return [(day, day.isoformat() + '-' + str(i), (0.9, 0.05, 0.05), (1/3, 1/3, 1/3), actual)
            for day in (date(2025, 1, 1), date(2025, 1, 2)) for i, actual in enumerate(outcomes)]


def test_fits_on_earlier_days_and_scores_frozen_candidate_against_same_holdout():
    data = predictions()
    before = deepcopy(data)
    report = evaluate_temporal_calibration(data)
    assert data == before
    assert report['state'] == 'TEMPORAL_CANDIDATE_EVALUATED'
    assert report['temperature'] == 3.0
    assert report['calibration_count'] == report['holdout_count'] == 100
    assert report['calibration_last_day'] < report['holdout_first_day']
    assert report['comparison_basis'] == 'SAME_FORWARD_HOLDOUT_FIXTURES'
    for field in ('holdout_raw', 'holdout_calibrated', 'holdout_baseline'):
        assert report[field]['sample_size'] == 100
    assert report['holdout_calibrated']['log_loss'] < report['holdout_raw']['log_loss']
    assert report['improves_holdout_baseline'] is True
    assert report['validated_for_customer'] is False and report['can_publish'] is False
    assert report['diagnostic_only'] is True
    assert len(report['prediction_set_sha256']) == 64


def test_holdout_labels_cannot_tune_temperature():
    data = predictions()
    first = evaluate_temporal_calibration(data)
    changed = [row if row[0] == date(2025, 1, 1) else (*row[:4], 2) for row in data]
    second = evaluate_temporal_calibration(changed)
    assert first['temperature'] == second['temperature']
    assert first['calibration_fit_log_loss'] == second['calibration_fit_log_loss']
    assert first['holdout_calibrated']['log_loss'] != second['holdout_calibrated']['log_loss']
    assert first['prediction_set_sha256'] != second['prediction_set_sha256']
    assert second['can_publish'] is False


def test_same_day_never_crosses_calibration_holdout_boundary():
    data = [(date(2025, 1, 1), *row[1:]) for row in predictions()]
    report = evaluate_temporal_calibration(data)
    assert report['state'] == 'NO_SEPARATE_HOLDOUT_DAYS'
    assert report['temperature'] is None
    assert report['calibration_count'] is None and report['holdout_count'] is None


@pytest.mark.parametrize('partition', ['calibration', 'holdout'])
def test_minimum_sample_not_weakened_by_unequal_days(partition):
    data = predictions()
    del data[0 if partition == 'calibration' else 100]
    report = evaluate_temporal_calibration(data)
    assert report['state'] == 'INSUFFICIENT_TEMPORAL_SAMPLE'
    assert report['temperature'] is None and report['can_publish'] is False
    assert report['minimum_per_partition'] == 100


@pytest.mark.parametrize('bad', [True, float('nan'), float('inf'), -0.1, '0.9'])
def test_invalid_probability_refuses_whole_cohort_without_false_zero(bad):
    data = predictions()
    data[0] = (*data[0][:2], (bad, 0.05, 0.05), data[0][3], data[0][4])
    report = evaluate_temporal_calibration(data)
    assert report['state'] == 'PREDICTION_SET_NOT_ADMITTED'
    assert report['temperature'] is None and report['holdout_raw'] is None
    assert report['calibration_count'] is None


@pytest.mark.parametrize('bad', [True, 1.0, -1, 3, '0'])
def test_invalid_outcome_cannot_be_coerced(bad):
    data = predictions()
    data[0] = (*data[0][:4], bad)
    assert evaluate_temporal_calibration(data)['state'] == 'PREDICTION_SET_NOT_ADMITTED'


def test_temperature_keeps_probability_simplex_and_rejects_bad_vector():
    assert scale_probabilities((0.2, 0.3, 0.5), 1) == pytest.approx((0.2, 0.3, 0.5))
    assert sum(scale_probabilities((1, 0, 0), 3)) == pytest.approx(1)
    with pytest.raises(ValueError):
        scale_probabilities((0.9, 0.3, 0.2), 1)
    with pytest.raises(ValueError):
        scale_probabilities((0.2, 0.3, 0.5), False)
    assert evaluate_temporal_calibration(predictions() * 51)['state'] == 'PREDICTION_SET_NOT_ADMITTED'


def test_real_elo_reader_and_explicit_tool_preserve_owned_database(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'owned-history.sqlite'
    rows = []
    for i in range(240):
        day = (date(2025, 1, 1) + timedelta(days=i)).isoformat()
        home, away = ((2, 0), (1, 1), (0, 1))[i % 3]
        rows.append((str(i), day, 'Owned league', 'Team A', 'Team B', 'FT', home, away))
    _database(path, rows)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    report = evaluate_shark_walk_forward(str(path))
    cal = report['temporal_calibration']
    assert cal['state'] == 'TEMPORAL_CANDIDATE_EVALUATED'
    assert cal['calibration_last_day'] < cal['holdout_first_day']
    assert cal['calibration_count'] + cal['holdout_count'] == report['eligible_model_evaluations']
    assert report['validated_for_customer'] is False and cal['can_publish'] is False
    spec = importlib.util.spec_from_file_location('owned_calibration_tool',
        Path(__file__).resolve().parents[1] / 'tools/check_shark_temporal_calibration.py')
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.setattr(sys, 'argv', ['check_shark_temporal_calibration.py', '--db', str(path)])
    assert tool.main() == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed['temporal_calibration']['prediction_set_sha256'] == cal['prediction_set_sha256']
    assert 'home_team' not in json.dumps(printed) and str(path) not in json.dumps(printed)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize('identifier', ['', True, 'x' * 257])
def test_missing_or_unbounded_identity_cannot_pad_a_training_set(identifier):
    rows = predictions()
    rows[0] = (rows[0][0], identifier, *rows[0][2:])
    assert evaluate_temporal_calibration(rows)['state'] == 'PREDICTION_SET_NOT_ADMITTED'


def test_duplicate_identity_cannot_inflate_either_partition():
    rows = predictions()
    rows[-1] = (rows[-1][0], rows[0][1], *rows[-1][2:])
    result = evaluate_temporal_calibration(rows)
    assert result['state'] == 'PREDICTION_SET_NOT_ADMITTED'
    assert result['calibration_count'] is None and result['temperature'] is None


def test_record_order_cannot_tune_or_reidentify_the_candidate():
    rows = predictions()
    assert evaluate_temporal_calibration(rows) == evaluate_temporal_calibration(list(reversed(rows)))



def test_forecast_fits_past_only_and_does_not_use_price_or_target_result(tmp_path):
    import sqlite3
    path = tmp_path / 'forecast.sqlite'
    rows = []
    for i in range(240):
        day = (date(2025, 1, 1) + timedelta(days=i)).isoformat()
        home, away = ((2, 0), (1, 1), (0, 1))[i % 3]
        rows.append(('past-' + str(i), day, 'Owned league', 'Team A', 'Team B', 'FT', home, away))
    rows += [('target', '2026-01-01', 'Owned league', 'Team A', 'Team B', 'NS', None, None),
             ('same-day', '2026-01-01', 'Owned league', 'Team A', 'Team B', 'FT', 50, 0),
             ('future', '2026-01-02', 'Owned league', 'Team A', 'Team B', 'FT', 80, 0)]
    _database(path, rows)
    first = evaluate_shark_walk_forward(str(path), forecast_match_id='target', as_of_day=date(2026, 1, 1))
    candidate = first['forecast_candidate']
    assert candidate['state'] == 'RESEARCH_FORECAST_CANDIDATE'
    assert candidate['research_candidate_available'] is True
    assert candidate['can_publish'] is False and candidate['validated_for_customer'] is False
    assert candidate['stake'] is None and candidate['ev'] is None
    assert sum(candidate['probability_pct'].values()) == pytest.approx(100)
    assert candidate['training_before_day'] == '2026-01-01'
    assert candidate['excluded_same_day_or_future_rows'] == 2
    conn = sqlite3.connect(path)
    conn.execute('ALTER TABLE matches ADD COLUMN home_price REAL')
    conn.execute("UPDATE matches SET home_price=999,home_score=90,away_score=0 WHERE id='target'")
    conn.execute("UPDATE matches SET home_score=0,away_score=90 WHERE id IN ('future','same-day')")
    conn.commit(); conn.close()
    second = evaluate_shark_walk_forward(str(path), forecast_match_id='target', as_of_day=date(2026, 1, 1))
    assert second['forecast_candidate']['probability_pct'] == candidate['probability_pct']
    assert second['temporal_calibration']['prediction_set_sha256'] == first['temporal_calibration']['prediction_set_sha256']
    assert evaluate_shark_walk_forward(str(path), forecast_match_id='unknown', as_of_day=date(2026, 1, 1))['state'] == 'FORECAST_FIXTURE_NOT_FOUND'
    assert evaluate_shark_walk_forward(str(path), forecast_match_id='future', as_of_day=date(2026, 1, 1))['state'] == 'FORECAST_TARGET_NOT_PREMATCH'
    assert evaluate_shark_walk_forward(str(path), forecast_match_id='target', as_of_day=date(2026, 1, 2))['state'] == 'FORECAST_OUTSIDE_PREDICTION_WINDOW'



def test_cli_fixture_evaluation_is_read_only_and_not_a_model_release(tmp_path, monkeypatch, capsys):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    path = tmp_path / 'cli-forecast.sqlite'
    rows = []
    for i in range(240):
        day = (date(2025, 1, 1) + timedelta(days=i)).isoformat()
        home, away = ((2, 0), (1, 1), (0, 1))[i % 3]
        rows.append(('row-' + str(i), day, 'Owned league', 'Team A', 'Team B', 'FT', home, away))
    target_day = datetime.now(ZoneInfo('Europe/Madrid')).date() + timedelta(days=1)
    rows.append(('target', target_day.isoformat(), 'Owned league', 'Team A', 'Team B', 'NS', None, None))
    _database(path, rows)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    spec = importlib.util.spec_from_file_location('owned_forecast_cli',
        Path(__file__).resolve().parents[1] / 'tools/check_shark_temporal_calibration.py')
    tool = importlib.util.module_from_spec(spec); spec.loader.exec_module(tool)
    monkeypatch.setattr(sys, 'argv', ['check_shark_temporal_calibration.py', '--db', str(path), '--fixture-id', 'target'])
    assert tool.main() == 0
    result = json.loads(capsys.readouterr().out)
    candidate = result['forecast_candidate']
    assert candidate['research_candidate_available'] is True
    assert candidate['can_publish'] is False and candidate['validated_for_customer'] is False
    monkeypatch.setattr(sys, 'argv', ['check_shark_temporal_calibration.py', '--db', str(path), '--fixture-id', 'unknown'])
    assert tool.main() == 2
    assert json.loads(capsys.readouterr().out)['state'] == 'FORECAST_FIXTURE_NOT_FOUND'
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before



@pytest.mark.parametrize('probabilities,expected', [
    ((0.2, 0.3, 0.5), (0.0, 0.0, 1.0)),
    ((0.5, 0.5, 0.0), (0.5, 0.5, 0.0)),
    ((1/3, 1/3, 1/3), (1/3, 1/3, 1/3)),
])
def test_admitted_tiny_temperature_cannot_produce_nan(probabilities, expected):
    import math
    result = scale_probabilities(probabilities, 5e-324)
    assert all(math.isfinite(p) for p in result)
    assert result == pytest.approx(expected)
