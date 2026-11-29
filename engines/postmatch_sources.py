"""Allowlisted official API adapters, never general-purpose scraping or video downloads.

Metadata/docs verified 2026-10-01: https://www.thesportsdb.com/documentation
and https://www.api-football.com/documentation-v3 . Free TSDB responses may be
truncated; partial coverage is not success for missing metrics. Requests are
budgeted before network access, redirects are rejected and raw errors discarded.
"""
from __future__ import annotations
from datetime import datetime, timezone
import json
import hashlib
from copy import deepcopy
import os
import re
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from engines.api_football_account_control import guarded_urlopen, AccountDeferred
from engines.cron_request_budget import CronTimeBudget
from zoneinfo import ZoneInfo

from engines.postmatch_store import BudgetStopped, StaleLease
from engines.sportsdb_pause_engine import sportsdb_paused

STAT_NAMES = {
    'total shots': ('shots_total', 'Tiros', 200, False),
    'shots on goal': ('shots_on_target', 'Tiros a puerta', 200, False),
    'shots off goal': ('shots_off_target', 'Tiros fuera', 200, False),
    'blocked shots': ('shots_blocked', 'Tiros bloqueados', 200, False),
    'ball possession': ('possession', 'Posesión', 100, True),
    'corner kicks': ('corners', 'Córners', 100, False),
    'fouls': ('fouls', 'Faltas', 200, False),
    'yellow cards': ('yellow_cards', 'Tarjetas amarillas', 50, False),
    'red cards': ('red_cards', 'Tarjetas rojas', 25, False),
    'offsides': ('offsides', 'Fueras de juego', 100, False),
    'goalkeeper saves': ('saves', 'Paradas', 200, False),
    'total passes': ('passes', 'Pases', 4000, False),
    'passes accurate': ('passes_accurate', 'Pases precisos', 4000, False),
}
BY_KEY = {value[0]: value for value in STAT_NAMES.values()}
REQUIRED = {'shots_total', 'shots_on_target', 'possession', 'corners', 'fouls', 'yellow_cards', 'red_cards'}
SOURCE_DIAGNOSTIC_STAGES = {
    'TRANSPORT', 'JSON_DECODE', 'RESPONSE_ROOT_SHAPE', 'PROVIDER_ERROR',
    'RESPONSE_FIELD_MISSING', 'RESPONSE_FIELD_SHAPE', 'RESPONSE_SIZE_LIMIT', 'STATISTICS_RESPONSE_SHAPE',
    'STATISTICS_ROW_SHAPE',
}


MAX_PROVIDER_RESPONSE_BYTES = 512 * 1024
MAX_SPORTSDB_EVENT_DAY_RESPONSE_BYTES = 2 * 1024 * 1024

class SourceError(ValueError):
    """Closed error category. Never carry provider messages, credentials or bodies."""

    def __init__(self, reason, *, diagnostic_stage=None):
        super().__init__(reason)
        self.diagnostic_stage = (
            diagnostic_stage if diagnostic_stage in SOURCE_DIAGNOSTIC_STAGES else ''
        )


def norm(value):
    text = unicodedata.normalize('NFKD', str(value or '')).casefold()
    return ''.join(c for c in text if c.isalnum())


def integer_id(value):
    raw = str(value or '').strip()
    return raw if re.fullmatch(r'[1-9][0-9]{0,14}', raw) else ''


def normalize_value(value, spec):
    if value is None or str(value).strip() in {'', '-', '—', 'null', 'None'}:
        return None
    raw = str(value).strip().rstrip('%')
    if isinstance(value, bool) or not re.fullmatch(r'\d+(?:\.\d{1,2})?', raw):
        raise SourceError('INVALID_STATISTIC')
    number = float(raw)
    if number > spec[2] or (not spec[3] and not number.is_integer()):
        raise SourceError('INVALID_STATISTIC')
    return format(number, 'g') + ('%' if spec[3] else '')


