"""Bounded API-Football pre-match 1X2 odds ingestion.

Uses existing API-Football fixture identities and the canonical ``odds_snapshots``
store. It never creates fixtures, invents prices, calls from page renders, or
claims to know the provider's remaining quota. A local UTC-day feature cap and
the shared application guard reserve calls before the request.
"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
import sqlite3
import unicodedata
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

from engines import api_usage_guard_engine as usage_guard
from engines.v935_launch_trust_engine import (
    api_football_odds_fresh_seconds,
    _FINISHED_STATUS_KEYS, _POSTPONED_STATUS_KEYS, _SUSPENDED_STATUS_KEYS,
    _CANCELLED_STATUS_KEYS, _ABANDONED_STATUS_KEYS,
)
from engines.api_football_allocation_receipt import claim_allocation_receipt, sanitize_allocation_receipt
from engines.api_football_live_tracker_engine import (
    _api_get,
    _provider_failure_labels,
    _safe_provider_error_shape,
)
from engines.cron_request_budget import CronTimeBudget, exhausted, sqlite_busy_timeout
from engines.provider_access_evidence import safe_failure_categories

STATE_TABLE = "api_football_odds_refresh_state"
DAILY_TABLE = "api_football_odds_daily_usage"
PROVIDER = "api_football"
UTC = timezone.utc
MADRID = ZoneInfo("Europe/Madrid")
SOURCE_ALIASES = frozenset({"api_football", "api_football_live", "api_sports", "api_sports_api_football"})
GLOBAL_FAILURES = frozenset({
    "AUTH_OR_ACCESS", "ACCESS_RESTRICTED", "ACCOUNT_SUSPENDED", "RATE_OR_QUOTA",
    "FREE_PLAN_RESTRICTED", "ENDPOINT_RESTRICTED", "SUBSCRIPTION_RESTRICTED",
})
FIXTURE_ID = re.compile(r"[0-9]{1,24}\Z")
MATCH_WINNER_MARKETS = frozenset({"match winner", "fulltime result", "full time result", "1x2"})
# Use the same explicit terminal families as Sports Truth before the SQL bound.
# This changes candidate admission only; it never rewrites a stored lifecycle.
_TERMINAL_STATUS_KEYS = frozenset().union(
    _FINISHED_STATUS_KEYS, _POSTPONED_STATUS_KEYS, _SUSPENDED_STATUS_KEYS,
    _CANCELLED_STATUS_KEYS, _ABANDONED_STATUS_KEYS,
)


def _now():
    return datetime.now(UTC)


def _stamp(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_stamp(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def _flag(env, name, default):
    return str(env.get(name, str(default))).strip().lower() in {"true", "1", "yes", "on", "si", "sí"}


def _int_setting(env, name, default, low, high):
    try:
        parsed = int(str(env.get(name, default)).strip())
    except (ValueError, TypeError, OverflowError):
        parsed = default
    return max(low, min(high, parsed))


def _settings(env, limit):
    configured_limit = _int_setting(env, "API_FOOTBALL_ODDS_FIXTURES_PER_TICK", 2, 0, 5)
    if limit is not None:
        try:
            configured_limit = min(configured_limit, max(0, int(limit)))
        except (TypeError, ValueError, OverflowError):
            configured_limit = 0
    return {
        "limit": configured_limit,
        "daily_budget": _int_setting(env, "API_FOOTBALL_ODDS_DAILY_CALL_BUDGET", 60, 0, 500),
        "fresh_seconds": api_football_odds_fresh_seconds(env),
        "refresh_seconds": _int_setting(env, "API_FOOTBALL_ODDS_REFRESH_SECONDS", 10800, 600, 86400),
        "empty_backoff_seconds": _int_setting(env, "API_FOOTBALL_ODDS_EMPTY_BACKOFF_SECONDS", 10800, 600, 86400),
        "failure_backoff_seconds": _int_setting(env, "API_FOOTBALL_ODDS_FAILURE_BACKOFF_SECONDS", 900, 60, 21600),
        "global_backoff_seconds": _int_setting(env, "API_FOOTBALL_ODDS_GLOBAL_FAILURE_BACKOFF_SECONDS", 21600, 300, 86400),
        "days_ahead": _int_setting(env, "API_FOOTBALL_ODDS_MAX_DAYS_AHEAD", 14, 1, 14),
    }


def _configured(env):
    return any(bool(str(env.get(name) or "").strip()) for name in (
        "API_FOOTBALL_KEY", "API_FOOTBALL_API_KEY", "API_SPORTS_KEY", "APISPORTS_KEY"))


def _enabled(env):
    return _configured(env) and all(_flag(env, name, True) for name in (
        "ENABLE_API_FOOTBALL_PROVIDER", "ENABLE_API_FOOTBALL_ODDS_SYNC", "ENABLE_API_SPORTS_NETWORK_CALLS"))


def _offline_safe(env):
    local_safe = _flag(env, "NEMESIS_LOCAL_SAFE_MODE", False)
    local_offline = (str(env.get("NEMESIS_LOCAL_MODE", "OFFLINE_SAFE")).upper() != "INTEGRATION_TEST"
                     or _flag(env, "NEMESIS_OFFLINE_MODE", True)
                     or not _flag(env, "NEMESIS_LOCAL_EXTERNAL_AUTHORIZED", False))
    return (local_safe and local_offline) or _flag(env, "NEMESIS_OFFLINE_MODE", False)


def _connect(db_path):
    conn = sqlite3.connect(db_path, timeout=sqlite_busy_timeout(500) / 1000)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn, table):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _ensure_schema(conn):
    usage_guard.ensure_api_usage_guard_schema(conn)
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {STATE_TABLE}(
        fixture_id TEXT PRIMARY KEY, status TEXT NOT NULL, last_attempt_at TEXT,
        next_due_at TEXT, last_success_at TEXT, provider_observed_at TEXT,
        failure_category TEXT, lease_token TEXT, lease_until TEXT)""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {DAILY_TABLE}(
        day_utc TEXT PRIMARY KEY, estimated_calls INTEGER NOT NULL DEFAULT 0,
        actual_calls INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)""")


