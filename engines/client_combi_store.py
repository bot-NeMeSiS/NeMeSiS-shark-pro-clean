"""Private draft persistence on the existing DB, separate from global editorial combis.

Reads never initialize schema. Writes use one short owned transaction and no network.
Only explicit saves create the additive private table; legacy global rows are not
assigned to users or broadcast. A draft is not evidence that a bet was placed.
"""
from __future__ import annotations
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import uuid

from engines.combi_advisor_engine import (CONTRACT, CombiError, assess_pick, capabilities,
    clock, decimal, key, outcome, preview, suggest, text, visible_pick, market_family)
from engines.v935_launch_trust_engine import (
    match_status_truth, match_kickoff_madrid, _FINISHED_STATUS_KEYS,
    _POSTPONED_STATUS_KEYS, _RESULT_PENDING_STATUS_KEYS, _SUSPENDED_STATUS_KEYS,
    _CANCELLED_STATUS_KEYS, _ABANDONED_STATUS_KEYS,
)
from engines.team_result_evidence_engine import build_team_result_evidence


def _table(conn, name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _json(value):
    try:
        data = json.loads(value or '{}')
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


@contextmanager
def connection(path, *, write=False):
    path = Path(path).resolve()
    if not path.is_file():
        raise CombiError('STORAGE_UNAVAILABLE', 'No se pudo leer la información guardada.', 503)
    try:
        with closing(sqlite3.connect(path.as_uri()+('?mode=rw' if write else '?mode=ro'), uri=True, timeout=.5)) as conn:
            conn.row_factory = sqlite3.Row
            if not write:
                conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            try:
                yield conn
                if write:
                    conn.commit()
            except Exception:
                if write:
                    conn.rollback()
                raise
    except sqlite3.Error:
        raise CombiError('STORAGE_UNAVAILABLE', 'No se ha podido confirmar la operación. No se reintenta automáticamente.', 503) from None


def actor(conn, user_id, now):
    if not user_id:
        return {'id': '', 'membership': 'FREE'}
    if not _table(conn, 'users'):
        raise CombiError('AUTH_REQUIRED', 'Inicia sesión para consultar tus combinadas.', 401)
    record = conn.execute('SELECT * FROM users WHERE id=?', (str(user_id),)).fetchone()
    if not record:
        raise CombiError('AUTH_REQUIRED', 'La cuenta ya no está disponible. Inicia sesión.', 401)
    record = dict(record)
    plan = text(record.get('membership') or 'FREE').upper()
    expires = record.get('membership_expires_at')
    if expires and (clock(expires) is None or clock(expires) <= now):
        plan = 'FREE'
    if record.get('role') == 'ADMIN':
        plan = 'ADMIN'
    if record.get('disabled') or record.get('is_blocked') or text(record.get('status')).lower() in {'blocked','disabled','deleted'}:
        raise CombiError('AUTH_REQUIRED', 'La cuenta no está activa.', 403)
    return {'id': str(record['id']), 'membership': plan}



# Only inputs used by the existing pure lifecycle/selection rules are projected
# into SQL callbacks. Unrelated or very wide legacy columns never become args.
_ADMISSION_MATCH_FIELDS = (
    'id', 'match_id', 'external_id', 'home_team', 'away_team', 'sport_key', 'source',
    'competition_name', 'league_name', 'is_fake', 'is_demo', 'simulated',
    'kickoff_iso', 'commence_time', 'start_time', 'datetime', 'date_time', 'match_date',
    'date', 'kickoff_time', 'match_time', 'calendar_time', 'client_time_label',
    'lifecycle', 'v935_lifecycle', 'v935_raw_lifecycle', 'match_status',
    'fixture_status', 'sports_status', 'provider_status', 'status_short',
    'short_status', 'status_code', 'status', 'strStatus', 'strProgress', 'progress',
    'safe_status', 'client_status_label', 'live_status_label', 'calendar_status',
    'status_info', 'is_finished', 'is_live', 'fixture', 'raw_json', 'payload_json',
    'home_score', 'away_score', 'score', 'result', 'live_updated_at',
    'provider_updated_at', 'last_synced_at', 'v935_freshness', 'freshness',
    'live_depth', 'is_stale', 'stale',
)
_ADMISSION_PICK_FIELDS = (
    'id', 'match_id', 'status', 'result_status', 'membership_required',
    'market', 'pick_type', 'selection', 'home_team', 'away_team',
    'is_fake', 'is_demo', 'simulated',
)



def _terminal_status_sql(alias, columns):
    """Cheap subset of canonical vetoes; ambiguous values reach the evaluator.

    Only TEXT exact spellings from the real classifier are excluded here. SQL
    lower/trim is less permissive than canonical normalization, not a new domain.
    """
    if 'status' not in columns:
        return '1=1'
    terminal = (_FINISHED_STATUS_KEYS | _POSTPONED_STATUS_KEYS |
                _RESULT_PENDING_STATUS_KEYS | _SUSPENDED_STATUS_KEYS |
                _CANCELLED_STATUS_KEYS | _ABANDONED_STATUS_KEYS)
    literals = ','.join("'" + value.replace("'", "''") + "'" for value in sorted(terminal))
    column = alias + '."status"'
    return "(typeof("+column+")!='text' OR lower(trim("+column+")) NOT IN ("+literals+"))"

def _admission_sql(conn, name, projections, predicate):
    """Project one row at a time; the SQL bound still owns materialization.

    This is no eligibility grant. Callers keep the full existing evaluator after
    their bound. Callbacks issue no SQL and retain no row cache. No network/schema write.
    """
    layout = [(alias, tuple(f for f in fields if f in columns))
              for alias, columns, fields in projections]

    def evaluate(*values):
        rows, offset = [], 0
        for _alias, fields in layout:
            rows.append(dict(zip(fields, values[offset:offset+len(fields)])))
            offset += len(fields)
        return int(bool(predicate(*rows)))

    expressions = []
    for alias, fields in layout:
        for field in fields:
            column = alias + '."' + field.replace('"', '""') + '"'
            if field in {'raw_json', 'payload_json'}:
                # The canonical classifier ignores larger/non-text payloads.
                # Avoid copying such an opaque payload into a Python callback.
                # SQLite length(TEXT) stops at NUL; literal NUL is invalid JSON
                # and must not bypass the opaque-payload bound into Python.
                # Up to four UTF-8 bytes per permitted Unicode codepoint:
                # this transport bound must not replace the canonical char cap.
                column = ("(CASE WHEN typeof(" + column + ")='text' AND length(CAST(" + column
                          + " AS BLOB))<=800000 AND length(" + column
                          + ")<=200000 AND instr(" + column + ",char(0))=0 THEN " + column + " END)")
            expressions.append(column)
    conn.create_function(name, len(expressions), evaluate, deterministic=True)
    return name + '(' + ','.join(expressions) + ')'


def _pick_admission_priority(pick, match, user, now):
    """Structural ordering hint; quote/identity/approval vetoes remain final."""
    if not visible_pick(pick, capabilities(user)['plan']):
        return False
    if key(pick.get('result_status')) not in {'', 'pending', 'pendiente'}:
        return False
    if any(key(row.get(flag)) in {'1', 'true', 'yes'}
           for row in (pick, match) for flag in ('is_fake', 'is_demo', 'simulated')):
        return False
    mid = text(match.get('id'), 180)
    if not text(pick.get('id'), 180) or not mid or text(pick.get('match_id'), 180) != mid:
        return False
    sport = key(match.get('sport_key'))
    if not (sport.startswith('soccer') or sport in {'football', 'futbol'}):
        return False
    kickoff = match_kickoff_madrid(match)
    truth = match_status_truth(match, now=now)
    if (not kickoff or kickoff <= now or truth.get('lifecycle') != 'UPCOMING'
            or truth.get('conflict_type') == 'LIVE_FUTURE_KICKOFF' or not outcome(pick, match)):
        return False
    return not any(pick.get(side+'_team') and key(pick[side+'_team']) != key(match.get(side+'_team'))
                   for side in ('home', 'away'))

def _records(conn, ids=None, *, user=None, now=None):
    if not _table(conn, 'picks') or not _table(conn, 'matches'):
        return [], {}, [], True
    if ids is not None:
        placeholders = ','.join('?' for _ in ids)
        picks = [dict(row) for row in conn.execute('SELECT * FROM picks WHERE id IN ('+placeholders+')', ids)] if ids else []
    else:
        pcols = {row[1] for row in conn.execute('PRAGMA table_info(picks)')}
        mcols = {row[1] for row in conn.execute('PRAGMA table_info(matches)')}
        if not {'id', 'match_id', 'status'} <= pcols or 'id' not in mcols:
            return [], {}, [], True
        rank = _admission_sql(conn, 'ns_combi_pick_priority', (
            ('p', pcols, _ADMISSION_PICK_FIELDS), ('m', mcols, _ADMISSION_MATCH_FIELDS),
        ), lambda pick, match: _pick_admission_priority(pick, match, user, now))
        # One scalar association per pick prevents duplicate match IDs from
        # multiplying its place in the 200-row sample. It cannot grant a leg:
        # the original exact batch and assessor below remain authoritative.
        priority = ('COALESCE((SELECT MAX('+rank+') FROM matches m WHERE m.id=p.match_id AND '
                    +_terminal_status_sql('m', mcols)+'),0)')
        order = 'p.updated_at DESC,' if 'updated_at' in pcols else ''
        picks = [dict(row) for row in conn.execute(
            "SELECT p.* FROM picks p WHERE lower(p.status) IN ('published','publicado') "
            'ORDER BY '+priority+' DESC,'+order+'p.id LIMIT 200')]
    mids = sorted({str(p.get('match_id') or '') for p in picks if p.get('match_id')})
    if not mids:
        return picks, {}, [], True
    placeholders = ','.join('?' for _ in mids)
    matches = {str(row['id']): dict(row) for row in conn.execute('SELECT * FROM matches WHERE id IN ('+placeholders+')', mids)}
    odds = []
    if _table(conn, 'odds_snapshots'):
        odds = [dict(row) for row in conn.execute('SELECT * FROM odds_snapshots WHERE match_id IN ('+placeholders+') ORDER BY created_at DESC,id DESC LIMIT 4001', mids)]
    # One sentinel detects an incomplete read; the accepted evidence cap stays 4000.
    return picks, matches, odds[:4000], len(odds) <= 4000


def _quote_stamp(row, bookmaker, *, raw=None):
    """A newly saved cache row does not make an old provider quote fresh."""
    payload_text = row.get('payload_json')
    if not payload_text:
        return row.get('created_at'), 'RECEIPT_ONLY'
    if raw is None:
        raw = _json(payload_text)
    if not raw:
        return None, 'INVALID_PROVIDER_PAYLOAD'
    if 'bookmakers' in raw:
        if not isinstance(raw.get('bookmakers'),list):
            return None, 'INVALID_PROVIDER_PAYLOAD'
        books = [b for b in raw.get('bookmakers') or [] if isinstance(b,dict)
                 and bookmaker in {key(b.get('title')),key(b.get('key'))}]
        if len(books) != 1:
            return None, 'QUOTE_CLOCK_UNAVAILABLE'
        if not isinstance(books[0].get('markets'),list):
            return None, 'INVALID_PROVIDER_PAYLOAD'
        markets = [m for m in books[0].get('markets') or [] if isinstance(m,dict) and m.get('key')=='h2h']
        if len(markets) != 1:
            return None, 'QUOTE_CLOCK_UNAVAILABLE'
        return markets[0].get('last_update') or books[0].get('last_update'), 'PROVIDER_QUOTE_TIME'
    for field in ('odds_updated_at','last_update','price_updated_at'):
        if field in raw:
            return raw[field], 'PROVIDER_QUOTE_TIME'
    # A manual authorized snapshot can have receipt evidence only. It is explicitly
    # labelled, never presented as a provider publication timestamp.
    return row.get('created_at'), 'RECEIPT_ONLY'


def _closed_flag(value):
    return value is not None and value != 0 and key(value) not in {'', '0', 'false', 'no'}


def _market_closed(*records):
    """Shared market-state veto; only the already-bound latest cohort owns it."""
    for record in records:
        for flag in ('market_closed', 'suspended', 'is_suspended'):
            if _closed_flag(record.get(flag)):
                return True
        if key(record.get('status')) in {'closed', 'suspended', 'removed', 'cancelled'}:
            return True
    return False


def _selection_price(row,selection,family, *, raw=None):
    if family!='double_chance':return row.get({'1':'home_price','X':'draw_price','2':'away_price'}.get(selection))
    if raw is None:raw=_json(row.get('payload_json'))
    prices=raw.get('prices')
    if market_family(raw.get('market'))!='double_chance' or not isinstance(prices,dict) or set(prices)!={'1X','X2','12'}:
        raise CombiError('INVALID_DC_MARKET','Mercado de doble oportunidad incompleto.')
    for value in prices.values():decimal(value)
    if any(row.get(k) is not None for k in ('home_price','draw_price','away_price')):
        raise CombiError('INVALID_DC_MARKET','Los precios de doble oportunidad no son precios 1X2.')
    return prices.get(selection)


def _quote_cohort(matching, book, family):
    """Order comparable provider revisions, retaining receipt-state barriers.

    This uses only the already bounded, identity-bound observations. A closure
    always wins on receipt; reopening needs a strictly later provider revision
    than the watermark before that closure. Invalid/receipt-only evidence keeps
    the existing latest-receipt policy and cannot lend a provider clock.
    """
    cohorts = {}
    for item in matching:
        cohorts.setdefault(item[0], []).append(item)
    selected, domain, watermark, closed, closure_received = [], None, None, False, None
    for received in sorted(cohorts):
        cohort = cohorts[received]
        rows = [item[2] for item in cohort]
        is_closed = False
        revisions = []
        sources, scopes = set(), set()
        positive = True
        for row in rows:
            raw = _json(row.get('payload_json'))
            is_closed = is_closed or _market_closed(row, raw)
            stamp, scope = _quote_stamp(row, book, raw=raw)
            observed = clock(stamp)
            source = key(row.get('source'))
            sources.add(source)
            scopes.add(scope)
            revisions.append((source, observed) if source and scope == 'PROVIDER_QUOTE_TIME'
                             and observed and observed <= received else None)
            try:
                for side in (('1X',) if family == 'double_chance' else ('1', 'X', '2')):
                    decimal(_selection_price(row, side, family, raw=raw))
            except CombiError:
                positive = False
        comparable = revisions[0] if revisions[0] is not None and len(set(revisions)) == 1 else None
        if is_closed:
            previous_closure_received = closure_received
            selected, closed, closure_received = cohort, True, received
            if comparable:
                source, observed = comparable
                if domain == source and watermark:
                    watermark = max(watermark, observed)
                elif previous_closure_received:
                    # Changing source cannot erase an already pending closure barrier.
                    watermark = max(previous_closure_received, observed)
                else:
                    watermark = observed
                domain = source
            elif len(sources) == 1 and '' not in sources and scopes != {'RECEIPT_ONLY'}:
                source = next(iter(sources))
                domain, watermark = source, received  # Ordering barrier, never a provider timestamp.
            else:
                domain, watermark = None, None
        elif comparable and positive:
            source, observed = comparable
            if closed:
                barrier = watermark if domain == source and watermark else closure_received
                if observed <= barrier:
                    continue
            if domain == source and watermark:
                if observed < watermark or (observed == watermark and closed):
                    continue  # Old positive replay cannot displace or reopen current evidence.
                if observed == watermark:
                    selected += cohort  # Equal original clocks retain price conflicts.
                    continue
            selected, domain, watermark, closed, closure_received = cohort, source, observed, False, None
        else:
            selected = cohort
            if closed:
                if positive and scopes == {'RECEIPT_ONLY'} and received > closure_received:
                    domain, watermark, closed, closure_received = None, None, False, None
            elif domain is None or sources != {domain}:
                domain, watermark = None, None
            elif not closed:
                known = [revision[1] for revision in revisions if revision is not None]
                if known:
                    watermark = max(known + ([watermark] if watermark else []))
    return selected, closed


def _quote(pick, match, observations, *, complete=True):
    if not complete:
        return {'observations_complete': False}
    selection = outcome(pick, match)
    family=market_family(pick.get('market') or pick.get('pick_type'))
    book = key(pick.get('bookmaker'))
    if not selection or not book:
        return {}
    raw = _json(pick.get('raw_json'))
    closed = _closed_flag(pick.get('market_closed')) or _closed_flag(raw.get('market_closed'))
    matching = []
    for row in observations:
        if str(row.get('match_id')) != str(match.get('id')) or key(row.get('bookmaker')) != book:
            continue
        if market_family(row.get('market')) != family:
            continue
        if any(key(row.get(side+'_team')) != key(match.get(side+'_team')) for side in ('home','away')):
            continue
        dt = clock(row.get('created_at'))
        if dt:
            matching.append((dt, str(row.get('id')), row))
    if matching:
        matching, revision_closed = _quote_cohort(matching, book, family)
        latest_rows = [item[2] for item in matching]
        closed = closed or revision_closed
        row = max(matching, key=lambda item:(item[0],item[1]))[2]
        quote_raw = _json(row.get('payload_json'))
        clocks = set()
        for candidate in latest_rows:
            stamp, scope = _quote_stamp(candidate, book, raw=quote_raw if candidate is row else None)
            clocks.add((scope, clock(stamp), key(candidate.get('source'))))
        if len(clocks) != 1:
            return {}  # One effective revision needs one source and one original clock.
        try:
            if family=='double_chance' and len({tuple(decimal(_selection_price(candidate,side,family, raw=quote_raw if candidate is row else None)) for side in ('1X','X2','12')) for candidate in latest_rows}) != 1:
                return {}  # One conflicting DC outcome invalidates this entire market cohort.
            prices = {decimal(_selection_price(candidate,selection,family, raw=quote_raw if candidate is row else None)) for candidate in latest_rows}
        except CombiError:
            return {}
        if len(prices) != 1:
            return {}  # Conflicting prices in the same effective revision are not a quote.
        stamp, clock_scope = _quote_stamp(row,book, raw=quote_raw)
        return {'id': row['id'], 'market': family,
                **({'prices': dict(quote_raw['prices'])} if family == 'double_chance' else {}),
                'odds': _selection_price(row,selection,family, raw=quote_raw),
                'observed_at': stamp, 'clock_scope':clock_scope, 'received_at':row.get('created_at'), 'source': row.get('source'), 'bookmaker': row.get('bookmaker'), 'closed':closed}
    if family=='double_chance':return {}  # A single editorial price cannot prove a complete DC market.
    # No fabrication of a quote clock from a pick's editorial updated_at.
    return {'id': 'pick:'+str(pick.get('id')), 'odds': pick.get('odds'),
            'observed_at': pick.get('odds_updated_at') or raw.get('odds_updated_at'), 'clock_scope':'RECORDED_QUOTE_TIME',
            'source': pick.get('odds_source') or raw.get('odds_source') or pick.get('source'),
            'bookmaker': pick.get('bookmaker'), 'closed': closed}


def _bind_fixture_identity(conn, legs):
    """Bind current assessed owners once; no quote or ID is replaced.

    One additional exact matches batch (<=200), then at most one exact-PK
    reference batch through the official readonly helper, in this transaction.
    The result's private fields are stripped by preview before output/revision.
    """
    from engines.fixture_snapshot_read_model import prepare_fixture_snapshot
    from engines.fixture_identity_read_model import provider_fixture_groups
    from engines.data_vault_engine import read_competition_references_from_connection
    if not isinstance(legs, list) or len(legs) > 200:
        raise CombiError('IDENTITY_EVIDENCE_UNAVAILABLE', 'No se pudo verificar la identidad dentro del límite de esta lectura.', 409)
    output = [{field: value for field, value in leg.items()
               if field not in {'_verified_fixture_key', '_verified_fixture_basis'}} for leg in legs]
    active = [leg for leg in output if leg.get('eligible')]
    if not active:
        return output
    if any(not isinstance(leg.get(field), str) or not 1 <= len(leg[field]) <= 180
           for leg in active for field in ('id', 'match_id')) or len({leg['id'] for leg in active}) != len(active):
        raise CombiError('IDENTITY_EVIDENCE_UNAVAILABLE', 'La asociación actual de las selecciones no es inequívoca.', 409)
    mids = sorted({leg['match_id'] for leg in active})
    try:
        rows = [dict(row) for row in conn.execute(
            'SELECT * FROM matches WHERE id IN (' + ','.join('?' for _ in mids) + ')', mids)]
    except sqlite3.Error:
        raise CombiError('IDENTITY_EVIDENCE_UNAVAILABLE', 'No se pudo leer la identidad actual de las selecciones.', 409) from None
    loaded = [row.get('id') for row in rows]
    if len(rows) != len(mids) or len(set(loaded)) != len(loaded) or set(loaded) != set(mids):
        raise CombiError('IDENTITY_EVIDENCE_UNAVAILABLE', 'Falta una asociación única de partido para verificar las selecciones.', 409)
    snapshot = prepare_fixture_snapshot({'financial': rows},
        lambda keys: read_competition_references_from_connection(conn, keys), kickoff_for=match_kickoff_madrid)
    if (snapshot.context.read_state not in {'OK', 'NOT_REQUESTED'}
            or any(snapshot.context_for(row).state in {'UNKNOWN_IDENTITY_LIMIT', 'UNKNOWN_IDENTITY_CHANGED', 'UNKNOWN_NOT_COVERED'} for row in rows)):
        raise CombiError('IDENTITY_EVIDENCE_UNAVAILABLE', 'No se pudo confirmar la lectura de referencias de identidad. Revisa de nuevo antes de continuar.', 409)
    selected = snapshot.select('financial')
    proof = {}
    for group, basis in zip(selected.groups, selected.identity_basis):
        if basis not in {'CANONICAL_COMPETITION', 'PROVIDER_NATIVE_FIXTURE'}:
            continue
        # C3 also labels a singleton by its resolved competition context when
        # fixture identity was rejected. That is not proof of a fixture match.
        if basis == 'CANONICAL_COMPETITION' and len(group) < 2:
            native = provider_fixture_groups(group, kickoff_for=match_kickoff_madrid,
                context_for=snapshot.context_for, with_evidence=True)
            if (len(native) != 1 or len(native[0][0]) != 1
                    or native[0][0][0] is not group[0] or not native[0][2]):
                continue
            # A resolved competition must not discard an independently proven
            # native fixture. Recheck C3 now; competition scope alone still fails.
            basis = 'PROVIDER_NATIVE_FIXTURE'
        marker = hashlib.sha256(json.dumps([basis, sorted(row['id'] for row in group)], ensure_ascii=False).encode()).hexdigest()
        for row in group:
            proof[row['id']] = (marker, basis)
    for leg in active:
        verified = proof.get(leg['match_id'])
        if verified:
            leg['_verified_fixture_key'], leg['_verified_fixture_basis'] = verified
    return output


def candidates(conn, user, now, ids=None, *, bind_fixtures=False):
    from engines.combi_match_catalogue import is_market_id, resolve_choices
    direct_ids = [i for i in (ids or []) if is_market_id(i)]
    editorial_ids = [i for i in ids if not is_market_id(i)] if ids is not None else None
    picks, matches, odds, quotes_complete = _records(conn, editorial_ids, user=user, now=now)
    result = []
    by_event_book = {}
    for observation in odds:
        by_event_book.setdefault((str(observation.get('match_id')), key(observation.get('bookmaker'))), []).append(observation)
    for pick in picks:
        if not visible_pick(pick, capabilities(user)['plan']):
            continue  # Never expose a premium selection through block explanations.
        match = matches.get(str(pick.get('match_id')), {})
        observations = by_event_book.get((str(pick.get('match_id')), key(pick.get('bookmaker'))), [])
        result.append(assess_pick(pick, match, _quote(pick, match, observations, complete=quotes_complete), user, now=now))
    result.extend(resolve_choices(conn,user,now,direct_ids))
    return _bind_fixture_identity(conn, result) if bind_fixtures else result


def _ids(values):
    if isinstance(values, str):
        values = [part.strip() for part in values.split(',') if part.strip()]
    if not isinstance(values, list) or len(values) > 15 or any(not isinstance(p,str) or not 1 <= len(p) <= 180 for p in values):
        raise CombiError('INVALID_SELECTION', 'Revisa los identificadores de las selecciones.')
    if len(set(values)) != len(values):
        raise CombiError('DUPLICATE_PICK', 'Una selección no puede aparecer dos veces.')
    return values


def _build(conn, user, values, now):
    if not user['id']:
        raise CombiError('AUTH_REQUIRED', 'Inicia sesión para crear un borrador privado.', 401)
    cap = capabilities(user)
    if not cap['can_build']:
        # Check the persisted plan before resolving submitted identifiers. Apart
        # from avoiding needless reads, this gives the client the correct locked
        # feature state instead of making an entitled selection look unavailable.
        raise CombiError('PLAN_REQUIRED', 'Combinadas básicas disponibles desde PRO.', 403)
    if values.get('mode') == 'suggest' and not cap['can_suggest']:
        raise CombiError('PLAN_REQUIRED', 'La propuesta automática pertenece a ELITE.', 403)
    ids = _ids(values.get('pick_ids') or values.get('picks') or [])
    if values.get('mode') == 'suggest':
        raw_count = str(values.get('count', values.get('limit','3')))
        if not re.fullmatch(r'\d{1,2}', raw_count):
            raise CombiError('INVALID_OPTIONS', 'Número de selecciones no válido.')
        legs = suggest(candidates(conn,user,now,bind_fixtures=True), int(raw_count), user=user,
                       risk=text(values.get('risk') or 'conservador'),
                       date=text(values.get('date'),10), bookmaker=text(values.get('bookmaker'),120))
    else:
        pool = {p['id']:p for p in candidates(conn,user,now,ids,bind_fixtures=True)}
        if any(pid not in pool for pid in ids):
            raise CombiError('SELECTION_UNAVAILABLE', 'Alguna selección no está disponible para tu cuenta.', 409)
        legs = [pool[pid] for pid in ids]
    return preview(legs, values.get('stake', '0.10'), user=user, now=now)


def _saved(conn, user, limit=20):
    if not user['id'] or not _table(conn, 'client_combi_drafts'):
        return []
    output = []
    for row in conn.execute('SELECT id,payload_json,created_at FROM client_combi_drafts WHERE user_id=? ORDER BY created_at DESC,id DESC LIMIT ?', (user['id'],limit)):
        payload = _json(row['payload_json'])
        allowed = all(visible_pick(p,capabilities(user)['plan']) for p in payload.get('legs') or [])
        output.append({'id':row['id'], 'created_at':row['created_at'], 'payload':payload if allowed else {},
                       'locked':not allowed, 'requires_revalidation':True})
    return output


def read_center(path, user_id='', *, now=None, catalogue_filters=None, selected=None):
    now = clock(now) or datetime.now(timezone.utc)
    with connection(path) as conn:
        user = actor(conn,user_id,now)
        pool = candidates(conn,user,now)
        extra = {}
        if catalogue_filters is not None:
            from engines.combi_match_catalogue import read_catalogue
            extra['catalogue'] = read_catalogue(conn,user,filters=catalogue_filters,now=now)
            if selected:
                current = {p['id'] for p in pool}
                pool.extend(p for p in candidates(conn,user,now,selected) if p['id'] not in current)
        provider = _provider_service(conn,user,now,filters=catalogue_filters)
        return {**extra, 'contract':CONTRACT, 'capabilities':capabilities(user), 'signed_in':bool(user['id']),
                'candidates':[p for p in pool if p['eligible']], 'blocked':[p for p in pool if not p['eligible']],
                'saved':_saved(conn,user), 'sample_limit':200, 'as_of':now.isoformat(), 'external_calls':0,
                **provider}


def _only_expired_originals(rows, historical, now):
    """Any uncertainty or potentially current price vetoes changing the window."""
    from engines.v935_launch_trust_engine import get_odds_freshness
    found = set()
    for row in rows:
        mid = row.get('match_id')
        if mid not in historical:
            continue
        if row.get('source') != 'API-Football':
            return False
        raw = _json(row.get('payload_json'))
        stamp, scope = _quote_stamp(row, key(row.get('bookmaker')), raw=raw)
        observed = clock(stamp)
        received = clock(row.get('created_at'))
        if (scope != 'PROVIDER_QUOTE_TIME' or observed is None or received is None
                or not observed <= received <= now):
            return False
        prices = raw.get('prices')
        price = prices.get('1X') if isinstance(prices, dict) else row.get('home_price')
        if get_odds_freshness(observed, now, source=row['source'], odds=price)['status'] != 'STALE':
            return False
        found.add(mid)
    return found == historical


def _front_page_receipts(conn, now):
    """Keep the six newest and every original subject with indexed history.

    Only replace unquoted slots. An existing price must be demonstrably stale
    before adding other leagues. The normal assessment still owns eligibility.
    """
    from engines.api_football_prediction_engine import TABLE, RECEIPT_TTL
    from engines.client_competition_order import competition_display_rank_sql
    if not conn.in_transaction or not _table(conn, TABLE):
        return None
    # The optional hint needs a complete, binary match lookup on this table.
    # A same-named index elsewhere or a partial predicate cannot serve it.
    if not any(len(item) >= 5 and item[1] == 'idx_odds_snapshots_match' and item[4] == 0
               for item in conn.execute('PRAGMA index_list(odds_snapshots)')):
        return None
    index = conn.execute('PRAGMA index_xinfo(idx_odds_snapshots_match)').fetchone()
    if not index or len(index) < 6 or index[2] != 'match_id' or index[4] != 'BINARY' or index[5] != 1:
        return None
    columns = {r[1] for r in conn.execute('PRAGMA table_info(matches)')}
    rank = competition_display_rank_sql(conn, columns, name='ns_offer_competition_rank')
    # Preserve the reader's actual cutoff even for tied timestamps. A plan
    # change between the two bounded projections must never evict a prior offer.
    order = " FROM "+TABLE+" WHERE status='AVAILABLE' ORDER BY received_at DESC"
    original = [row[0] for row in conn.execute('SELECT rowid'+order+' LIMIT 12')]
    if len(original) < 12:
        return None
    rows = conn.execute("""
        SELECT r.rid,r.mid,r.stamp,
          CASE WHEN typeof(m.kickoff_iso)='text' AND length(CAST(m.kickoff_iso AS BLOB))<=64
               THEN m.kickoff_iso END AS kickoff,
          EXISTS(SELECT 1 FROM odds_snapshots AS os INDEXED BY idx_odds_snapshots_match
                 WHERE os.match_id=r.mid) AS has_history,
          """+rank+""" AS league_rank
        FROM (SELECT rowid AS rid,
            CASE WHEN typeof(match_id)='text' AND length(CAST(match_id AS BLOB))<=27 THEN match_id END AS mid,
            CASE WHEN typeof(received_at)='text' AND length(CAST(received_at AS BLOB))<=64 THEN received_at END AS stamp
            """+order+""" LIMIT 60) r
        LEFT JOIN matches m ON m.id=r.mid
        ORDER BY r.stamp DESC,r.rid ASC""").fetchall()
    head = rows[:12]
    if (len(rows) <= 12 or [row['rid'] for row in head] != original
            or any(not row['mid'] or not row['stamp'] for row in rows)):
        return None
    candidates = []
    for row in rows[12:]:
        if not row['has_history'] or row['league_rank'] >= 95:
            continue
        received, kickoff = clock(row['stamp']), clock(row['kickoff'])
        if (received and 0 <= (now-received).total_seconds() < RECEIPT_TTL.total_seconds()
                and kickoff and 0 < (kickoff-now).total_seconds() <= 3*86400):
            candidates.append((row['league_rank'], kickoff, row['rid']))
    by_id = {row['rid']:row for row in rows}
    historical = {row['mid'] for row in head if row['has_history']}
    slots = sorted((i for i in range(6,12) if not head[i]['has_history']),
                   key=lambda i:(head[i]['league_rank'], i), reverse=True)
    seen = set()
    for priority, _, rid in sorted(candidates):
        if not slots or priority >= head[slots[0]]['league_rank']:
            break
        row = by_id[rid]
        if row['mid'] not in seen and row['mid'] not in historical:
            head[slots.pop(0)] = row
            seen.add(row['mid'])
    if not seen:
        return None
    observations = None
    if historical:
        # The union fits the same 12 subjects because only empty slots moved.
        # Read the canonical bounded cohort once in this transaction. Never
        # replace an existing offer if the combined cohort exceeds that budget.
        from engines.combi_match_catalogue import _odds
        observations, truncated = _odds(conn, sorted(historical | seen), _max_transfer_bytes=2000000)
        if truncated:
            return None
        if not _only_expired_originals(observations, historical, now):
            return None, observations
    return tuple(row['rid'] for row in head), observations


def _filtered_prediction_rows(conn, *, day, q, league):
    """Filter bounded native metadata, never forecast bodies or native proofs."""
    from engines.api_football_prediction_engine import TABLE, MAX_ROWS
    if not _table(conn, TABLE):
        return ()
    fields = list(('home_team', 'away_team', 'competition_name', 'league_name', 'country') if q
                  else ('competition_name', 'league_name') if league else ())
    if day:
        fields.append('kickoff_iso')
    # Native presentation fields are small. A malformed/wide value is unknown,
    # not proof of no matching forecast. Do not fetch raw_json or receipt bodies.
    columns = ['r.rowid AS receipt_row']
    for field in fields:
        bound = 64 if field == 'kickoff_iso' else 960
        columns.append("CASE WHEN m."+field+" IS NULL THEN '' WHEN typeof(m."+field+
                       ") IN ('text','integer','real') AND length(CAST(m."+field+
                       " AS BLOB))<="+str(bound)+" THEN CAST(m."+field+" AS TEXT) END AS "+field)
    rows = conn.execute('SELECT '+','.join(columns)+' FROM '+TABLE+' r '
        'LEFT JOIN matches m ON m.id=r.match_id WHERE r.status=\'AVAILABLE\' '
        'ORDER BY r.received_at DESC LIMIT ?', (MAX_ROWS+1,))
    selected = []
    for index, row in enumerate(rows):
        # The existing cache capacity bounds metadata work too. Legacy overflow
        # cannot silently turn a partial scan into an empty or complete result.
        if index == MAX_ROWS:
            raise ValueError('Forecast metadata capacity is unconfirmed')
        if len(selected) == 12:
            continue
        if any(row[field] is None for field in fields):
            raise ValueError('Forecast filter metadata is incomplete')
        if day:
            from zoneinfo import ZoneInfo
            kickoff = clock(row['kickoff_iso'])
            if not kickoff or kickoff.astimezone(ZoneInfo('Europe/Madrid')).date().isoformat() != day:
                continue
        if q and q not in key(' '.join(str(row[field] or '') for field in
                ('home_team','away_team','competition_name','league_name','country'))):
            continue
        if league and league != key(row['competition_name'] or row['league_name']):
            continue
        selected.append(row['receipt_row'])
    return tuple(selected)


def _provider_service(conn, user, now, *, filters=None):
    """One read snapshot; existing forecast, quote, identity and draft policies."""
    empty={'provider_predictions':[],'provider_opportunities':[],'provider_proposals':[],
           'provider_read_state':'NOT_AVAILABLE','as_of':now.isoformat(),'external_calls':0,
           'provider_capabilities':capabilities(user),'provider_signed_in':bool(user.get('id'))}
    cap=capabilities(user)
    if not user.get('id') or not cap['can_build']:
        return {**empty,'provider_read_state':'LOCKED'}
    from engines.api_football_prediction_engine import _read_predictions_from_connection, native_match
    from engines.combi_match_catalogue import provider_opportunities
    filters=filters if isinstance(filters,dict) else {}
    day=text(filters.get('day'),10)
    q=key(text(filters.get('q'),100));league=key(text(filters.get('league'),160))
    if not day and filters.get('date_mode')=='today':
        from zoneinfo import ZoneInfo
        day=now.astimezone(ZoneInfo('Europe/Madrid')).date().isoformat()
    if day:
        try:datetime.strptime(day,'%Y-%m-%d')
        except ValueError:raise CombiError('INVALID_DATE','Selecciona una fecha válida.') from None
    empty.update(provider_day=day,
        provider_date_mode='explicit' if filters.get('day') else 'today' if filters.get('date_mode')=='today' else 'upcoming',
        provider_query=text(filters.get('q'),100),provider_league=text(filters.get('league'),160))
    def scoped_native(db,match_id,at):
        row=db.execute('SELECT * FROM matches WHERE id=?',(match_id,)).fetchone()
        if row is None:return None
        row=dict(row);subject=native_match(row,at)
        if not subject:return None
        if day:
            from zoneinfo import ZoneInfo
            if clock(subject['kickoff']).astimezone(ZoneInfo('Europe/Madrid')).date().isoformat()!=day:return None
        if q and q not in key(' '.join(str(row.get(k) or '') for k in ('home_team','away_team','competition_name','league_name','country'))):return None
        if league and league!=key(row.get('competition_name') or row.get('league_name')):return None
        return subject
    owned_transaction=conn.in_transaction
    try:
        window = {}
        observations = None
        if day or q or league:
            window['_receipt_rows'] = _filtered_prediction_rows(conn, day=day, q=q, league=league)
        elif owned_transaction:
            front = _front_page_receipts(conn, now)
            if not conn.in_transaction:
                raise sqlite3.OperationalError('Lost forecast read snapshot')
            if front is not None:
                receipt_ids, observations = front
                if receipt_ids is not None:
                    window['_receipt_rows'] = receipt_ids
        forecasts=_read_predictions_from_connection(conn,now=now,limit=12,
            native_reader=scoped_native,_composition_window=True, **window)
    except (sqlite3.Error,ValueError,TypeError,KeyError,AttributeError,RecursionError):
        if owned_transaction and not conn.in_transaction:raise
        return {**empty,'provider_read_state':'READ_UNAVAILABLE'}
    try:
        opportunities,truncated=provider_opportunities(conn,user,forecasts,now,day=day,
            _composition_window=True, _observations=observations)
        flat=[leg for item in opportunities for leg in item['quotes']]
        bound=_bind_fixture_identity(conn,flat) if flat else []
    except (CombiError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError,RecursionError):
        if owned_transaction and not conn.in_transaction:raise
        forecasts=forecasts[:6]
        return {**empty,'provider_predictions':forecasts,'provider_read_state':'READ_UNAVAILABLE',
            'provider_opportunities':[{'forecast':f,'quotes':[],'state':'READ_UNAVAILABLE',
                'match_url':'/match/'+f['match_id'],
                'catalogue_url':'/combinadas?match_id='+f['match_id']} for f in forecasts]}
    # Current proof is operation-local. Keep it through ordering, then strip it
    # from every public leg; submitted IDs are verified again by normal preview.
    bound=[leg for leg in bound if leg.get('_verified_fixture_key')]
    by_id={leg['id']:leg for leg in bound}
    from engines.combi_refresh_contract import evidence, valid_until
    from urllib.parse import urlencode
    for item in opportunities:
        item['quotes']=[{k:v for k,v in by_id[leg['id']].items()
                        if k not in {'_verified_fixture_key','_verified_fixture_basis'}}
                       for leg in item['quotes'] if leg['id'] in by_id]
        for leg in item['quotes']:
            leg['valid_until']=valid_until(leg)
            leg['handoff_url']='/combinadas?'+urlencode({'pick':leg['id'],'evidence':evidence(leg)})
        if not item['quotes'] and item['state']=='CURRENT_QUOTE':item['state']='NO_CURRENT_QUOTE'
    # Quote eligibility alone is insufficient: use only the legs that survived
    # the current operation's fixture-identity binding above. Keep informative
    # receipts too, and preserve receipt recency within each usefulness group.
    receipt_order={f['match_id']:index for index,f in enumerate(forecasts)}
    audience_rank={item['forecast']['match_id']:item.pop('_audience_rank',95) for item in opportunities}
    visible=sorted(opportunities,key=lambda item:(not bool(item['quotes']),
        audience_rank[item['forecast']['match_id']],
        receipt_order[item['forecast']['match_id']]))[:6]
    visible_ids={item['forecast']['match_id'] for item in visible}
    forecasts=sorted((item['forecast'] for item in visible),key=lambda f:receipt_order[f['match_id']])
    opportunities=[item for item in opportunities if item['forecast']['match_id'] in visible_ids]
    opportunities.sort(key=lambda item:(not bool(item['quotes']),audience_rank[item['forecast']['match_id']]))
    bound=[leg for leg in bound if leg['match_id'] in visible_ids]
    proposals=[]
    if cap['can_suggest']:
        count_limit=min(6,cap['max_legs'],len(opportunities))
        for count in range(2,count_limit+1):
            try:legs=suggest(bound,count,user=user,risk='equilibrado',date=day,
                             _priority_for=lambda leg:audience_rank.get(leg['match_id'],95))
            except CombiError as exc:
                if exc.code=='INSUFFICIENT_EVIDENCE':continue
                raise
            public=[{k:v for k,v in leg.items() if k not in {'_verified_fixture_key','_verified_fixture_basis'}} for leg in legs]
            receipts={f['match_id']:f for f in forecasts}
            basis=[[leg['id'],leg['quote_id'],leg['observed_at'],leg['odds'],receipts[leg['match_id']]] for leg in public]
            digest=hashlib.sha256(json.dumps(basis,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            proposals.append({'id':digest,'legs':public,'bookmaker':public[0]['bookmaker'],
                'criterion':'Prioridad deportiva y fecha · '+str(count)+' encuentros con cuota vigente',
                'forecast_match_ids':[leg['match_id'] for leg in public],
                'valid_until':min(valid_until(leg) for leg in public),
                'handoff_url':'/combinadas?'+urlencode({'proposal':digest,'day':day,
                    'date_mode':'today' if filters.get('date_mode')=='today' and not filters.get('day') else 'upcoming',
                    'q':text(filters.get('q'),100),'league':text(filters.get('league'),160)})})
    return {**empty,'provider_predictions':forecasts,'provider_opportunities':opportunities,
            'provider_proposals':proposals,'provider_read_state':'READ_LIMIT' if truncated else 'OBSERVED',
            'provider_day':day,'provider_date_mode':'explicit' if filters.get('day') else 'today' if filters.get('date_mode')=='today' else 'upcoming',
            'provider_query':text(filters.get('q'),100),'provider_league':text(filters.get('league'),160)}


def read_provider_service(path, user_id='', *, now=None, filters=None):
    now=clock(now) or datetime.now(timezone.utc)
    with connection(path) as conn:
        return _provider_service(conn,actor(conn,user_id,now),now,filters=filters)


def make_preview(path, user_id, values, *, now=None):
    now = clock(now) or datetime.now(timezone.utc)
    with connection(path) as conn:
        return _build(conn,actor(conn,user_id,now),values,now)


def save_draft(path, user_id, values, *, now=None):
    now = clock(now) or datetime.now(timezone.utc)
    request_id = str(values.get('request_id') or '')
    revision = str(values.get('revision') or '')
    if not re.fullmatch('[a-f0-9]{32}', request_id) or not re.fullmatch('[a-f0-9]{64}', revision):
        raise CombiError('PREVIEW_REQUIRED', 'Revisa una vista previa antes de guardar.', 409)
    with connection(path,write=True) as conn:
        user = actor(conn,user_id,now)
        if not user['id']:
            raise CombiError('AUTH_REQUIRED','Inicia sesión.',401)
        if _table(conn,'client_combi_drafts'):
            old = conn.execute('SELECT id,revision,payload_json FROM client_combi_drafts WHERE user_id=? AND request_id=?', (user['id'],request_id)).fetchone()
            if old:
                saved = _json(old['payload_json'])
                requested_ids = _ids(values.get('pick_ids') or values.get('picks') or [])
                same_request = requested_ids == [p['id'] for p in saved.get('legs',[])] and decimal(values.get('stake','0.10'),money=True) == decimal(saved.get('stake'),money=True)
                if old['revision'] != revision or not same_request:
                    raise CombiError('REQUEST_CONFLICT','La operación ya se utilizó para otro borrador.',409)
                return {'id':old['id'],'replayed':True,'not_a_bet':True}
        result = _build(conn,user,values,now)
        if result['revision'] != revision:
            raise CombiError('QUOTE_CHANGED','Las cuotas o el contexto han cambiado. Genera y revisa otra vista previa.',409)
        conn.execute('''CREATE TABLE IF NOT EXISTS client_combi_drafts(
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_id TEXT NOT NULL,
            revision TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(user_id,request_id))''')
        count = conn.execute('SELECT COUNT(*) FROM client_combi_drafts WHERE user_id=?',(user['id'],)).fetchone()[0]
        if count >= 100:
            raise CombiError('DRAFT_LIMIT','Has alcanzado 100 borradores. No se eliminan los anteriores automáticamente.',409)
        draft_id = uuid.uuid4().hex
        conn.execute('INSERT INTO client_combi_drafts VALUES (?,?,?,?,?,?)',
            (draft_id,user['id'],request_id,revision,json.dumps(result,ensure_ascii=False),now.isoformat()))
        return {'id':draft_id,'replayed':False,'not_a_bet':True}


def _recent_form(conn, match, now):
    result = {}
    cutoff = min(now, match_kickoff_madrid(match) or now)
    for side in ('home','away'):
        name = text(match.get(side+'_team'))
        related = [dict(row) for row in conn.execute(
            'SELECT * FROM matches WHERE home_team=? OR away_team=? ORDER BY match_date DESC,id LIMIT 300',
            (name,name))] if 'match_date' in match else [dict(row) for row in conn.execute(
            'SELECT * FROM matches WHERE home_team=? OR away_team=? LIMIT 300', (name,name))]
        related = [row for row in related if str(row.get('id')) != str(match.get('id'))
                   and key(row.get('source')) == key(match.get('source'))
                   and (not match.get('season') or row.get('season') == match.get('season'))
                   and (match_kickoff_madrid(row) is not None and match_kickoff_madrid(row) < cutoff)]
        evidence = build_team_result_evidence(related, name)
        recent = evidence['items'][:5]
        result[side] = {'team':name,'sample_size':len(recent),
                       'wins':sum(item['outcome']=='Victoria' for item in recent),
                       'draws':sum(item['outcome']=='Empate' for item in recent),
                       'losses':sum(item['outcome']=='Derrota' for item in recent),
                       'goals_for':sum(item['goals_for'] for item in recent),
                       'goals_against':sum(item['goals_against'] for item in recent),
                       'items':[{'label':text(item['match'].get('home_team'))+' vs '+text(item['match'].get('away_team')),
                                 'score':str(item['home_score'])+'–'+str(item['away_score']),
                                 'outcome':item['outcome'],'href':item['href']} for item in recent],
                       'season_complete':False,'source':text(match.get('source')),
                       'scope':'Lectura actual de resultados anteriores al inicio; no reconstrucción de lo sabido entonces.'}
    return result


def read_advice(path, user_id='', *, pick_id='', match_id='', now=None):
    now = clock(now) or datetime.now(timezone.utc)
    with connection(path) as conn:
        user = actor(conn,user_id,now)
        if pick_id:
            pool = candidates(conn,user,now,[text(pick_id,180)])
            if not pool:
                raise CombiError('SELECTION_UNAVAILABLE','Selección no disponible para tu cuenta.',404)
            pick = pool[0]
            match_id = pick['match_id']
        else:
            pick = None
        if not _table(conn,'matches'):
            raise CombiError('MATCH_UNAVAILABLE','Partido no disponible.',404)
        row = conn.execute('SELECT * FROM matches WHERE id=?', (text(match_id,180),)).fetchone()
        if not row:
            raise CombiError('MATCH_UNAVAILABLE','Partido no disponible.',404)
        match = dict(row)
        truth = match_status_truth(match,now=now)
        return {'contract':CONTRACT, 'mode':'EVIDENCE_RULES_NO_GENERATIVE_MODEL',
                'match_id':str(match['id']), 'match':text(match.get('home_team'))+' vs '+text(match.get('away_team')),
                'source':text(match.get('source')), 'status':truth.get('lifecycle'),
                'observed_at':text(match.get('last_synced_at')), 'pick':pick,
                'advice':('Puede revisarse como selección 1X2 con cuota reciente; eso no demuestra ventaja ni garantiza el resultado.'
                          if pick and pick['eligible'] else 'Esperar o no apostar también es una decisión: faltan condiciones para construir una combinada con esta evidencia.'),
                'checklist':['Revisar bajas y alineaciones confirmadas en la ficha; no se dan por conocidas.',
                             'Distinguir resultados registrados de una temporada completa.',
                             'Comparar cuota, contexto y condiciones de liquidación; no perseguir pérdidas.'],
                'team_form':_recent_form(conn,match,now), 'probability':None, 'external_calls':0}