def validate_rows(rows):
    result = {}
    for row in rows:
        spec = STAT_NAMES.get(str(row.get('label') or '').strip().casefold())
        if not spec:
            continue  # No derived metrics (e.g. xG) relabelled as objective counts.
        value = {'key': spec[0], 'label': spec[1],
                 'home': normalize_value(row.get('home'), spec),
                 'away': normalize_value(row.get('away'), spec)}
        if value['home'] is None and value['away'] is None:
            continue
        if spec[0] in result and result[spec[0]] != value:
            raise SourceError('CONFLICTING_STATISTICS')
        result[spec[0]] = value
    for small, large in [('shots_on_target', 'shots_total'), ('passes_accurate', 'passes')]:
        for side in ('home', 'away'):
            left, right = result.get(small, {}).get(side), result.get(large, {}).get(side)
            if left is not None and right is not None and float(left) > float(right):
                raise SourceError('INCONSISTENT_STATISTICS')
    possession = result.get('possession', {})
    if possession.get('home') is not None and possession.get('away') is not None:
        if abs(float(possession['home'][:-1]) + float(possession['away'][:-1]) - 100) > 1:
            raise SourceError('INCONSISTENT_STATISTICS')
    return list(result.values())


def match_date(match):
    return str(match.get('match_date') or '')[:10]


def sportsdb_query_date(match):
    """Existing dated reconciliation uses the provider UTC date, not a guessed day."""
    day = match_date(match)
    try:
        local = datetime.fromisoformat(day + 'T' + str(match.get('kickoff_time') or ''))
        if local.tzinfo is None:
            local = local.replace(tzinfo=ZoneInfo('Europe/Madrid'))
        return local.astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return day


def match_event(match, event):
    """Cross-source identity requires exact names AND date AND competition.

    A provider ID is not evidence that a previously mapped event is still the
    same date/team pair. Ambiguous aliases go to review rather than fuzzy match.
    """
    if not isinstance(event, dict):
        return False
    if (norm(match.get('home_team')), norm(match.get('away_team'))) != (
            norm(event.get('strHomeTeam')), norm(event.get('strAwayTeam'))):
        return False
    expected_date = match_date(match)
    observed_date = str(event.get('dateEvent') or '')[:10]
    # SportsDB UTC evening fixtures can move to the next Madrid calendar date.
    clock = event.get('strTimestamp')
    if clock:
        try:
            dt = datetime.fromisoformat(str(clock).replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)  # API timestamp documented UTC, not manual data.
            observed_date = dt.astimezone(ZoneInfo('Europe/Madrid')).date().isoformat()
        except ValueError:
            return False
    if not expected_date or observed_date != expected_date:
        return False
    source = norm(match.get('source'))
    if 'sportsdb' in source and match.get('league_id') and event.get('idLeague'):
        return str(match['league_id']) == str(event['idLeague'])
    names = [match.get('competition_name'), match.get('league_name'), match.get('league')]
    return any(norm(name) == norm(event.get('strLeague')) for name in names if name) and bool(event.get('strLeague'))


def final_scope(status):
    label = str(status or '').strip().upper()
    if label in {'FT', 'MATCH FINISHED', 'FINISHED', 'FINAL', 'FINALIZADO'}:
        return 'REGULATION'
    if label in {'AET', 'PEN', 'AFTER EXTRA TIME', 'AFTER PENALTIES'}:
        return 'INCLUDING_EXTRA_TIME'
    raise SourceError('SOURCE_NOT_FINAL')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SourceError('REDIRECT_BLOCKED')