def _normalized(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _fixture_clock(row):
    kickoff = _parse_stamp(row.get("kickoff_iso"))
    if kickoff:
        return kickoff
    day = str(row.get("match_date") or "")[:10]
    time = str(row.get("kickoff_time") or row.get("match_time") or "").strip()
    if not day or not time:
        return None
    try:
        local = datetime.fromisoformat(f"{day}T{time[:8]}")
        if local.tzinfo is None:
            local = local.replace(tzinfo=MADRID)
        return local.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def _fixture_id(row):
    external = str(row.get("external_id") or "").strip()
    internal = str(row.get("id") or "").strip()
    encoded = internal[3:] if internal.startswith("af-") and FIXTURE_ID.fullmatch(internal[3:]) else ""
    if FIXTURE_ID.fullmatch(external):
        # Both provider identities must agree before reserving a request or
        # choosing a target row for the returned prices. Legacy local IDs do
        # not encode an API-Football fixture and remain supported.
        return external if not encoded or external == encoded else ""
    return encoded



def _candidate_identity_valid(match_id, external_id):
    """Use the existing provider-ID contract before the candidate LIMIT."""
    return int(bool(_fixture_id({"id": match_id, "external_id": external_id})))


def _candidate_clock_in_window(kickoff_iso, match_date, kickoff_time, match_time,
                               lower_bound, upper_bound):
    """SQL admission over the same four inputs/parser as the final clock check.

    Keep original SQLite scalar types: casting/truncating BLOB or oversized text
    could turn an invalid preferred clock into a valid fallback. Bounds are
    parameterized UTC values, fixed once by the caller for this query.
    """
    lower, upper = _parse_stamp(lower_bound), _parse_stamp(upper_bound)
    if lower is None or upper is None:
        raise ValueError("invalid_odds_candidate_bounds")
    kickoff = _fixture_clock({
        "kickoff_iso": kickoff_iso, "match_date": match_date,
        "kickoff_time": kickoff_time, "match_time": match_time,
    })
    return int(kickoff is not None and lower < kickoff <= upper)


def _forecast_subject_rank(row, subject):
    """Only a closed native provider-ID reference may grant scheduling priority."""
    try:
        raw = json.loads(row.get("raw_json") or "{}")
        league = raw["league"]
        if (not isinstance(league, dict)
                or str(league.get("id")) != subject["league_id"]
                or str(league.get("season")) != subject["season"]
                or str(row.get("source") or "").strip().casefold().replace("-","_") not in SOURCE_ALIASES):
            return 95
        for field in ("competition_id","league_id"):
            value = row.get(field)
            if value not in (None,"") and str(value) != subject["league_id"]:
                return 95
        name, country = league.get("name"), league.get("country")
        def bounded_text(value):
            return (type(value) is str and bool(value.strip()) and len(value)<=200
                    and len(value.encode("utf-8"))<=800
                    and not any(ord(char)<32 or ord(char)==127 for char in value))
        if not bounded_text(name) or not bounded_text(country):
            return 95
        from engines.competition_reference_registry import CURATED_COMPETITION_REFERENCES, _scope_conflicts
        references = [reference for reference in CURATED_COMPETITION_REFERENCES
                      if reference.provider=="api-football" and reference.native_id==subject["league_id"]]
        if len(references) != 1:
            return 95
        reference = references[0]
        from engines.client_competition_order import _RULES, _norm
        rules = [rule for rule in _RULES if rule[1]["key"]==reference.canonical_key]
        if len(rules) != 1:
            return 95
        rank, _catalog, aliases, allowed_countries = rules[0]
        # Labels can contradict an explicit native identity; they cannot create one.
        if (_norm(country) not in allowed_countries
                or _norm(name) not in aliases
                or _norm(country) not in aliases[_norm(name)]
                or _scope_conflicts(reference,{"name":name,"country":country})):
            return 95
        for field in ("country","league_name","competition_name","sport_key"):
            value = row.get(field)
            if value in (None,""):
                continue
            if not bounded_text(value):
                return 95
            if field=="country" and _norm(value) not in allowed_countries:
                return 95
            if field in {"league_name","competition_name"} and (
                    _norm(value) not in aliases or _norm(country) not in aliases[_norm(value)]):
                return 95
        if _scope_conflicts(reference,{field:row.get(field) for field in
                                      ("country","league_name","competition_name","sport_key")}):
            return 95
        return rank if type(rank) is int and 1 <= rank <= 94 else 95
    except (ValueError,TypeError,KeyError,AttributeError,RecursionError):
        return 95


def _forecast_claim_rank(item):
    rank = item.get("forecast_competition_rank")
    return rank if type(rank) is int and 1 <= rank <= 94 else 95


def _forecast_quote_targets(conn, now):
    """Bounded cached hint only; never price, approval, provider I/O or due authority."""
    owned_transaction = conn.in_transaction
    try:
        if exhausted():
            return {}
        conn.execute('PRAGMA busy_timeout='+str(sqlite_busy_timeout(500)))
        from engines.api_football_prediction_engine import _read_predictions_from_connection,native_match
        columns = {row[1] for row in conn.execute('PRAGMA table_info(matches)')}
        native_fields = ('id','external_id','source','kickoff_iso','home_team_id','away_team_id',
                         'competition_id','league_id','season','home_team','away_team','status','raw_json',
                         'country','league_name','competition_name','sport_key')
        state_columns = {row[1] for row in conn.execute('PRAGMA table_info('+STATE_TABLE+')')}
        has_state = bool(state_columns)
        state_join = (' LEFT JOIN '+STATE_TABLE+' AS refresh ON refresh.fixture_id=substr(m.id,4)') if has_state else ''
        state_projection = ',refresh.next_due_at AS hint_due,refresh.lease_until AS hint_lease' if has_state else ''
        if has_state:
            state_projection += (",CASE WHEN typeof(refresh.last_attempt_at)='text' "
                                 "AND length(CAST(refresh.last_attempt_at AS BLOB))<=128 "
                                 "THEN refresh.last_attempt_at END AS hint_attempt" if 'last_attempt_at' in state_columns
                                 else ',NULL AS hint_attempt')
        renewal = {}
        subject_ranks = {}
        subject_order = {}
        projection = []
        for field in native_fields:
            if field not in columns:
                continue
            expression = 'm.'+field
            if field == 'raw_json':
                # Same Unicode/NUL transport bounds used by constructor admission.
                expression = ("CASE WHEN typeof(m.raw_json)='text' AND length(CAST(m.raw_json AS BLOB))<=800000 "
                              "AND length(m.raw_json)<=200000 AND instr(m.raw_json,char(0))=0 THEN m.raw_json END AS raw_json")
            elif field in {'home_team','away_team'}:
                expression = 'substr(m.'+field+',1,161) AS '+field
            elif field in {'country','league_name','competition_name','sport_key'}:
                # A nonempty malformed/oversized field must veto priority rather
                # than disappear as though the redundant metadata were absent.
                expression = ("CASE WHEN m."+field+" IS NULL THEN NULL "
                              "WHEN typeof(m."+field+")='text' AND length(CAST(m."+field+" AS BLOB))<=800 "
                              "AND length(m."+field+")<=200 AND instr(m."+field+",char(0))=0 "
                              "THEN m."+field+" ELSE char(0) END AS "+field)
            projection.append(expression)
        def native_hint(db,match_id,at):
            if not isinstance(match_id,str) or not re.fullmatch(r'af-[1-9][0-9]{0,23}',match_id) or exhausted():
                return None
            rows = db.execute('SELECT '+','.join(projection)+state_projection+
                              ' FROM matches AS m'+state_join+' WHERE m.id=? LIMIT 2',(match_id,)).fetchall()
            if len(rows) != 1:
                return None
            row = dict(rows[0])
            # Filter within the existing top12 window before the reader returns
            # six hints. A future due/lease must not consume a returned slot.
            if has_state and any((_parse_stamp(row[field]) or at) > at for field in ('hint_due','hint_lease')):
                return None
            subject = native_match(row,at)
            if subject is not None:
                previous = _parse_stamp(row.get('hint_attempt'))
                renewal[subject['fixture_id']] = previous is not None and previous <= at
                subject_ranks[subject['fixture_id']] = _forecast_subject_rank(row,subject)
                kickoff = _parse_stamp(subject['kickoff'])
                subject_order[subject['fixture_id']] = (
                    kickoff > at+timedelta(hours=24), row.get('hint_attempt') or '',
                    subject_ranks[subject['fixture_id']], kickoff, subject['fixture_id'])
            return subject
        # Use the same already-validated twelve-receipt window before choosing
        # six scheduling hints. Represent renewal and discovery independently;
        # recent unquoted discoveries must not erase the renewal forecast lane.
        # This is no price/admission authority: _claim still rereads every state
        # under BEGIN IMMEDIATE and retains its four existing reservation turns.
        records = _read_predictions_from_connection(conn,now=now,limit=12,
            native_reader=native_hint,_composition_window=True)
        if exhausted():
            return {}
        records = [row for row in records if (
            row.get('market') == '1X2' and row.get('selection') in {'1','X','2'}
            or row.get('market') == 'DOUBLE_CHANCE' and row.get('selection') in {'1X','X2','12'})]
        # A second receipt for one native fixture cannot spend another turn.
        unique = {}
        for record in records:
            unique.setdefault(record['fixture_id'], record)
        groups = {kind: [row for row in unique.values() if renewal.get(row['fixture_id'],False) is kind]
                  for kind in (True,False)}
        # The six hints must use the same bounded order as their claim group.
        # Keep renewal urgency/age before rank; discovery uses rank then kickoff.
        # This never changes the top12 cohort or any ordinary/four-turn claim lane.
        for kind, group in groups.items():
            group.sort(key=(lambda row:subject_order[row['fixture_id']]) if kind
                       else (lambda row:subject_order[row['fixture_id']][2:]))
        targets = {}
        for index in range(max(map(len,groups.values()))):
            for kind in (True,False):
                if index < len(groups[kind]):
                    row = groups[kind][index]
                    targets.setdefault(row['fixture_id'],{**row,
                        'forecast_competition_rank':subject_ranks.get(row['fixture_id'],95)})
                    if len(targets) == 6:
                        return targets
        return targets
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,AttributeError,RecursionError,CronTimeBudget):
        if owned_transaction and not conn.in_transaction:
            raise
        return {}


