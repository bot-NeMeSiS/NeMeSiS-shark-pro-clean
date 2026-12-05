"""Display-only expiry and evidence for the existing server-authorized legs.

These projections never grant eligibility, mutate a leg or enter draft hashes.
"""
from datetime import timedelta
import hashlib
import json
import re

from engines.combi_advisor_engine import clock, _copied_quote_clock
from engines.v935_launch_trust_engine import api_football_odds_fresh_seconds


def evidence(leg):
    fields = ('id','match_id','market','selection','bookmaker','odds_source',
              'observed_at','odds','quote_id')
    return hashlib.sha256(json.dumps([leg.get(k) for k in fields],
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def valid_until(leg):
    if leg.get('eligible') is not True:
        return ''
    stamp, kickoff = clock(leg.get('observed_at')), clock(leg.get('kickoff'))
    if stamp is None or kickoff is None:
        return ''
    source = re.sub(r'[^a-z0-9]+','_',str(leg.get('odds_source') or '').casefold()).strip('_')
    seconds = (api_football_odds_fresh_seconds() if source in {
        'api_football','api_sports','api_football_live','api_sports_api_football'} else 900)
    try:
        # Canonical freshness admits floor(age_seconds)<=window; kickoff is
        # strictly future. A browser can only veto after the earlier boundary.
        return min(kickoff, stamp + timedelta(seconds=seconds + 1)).isoformat()
    except (ValueError, OverflowError):
        return ''


def selection_state(leg):
    return {'eligible':leg.get('eligible') is True, 'evidence':evidence(leg),
            'valid_until':valid_until(leg)}


def original_label(leg):
    return (f"{leg.get('match') or ''} · Cuota original: {leg.get('odds') or 'No disponible'} · "
            f"{leg.get('bookmaker') or ''} · Fuente: {leg.get('odds_source') or 'No confirmada'} · "
            + _copied_quote_clock(leg))