class OfficialSources:
    def __init__(self, store, job, config, *, deadline, clock=time.time, transport=None):
        self.store, self.job, self.config = store, job, config
        self.deadline, self.clock = deadline, clock
        self.transport = transport or self._http
        self.calls = 0
        self.cache = {}
        self.receipts = {}
        self.diagnostics = {}

    def _record_source_failure(self, provider, endpoint, stage, reason):
        """Keep only closed labels; never retain provider response text or values."""
        failures = self.diagnostics.setdefault('source_failures', [])
        if len(failures) >= 6:
            return
        endpoints = {
            'fixtures', 'fixtures/statistics', 'fixtures/events', 'fixtures/lineups',
            'lookupevent.php', 'eventsday.php', 'lookupeventstats.php', 'eventshighlights.php',
            'lookuplineup.php', 'lookuptimeline.php',
        }
        reasons = {
            'MALFORMED', 'ACCESS_DENIED', 'RATE_LIMIT', 'NETWORK', 'REDIRECT_BLOCKED',
            'MISSING_KEY', 'SOURCE_DISABLED', 'IDENTITY_MISMATCH', 'SOURCE_NOT_FINAL',
            'SOURCE_NOT_ALLOWED', 'TICK_BUDGET',
        }
        failures.append({
            'provider': provider if provider in {'api_football', 'thesportsdb'} else 'unknown',
            'endpoint': endpoint if endpoint in endpoints else 'unknown',
            'stage': stage if stage in SOURCE_DIAGNOSTIC_STAGES else 'TRANSPORT',
            'reason': reason if reason in reasons else 'UNKNOWN',
        })

    @staticmethod
    def _http(request, timeout):
        endpoint = urllib.parse.urlsplit(request.full_url).path.rsplit('/', 1)[-1]
        max_bytes = (
            MAX_SPORTSDB_EVENT_DAY_RESPONSE_BYTES if endpoint == "eventsday.php"
            else MAX_PROVIDER_RESPONSE_BYTES
        )
        opener = urllib.request.build_opener(NoRedirect())
        if urllib.parse.urlsplit(request.full_url).hostname == "v3.football.api-sports.io":
            try:
                response_context = guarded_urlopen(request, timeout, caller="postmatch")
            except AccountDeferred as exc:
                raise BudgetStopped(exc.reason_code) from None
            except CronTimeBudget:
                raise BudgetStopped("TICK_BUDGET") from None
        else:
            response_context = opener.open(request, timeout=timeout)
        with response_context as response:
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise SourceError('MALFORMED', diagnostic_stage='RESPONSE_SIZE_LIMIT')
            return json.loads(data.decode('utf-8'))

    def request(self, provider, endpoint, params):
        allowed = {'thesportsdb': {'lookupevent.php', 'eventsday.php', 'lookupeventstats.php', 'eventshighlights.php',
                                  'lookuplineup.php', 'lookuptimeline.php'},
                   'api_football': {'fixtures', 'fixtures/statistics', 'fixtures/events', 'fixtures/lineups'}}
        if provider not in self.config['sources'] or endpoint not in allowed.get(provider, set()):
            raise SourceError('SOURCE_NOT_ALLOWED')
        if provider == 'thesportsdb':
            key = (os.getenv('THESPORTSDB_KEY') or os.getenv('THESPORTSDB_API_KEY') or '').strip()
            if not key:
                raise SourceError('MISSING_KEY')
            self.diagnostics['key_mode'] = 'PUBLIC_DEMO_KEY' if key in {'3', '123'} else 'CONFIGURED_KEY_NOT_PLAN_VERIFIED'
            base = 'https://www.thesportsdb.com/api/v1/json/' + urllib.parse.quote(key, safe='') + '/'
            headers = {}
        else:
            from engines.api_sports_provider_engine import _provider_key, usage_guard
            key = _provider_key()
            if not key:
                raise SourceError('MISSING_KEY')
            if os.getenv('ENABLE_API_FOOTBALL_PROVIDER', 'true').lower() in {'0', 'false', 'off'}:
                raise SourceError('SOURCE_DISABLED')
            base = 'https://v3.football.api-sports.io/'
            headers = {'x-apisports-key': key}
        cache_key = (provider, hashlib.sha256(key.encode()).digest(), endpoint, tuple(sorted(params.items())))
        receipt_key = (provider,endpoint,tuple(sorted(params.items())))
        if self.clock() >= self.deadline - .5:
            raise BudgetStopped('TICK_BUDGET')
        if cache_key in self.cache:
            self.diagnostics['cache_hits'] = self.diagnostics.get('cache_hits', 0) + 1
            return deepcopy(self.cache[cache_key])
        persistent_key = hashlib.sha256(repr(cache_key).encode()).hexdigest()
        cached = self.store.cached_request(persistent_key, self.job['identity'], self.clock())
        if cached is not None:
            self.diagnostics['cache_hits'] = self.diagnostics.get('cache_hits', 0) + 1
            self.cache[cache_key] = cached['payload']
            self.receipts[receipt_key] = cached['observed_at']
            return deepcopy(cached['payload'])
        # Pause new provider I/O, while retaining the existing credential- and
        # identity-scoped cache reads above. A paused request spends no attempt.
        if provider == 'thesportsdb' and sportsdb_paused():
            raise SourceError('SOURCE_DISABLED')
        if provider=='api_football' and not usage_guard()['network_enabled']:
            raise SourceError('SOURCE_DISABLED')
        if self.calls >= 6:
            raise BudgetStopped('TICK_BUDGET')
        self.store.reserve(provider, self.job, self.clock(), self.config['daily_limit'])
        self.calls += 1
        req = urllib.request.Request(base + endpoint + '?' + urllib.parse.urlencode(params),
                headers={**headers, 'Accept': 'application/json', 'User-Agent': 'NeMeSiS-Postmatch/1.0'})
        failure_stage = 'TRANSPORT'
        try:
            payload = self.transport(req, min(4.0, max(.1, self.deadline - self.clock())))
            if not isinstance(payload, dict):
                failure_stage = 'RESPONSE_ROOT_SHAPE'
                raise SourceError('MALFORMED')
            if payload.get('errors') or payload.get('error'):
                failure_stage = 'PROVIDER_ERROR'
                raw = json.dumps(payload.get('errors') or payload.get('error')).lower()[:1000]
                reason = 'RATE_LIMIT' if any(t in raw for t in ('quota','limit','429')) else 'ACCESS_DENIED'
                raise SourceError(reason)
            expected = {'fixtures':'response','fixtures/statistics':'response','fixtures/events':'response',
                        'fixtures/lineups':'response','lookupevent.php':'events','eventsday.php':'events',
                        'lookupeventstats.php':'eventstats','lookuplineup.php':'lineup','lookuptimeline.php':'timeline'}
            field = expected.get(endpoint)
            if endpoint=='eventshighlights.php':
                field = next((key for key in ('tvhighlights','eventshighlights','highlights','events') if key in payload),None)
                if not field:
                    failure_stage = 'RESPONSE_FIELD_MISSING'
                    raise SourceError('MALFORMED')
            if field:
                if field not in payload:
                    failure_stage = 'RESPONSE_FIELD_MISSING'
                    raise SourceError('MALFORMED')
                if payload[field] is not None and (not isinstance(payload[field], list) or
                        any(not isinstance(row, dict) for row in payload[field])):
                    failure_stage = 'RESPONSE_FIELD_SHAPE'
                    raise SourceError('MALFORMED')
            observed = self.clock()
            self.store.cache_request(persistent_key, self.job, payload, observed)
            self.receipts[receipt_key] = observed
            self.cache[cache_key] = deepcopy(payload)
            self.store.circuit(provider, False, '', self.clock())
            return payload
        except (BudgetStopped, StaleLease, sqlite3.Error):
            raise
        except Exception as exc:
            failure_stage = getattr(exc, 'diagnostic_stage', '') or failure_stage
            code = getattr(exc, 'code', None)
            reason = 'RATE_LIMIT' if code == 429 else 'ACCESS_DENIED' if code in {401, 403} else (
                     str(exc) if isinstance(exc, SourceError) else 'MALFORMED' if isinstance(exc, (ValueError, UnicodeError)) else 'NETWORK')
            if reason == 'MALFORMED' and not isinstance(exc, SourceError):
                failure_stage = 'JSON_DECODE'
            self._record_source_failure(provider, endpoint, failure_stage, reason)
            self.store.circuit(provider, True, reason, self.clock())
            raise SourceError(reason if reason in {'RATE_LIMIT','ACCESS_DENIED','MALFORMED','REDIRECT_BLOCKED'} else 'NETWORK') from None

    def identities(self, match):
        sid, fid = '', ''
        ext, source = str(match.get('external_id') or ''), norm(match.get('source'))
        if ext.startswith('sportsdb-'):
            sid = integer_id(ext.removeprefix('sportsdb-'))
        elif 'sportsdb' in source:
            sid = integer_id(ext)
        if ext.startswith(('api-football-', 'api_football_')):
            fid = integer_id(re.sub(r'^api[-_]football[-_]', '', ext))
        elif 'apifootball' in source or 'apisports' in source:
            fid = integer_id(match.get('fixture_id') or ext)
        # Read provider-qualified persisted mappings, never interpret an arbitrary numeric local ID.
        with self.store.connection() as conn:
            for table, field in [('sportsdb_event_profiles','sportsdb_event_id'), ('api_football_live_snapshots','fixture_id')]:
                try:
                    rows = conn.execute(f'SELECT {field} FROM {table} WHERE match_id=? LIMIT 2', (str(match['id']),)).fetchall()
                except sqlite3.OperationalError as exc:
                    if 'no such table' in str(exc):
                        continue
                    raise
                if len(rows) == 1:
                    value = integer_id(rows[0][0])
                    if table.startswith('sportsdb'):
                        sid = sid or value
                    else:
                        fid = fid or value
        return sid, fid

    def sportsdb_event(self, match):
        sid, fid = self.identities(match)
        if sid:
            from engines.highlight_coverage import persisted_event
            with self.store.connection() as conn:
                recorded = persisted_event(conn,match,sid)
            if recorded:
                try:
                    compatible = final_scope(recorded.get('strStatus'))==final_scope(match.get('status'))
                except SourceError:
                    compatible = False
                if compatible and (not fid or not recorded.get('idAPIfootball') or str(recorded['idAPIfootball'])==fid):
                    self.diagnostics['cache_hits'] = self.diagnostics.get('cache_hits',0)+1
                    self.diagnostics['sportsdb_event_id'] = sid
                    return recorded
        if sid:
            payload = self.request('thesportsdb', 'lookupevent.php', {'id': sid})
        else:
            # Exact dated discovery, capped by provider response and the worker's request budget.
            day = sportsdb_query_date(match)
            payload = self.request('thesportsdb', 'eventsday.php', {'d': day, 's': 'Soccer'})
        if 'events' not in payload:
            raise SourceError('MALFORMED')
        events = payload['events']
        self.diagnostics['event_rows'] = len(events) if isinstance(events, list) else 0
        if events is None:
            return None
        if not isinstance(events, list) or len(events) > 1500:
            raise SourceError('MALFORMED')
        found = [e for e in events if match_event(match, e) and
                 (not sid or str(e.get('idEvent')) == sid) and
                 (not fid or not e.get('idAPIfootball') or str(e['idAPIfootball']) == fid)]
        if len(found) > 1:
            raise SourceError('AMBIGUOUS_MATCH')
        if not found:
            if sid and events:
                raise SourceError('IDENTITY_MISMATCH')
            return None
        self.diagnostics['sportsdb_event_id'] = integer_id(found[0].get('idEvent'))
        return found[0]

    def statistics(self, match):
        observations, reasons = [], []
        _, fid = self.identities(match)
        # Existing primary first; public metadata fallback second. Failures are isolated.
        for provider in ('api_football', 'thesportsdb'):
            if provider not in self.config['sources']:
                continue
            try:
                if provider == 'api_football':
                    if not fid:
                        reasons.append('MISSING_PROVIDER_ID'); continue
                    payload = self.request(provider, 'fixtures', {'id': fid})
                    fixtures = payload.get('response')
                    if not isinstance(fixtures, list) or len(fixtures) != 1:
                        raise SourceError('IDENTITY_MISMATCH')
                    event = fixtures[0]
                    fixture, teams, league = event.get('fixture') or {}, event.get('teams') or {}, event.get('league') or {}
                    mapped = {'strHomeTeam': (teams.get('home') or {}).get('name'), 'strAwayTeam': (teams.get('away') or {}).get('name'),
                              'dateEvent': str(fixture.get('date') or '')[:10], 'strTimestamp': fixture.get('date'),
                              'strLeague': league.get('name')}
                    if str(fixture.get('id')) != fid or not match_event(match, mapped):
                        raise SourceError('IDENTITY_MISMATCH')
                    scope = final_scope((fixture.get('status') or {}).get('short'))
                    expected_ids = {str((teams.get(side) or {}).get('id')): side for side in ('home','away')}
                    if len(expected_ids) != 2 or 'None' in expected_ids:
                        raise SourceError('IDENTITY_MISMATCH')
                    stats = self.request(provider, 'fixtures/statistics', {'fixture': fid}).get('response')
                    if not isinstance(stats, list):
                        self._record_source_failure(provider, 'fixtures/statistics', 'STATISTICS_RESPONSE_SHAPE', 'MALFORMED')
                        raise SourceError('MALFORMED')
                    grouped, seen = {}, set()
                    for team in stats:
                        team_id = str((team.get('team') or {}).get('id'))
                        if team_id not in expected_ids or team_id in seen:
                            raise SourceError('IDENTITY_MISMATCH')
                        seen.add(team_id)
                        for stat in team.get('statistics') or []:
                            label = str(stat.get('type') or '').casefold()
                            row = grouped.setdefault(label, {'label': label})
                            side = expected_ids[team_id]
                            if side in row and row[side] != stat.get('value'):
                                raise SourceError('CONFLICTING_STATISTICS')
                            row[side] = stat.get('value')
                    rows, ref = validate_rows(grouped.values()), 'api-football:fixture:' + fid
                else:
                    event = self.sportsdb_event(match)
                    if not event:
                        reasons.append('NO_EVENT'); continue
                    sid = integer_id(event.get('idEvent'))
                    if not sid:
                        raise SourceError('IDENTITY_MISMATCH')
                    scope = final_scope(event.get('strStatus'))
                    payload = self.request(provider, 'lookupeventstats.php', {'id': sid})
                    if 'eventstats' not in payload:
                        raise SourceError('MALFORMED')
                    stats = payload['eventstats']
                    if stats is None:
                        stats = []
                    if not isinstance(stats, list):
                        self._record_source_failure(provider, 'lookupeventstats.php', 'STATISTICS_RESPONSE_SHAPE', 'MALFORMED')
                        raise SourceError('MALFORMED')
                    if any(not isinstance(s, dict) or str(s.get('idEvent')) != sid for s in stats):
                        raise SourceError('IDENTITY_MISMATCH')
                    self.diagnostics['statistics_received'] = len(stats)
                    if any(not isinstance(s.get('strStat'), str) or not s['strStat'].strip()
                           or not ('intHome' in s or 'intAway' in s) for s in stats):
                        self._record_source_failure(provider, 'lookupeventstats.php', 'STATISTICS_ROW_SHAPE', 'MALFORMED')
                        raise SourceError('MALFORMED')
                    self.diagnostics['statistics_recognized'] = sum(
                        s['strStat'].strip().casefold() in STAT_NAMES for s in stats)
                    rows = validate_rows({'label': s.get('strStat'), 'home': s.get('intHome'), 'away': s.get('intAway')} for s in stats)
                    self.diagnostics['statistics_accepted'] = len(rows)
                    if stats and not rows:
                        reasons.append('EMPTY_STATISTIC_VALUES' if self.diagnostics['statistics_recognized'] else 'UNSUPPORTED_STATISTICS')
                        continue
                    ref = 'thesportsdb:event:' + sid
                if rows:
                    endpoint, params = ('fixtures/statistics',{'fixture':fid}) if provider=='api_football' else ('lookupeventstats.php',{'id':sid})
                    observed = self.receipts.get((provider,endpoint,tuple(sorted(params.items()))),self.clock())
                    observations.append({'source': provider, 'reference': ref, 'scope': scope, 'items': rows, 'observed_at': observed})
                else:
                    reasons.append('NO_STATISTICS')
            except (SourceError, BudgetStopped) as exc:
                reasons.append(str(exc))
        return {'observations': observations, 'reasons': reasons, 'external_calls': self.calls}

    def highlights(self, match):
        from engines.highlight_url_engine import public_https_url
        if 'thesportsdb' not in self.config['sources']:
            return {'event': None, 'reasons': ['SOURCE_NOT_ALLOWED'], 'external_calls': 0}
        try:
            event = self.sportsdb_event(match)
            # Link acquisition is metadata only. Approval always remains with the existing rights guard.
            if not event:
                return {'event': None, 'reasons': ['NO_EVENT'], 'external_calls': self.calls}
            final_scope(event.get('strStatus'))
            if public_https_url(event.get('strVideo')):
                self.diagnostics['video_lookup'] = 'EVENT_LINK'
            else:
                original_invalid = bool(str(event.get('strVideo') or '').strip())
                event = self.sportsdb_highlight_fallback(match, event)
                if not event:
                    return {'event': None, 'reasons': ['INVALID_VIDEO_URL' if original_invalid else 'NO_VIDEO'], 'external_calls': self.calls}
            return {'event': event, 'reasons': [], 'external_calls': self.calls}
        except (SourceError, BudgetStopped) as exc:
            return {'event': None, 'reasons': [str(exc)], 'external_calls': self.calls}

    def archive(self, match):
        from engines.postmatch_archive import acquire
        return acquire(self, match)


    def sportsdb_highlight_fallback(self, match, event):
        """One dated league query using the SAME credential, lease and daily budget.

        The official tvhighlights projection may omit teams/date/status. Only its
        URL is joined to a fully validated final event by exact provider/league ID.
        No rights fields, thumbnails or scores from this projection are copied.
        """
        from engines.highlight_url_engine import public_https_url
        sid, league = integer_id(event.get('idEvent')), integer_id(event.get('idLeague'))
        try:
            day = datetime.strptime(str(event.get('dateEvent') or ''), '%Y-%m-%d').date().isoformat()
        except ValueError:
            raise SourceError('VIDEO_LOOKUP_UNAVAILABLE') from None
        if not sid or not league:
            raise SourceError('VIDEO_LOOKUP_UNAVAILABLE')
        self.diagnostics['video_lookup'] = 'LEAGUE_DAY'
        payload = self.request('thesportsdb', 'eventshighlights.php', {'d': day, 'l': league, 's': 'Soccer'})
        keys = ('tvhighlights', 'eventshighlights', 'highlights', 'events')
        key = next((key for key in keys if key in payload), None)
        if key is None:
            raise SourceError('MALFORMED')
        rows = payload[key]
        if rows is None:
            rows = []
        if not isinstance(rows, list) or len(rows) > 1500 or any(not isinstance(row, dict) for row in rows):
            raise SourceError('MALFORMED')
        self.diagnostics['highlight_rows'] = len(rows)
        urls = set()
        for row in rows:
            if integer_id(row.get('idEvent')) != sid:
                continue
            if integer_id(row.get('idLeague')) != league:
                raise SourceError('IDENTITY_MISMATCH')
            if row.get('strSport') and norm(row['strSport']) != 'soccer':
                raise SourceError('IDENTITY_MISMATCH')
            for field in ('strHomeTeam', 'strAwayTeam', 'strEvent'):
                if row.get(field) and event.get(field) and norm(row[field]) != norm(event[field]):
                    raise SourceError('IDENTITY_MISMATCH')
            if row.get('dateEvent') and str(row['dateEvent'])[:10] != day:
                raise SourceError('IDENTITY_MISMATCH')
            url = public_https_url(row.get('strVideo'))
            if url:
                urls.add(url)
        if len(urls) > 1:
            raise SourceError('AMBIGUOUS_VIDEO')
        if not urls:
            if len(rows) >= 50:
                raise SourceError('HIGHLIGHT_RESPONSE_LIMIT')
            return None
        self.diagnostics['video_lookup'] = 'LEAGUE_DAY_LINK'
        return {**event, 'strVideo': next(iter(urls))}