def _candidates(conn, now, days_ahead):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("invalid_odds_candidate_clock")
    now = now.astimezone(UTC)
    if not _table_exists(conn, "matches"):
        raise sqlite3.OperationalError("matches table unavailable")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(matches)")}
    required = {"id", "source"}
    if not required.issubset(columns) or not ({"external_id", "id"} & columns) or not ({"kickoff_iso", "match_date"} & columns):
        raise sqlite3.OperationalError("fixture identity columns unavailable")
    selected = [name for name in (
        "id", "external_id", "source", "match_date", "kickoff_iso", "kickoff_time", "match_time",
        "status", "home_team", "away_team", "league_name", "competition_name") if name in columns]
    source_clause = "lower(replace(COALESCE(m.source,''),'-','_')) IN (" + ",".join("?" for _ in SOURCE_ALIASES) + ")"
    external_column = "m.external_id" if "external_id" in columns else "NULL"
    conn.create_function("ns_odds_candidate_identity", 2, _candidate_identity_valid, deterministic=True)
    identity_clause = f" AND ns_odds_candidate_identity(m.id,{external_column})=1"
    date_columns = ["m."+name for name in ("kickoff_iso", "match_date") if name in columns]
    order_expr = ("COALESCE(" + ",".join(date_columns) + ")") if len(date_columns) > 1 else date_columns[0]
    upper = now + timedelta(days=days_ahead)
    # Bound the SQL result by a broad calendar window before applying LIMIT.
    # Limiting all historical provider rows first can hide upcoming fixtures
    # once a long-running database has more than 3,000 older API-Football rows.
    date_floor = (now - timedelta(days=1)).date().isoformat()
    date_ceiling = (upper + timedelta(days=1)).date().isoformat()
    date_predicates = []
    date_params = []
    if "kickoff_iso" in columns:
        date_predicates.append("substr(COALESCE(m.kickoff_iso,''),1,10) BETWEEN ? AND ?")
        date_params.extend((date_floor, date_ceiling))
    if "match_date" in columns:
        date_predicates.append("substr(COALESCE(m.match_date,''),1,10) BETWEEN ? AND ?")
        date_params.extend((date_floor, date_ceiling))
    date_clause = " AND (" + " OR ".join(date_predicates) + ")" if date_predicates else ""
    # Exclude only explicit text lifecycle labels already rejected below.
    # Otherwise yesterday's finished rows can consume the whole bounded result.
    # Unknown/non-text/Unicode variants still go through canonical Python checks.
    terminal = tuple(sorted(_TERMINAL_STATUS_KEYS))
    status_clause = ""
    status_params = []
    if "status" in columns:
        status_clause = (" AND (typeof(m.status)!='text' OR lower(trim(m.status)) NOT IN ("
                         + ",".join("?" for _ in terminal) + "))")
        status_params = list(terminal)
    # Elapsed/unknown clocks must not consume the bounded future cohort.
    # Only four clock columns cross this callback; no provider payload is read.
    clock_columns = ("kickoff_iso", "match_date", "kickoff_time", "match_time")
    clock_arguments = ",".join("m."+name if name in columns else "NULL" for name in clock_columns)
    conn.create_function("ns_odds_candidate_clock", 6, _candidate_clock_in_window, deterministic=True)
    clock_clause = f" AND ns_odds_candidate_clock({clock_arguments},?,?)=1"
    clock_params = [now.isoformat(), upper.isoformat()]
    targets = _forecast_quote_targets(conn,now)
    target_ids = tuple(row['match_id'] for row in targets.values())
    priority = ('CASE WHEN m.id IN ('+','.join('?' for _ in target_ids)+') THEN 0 ELSE 1 END,') if target_ids else ''
    # Current due/lease state orders the bounded cohort; it is not claim authority.
    # Keep non-due rows as fallback so an all-not-due cohort retains NO_DUE_ODDS.
    # The transaction in _claim still rereads every selected subject before I/O.
    refresh_join, due_priority = "", ""
    state_columns = {row[1] for row in conn.execute(f"PRAGMA table_info({STATE_TABLE})")}
    if "fixture_id" in state_columns:
        conn.create_function("ns_odds_fixture_key", 2,
            lambda ident, external: _fixture_id({"id": ident, "external_id": external}), deterministic=True)
        conn.create_function("ns_odds_refresh_due", 2,
            lambda due, lease: int(not any(at and at > now for at in (_parse_stamp(due), _parse_stamp(lease)))),
            deterministic=True)
        refresh_join = (f" LEFT JOIN {STATE_TABLE} AS refresh ON "
                        f"refresh.fixture_id=ns_odds_fixture_key(m.id,{external_column})")
        due_column = "refresh.next_due_at" if "next_due_at" in state_columns else "NULL"
        lease_column = "refresh.lease_until" if "lease_until" in state_columns else "NULL"
        due_priority = f"CASE WHEN ns_odds_refresh_due({due_column},{lease_column})=1 THEN 0 ELSE 1 END,"
    projection = ','.join('m.'+name for name in selected)
    sql = (f"SELECT {projection} FROM matches AS m{refresh_join} WHERE {source_clause}{identity_clause}{date_clause}{status_clause}{clock_clause} "
           f"ORDER BY {due_priority}{priority}{order_expr} LIMIT 3000")
    rows = [dict(row) for row in conn.execute(sql, [
        *sorted(SOURCE_ALIASES), *date_params, *status_params, *clock_params, *target_ids])]
    found = {}
    for row in rows:
        fid = _fixture_id(row)
        kickoff = _fixture_clock(row)
        if not fid or not kickoff or kickoff <= now or kickoff > upper:
            continue
        status = _normalized(row.get("status"))
        if status in _TERMINAL_STATUS_KEYS:
            continue
        item = {**row, "fixture_id": fid, "kickoff_at": kickoff}
        current = found.get(fid)
        if current is None or (not current.get("home_team") and item.get("home_team")):
            found[fid] = item
    return sorted(found.values(), key=lambda item: (item["kickoff_at"], item["fixture_id"]))


def _is_1x2_market(name):
    return _normalized(name) in MATCH_WINNER_MARKETS


