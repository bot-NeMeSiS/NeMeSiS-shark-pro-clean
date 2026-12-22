"""Read-only forthcoming fixtures and 1X2 choices, independent of editorial picks.

Uses the existing quote, lifecycle, entitlement and draft evaluator. No provider
calls, migrations, synthetic pick rows, price claims or changes to stored matches.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import quote

from engines.combi_advisor_engine import (
    CombiError, assess_market_choice, capabilities, clock, key, text, market_family,
)
from engines.market_forecast_engine import normalized_market_probabilities
from engines.picks_quality_engine import competition_priority
from engines.client_competition_order import competition_display_rank, competition_display_rank_sql
from engines.spanish_localization_engine import spanish_country_name
from engines.v935_launch_trust_engine import match_kickoff_madrid, match_status_truth
from engines.fixture_snapshot_read_model import prepare_fixture_snapshot
from engines.data_vault_engine import read_competition_references_from_connection

PREFIX = 'market:'
SCAN_LIMIT = 2000
PAGE_SIZE = 24


def is_market_id(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def _anchor(row):
    fields = ['id','match_id','bookmaker','market','home_team','away_team','source']
    return hashlib.sha256(json.dumps([str(row.get(f) or '') for f in fields],
                                    ensure_ascii=False).encode()).hexdigest()[:20]


def choice_id(row, selection):
    sid = str(row.get('id') or '')
    if not sid or len(sid) > 140 or selection not in ({'1X','X2','12'} if market_family(row.get('market'))=='double_chance' else {'1','X','2'}):
        return ''
    return PREFIX + sid + ':' + selection + ':' + _anchor(row)


def _odds(conn, mids, *, _max_transfer_bytes=None):
    from engines import client_combi_store as store
    if not mids or not store._table(conn, 'odds_snapshots'):
        return [], False
    if _max_transfer_bytes is not None:
        # New small forecast surfaces use the same quote authority, but must not
        # transfer an arbitrarily wide history. The caller owns a read snapshot;
        # this guard and the existing fetch below see the same revisions.
        columns = [r[1] for r in conn.execute('PRAGMA table_info(odds_snapshots)')]
        sizes = '+'.join('COALESCE(length(CAST("'+c.replace('"','""')+'" AS BLOB)),0)' for c in columns)
        total, count = 0, 0
        for offset in range(0,len(mids),400):
            chunk=mids[offset:offset+400]
            for row in conn.execute('SELECT '+sizes+' FROM odds_snapshots WHERE match_id IN ('+
                    ','.join('?' for _ in chunk)+') ORDER BY created_at DESC,id DESC LIMIT ?',
                    [*chunk,4001-count]):
                total+=row[0];count+=1
                if total>_max_transfer_bytes or count>4000:
                    return [], True
    # Keep the lookup batched and below SQLite's variable limit. A visible card
    # may represent several provider records for the same canonical fixture.
    rows = []
    for offset in range(0, len(mids), 400):
        chunk = mids[offset:offset + 400]
        args = ','.join('?' for _ in chunk)
        remaining = 4001 - len(rows)
        batch = [dict(r) for r in conn.execute(
            'SELECT * FROM odds_snapshots WHERE match_id IN ('+args+') ORDER BY created_at DESC,id DESC LIMIT ?',
            [*chunk, remaining])]
        rows.extend(batch)
        if len(rows) > 4000:
            return rows[:4000], True
    rows.sort(key=lambda row: (_quote_clock(row), str(row.get('id') or '')), reverse=True)
    return rows, False


def provider_opportunities(conn, user, forecasts, now, *, day='', _composition_window=False, _observations=None):
    """Compose existing native receipts with existing assessed market choices.

    A receipt is never an editorial pick. Quotes keep their own source, original
    clock and immutable market ID, and the normal preview/save gates reread them.
    """
    from engines import client_combi_store as store
    bound = 12 if _composition_window is True else 6
    forecasts=list({f['match_id']:f for f in reversed(forecasts[:bound])}.values())
    forecasts.sort(key=lambda f:(f['kickoff'],f['fixture_id']))
    if day:
        forecasts=[f for f in forecasts if clock(f['kickoff']).astimezone(ZoneInfo('Europe/Madrid')).date().isoformat()==day]
    mids=[f['match_id'] for f in forecasts]
    if not mids:
        return [], False
    if _observations is None:
        observations,truncated=_odds(conn,mids,_max_transfer_bytes=2000000)
    else:
        # Only the current transaction's bounded lookup, intersected with the
        # native subjects that passed receipt, identity and visibility checks.
        observations = [row for row in _observations if row.get('match_id') in mids]
        truncated = False
    matches={str(r['id']):dict(r) for r in conn.execute('SELECT * FROM matches WHERE id IN ('+
        ','.join('?' for _ in mids)+')',mids)}
    opportunities=[]
    for forecast in forecasts:
        match=matches.get(forecast['match_id']);anchors={};quotes=[]
        if match and not truncated:
            for row in observations:
                if (str(row.get('match_id'))!=forecast['match_id']
                        or market_family(row.get('market'))!=market_family(forecast.get('market'))
                        or any(key(row.get(s+'_team'))!=key(match.get(s+'_team')) for s in ('home','away'))):
                    continue
                book=key(row.get('bookmaker'))
                if book and (book not in anchors or _quote_clock(row)>_quote_clock(anchors[book])):
                    anchors[book]=row
            for book,anchor in sorted(anchors.items()):
                choices,_=_assess_market_group(anchor,match,observations,user,now)
                leg=next((x for x in choices if x['selection']==forecast.get('selection')),None)
                if not leg or not leg['eligible'] or leg.get('quote_clock_scope')!='PROVIDER_QUOTE_TIME':
                    continue
                current=next((r for r in observations if str(r.get('id'))==str(leg.get('quote_id'))),None)
                # Do not discard an adverse revision before the normal cohort
                # evaluator. Reject a mismatched effective native receipt here;
                # never fall back to an older positive quote.
                native_source=re.sub(r'[^a-z0-9]+','_',str((current or {}).get('source') or '').casefold()).strip('_')
                if (current and native_source in {'api_football','api_football_odds','api_sports','api_football_live','api_sports_api_football'}
                        and str(current.get('external_id'))!=forecast['fixture_id']):
                    continue
                quotes.append(leg)
        opportunities.append({'forecast':forecast,'quotes':quotes[:12],
            'competition':text((match or {}).get('competition_name') or (match or {}).get('league_name')),
            'country':text(next(((match or {}).get(field) for field in
                ('country','league_country','competition_country','calendar_country','safe_country')
                if text((match or {}).get(field))),'')),
            '_audience_rank':competition_display_rank(match or {}),
            'books_truncated':len(quotes)>12,'state':'READ_LIMIT' if truncated else 'CURRENT_QUOTE' if quotes else 'NO_CURRENT_QUOTE',
            'match_url':'/match/'+quote(forecast['match_id'],safe=''),
            'catalogue_url':'/combinadas?match_id='+quote(forecast['match_id'],safe='')})
    return opportunities,truncated


def _fixture_record_score(item):
    match, _kickoff, _competition, rank = item
    useful_fields = (
        'external_id', 'competition_id', 'league_id', 'home_team_id', 'away_team_id',
        'home_logo', 'away_logo', 'venue_name', 'stadium', 'referee', 'season',
        'round', 'round_name', 'status',
    )
    source = key(match.get('source'))
    provider_preference = 2 if 'api football' in source or 'api-sports' in source else 1 if 'sportsdb' in source else 0
    return (
        sum(bool(text(match.get(field))) for field in useful_fields),
        provider_preference,
        rank,
        str(match.get('id') or ''),
    )


def _group_fixtures(items, *, read_competitions):
    """Select verified fixtures after eligibility filters, retaining every member.

    The context reader runs once for the complete filtered cohort. Members stay
    attached to their original match dictionary so each saved quote is assessed
    against the provider row that owns its match_id. Unknown and conflicting
    competition references remain separate groups.
    """
    by_object = {id(item[0]): item for item in items}
    snapshot = prepare_fixture_snapshot(
        {'catalogue': [item[0] for item in items]},
        read_competitions,
        kickoff_for=match_kickoff_madrid,
    )
    selected = snapshot.select(
        'catalogue',
        rank_for=lambda row: _fixture_record_score(by_object[id(row)]),
    )
    primary_by_object = {id(row): row for row in selected.rows}
    output = []
    for rows in selected.groups:
        primary = next(row for row in rows if id(row) in primary_by_object)
        output.append({
            'primary': by_object[id(primary)],
            'members': [by_object[id(row)] for row in rows],
            'identity_states': tuple(snapshot.context_for(row).state for row in rows),
            'identity_confirmed': all(snapshot.context_for(row).state == 'RESOLVED' for row in rows),
        })
    return output


def _quote_clock(row):
    value = clock(row.get('created_at'))
    return value.timestamp() if value else 0.0


def _market_quote(choice, match, observations):
    from engines import client_combi_store as store
    # Editorial and market choices share the same latest-cohort closure veto.
    return store._quote(choice, match, observations)


def _market_reading(choices, user):
    """A PRO/ELITE market reference only when one fresh quote supports all 1X2 sides."""
    base = {
        'available': False,
        'state': 'UNAVAILABLE',
        'probabilities': {},
        'source': '',
        'bookmaker': '',
        'observed_at': '',
        'message': 'No hay una lectura 1X2 completa y verificable para este partido.',
        'method': '',
        'disclaimer': 'No es una probabilidad calibrada por SHARK ni una promesa de resultado.',
    }
    if not capabilities(user)['can_build']:
        return {**base, 'state': 'PLAN_LOCKED',
                'message': 'La referencia de mercado está disponible en PRO y ELITE.'}
    by_selection = {str(choice.get('selection') or ''): choice for choice in choices}
    if len(choices) != 3 or set(by_selection) != {'1', 'X', '2'}:
        return {**base, 'state': 'INCOMPLETE_MARKET',
                'message': 'No mostramos porcentajes porque falta alguna de las tres opciones 1/X/2.'}
    legs = [by_selection[value] for value in ('1', 'X', '2')]
    if not all(leg.get('eligible') for leg in legs):
        return {**base, 'state': 'QUOTE_NOT_CURRENT',
                'message': 'No mostramos porcentajes porque alguna opción no supera las comprobaciones de vigencia, partido próximo y procedencia.'}
    if any(str(leg.get('quote_clock_scope') or '') != 'PROVIDER_QUOTE_TIME' for leg in legs):
        return {**base, 'state': 'PROVIDER_TIME_UNVERIFIED',
                'message': 'No mostramos porcentajes: falta la hora original confirmada por la fuente de cuotas.'}
    if any(str(leg.get('odds_source') or '').casefold() not in {
            'the odds api', 'api-football', 'api football', 'api_football'} for leg in legs):
        return {**base, 'state': 'UNVERIFIED_SOURCE',
                'message': 'No mostramos porcentajes porque la procedencia de las cuotas no está confirmada.'}
    signatures = {
        (str(leg.get('quote_id') or ''), str(leg.get('observed_at') or ''),
         key(leg.get('bookmaker')), str(leg.get('odds_source') or '').casefold())
        for leg in legs
    }
    if len(signatures) != 1 or not next(iter(signatures))[0]:
        return {**base, 'state': 'INCONSISTENT_QUOTES',
                'message': 'No se calcula la lectura: las tres opciones no comparten la misma revisión de cuotas.'}
    probabilities = normalized_market_probabilities({
        'home': by_selection['1'].get('odds'),
        'draw': by_selection['X'].get('odds'),
        'away': by_selection['2'].get('odds'),
    })
    if probabilities is None:
        return {**base, 'state': 'INVALID_QUOTES',
                'message': 'No mostramos porcentajes porque alguna cuota decimal no es válida.'}
    first = legs[0]
    return {
        **base,
        'available': True,
        'state': 'CURRENT',
        'probabilities': probabilities['probabilities'],
        'favorite_key': probabilities['favorite_key'],
        'source': text(first.get('odds_source')),
        'bookmaker': text(first.get('bookmaker')),
        'observed_at': text(first.get('observed_at'), 80),
        'message': 'Lectura implícita calculada desde las tres cuotas 1X2 actuales de una misma revisión.',
        'method': '1/cuota, normalizado entre local, empate y visitante.',
    }


def _assess_market_group(anchor, match, observations, user, now):
    choices = []
    family=market_family(anchor.get('market'))
    for selection in (('1X','X2','12') if family=='double_chance' else ('1','X','2')):
        ident = choice_id(anchor, selection)
        if not ident:
            continue
        choice = {'id': ident, 'match_id': str(match['id']), 'market': family,
                  'selection': selection, 'bookmaker': anchor.get('bookmaker'),
                  'membership_required': 'PRO'}
        price = _market_quote(choice, match, observations)
        choices.append(assess_market_choice(choice, match, price, user, now=now))
    reading = (_market_reading(choices,user) if family=='1x2' else {'available':False,'state':'OVERLAPPING_OUTCOMES','probabilities':{},'message':'Doble oportunidad: las opciones se solapan; no se normalizan como tres resultados 1X2.'})
    if reading['available']:
        probability_key = {'1': 'home', 'X': 'draw', '2': 'away'}
        for leg in choices:
            leg['market_implied_probability_pct'] = reading['probabilities'][probability_key[leg['selection']]]
    return choices, reading


def resolve_choices(conn, user, now, ids):
    """Re-read the immutable association before resolving the newest stored price."""
    from engines import client_combi_store as store
    if not ids or not store._table(conn, 'odds_snapshots') or not store._table(conn, 'matches'):
        return []
    parsed = {}
    for ident in ids:
        try:
            sid, selection, fingerprint = ident[len(PREFIX):].rsplit(':', 2)
        except ValueError:
            continue
        if selection in {'1','X','2','1X','X2','12'} and sid and len(ident) <= 180:
            parsed[ident] = (sid,selection,fingerprint)
    if not parsed:
        return []
    sids = sorted({p[0] for p in parsed.values()})
    rows = list(conn.execute('SELECT * FROM odds_snapshots WHERE id IN ('+','.join('?' for _ in sids)+')', sids))
    anchors = {}
    for row in rows:
        anchors.setdefault(str(row['id']), []).append(dict(row))
    mids = sorted({str(row['match_id']) for row in rows if row['match_id']})
    if not mids:
        return []
    matches = {str(r['id']):dict(r) for r in conn.execute(
        'SELECT * FROM matches WHERE id IN ('+','.join('?' for _ in mids)+')', mids)}
    observations, truncated = _odds(conn,mids)
    if truncated:
        raise CombiError('QUOTE_WINDOW_LIMIT', 'Hay demasiadas revisiones de cuotas para verificarlas en esta lectura.', 503)
    output = []
    evaluated = {}
    for ident,(sid,selection,fingerprint) in parsed.items():
        group = anchors.get(sid,[])
        if len(group) != 1 or _anchor(group[0]) != fingerprint:
            continue
        anchor = group[0]
        match = matches.get(str(anchor.get('match_id')))
        if not match or not market_family(anchor.get('market')):
            continue
        if any(key(anchor.get(side+'_team')) != key(match.get(side+'_team')) for side in ('home','away')):
            continue
        if sid not in evaluated:
            evaluated[sid] = _assess_market_group(anchor, match, observations, user, now)
        leg = next((item for item in evaluated[sid][0] if item['id'] == ident), None)
        if leg:
            output.append(leg)
    return output



def _catalogue_item(match, now, day, league):
    """The same admission rule before the SQL bound and before presentation."""
    sport = key(match.get('sport_key'))
    if not (sport.startswith('soccer') or sport in {'football', 'futbol'}) or not text(match.get('source')):
        return None
    if any(key(match.get(f)) in {'1', 'true', 'yes'} for f in ('is_fake', 'is_demo', 'simulated')):
        return None
    kickoff = match_kickoff_madrid(match)
    truth = match_status_truth(match, now=now)
    if not kickoff or kickoff <= now or truth['lifecycle'] != 'UPCOMING' or truth.get('status_conflict'):
        return None
    competition = text(match.get('competition_name') or match.get('league_name'))
    if day and kickoff.date().isoformat() != day:
        return None
    if league and key(competition) != key(league):
        return None
    return match, kickoff, competition, competition_priority(competition)

def _catalogue_order_sql(conn, columns):
    """Use the final display policy before the unchanged raw-observation bound.

    This is ordering only, not admission. Parse clocks with the same canonical
    helper, including optional schemas/timezones, rather than a legacy date label.
    """
    fields = tuple(field for field in (
        'kickoff_iso', 'commence_time', 'start_time', 'datetime', 'date_time',
        'match_date', 'date', 'kickoff_time', 'match_time', 'calendar_time', 'client_time_label',
    ) if field in columns)

    def kickoff_key(*values):
        value = match_kickoff_madrid(dict(zip(fields, values)))
        return value.astimezone(timezone.utc).isoformat(timespec='microseconds') if value else ''

    conn.create_function('ns_combi_catalogue_kickoff', len(fields), kickoff_key, deterministic=True)
    conn.create_function('ns_combi_catalogue_rank', 2,
                         lambda competition, league: competition_priority(text(competition or league)),
                         deterministic=True)
    competition = '"competition_name"' if 'competition_name' in columns else 'NULL'
    league = '"league_name"' if 'league_name' in columns else 'NULL'
    clocks = ','.join('"'+field+'"' for field in fields)
    audience = competition_display_rank_sql(conn,columns,name='ns_combi_audience_order')
    return (audience+',ns_combi_catalogue_rank('+competition+','+league+') DESC,'
            'ns_combi_catalogue_kickoff('+clocks+'),id')

def read_catalogue(conn, user, *, filters=None, selected=None, now=None):
    from engines import client_combi_store as store
    now = clock(now) or datetime.now(timezone.utc)
    filters = filters if isinstance(filters,dict) else {}
    q, day = text(filters.get('q'),100), text(filters.get('day'),10)
    date_mode = 'explicit' if day else ('today' if filters.get('date_mode') == 'today' else 'upcoming')
    if date_mode == 'today':
        day = now.astimezone(ZoneInfo('Europe/Madrid')).date().isoformat()
    league = text(filters.get('league'),160)
    try:
        page = max(1,min(int(filters.get('page') or 1),100))
    except (ValueError,TypeError):
        page = 1
    if day:
        try:
            datetime.strptime(day,'%Y-%m-%d')
        except ValueError:
            raise CombiError('INVALID_DATE','Selecciona una fecha válida.') from None
    result = {'state':'EMPTY','matches':[], 'total':0,'page':page,'pages':1,
              'q':q,'day':day,'date_mode':date_mode,'league':league,'leagues':[], 'truncated':False,
              'external_calls':0, 'scan_limit':SCAN_LIMIT, 'quote_truncated':False}
    result['identity_coverage'] = {
        'state': 'NOT_PREPARED', 'confirmed_fixture_groups': None,
        'unresolved_observations': None,
    }
    if not store._table(conn,'matches'):
        return result
    cols = {r[1] for r in conn.execute('PRAGMA table_info(matches)')}
    if not {'id','home_team','away_team'} <= cols:
        result['state']='SCHEMA_UNAVAILABLE'
        return result
    conn.create_function('ns_catalogue_fold',1,lambda v:key(v),deterministic=True)
    sql = 'SELECT * FROM matches WHERE 1=1'
    params = []
    if q:
        parts = ["COALESCE(\""+c+"\",'')" for c in ('home_team','away_team','competition_name','league_name') if c in cols]
        sql += " AND instr(ns_catalogue_fold("+"||' '||".join(parts)+'),?)>0'
        params.append(key(q))
    # Search and the existing forthcoming/date/league rules precede the same
    # safety bound. Terminal/demo/out-of-scope rows cannot consume its places.
    admission = store._admission_sql(conn, 'ns_combi_catalogue_admission', (
        ('matches', cols, store._ADMISSION_MATCH_FIELDS),
    ), lambda match: _catalogue_item(match, now, day, league) is not None)
    sql += ' AND '+store._terminal_status_sql('matches', cols)+' AND '+admission+'=1'
    target=text(filters.get('target'),180) if not q else ''
    order = _catalogue_order_sql(conn, cols)
    if target:
        order = 'CASE WHEN id=? THEN 0 ELSE 1 END,' + order
        params.append(target)
    sql += ' ORDER BY '+order+' LIMIT ?'
    params.append(SCAN_LIMIT+1)
    records = [dict(r) for r in conn.execute(sql,params)]
    result['truncated'] = len(records)>SCAN_LIMIT
    items = []
    for m in records[:SCAN_LIMIT]:
        item = _catalogue_item(m, now, day, league)
        if item is not None:
            items.append(item)
    fixture_groups = _group_fixtures(
        items,
        read_competitions=lambda keys: read_competition_references_from_connection(conn, keys),
    )
    result['identity_coverage'] = {
        'state': 'OBSERVED',
        'scope': 'bounded_filtered_cohort',
        'confirmed_fixture_groups': sum(1 for group in fixture_groups if group['identity_confirmed']),
        'unresolved_observations': sum(len(group['members']) for group in fixture_groups if not group['identity_confirmed']),
        'states': sorted({state for group in fixture_groups for state in group['identity_states']}),
    }
    fixture_groups.sort(key=lambda group: (
        bool(target) and all(str(item[0]['id']) != target for item in group['members']),
        competition_display_rank(group['primary'][0]),
        -group['primary'][3], group['primary'][1], str(group['primary'][0]['id']),
    ))
    result.update(total=len(fixture_groups),pages=max(1,(len(fixture_groups)+PAGE_SIZE-1)//PAGE_SIZE),
                  leagues=sorted({group['primary'][2] for group in fixture_groups if group['primary'][2]}))
    result['page']=min(page,result['pages'])
    page_groups=fixture_groups[(result['page']-1)*PAGE_SIZE:result['page']*PAGE_SIZE]
    page_items=[group['primary'] for group in page_groups]
    member_items = {}
    for group in page_groups:
        for item in group['members']:
            member_items[str(item[0]['id'])] = item
    mids=list(member_items)
    observations, truncated=_odds(conn,mids)
    result['quote_truncated']=truncated
    for group in page_groups:
        m,kickoff,competition,rank=group['primary']
        member_ids={str(item[0]['id']) for item in group['members']}
        quotes={}
        for r in observations:
            match_id=str(r.get('match_id') or '')
            if match_id not in member_ids or not market_family(r.get('market')):
                continue
            quote_match=member_items.get(match_id)
            if not quote_match:
                continue
            quote_match=quote_match[0]
            if any(key(r.get(side+'_team'))!=key(quote_match.get(side+'_team')) for side in ('home','away')):
                continue
            book=(key(r.get('bookmaker')),market_family(r.get('market')))
            if book[0] and (book not in quotes or _quote_clock(r) > _quote_clock(quotes[book])):
                quotes[book]=r
        groups=[]
        for book,anchor in sorted(quotes.items()):
            quote_match=member_items[str(anchor.get('match_id'))][0]
            choices, reading = _assess_market_group(anchor,quote_match,observations,user,now) if not truncated else ([], {
                'available': False, 'state': 'QUOTE_WINDOW_LIMIT',
                'message': 'Omitimos la lectura porcentual para mantener acotada esta consulta.'})
            groups.append({'bookmaker':text(anchor.get('bookmaker')), 'market':market_family(anchor.get('market')), 'choices':choices,
                           'market_reading':reading})
        info={'id':str(m['id']), 'home':text(m.get('home_team')),'away':text(m.get('away_team')),
              'competition':competition,
              'country':spanish_country_name(text(m.get('country'))) or text(m.get('country')),
              'kickoff':kickoff.isoformat(), 'featured':rank>=14,
              'source':text(m.get('source')), 'groups':groups,
              'match_url':'/match/'+quote(str(m['id']),safe=''),
              'venue':text(m.get('venue_name') or m.get('stadium')),
              'referee':text(m.get('referee')), 'season':text(m.get('season')),
              'round':text(m.get('round') or m.get('round_name'))}
        result['matches'].append(info)
    result['state']='RECORDED' if items else 'EMPTY'
    return result
