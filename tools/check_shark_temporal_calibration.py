"""Explicit read-only evaluation of an existing, separately authorized history.

No default production path, database creation, provider call, job or publication.
Run only on history whose use is authorized; synthetic tests are not real evidence.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engines.shark_walk_forward_validation_engine import evaluate_shark_walk_forward


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='Existing authorized historical SQLite file')
    parser.add_argument('--fixture-id', help='Exact persisted pre-match fixture ID; research output only')
    args = parser.parse_args()
    report = evaluate_shark_walk_forward(args.db, max_matches=10000, forecast_match_id=args.fixture_id)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    if args.fixture_id and (report.get('forecast_candidate') or {}).get('research_candidate_available') is not True:
        return 2
    # Success means evaluation completed, never customer-model acceptance.
    return 0 if report.get('temporal_calibration', {}).get('state') == 'TEMPORAL_CANDIDATE_EVALUATED' else 2


if __name__ == '__main__':
    raise SystemExit(main())