def _price(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 1 else None


def _outcome_key(label, home, away):
    value = _normalized(label)
    if value in {"home", "local", "1"} or (home and value == _normalized(home)):
        return "home"
    if value in {"draw", "tie", "empate", "x"}:
        return "draw"
    if value in {"away", "visitor", "visiting", "visitante", "2"} or (away and value == _normalized(away)):
        return "away"
    return ""


def _prices_from_bet(bet, home, away):
    values = bet.get("values") if isinstance(bet, dict) else None
    if not isinstance(values, list) or len(values) > 30:
        return None
    prices = {}
    for item in values:
        if not isinstance(item, dict):
            return None
        key = _outcome_key(item.get("value") or item.get("name"), home, away)
        if not key:
            continue
        odd = _price(item.get("odd"))
        if odd is None or (key in prices and not math.isclose(prices[key], odd, rel_tol=1e-9, abs_tol=1e-9)):
            return None
        prices[key] = odd
    return prices if set(prices) == {"home", "draw", "away"} else None


def _provider_time(event):
    return _parse_stamp(event.get("update") or event.get("updated_at"))


def _market_prices(event, match):
    bets = event.get("bets")
    if not isinstance(bets, list) or len(bets) > 100:
        return None
    markets = [bet for bet in bets if isinstance(bet, dict) and _is_1x2_market(bet.get("name"))]
    complete = []
    for bet in markets:
        prices = _prices_from_bet(bet, match.get("home_team"), match.get("away_team"))
        if prices:
            complete.append((bet, prices))
    if not complete:
        return None
    signatures = {tuple(sorted(prices.items())) for _bet, prices in complete}
    if len(signatures) != 1:
        return None
    return complete[0]


def _failure(payload):
    labels = _provider_failure_labels(payload if isinstance(payload, dict) else {})
    shape = _safe_provider_error_shape(payload if isinstance(payload, dict) else {})
    if shape == "ERROR_KEY_ACCESS" and not labels:
        labels = ["ACCESS_RESTRICTED"]
    elif shape == "ERROR_KEY_ACCESS" and labels == ["PROVIDER_RESPONSE"]:
        labels = ["ACCESS_RESTRICTED"]
    safe = safe_failure_categories(labels)
    return safe[0] if safe else "PROVIDER_RESPONSE"


def _ttl(status, failure, cfg):
    if status == "TIME_BUDGET":
        return 30
    if failure:
        if failure == "NETWORK_OR_TIMEOUT":
            return cfg["failure_backoff_seconds"]
        if failure == "RATE_OR_QUOTA":
            return cfg["global_backoff_seconds"]
        return cfg["global_backoff_seconds"] if failure in GLOBAL_FAILURES else cfg["failure_backoff_seconds"]
    return cfg["empty_backoff_seconds"] if status == "NO_DATA" else cfg["refresh_seconds"]


def _finish(conn, item, status, cfg, now, *, failure="", observed=False, inserted=0, quote_updated_at=None):
    due_at = now + timedelta(seconds=_ttl(status, failure, cfg))
    quote_time = _parse_stamp(quote_updated_at)
    fresh_until = None
    renewal_basis = "RECEIPT_POLICY"
    if status == "AVAILABLE" and quote_time is not None:
        try:
            fresh_until = quote_time + timedelta(seconds=cfg["fresh_seconds"])
        except OverflowError:
            fresh_until = None
        if fresh_until is not None and quote_time <= now < fresh_until:
            due_at = min(due_at, fresh_until)
            renewal_basis = "PROVIDER_QUOTE_EXPIRY"
        else:
            # Unchanged/expired or future-dated prices do not gain freshness.
            # Reuse the existing failure delay instead of retrying every tick.
            due_at = now + timedelta(seconds=min(cfg["refresh_seconds"], cfg["failure_backoff_seconds"]))
            renewal_basis = "UNUSABLE_QUOTE_BACKOFF"
    due = _stamp(due_at)
    conn.execute(f"""UPDATE {STATE_TABLE} SET status=?,next_due_at=?,
        last_success_at=CASE WHEN ?='AVAILABLE' THEN ? ELSE last_success_at END,
        provider_observed_at=CASE WHEN ? THEN ? ELSE provider_observed_at END,
        failure_category=?,lease_token='',lease_until=''
        WHERE fixture_id=? AND lease_token=?""",
        (status, due, status, _stamp(now), int(observed), _stamp(now), failure,
         item["fixture_id"], item["lease_token"]))
    if failure in GLOBAL_FAILURES:
        conn.execute(f"""INSERT INTO {STATE_TABLE}
            (fixture_id,status,last_attempt_at,next_due_at,provider_observed_at,failure_category)
            VALUES ('*',?,?,?,?,?) ON CONFLICT(fixture_id) DO UPDATE SET
            status=excluded.status,last_attempt_at=excluded.last_attempt_at,next_due_at=excluded.next_due_at,
            provider_observed_at=excluded.provider_observed_at,failure_category=excluded.failure_category""",
            (status, _stamp(now), due, _stamp(now), failure))
    return {"fixture_id": item["fixture_id"], "status": status, "snapshots_inserted": inserted,
            "failure_category": failure, "next_due_at": due,
            "renewal_basis": renewal_basis, "quote_provider_updated_at": _stamp(quote_time) if quote_time else None,
            "quote_fresh_until": _stamp(fresh_until) if fresh_until else None}


def _pacing_admission(now, budget, used):
    """Release the existing UTC cap over the day, with one two-fixture tick upfront.

    Unused releases carry within this UTC day only. This is local admission,
    never a statement about contracted provider quota or future stored prices.
    """
    utc = now.astimezone(UTC)
    start = utc.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = int((utc - start).total_seconds())
    burst = min(2, budget)
    released = min(budget, burst + elapsed * budget // 86400)
    available = max(0, released - used)
    next_due = None
    if not available and 0 < budget and used < budget:
        needed = used + 1 - burst
        next_seconds = (needed * 86400 + budget - 1) // budget
        next_due = start + timedelta(seconds=next_seconds)
    return available, released, next_due


def _select_due_fairly(due, count, feature_used, now):
    """Keep renewal/discovery turns; split each between current forecasts and ordinary rows.

    Existing committed reservation positions supply four alternating turns without
    new scheduling state. Empty subgroups give their slot back; no new slot is added.
    """
    from engines.api_football_prediction_engine import RECEIPT_TTL
    groups = {(outer,forecast):[] for outer in (0,1) for forecast in (True,False)}
    for item in due:
        previous = _parse_stamp(item.get('last_attempt_at'))
        outer = 0 if previous is not None and previous <= now else 1
        received = _parse_stamp(item.get('forecast_received_at'))
        forecast = received is not None and 0 <= (now-received).total_seconds() < RECEIPT_TTL.total_seconds()
        groups[outer,forecast].append(item)
    for (outer,forecast),items in groups.items():
        if forecast:
            # Keep the existing renewal urgency/age before this bounded tie-break.
            # Ordinary groups and all four reservation turns remain unchanged.
            items.sort(key=(lambda item:(item['kickoff_at'] > now+timedelta(hours=24),item['last_attempt_at'],_forecast_claim_rank(item),item['kickoff_at'],item['fixture_id']))
                       if outer == 0 else (lambda item:(_forecast_claim_rank(item),item['kickoff_at'],item['fixture_id'])))
        else:
            items.sort(key=(lambda item:(item['kickoff_at'] > now+timedelta(hours=24),item['last_attempt_at'],item['kickoff_at'],item['fixture_id']))
                       if outer == 0 else (lambda item:(item['kickoff_at'],item['fixture_id'])))
    positions = {key:0 for key in groups}
    selected = []
    for slot in range(count):
        position = feature_used+slot
        outer,forecast = position % 2,(position // 2) % 2 == 0
        for key in ((outer,forecast),(outer,not forecast),(1-outer,forecast),(1-outer,not forecast)):
            if positions[key] < len(groups[key]):
                selected.append(groups[key][positions[key]])
                positions[key] += 1
                break
    return selected


def _claim(conn, candidates, cfg, env, now, *, allocation_evidence=None):
    if isinstance(allocation_evidence, dict):
        allocation_evidence.clear()
        allocation_evidence.update(sanitize_allocation_receipt(None))
    conn.execute("BEGIN IMMEDIATE")
    global_row = conn.execute(f"SELECT * FROM {STATE_TABLE} WHERE fixture_id='*'").fetchone()
    global_due = _parse_stamp(global_row["next_due_at"]) if global_row else None
    if global_due and global_due > now and global_row["failure_category"]:
        observed = _parse_stamp(global_row["provider_observed_at"])
        if observed and observed > now:
            observed = None
        conn.rollback()
        return [], None, {"status": "PROVIDER_FAILURE_BACKOFF", "failure_category": global_row["failure_category"],
                          "next_due_at": global_row["next_due_at"],
                          "provider_observed_at": _stamp(observed) if observed else ""}, 0, 0, ""

    # Revalidate the cached receipt and current native identity under the same
    # transaction that owns due checks and reservations. It is a scheduling hint.
    targets = _forecast_quote_targets(conn,now)
    due = []
    for item in candidates:
        row = conn.execute(f"SELECT * FROM {STATE_TABLE} WHERE fixture_id=?", (item["fixture_id"],)).fetchone()
        state = dict(row) if row else {}
        lease = _parse_stamp(state.get("lease_until"))
        next_due = _parse_stamp(state.get("next_due_at"))
        if lease and lease > now:
            continue
        if next_due and next_due > now:
            continue
        subject = targets.get(item['fixture_id'])
        bound = bool(subject and str(item.get('id')) == subject['match_id']
                     and item['kickoff_at'] == _parse_stamp(subject['kickoff'])
                     and str(item.get('home_team') or '') == subject['home']
                     and str(item.get('away_team') or '') == subject['away'])
        due.append({**item, "last_attempt_at": state.get("last_attempt_at") or "",
                    "forecast_received_at": subject['received_at'] if bound else '',
                    "forecast_competition_rank": _forecast_claim_rank(subject) if bound else 95})
    if not due:
        conn.rollback()
        return [], None, None, 0, 0, ""

    feature_row = conn.execute(f"SELECT estimated_calls FROM {DAILY_TABLE} WHERE day_utc=?", (now.date().isoformat(),)).fetchone()
    feature_used = 0
    if feature_row:
        stored_estimate = feature_row[0]
        if type(stored_estimate) is not int or stored_estimate < 0:
            raise ValueError("invalid_odds_daily_estimate")
        feature_used = stored_estimate
    from engines.api_football_account_control import adaptive_allocation, VERIFIED_CAPACITY
    allocation = adaptive_allocation(conn,env,now,legacy_feature=cfg["daily_budget"])
    if isinstance(allocation_evidence, dict):
        allocation_evidence.clear()
        allocation_evidence.update(claim_allocation_receipt(allocation, now))
    cfg = {**cfg,"daily_budget":allocation["feature"]}
    feature_remaining = max(0, cfg["daily_budget"] - feature_used)
    madrid_day = now.astimezone(MADRID).date().isoformat()
    shared_budget = usage_guard._budget("API_FOOTBALL_DAILY_CALL_BUDGET", usage_guard.DEFAULT_API_FOOTBALL_DAILY_CALL_BUDGET, env)
    shared_budget = min(shared_budget,allocation["shared"]) if allocation["mode"] != VERIFIED_CAPACITY else allocation["shared"]
    shared_used = usage_guard._recorded_estimate(conn, PROVIDER, madrid_day)
    shared_remaining = max(0, shared_budget - shared_used)
    count = min(cfg["limit"], len(due), feature_remaining, shared_remaining)
    if count <= 0:
        conn.rollback()
        scope = "LOCAL_FEATURE_GUARD" if feature_remaining <= 0 else "LOCAL_APPLICATION_GUARD"
        return [], None, {"status": "DAILY_BUDGET", "budget_scope": scope,
                          "budget_limit": cfg["daily_budget"] if scope == "LOCAL_FEATURE_GUARD" else shared_budget,
                          "budget_used": feature_used if scope == "LOCAL_FEATURE_GUARD" else shared_used,
                          "budget_remaining": 0, "provider_quota_consulted": False}, len(due), 0, ""

    paced_remaining, released, paced_due = _pacing_admission(now, cfg["daily_budget"], feature_used)
    count = min(count, paced_remaining)
    if count <= 0:
        conn.rollback()
        return [], None, {"status": "PACED", "budget_scope": "LOCAL_FEATURE_PACING",
                          "budget_limit": cfg["daily_budget"], "budget_used": feature_used,
                          "budget_remaining": feature_remaining, "budget_released": released,
                          "next_due_at": _stamp(paced_due) if paced_due else "",
                          "provider_quota_consulted": False}, len(due), 0, ""

    selected = _select_due_fairly(due, count, feature_used, now)
    # Selection shares this request's deadline; no reservation has been written.
    if exhausted():
        conn.rollback()
        return [], None, {"status": "TIME_BUDGET",
                          "budget_scope": "LOCAL_REQUEST_TIME_BUDGET"}, len(due), 0, ""
    lease_until = _stamp(now + timedelta(seconds=90))
    for item in selected:
        item["lease_token"] = uuid.uuid4().hex
        conn.execute(f"""INSERT INTO {STATE_TABLE}
            (fixture_id,status,last_attempt_at,lease_token,lease_until)
            VALUES (?,'FETCHING',?,?,?) ON CONFLICT(fixture_id) DO UPDATE SET
            status='FETCHING',last_attempt_at=excluded.last_attempt_at,
            lease_token=excluded.lease_token,lease_until=excluded.lease_until""",
            (item["fixture_id"], _stamp(now), item["lease_token"], lease_until))
    conn.execute(f"""INSERT INTO {DAILY_TABLE}(day_utc,estimated_calls,actual_calls,updated_at)
        VALUES (?,?,0,?) ON CONFLICT(day_utc) DO UPDATE SET
        estimated_calls=estimated_calls+excluded.estimated_calls,updated_at=excluded.updated_at""",
        (now.date().isoformat(), count, _stamp(now)))
    reservation = conn.execute("""INSERT INTO api_usage_guard
        (provider,window_key,job_key,estimated_calls,actual_calls,status,details_json,created_at)
        VALUES (?,?,?,?,0,'ALLOWED',?,?)""", (PROVIDER, madrid_day, "api_football_odds_fixture",
        count, json.dumps({"usage_scope": "LOCAL_GUARD_RESERVATIONS_NOT_PROVIDER_QUOTA", "utc_feature_cap": cfg["daily_budget"]}), _stamp(now))).lastrowid
    conn.commit()
    return selected, reservation, None, len(due), count, now.date().isoformat()


def _persist_1x2_fixture(conn, item, event, observed_at, snapshot_callback=None):
    bookmakers = event.get("bookmakers")
    if not isinstance(bookmakers, list) or len(bookmakers) > 60:
        return {"status": "NO_DATA", "inserted": 0, "valid": 0, "skipped": 0, "callback_errors": 0, "capture_reason": "BOOKMAKERS_UNAVAILABLE"}
    fixture = event.get("fixture") if isinstance(event.get("fixture"), dict) else {}
    if str(fixture.get("id") or "") != item["fixture_id"]:
        return {"status": "INVALID_RESPONSE", "inserted": 0, "valid": 0, "skipped": 0, "callback_errors": 0, "capture_reason": "INVALID_FIXTURE_RESPONSE"}
    update = _provider_time(event)
    if not update:
        return {"status": "INVALID_RESPONSE", "inserted": 0, "valid": 0, "skipped": 0, "callback_errors": 0, "capture_reason": "INVALID_PROVIDER_QUOTE_CLOCK"}
    update_text = _stamp(update)
    inserted = valid = skipped = callback_errors = 0
    for bookmaker in bookmakers:
        if not isinstance(bookmaker, dict):
            skipped += 1
            continue
        name = str(bookmaker.get("name") or "").strip()[:160]
        if not name:
            skipped += 1
            continue
        selected = _market_prices(bookmaker, item)
        if not selected:
            skipped += 1
            continue
        bet, prices = selected
        valid += 1
        book_id = str(bookmaker.get("id") or name)[:80]
        market_id = str(bet.get("id") or "")[:80]
        outcome_rows = [
            {"name": item.get("home_team") or "Home", "price": prices["home"]},
            {"name": "Draw", "price": prices["draw"]},
            {"name": item.get("away_team") or "Away", "price": prices["away"]},
        ]
        snapshot = {
            "provider": "API-Football", "source": "API-Football", "bookmaker": name,
            "bookmaker_id": book_id, "market": "1X2", "market_id": market_id,
            "home": prices["home"], "draw": prices["draw"], "away": prices["away"],
            "outcomes": outcome_rows, "odds_updated_at": update_text, "last_update": update_text,
        }
        identity_material = json.dumps([item["fixture_id"], book_id, market_id, update_text,
                                        prices["home"], prices["draw"], prices["away"]],
                                       ensure_ascii=False, separators=(",", ":"))
        snapshot_id = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()[:40]
        existed = conn.execute("SELECT 1 FROM odds_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        conn.execute("""INSERT OR IGNORE INTO odds_snapshots
            (id,match_id,external_id,source,sport_key,league_name,bookmaker,market,
             home_team,away_team,home_price,draw_price,away_price,commence_time,payload_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (snapshot_id, item["id"], item["fixture_id"], "API-Football", "soccer",
             str(item.get("league_name") or item.get("competition_name") or "")[:160], name, "1x2",
             str(item.get("home_team") or "")[:160], str(item.get("away_team") or "")[:160],
             format(prices["home"], ".12g"), format(prices["draw"], ".12g"), format(prices["away"], ".12g"),
             str(item.get("kickoff_iso") or item.get("match_date") or "")[:80],
             json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))[:5000], _stamp(observed_at)))
        if not existed:
            inserted += 1
        old = conn.execute("SELECT odds_updated_at FROM matches WHERE id=?", (item["id"],)).fetchone()
        old_time = _parse_stamp(old[0]) if old and old[0] else None
        if old_time is None or update >= old_time:
            conn.execute("UPDATE matches SET bookmaker=?,odds_h2h_json=?,odds_updated_at=? WHERE id=?",
                         (name, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))[:5000], update_text, item["id"]))
            if snapshot_callback is not None:
                try:
                    snapshot_callback(conn.cursor(), item["id"], snapshot_id)
                except Exception:
                    callback_errors += 1
    status = "AVAILABLE" if valid else "NO_DATA"
    capture_reason = ("SNAPSHOT_INSERTED" if inserted else "EXACT_SNAPSHOT_ALREADY_STORED") if valid else (
        "NO_VERIFIED_1X2" if bookmakers else "BOOKMAKERS_UNAVAILABLE")
    return {"status": status, "inserted": inserted, "valid": valid, "skipped": skipped,
            "capture_reason": capture_reason, "callback_errors": callback_errors, "quote_updated_at": update_text if valid else None}


