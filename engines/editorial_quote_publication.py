"""Explicit staff review of an existing quote, not an automatic prediction model.

No network, migrations, sends or defaults for confidence/stake. Publication is
one authenticated user action; its original price and explanation are immutable.
The existing combi evaluator owns fixture, market, closure and freshness checks.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json

from engines import client_combi_store as store
from engines.combi_advisor_engine import CombiError, clock, key, market_family
from engines.combi_match_catalogue import choice_id

CONTRACT = 'NEMESIS-EDITORIAL-PREDICTION-V1'
SOURCE = 'editorial_quote_review'


def _admin(conn, user_id, now):
    user = store.actor(conn, user_id, now)
    if not user['id'] or user['membership'] != 'ADMIN':
        raise CombiError('ADMIN_REQUIRED', 'La publicación requiere una cuenta administradora activa.', 403)
    return user


def _revision(leg):
    fields = ('id', 'match_id', 'home', 'away', 'competition', 'kickoff', 'market',
              'selection', 'odds', 'bookmaker', 'odds_source', 'observed_at',
              'quote_id', 'quote_clock_scope')
    return hashlib.sha256(json.dumps([CONTRACT, *[leg.get(k) for k in fields]],
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _eligible(leg):
    # Receipt time alone cannot be sold as this price's observation time.
    return bool(leg.get('eligible') and leg.get('quote_clock_scope') == 'PROVIDER_QUOTE_TIME')



def _native_match(conn, match_id):
    from engines.fixture_snapshot_read_model import prepare_fixture_snapshot
    from engines.fixture_identity_read_model import provider_fixture_groups
    from engines.data_vault_engine import read_competition_references_from_connection
    from engines.v935_launch_trust_engine import match_kickoff_madrid
    stored = conn.execute('SELECT * FROM matches WHERE id=?', (match_id,)).fetchone()
    if not stored:
        return None
    row = dict(stored)
    snapshot = prepare_fixture_snapshot({'editorial': [row]},
        lambda keys: read_competition_references_from_connection(conn, keys), kickoff_for=match_kickoff_madrid)
    groups = provider_fixture_groups([row], kickoff_for=match_kickoff_madrid,
        context_for=snapshot.context_for, with_evidence=True)
    # The native key requires original provider IDs, teams and kickoff to agree;
    # a canonical league or plausible display labels alone are insufficient.
    return row if len(groups) == 1 and groups[0][2] else None


def read_choices(path, user_id, match_id, *, now=None):
    now = clock(now) or datetime.now(timezone.utc)
    if not isinstance(match_id, str) or not 1 <= len(match_id) <= 180:
        return []
    with store.connection(path) as conn:
        user = _admin(conn, user_id, now)
        if not _native_match(conn, match_id):
            return []
        if not store._table(conn, 'odds_snapshots'):
            return []
        # Compact discovery only. The shared resolver still checks the complete
        # bounded quote cohort and its closure veto before accepting any choice.
        observations = [dict(row) for row in conn.execute(
            'SELECT id,match_id,bookmaker,market,home_team,away_team,source FROM odds_snapshots '
            'WHERE match_id=? ORDER BY created_at DESC,id DESC LIMIT 64', (match_id,))]
        # At most eight bookmaker groups from this exact fixture's latest rows;
        # neither full payloads nor a second quote-history list are retained here.
        anchors = {}
        for row in observations:
            book = (key(row.get('bookmaker')),market_family(row.get('market')))
            if book[0] and book[1] and book not in anchors:
                anchors[book] = row
        ids = [choice_id(row, side) for row in list(anchors.values())[:8] for side in (('1X','X2','12') if market_family(row.get('market'))=='double_chance' else ('1','X','2'))]
        legs = store.candidates(conn, user, now, ids=ids)
        return [{**leg, 'review_revision': _revision(leg)} for leg in legs if _eligible(leg)]


def publish_choice(path, user_id, ident, revision, reason, *, now=None):
    now = clock(now) or datetime.now(timezone.utc)
    if (not isinstance(ident, str) or not ident.startswith('market:') or len(ident) > 180
            or not isinstance(revision, str) or len(revision) != 64):
        raise CombiError('INVALID_REVIEW', 'Revisa una selección guardada antes de publicarla.', 409)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 2000:
        raise CombiError('REASON_REQUIRED', 'Documenta el fundamento editorial y sus limitaciones (hasta 2000 caracteres).', 400)
    with store.connection(path, write=True) as conn:
        user = _admin(conn, user_id, now)
        legs = store.candidates(conn, user, now, ids=[ident])
        leg = legs[0] if len(legs) == 1 else {}
        original = _native_match(conn, leg.get('match_id')) if leg else None
        if not original or not _eligible(leg) or _revision(leg) != revision:
            raise CombiError('REVIEW_CHANGED', 'La selección o su cuota han cambiado o ya no están vigentes. Revisa de nuevo antes de publicar.', 409)
        pid = 'editorial-' + revision[:40]
        existing = conn.execute('SELECT * FROM picks WHERE id=?', (pid,)).fetchone()
        if existing:
            if existing['source'] != SOURCE or existing['status'] != 'published':
                raise CombiError('PUBLICATION_CLOSED', 'Esta revisión ya tiene un registro cerrado. No se vuelve a publicar.', 409)
            return {'id': pid, 'created': False, 'status': 'published'}
        stamp = now.isoformat()
        record = {
            'id': pid, 'match_id': leg['match_id'], 'match_date': leg['date'],
            'competition_key': original.get('competition_key'), 'competition_name': leg['competition'],
            'home_team': leg['home'], 'away_team': leg['away'], 'pick_type': market_family(leg['market']), 'market': market_family(leg['market']),
            'selection': leg['selection'], 'odds': leg['odds'], 'bookmaker': leg['bookmaker'],
            'confidence': None, 'stake_units': None, 'stake_euros_example': None, 'risk_level': None,
            'status': 'published', 'result_status': 'pending', 'source': SOURCE,
            'legal_note': 'Pronóstico revisado editorialmente. No es una predicción automática validada ni una garantía.',
            'reasoning': reason.strip(),
            'warning_reason': 'La cuota puede cambiar. No hay stake ni probabilidad de acierto publicados. Sólo +18.',
            'membership_required': 'PRO', 'created_at': stamp, 'updated_at': stamp, 'published_at': stamp,
        }
        evidence = {**record, 'contract': CONTRACT, 'prediction_method': 'Revisión editorial',
            'odds_source': leg['odds_source'], 'odds_updated_at': leg['observed_at'],
            'observed_at': leg['observed_at'], 'quote_clock_scope': leg['quote_clock_scope'],
            'quote_id': leg['quote_id'], 'review_revision': revision, 'reviewer_id': user['id']}
        record['raw_json'] = json.dumps(evidence, ensure_ascii=False, separators=(',', ':'))
        if len(record['raw_json']) > 5000:
            raise CombiError('REVIEW_TOO_LARGE', 'La evidencia completa excede el límite. Acorta el fundamento antes de publicar.', 400)
        conn.execute('INSERT INTO picks ('+','.join(record)+') VALUES ('+','.join('?' for _ in record)+')', list(record.values()))
        return {'id': pid, 'created': True, 'status': 'published'}


def presentation(row):
    """Expand only this persisted record's bound quote, before display localization.

    This is display metadata, never an approval of a model or a write permission.
    Reviewer identity stays in custody and is not copied into client fields.
    """
    if row.get('source') != SOURCE:
        return {}
    try:
        raw = store._json(row.get('raw_json'))
    except RecursionError:
        return {}
    if raw.get('contract') != CONTRACT:
        return {}
    fields = ('id','match_id','home_team','away_team','market','selection','bookmaker')
    if any(str(raw.get(k) or '') != str(row.get(k) or '') for k in fields):
        return {}
    try:
        price, stored = Decimal(str(row.get('odds'))), Decimal(str(raw.get('odds')))
        if not price.is_finite() or price <= 1 or price != stored:
            return {}
    except (InvalidOperation, ValueError, TypeError):
        return {}
    if raw.get('quote_clock_scope') != 'PROVIDER_QUOTE_TIME' or not clock(raw.get('odds_updated_at')):
        return {}
    return {k: raw.get(k) for k in ('prediction_method','odds_source','odds_updated_at',
        'observed_at','quote_clock_scope','quote_id','confidence','stake_units','stake_euros_example','risk_level')}


def client_record(row):
    """Project the bound editorial quote before any client freshness decision.

    Pure display preparation: no reads, writes, approval or clock substitution.
    """
    item = dict(row or {})
    if item.get('source') != SOURCE:
        return item
    evidence = presentation(item)
    item.update(evidence)
    try:
        raw = json.loads(item.get('raw_json') or '{}')
    except (ValueError, TypeError, RecursionError):
        raw = {}
    if isinstance(raw, dict):
        raw.pop('reviewer_id', None)
        item['raw_json'] = json.dumps(raw, ensure_ascii=False)
    if not evidence:
        item.update(status='draft', odds_updated_at='unverified')
    item.update(confidence=None, stake_units=None, stake_euros_example=None, risk_level=None)
    return item
