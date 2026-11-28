"""Fit and test an independent Elo reference's temperature on disjoint days.

This is a real calibration candidate, not a customer-model release certificate.
Temperature scaling: Guo et al., PMLR70 (2017), https://proceedings.mlr.press/v70/guo17a.html.
The method's performance on football must be measured, never inferred from that paper.
No odds, confidence labels, stakes, provider calls, writes or publication authority.
"""
from datetime import date
import hashlib
import json
import math

CONTRACT = 'SHARK_TEMPORAL_CALIBRATION_V1'
MIN_PARTITION = 100
MAX_PREDICTIONS = 10000
TEMPERATURES = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0)


def scale_probabilities(probabilities, temperature):
    if type(temperature) not in (int, float) or not math.isfinite(temperature) or temperature <= 0:
        raise ValueError('INVALID_TEMPERATURE')
    if (type(probabilities) not in (tuple, list) or len(probabilities) != 3
            or any(type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p <= 1
                   for p in probabilities) or abs(sum(probabilities) - 1) > 1e-9):
        raise ValueError('INVALID_PROBABILITIES')
    logits = [math.log(max(1e-12, p)) for p in probabilities]
    peak = max(logits)
    weights = [math.exp((value - peak) / temperature) for value in logits]
    total = sum(weights)
    return tuple(value / total for value in weights)


def _metrics(observations):
    n = len(observations)
    loss = sum(-math.log(max(1e-12, p[actual])) for p, actual in observations) / n
    brier = sum(sum((value - int(index == actual)) ** 2 for index, value in enumerate(p))
                for p, actual in observations) / n
    bins = {}
    for probabilities, actual in observations:
        for index, probability in enumerate(probabilities):
            key = (index, min(9, int(probability * 10)))
            values = bins.setdefault(key, [0, 0.0, 0])
            values[0] += 1
            values[1] += probability
            values[2] += int(actual == index)
    gap = sum(abs(total_p - positives) for count, total_p, positives in bins.values()) / (3 * n)
    return {'sample_size': n, 'log_loss': loss, 'brier_score': brier,
            'classwise_calibration_error': gap}


def evaluate_temporal_calibration(predictions):
    """Input: (date, fixture ID, prior-only Elo vector, prior-only baseline vector, actual).

    Whole earlier days fit a fixed temperature grid by log loss. Whole later
    days evaluate that frozen calibrator and both references on identical rows.
    The input reference may update from earlier holdout days, never its current
    day; that is chronological walk-forward evaluation, not a frozen Elo fit.
    No result (even a favorable one) certifies profit or enables publication.
    """
    result = {'contract': CONTRACT, 'state': 'NO_ELIGIBLE_PREDICTIONS',
              'diagnostic_only': True, 'validated_for_customer': False,
              'can_publish': False, 'temperature': None,
              'calibration_count': 0, 'holdout_count': 0,
              'minimum_per_partition': MIN_PARTITION,
              'holdout_raw': None, 'holdout_calibrated': None, 'holdout_baseline': None,
              'method': 'ELO_REFERENCE_DISCRETE_TEMPERATURE_GRID',
              'publication_blocker': 'CUSTOMER_MODEL_RELEASE_NOT_VALIDATED',
              'release_requirements': [
                  'REAL_HISTORY_PROVENANCE_AND_IDENTITY_AUDIT',
                  'OUT_OF_TIME_PER_COMPETITION_AND_PROBABILITY_RANGE_VALIDATION',
                  'CURRENT_BOUND_QUOTE_AND_STAKING_POLICY',
                  'APPROVED_CUSTOMER_MODEL_VERSION_AND_EMISSION_ADAPTER',
              ]}
    if type(predictions) not in (list, tuple) or len(predictions) > MAX_PREDICTIONS:
        return {**result, 'state': 'PREDICTION_SET_NOT_ADMITTED',
                'calibration_count': None, 'holdout_count': None}
    records = []
    seen = set()
    try:
        for row in predictions:
            if type(row) not in (tuple, list) or len(row) != 5:
                raise ValueError('INVALID_PREDICTION')
            day, fixture_id, model, baseline, actual = row
            if type(day) is not date or type(actual) is not int or actual not in (0, 1, 2):
                raise ValueError('INVALID_PREDICTION')
            if type(fixture_id) is not str or not fixture_id.strip() or len(fixture_id) > 256 or fixture_id in seen:
                raise ValueError('INVALID_FIXTURE_IDENTITY')
            seen.add(fixture_id)
            # Validation only, preserving the original vectors at T=1.
            scale_probabilities(model, 1)
            scale_probabilities(baseline, 1)
            records.append((day, fixture_id, tuple(model), tuple(baseline), actual))
    except (ValueError, TypeError, OverflowError):
        return {**result, 'state': 'PREDICTION_SET_NOT_ADMITTED',
                'calibration_count': None, 'holdout_count': None}
    if not records:
        return result
    records.sort()  # Stable fitting/metrics independent of SQL or input order.
    days = sorted({row[0] for row in records})
    if len(days) < 2:
        return {**result, 'state': 'NO_SEPARATE_HOLDOUT_DAYS',
                'calibration_count': None, 'holdout_count': None}
    boundary = days[len(days) // 2]
    calibration = [row for row in records if row[0] < boundary]
    holdout = [row for row in records if row[0] >= boundary]
    result.update(calibration_count=len(calibration), holdout_count=len(holdout),
                  calibration_last_day=max(row[0] for row in calibration).isoformat(),
                  holdout_first_day=boundary.isoformat(),
                  holdout_last_day=max(row[0] for row in holdout).isoformat())
    if len(calibration) < MIN_PARTITION or len(holdout) < MIN_PARTITION:
        return {**result, 'state': 'INSUFFICIENT_TEMPORAL_SAMPLE'}
    losses = []
    for temperature in TEMPERATURES:
        scored = [(scale_probabilities(model, temperature), actual)
                  for day, fixture_id, model, baseline, actual in calibration]
        loss = sum(-math.log(max(1e-12, p[actual])) for p, actual in scored) / len(scored)
        losses.append((loss, abs(temperature - 1), temperature))
    temperature = min(losses)[2]
    raw = _metrics([(model, actual) for day, fixture_id, model, baseline, actual in holdout])
    calibrated = _metrics([(scale_probabilities(model, temperature), actual)
                           for day, fixture_id, model, baseline, actual in holdout])
    baseline = _metrics([(baseline, actual) for day, fixture_id, model, baseline, actual in holdout])
    digest_rows = [[day.isoformat(), fixture_id, model, baseline_p, actual]
                   for day, fixture_id, model, baseline_p, actual in sorted(records)]
    result.update(state='TEMPORAL_CANDIDATE_EVALUATED', temperature=temperature,
                  calibration_fit_log_loss=min(losses)[0], temperature_grid=list(TEMPERATURES),
                  holdout_raw=raw, holdout_calibrated=calibrated, holdout_baseline=baseline,
                  comparison_basis='SAME_FORWARD_HOLDOUT_FIXTURES',
                  calibrator_frozen_during_holdout=True,
                  reference_updates='PRIOR_DAY_ONLY_INCLUDING_PREVIOUS_HOLDOUT_DAYS',
                  improves_holdout_baseline=(calibrated['brier_score'] < baseline['brier_score']
                                             and calibrated['log_loss'] < baseline['log_loss']),
                  prediction_set_sha256=hashlib.sha256(json.dumps(digest_rows, separators=(',', ':'),
                                                                 allow_nan=False).encode()).hexdigest())
    return result