def _exact_dc_price(value):
    raw = str(value).strip().replace(',', '.')
    if type(value) is bool or len(raw) > 32 or (not re.fullmatch('[0-9]+(?:\\.[0-9]+)?', raw)):
        return None
    price = Decimal(raw)
    if not price.is_finite() or not 1 < price <= 1000:
        return None
    rendered = format(price, 'f')
    return rendered.rstrip('0').rstrip('.') if '.' in rendered else rendered

def _dc_prices(bookmaker):
    bets = bookmaker.get('bets')
    if not isinstance(bets, list) or len(bets) > 100:
        return None
    candidates = []
    aliases = {'home/draw': '1X', '1x': '1X', 'draw/away': 'X2', 'x2': 'X2', 'home/away': '12', '12': '12'}
    for bet in bets:
        if exhausted():
            return None
        if not isinstance(bet, dict):
            continue
        name = ''.join(str(bet.get('name') or '').casefold().replace('_', ' ').replace('-', ' ').split())
        if name != 'doublechance':
            continue
        values = bet.get('values')
        prices = {}
        if not isinstance(values, list) or len(values) > 30:
            return None
        for value in values:
            if exhausted():
                return None
            if not isinstance(value, dict):
                return None
            selection = aliases.get(str(value.get('value') or '').strip().casefold())
            rendered = _exact_dc_price(value.get('odd'))
            if selection is None or rendered is None:
                return None
            if selection in prices and prices[selection] != rendered:
                return None
            prices[selection] = rendered
        if set(prices) != {'1X', 'X2', '12'}:
            return None
        market_id = str(bet.get('id') or '')[:80]
        if type(bet.get('id')) is bool:
            return None
        candidates.append((market_id, prices))
    signatures = {(mid, tuple(sorted(prices.items()))) for mid, prices in candidates}
    return candidates[0] if candidates and len(signatures) == 1 else None

def _persist_fixture(conn, item, event, observed_at, snapshot_callback=None):
    result = _persist_1x2_fixture(conn, item, event, observed_at, snapshot_callback)
    if exhausted():
        return {**result, 'dc_deferred': 'TIME_BUDGET'}
    books = event.get('bookmakers')
    fixture = event.get('fixture')
    update = _provider_time(event)
    if result.get('status') == 'INVALID_RESPONSE' or not isinstance(books, list) or len(books) > 60 or (not isinstance(fixture, dict)) or (str(fixture.get('id') or '') != item['fixture_id']) or (update is None):
        return result
    columns = {row[1]: row for row in conn.execute('PRAGMA table_info(odds_snapshots)')}
    if any((name not in columns or columns[name][3] for name in ('home_price', 'draw_price', 'away_price'))):
        return {**result, 'dc_deferred': 'INCOMPATIBLE_NULL_PRICE_SCHEMA'}
    groups = {}
    conflicts = set()
    for book in books:
        if exhausted():
            return {**result, 'dc_deferred': 'TIME_BUDGET'}
        if not isinstance(book, dict):
            continue
        name = str(book.get('name') or '').strip()[:160]
        parsed = _dc_prices(book)
        if exhausted():
            return {**result, 'dc_deferred': 'TIME_BUDGET'}
        if not name:
            continue
        if parsed is None:
            bets = book.get('bets')
            explicit_or_unknown = not isinstance(bets, list) or len(bets) > 100 or any((isinstance(bet, dict) and ''.join(str(bet.get('name') or '').casefold().replace('_', ' ').replace('-', ' ').split()) == 'doublechance' for bet in bets))
            if explicit_or_unknown:
                conflicts.add(name.casefold())
            continue
        book_id = str(book.get('id') or name)[:80]
        if type(book.get('id')) is bool:
            conflicts.add(name.casefold())
            continue
        mid, prices = parsed
        key = name.casefold()
        proposal = (book_id, mid, prices, name)
        if key in groups and groups[key] != proposal:
            conflicts.add(key)
        else:
            groups[key] = proposal
    inserted = valid = 0
    update_text = _stamp(update)
    room = max(0, 60 - int(result.get('valid') or 0))
    if room <= 0 or not any((key not in conflicts for key in groups)):
        return result
    if exhausted():
        return {**result, 'dc_deferred': 'TIME_BUDGET'}
    conn.execute('PRAGMA busy_timeout=' + str(sqlite_busy_timeout(500)))
    if not conn.in_transaction:
        conn.execute('BEGIN')
    conn.execute('SAVEPOINT ns_owned_dc_write')
    try:
        for key, (book_id, mid, prices, name) in groups.items():
            if exhausted():
                raise CronTimeBudget()
            if key in conflicts or valid >= room:
                continue
            body = {'provider': 'API-Football', 'source': 'API-Football', 'market': 'double_chance', 'market_id': mid, 'bookmaker': name, 'bookmaker_id': book_id, 'prices': prices, 'odds_updated_at': update_text, 'last_update': update_text}
            packed = json.dumps(body, ensure_ascii=False, separators=(',', ':'))
            if len(packed.encode('utf-8')) > 5000:
                continue
            material = json.dumps(['double_chance', item['fixture_id'], book_id, mid, update_text, sorted(prices.items())], ensure_ascii=False, separators=(',', ':'))
            sid = hashlib.sha256(material.encode()).hexdigest()[:40]
            existed = conn.execute('SELECT 1 FROM odds_snapshots WHERE id=?', (sid,)).fetchone()
            written = conn.execute('INSERT OR IGNORE INTO odds_snapshots\n                    (id,match_id,external_id,source,sport_key,league_name,bookmaker,market,\n                     home_team,away_team,home_price,draw_price,away_price,commence_time,payload_json,created_at)\n                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (sid, item['id'], item['fixture_id'], 'API-Football', 'soccer', str(item.get('league_name') or item.get('competition_name') or '')[:160], name, 'double_chance', str(item.get('home_team') or '')[:160], str(item.get('away_team') or '')[:160], None, None, None, str(item.get('kickoff_iso') or item.get('match_date') or '')[:80], packed, _stamp(observed_at)))
            if written.rowcount != 1 and (not existed):
                continue
            inserted += int(written.rowcount == 1)
            valid += 1
    except (sqlite3.Error, CronTimeBudget) as exc:
        if not conn.in_transaction:
            raise
        conn.execute('ROLLBACK TO ns_owned_dc_write')
        conn.execute('RELEASE ns_owned_dc_write')
        return {**result, 'dc_deferred': 'TIME_BUDGET' if isinstance(exc, CronTimeBudget) else 'STORAGE_UNAVAILABLE'}
    else:
        conn.execute('RELEASE ns_owned_dc_write')
    if not valid:
        return result
    return {**result, 'status': 'AVAILABLE', 'inserted': result['inserted'] + inserted, 'valid': result['valid'], 'dc_inserted': inserted, 'dc_valid': valid, 'capture_reason': 'SNAPSHOT_INSERTED' if result['inserted'] + inserted else 'EXACT_SNAPSHOT_ALREADY_STORED', 'quote_updated_at': update_text}


def _settle_usage(conn, reservation, feature_day, reserved, actual_calls, *, release_unused):
    """Settle the admitted run once on its owned connection, even after a write error.

    Never retry a provider request or refund a physical attempt. Unknown settlement
    remains explicit; an uncertain commit may have released known unused slots,
    but every charged attempt stays covered. Error-interrupted loops release none.
    """
    try:
        conn.execute('PRAGMA busy_timeout='+str(sqlite_busy_timeout(500)))
        with conn:
            guard = conn.execute('UPDATE api_usage_guard SET actual_calls=? WHERE id=?', (actual_calls,reservation))
            daily = conn.execute(f'UPDATE {DAILY_TABLE} SET actual_calls=actual_calls+?,updated_at=? WHERE day_utc=?',
                                 (actual_calls,_stamp(_now()),feature_day))
            if guard.rowcount != 1 or daily.rowcount != 1:
                raise sqlite3.OperationalError('usage reservation no longer bound')
            if release_unused and actual_calls < reserved:
                delta = reserved-actual_calls
                conn.execute('UPDATE api_usage_guard SET estimated_calls=? WHERE id=?', (actual_calls,reservation))
                conn.execute(f'UPDATE {DAILY_TABLE} SET estimated_calls=MAX(0,estimated_calls-?),updated_at=? WHERE day_utc=?',
                             (delta,_stamp(_now()),feature_day))
        return 'PERSISTED'
    except CronTimeBudget:
        return 'TIME_BUDGET'
    except (sqlite3.Error,OSError,ValueError,TypeError,OverflowError):
        return 'UNKNOWN'


def refresh_api_football_odds_if_due(db_path, *, limit=None, env=None, transport=None, snapshot_callback=None):
    """Refresh only due, upcoming API-Football fixtures; never force-bypass cache or caps."""
    env = os.environ if env is None else env
    cfg = _settings(env, limit)
    configured, enabled = _configured(env), _enabled(env)
    result = {"ok": True, "status": "NO_DUE_ODDS", "account_allocation": sanitize_allocation_receipt(None), "configured": configured, "enabled": enabled,
              "skipped": True, "external_calls": 0, "processed": 0, "fixtures_count": 0,
              "snapshots_inserted": 0, "eligible_count": 0, "due_count": 0,
              "provider_http": None, "provider_http_statuses": [],
              "selected_fixture_ids": [], "provider_observation_current": False,
              "provider_observed_at": "", "provider_quota_consulted": False,
              "budget_scope": "LOCAL_GUARD_RESERVATIONS_NOT_PROVIDER_QUOTA", "items": [], "errors": []}
    if not configured:
        return {**result, "status": "NOT_CONFIGURED", "disabled": True}
    if not enabled or not cfg["limit"]:
        return {**result, "status": "DISABLED", "disabled": True}
    if _offline_safe(env):
        return {**result, "status": "OFFLINE_SAFE", "enabled": False, "disabled": True}
    if exhausted():
        return {**result, "status": "TIME_BUDGET"}

    try:
        with closing(_connect(db_path)) as conn:
            if not _table_exists(conn, "odds_snapshots"):
                raise sqlite3.OperationalError("odds snapshot store unavailable")
            with conn:
                _ensure_schema(conn)
            now = _now()
            candidates = _candidates(conn, now, cfg["days_ahead"])
            result["eligible_count"] = len(candidates)
            if not candidates:
                return {**result, "status": "SKIPPED_NO_API_FOOTBALL_FIXTURE"}
            # Local candidate reads share the original provider deadline.
            # Do not create a lease/reservation when that budget is already gone.
            if exhausted():
                return {**result, "status": "TIME_BUDGET"}
            selected, reservation, blocked, due_count, reserved, feature_day = _claim(conn, candidates, cfg, env, now, allocation_evidence=result["account_allocation"])
            result["due_count"] = due_count
            if blocked:
                failure = str(blocked.get("failure_category") or "")
                return {**result, "ok": not bool(failure), "status": blocked.get("status") or "DAILY_BUDGET",
                        "skipped": True, "provider_failure_backoff": bool(failure),
                        "failure_category": failure, "failure_categories": [failure] if failure else [],
                        "reason_code": ("LOCAL_APPLICATION_BUDGET_EXHAUSTED" if blocked.get("status") == "DAILY_BUDGET"
                                        else "LOCAL_FEATURE_PACING" if blocked.get("status") == "PACED" else ""),
                        "budget_scope": blocked.get("budget_scope") or "PROVIDER_FAILURE_BACKOFF",
                        "budget_limit": blocked.get("budget_limit"), "budget_used": blocked.get("budget_used"),
                        "budget_remaining": blocked.get("budget_remaining"),
                        "provider_quota_consulted": False,
                        "provider_observed_at": blocked.get("provider_observed_at") or "",
                        "retry_after": blocked.get("next_due_at") or ""}
            if not selected:
                return {**result, "status": "NO_DUE_ODDS"}

            result.update(skipped=False, selected_fixture_ids=[item["fixture_id"] for item in selected])
            caller = transport or _api_get
            stop = False
            loop_finished = False
            result['local_usage_settlement'] = 'PENDING'
            try:
                for item in selected:
                    if exhausted() or stop:
                        with conn:
                            result["items"].append(_finish(conn, item, "TIME_BUDGET" if not stop else "DEFERRED_PROVIDER_FAILURE",
                                                            cfg, _now(), observed=False))
                        continue
                    try:
                        payload = caller("odds", {"fixture": item["fixture_id"]}, timeout=4)
                        if isinstance(payload, dict) and type(payload.get("external_calls")) is int and payload["external_calls"] == 0:
                            with conn:
                                result["items"].append(_finish(conn, item, "OFFLINE_SAFE", cfg, _now(), observed=False))
                            continue
                        result["external_calls"] += 1
                    except CronTimeBudget as exc:
                        if getattr(exc,"reason_code","").startswith("LOCAL_ACCOUNT_"):
                            result["reason_code"] = exc.reason_code
                        attempted_calls = max(0, int(getattr(exc, "external_calls", 0) or 0))
                        result["external_calls"] += attempted_calls
                        result["provider_http_statuses"].extend([None] * attempted_calls)
                        with conn:
                            result["items"].append(_finish(conn, item, "TIME_BUDGET", cfg, _now(), observed=False))
                        continue
                    except Exception:
                        # _api_get returns transport failures as closed error labels;
                        # an unexpected transport exception is conservatively charged.
                        result["external_calls"] += 1
                        payload = {"ok": False, "error": "PROVIDER_RESPONSE"}

                    http_status = payload.get("http_status") if isinstance(payload, dict) else None
                    if type(http_status) is not int or not 100 <= http_status <= 599:
                        http_status = None
                    result["provider_http_statuses"].append(http_status)
                    observed_http = result["provider_http_statuses"]
                    result["provider_http"] = (
                        observed_http[0]
                        if observed_http and observed_http[0] is not None
                        and all(status == observed_http[0] for status in observed_http)
                        else None
                    )

                    observed_at = _now()
                    result.update(provider_observation_current=True, provider_observed_at=_stamp(observed_at))
                    if not isinstance(payload, dict) or (payload.get("ok") and not isinstance(payload.get("response"), list)):
                        payload = {"ok": False, "errors": {"response": "INVALID_RESPONSE_SHAPE"}}
                    if not payload.get("ok"):
                        failure = _failure(payload)
                        with conn:
                            result["items"].append(_finish(conn, item, "PROVIDER_FAILURE_" + failure, cfg,
                                                            observed_at, failure=failure, observed=True))
                        result["failure_categories"] = sorted(set(result.get("failure_categories", []) + [failure]))
                        stop = failure in GLOBAL_FAILURES
                        continue

                    responses = payload.get("response")
                    if len(responses) > 20 or any(not isinstance(row, dict) for row in responses):
                        with conn:
                            result["items"].append(_finish(conn, item, "PROVIDER_FAILURE_INVALID_RESPONSE", cfg,
                                                            observed_at, failure="PROVIDER_RESPONSE", observed=True))
                        result["failure_categories"] = sorted(set(result.get("failure_categories", []) + ["PROVIDER_RESPONSE"]))
                        continue
                    matches = [row for row in responses if isinstance(row.get("fixture"), dict)
                               and str(row["fixture"].get("id") or "") == item["fixture_id"]]
                    if len(matches) > 1:
                        outcome = {"status": "INVALID_RESPONSE", "inserted": 0, "valid": 0, "skipped": 0, "callback_errors": 0,
                                   "capture_reason": "INVALID_FIXTURE_RESPONSE"}
                    elif not matches:
                        outcome = {"status": "NO_DATA", "inserted": 0, "valid": 0, "skipped": 0, "callback_errors": 0,
                                   "capture_reason": "FIXTURE_NOT_RETURNED" if responses else "EMPTY_PROVIDER_RESPONSE"}
                    else:
                        with conn:
                            outcome = _persist_fixture(conn, item, matches[0], observed_at, snapshot_callback)
                    if outcome["status"] == "INVALID_RESPONSE":
                        with conn:
                            finished = _finish(conn, item, "PROVIDER_FAILURE_INVALID_RESPONSE", cfg,
                                               observed_at, failure="PROVIDER_RESPONSE", observed=True)
                            finished["capture_reason"] = outcome["capture_reason"]
                            result["items"].append(finished)
                        result["failure_categories"] = sorted(set(result.get("failure_categories", []) + ["PROVIDER_RESPONSE"]))
                    else:
                        with conn:
                            finished = _finish(conn, item, outcome["status"], cfg, observed_at,
                                               observed=True, inserted=outcome["inserted"],
                                               quote_updated_at=outcome.get("quote_updated_at"))
                            finished.update({"capture_reason": outcome["capture_reason"],
                                             "bookmakers_received": len(matches[0].get("bookmakers") or []) if matches else 0,
                                             "bookmakers_with_1x2": outcome["valid"],
                                             "market_forecast_snapshot_errors": outcome["callback_errors"]})
                            result["items"].append(finished)
                        result["snapshots_inserted"] += outcome["inserted"]
                        result["bookmakers_with_1x2"] = result.get("bookmakers_with_1x2", 0) + outcome["valid"]

                loop_finished = True
            finally:
                settled = _settle_usage(conn, reservation, feature_day, reserved,
                                        result['external_calls'], release_unused=loop_finished)
                result['local_usage_settlement'] = settled
                if settled != 'PERSISTED':
                    result.update(ok=False, status='TIME_BUDGET' if settled == 'TIME_BUDGET' else 'LOCAL_STORAGE_UNAVAILABLE',
                                  errors=['API_FOOTBALL_ODDS_USAGE_SETTLEMENT_UNCONFIRMED'])
    except CronTimeBudget as exc:
        result["external_calls"] += max(0, int(getattr(exc, "external_calls", 0) or 0))
        result["status"] = "TIME_BUDGET"
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        result.update(ok=False, status="LOCAL_STORAGE_UNAVAILABLE", errors=["API_FOOTBALL_ODDS_LOCAL_STORAGE_UNAVAILABLE"])

    items = result["items"]
    result["processed"] = sum(item["status"] in {"AVAILABLE", "NO_DATA"} for item in items)
    result["fixtures_count"] = sum(item["status"] == "AVAILABLE" for item in items)
    result["failed_count"] = sum(item["status"].startswith("PROVIDER_FAILURE_") for item in items)
    result["data_contributed"] = result["snapshots_inserted"] > 0
    if result['status'] in {'LOCAL_STORAGE_UNAVAILABLE','TIME_BUDGET'}:
        # A committed quote is still data; it does not prove usage settlement.
        result.update(ok=False,
                      status='PARTIAL' if result['data_contributed'] else result['status'])
    elif result["failed_count"]:
        result.update(ok=result["data_contributed"], status="PARTIAL" if result["data_contributed"] else "PROVIDER_FAILURE",
                      errors=result.get("failure_categories") or ["PROVIDER_RESPONSE"])
    elif result["data_contributed"]:
        result["status"] = "OK"
    elif any(item["status"] == "NO_DATA" for item in items):
        result["status"] = "NO_DATA"
    elif any(item["status"] == "TIME_BUDGET" for item in items):
        result["status"] = "TIME_BUDGET"
    elif items:
        result["status"] = "PARTIAL"
    return result


def odds_runtime_status(db_path, env=None):
    """Read stored odds-sync evidence and local reservations without making requests."""
    env = os.environ if env is None else env
    cfg = _settings(env, None)
    result = {"configured": _configured(env), "enabled": _enabled(env),
              "last_status": "NOT_OBSERVED", "last_attempt_at": "", "last_success_at": "",
              "provider_observed_at": "", "failure_category": "", "fixtures_seen": 0,
              "snapshots_inserted": 0, "utc_day": _now().date().isoformat(),
              "local_daily_budget": cfg["daily_budget"], "local_daily_estimated_calls": None,
              "local_daily_actual_calls": None, "local_daily_remaining_estimate": None,
              "snapshots_total": 0,
              "usage_scope": "LOCAL_APPLICATION_GUARD_NOT_PROVIDER_QUOTA",
              "provider_quota_consulted": False, "read_only": True}
    try:
        path = Path(db_path).expanduser().resolve()
        if not path.is_file():
            return result
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            from engines.api_football_account_control import adaptive_allocation
            allocation=adaptive_allocation(conn,env,_now(),legacy_feature=cfg["daily_budget"])
            cfg={**cfg,"daily_budget":allocation["feature"]}
            result.update(local_daily_budget=cfg["daily_budget"],account_policy_mode=allocation["mode"],
                          account_numeric_capacity_observation=allocation["numeric_capacity_observation"],
                          account_subscription_observation=allocation["subscription_observation"])
            if _table_exists(conn, STATE_TABLE):
                row = conn.execute(f"SELECT * FROM {STATE_TABLE} WHERE fixture_id!='*' ORDER BY last_attempt_at DESC LIMIT 1").fetchone()
                if row:
                    item = dict(row)
                    result.update(last_status=item.get("status") or "NOT_OBSERVED",
                                  last_attempt_at=item.get("last_attempt_at") or "",
                                  last_success_at=item.get("last_success_at") or "",
                                  provider_observed_at=item.get("provider_observed_at") or "",
                                  failure_category=(safe_failure_categories(item.get("failure_category")) or [""])[0])
                result["fixtures_seen"] = max(0, int(conn.execute(f"SELECT COUNT(*) FROM {STATE_TABLE} WHERE fixture_id!='*'").fetchone()[0]))
            if _table_exists(conn, DAILY_TABLE):
                row = conn.execute(f"SELECT estimated_calls,actual_calls FROM {DAILY_TABLE} WHERE day_utc=?",
                                   (result["utc_day"],)).fetchone()
                if row:
                    estimated = max(0, int(row[0]))
                    actual = max(0, int(row[1]))
                    result.update(local_daily_estimated_calls=estimated,
                                  local_daily_actual_calls=actual,
                                  local_daily_remaining_estimate=max(0, cfg["daily_budget"] - estimated))
            if _table_exists(conn, "odds_snapshots"):
                row = conn.execute("SELECT COUNT(*) FROM odds_snapshots WHERE source='API-Football'").fetchone()
                result["snapshots_total"] = max(0, int(row[0] or 0))
                result["snapshots_inserted"] = result["snapshots_total"]
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        result["last_status"] = "READ_UNAVAILABLE"
    return result

