"""API-Football forecasts: bounded receipts, never approvals or SHARK scores.
Only the existing deep runner may write; reads never initialize or call a provider.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

TABLE = "api_football_prediction_receipts"
CONTRACT = "API-FOOTBALL-PREDICTION-RECEIPT-V1"
MAX_ROWS, MAX_BYTES = 2048, 8192
RECEIPT_TTL = timedelta(hours=24)


def utc_now():
    return datetime.now(timezone.utc)


def clock(value):
    try:
        value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def ident(value):
    return str(value) if type(value) in (str, int) and re.fullmatch(r"[1-9][0-9]{0,23}", str(value)) else None


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def native_match(row, now):
    """Original fixture, ordered teams, competition and exact kickoff must agree."""
    try:
        raw = json.loads(row.get("raw_json") or "{}")
        fixture, teams, league = raw["fixture"], raw["teams"], raw["league"]
        fid, kickoff = ident(fixture["id"]), clock(row.get("kickoff_iso"))
        home, away = ident(teams["home"]["id"]), ident(teams["away"]["id"])
        lid = ident(league["id"])
        if (not fid or row.get("id") != "af-" + fid or str(row.get("external_id")) != fid
                or str(row.get("source", "")).casefold().replace("-", "_") not in
                   {"api_football", "api_football_live", "api_sports", "api_sports_api_football"}
                or not home or not away or home == away or not lid or not kickoff
                or not now < kickoff <= now + timedelta(days=3)
                or clock(fixture.get("date")) != kickoff
                or str(row.get("home_team_id")) != home or str(row.get("away_team_id")) != away
                or str(row.get("competition_id") or row.get("league_id")) != lid
                or not re.fullmatch(r"[0-9]{4}", str(league.get("season")))
                or str(row.get("season")) != str(league.get("season"))
                or not row.get("home_team") or not row.get("away_team")
                or str(row.get("status", "")).upper() != "NS"
                or fixture.get("status", {}).get("short") != "NS"):
            return None
        if league.get("coverage", {}).get("predictions") is False:
            return None
        return {"fixture_id": fid, "match_id": row["id"], "home_team_id": home, "away_team_id": away,
                "league_id": lid, "season": str(league.get("season") or ""),
                "kickoff": kickoff.isoformat(), "home": str(row["home_team"])[:160],
                "away": str(row["away_team"])[:160]}
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        return None


def canonical(conn, match_id, now):
    row = conn.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
    return native_match(dict(row), now) if row else None


def percentage(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,4})?%", value):
        raise ValueError("INVALID_PERCENT")
    if not 0 <= Decimal(value[:-1]) <= 100:
        raise ValueError("INVALID_PERCENT")
    return value


def parse_response(payload, subject):
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return "PROVIDER_UNAVAILABLE", None
    response, raw = payload.get("response"), payload.get("raw")
    if (not isinstance(raw, dict) or raw.get("get") != "predictions"
            or not isinstance(raw.get("parameters"), dict)
            or ident(raw["parameters"].get("fixture")) != subject["fixture_id"]
            or raw.get("errors") or not isinstance(response, list) or len(response) > 1):
        return "INVALID_IDENTITY", None
    if not response:
        return "NO_DATA", None
    try:
        item = response[0]
        if (ident(item["teams"]["home"]["id"]) != subject["home_team_id"]
                or ident(item["teams"]["away"]["id"]) != subject["away_team_id"]
                or ident(item["league"]["id"]) != subject["league_id"]
                or str(item["league"].get("season") or "") != subject["season"]):
            return "INVALID_IDENTITY", None
        data = item["predictions"]
        winner = data.get("winner")
        if winner is not None and not isinstance(winner, dict):
            return "INVALID_RESPONSE", None
        winner = winner or {}
        winner_id = ident(winner.get("id"))
        if winner.get("id") is not None and winner_id not in {subject["home_team_id"], subject["away_team_id"]}:
            return "INVALID_IDENTITY", None
        double = data.get("win_or_draw")
        if double is not None and type(double) is not bool:
            return "INVALID_RESPONSE", None
        percents = data.get("percent")
        if percents is not None and not isinstance(percents, dict):
            return "INVALID_RESPONSE", None
        percents = percents or {}
        values = {side: percentage(percents.get(side)) for side in ("home", "draw", "away")}
        known = [Decimal(v[:-1]) for v in values.values() if v is not None]
        if len(known) == 3 and abs(sum(known) - 100) > Decimal("0.1"):
            return "INVALID_RESPONSE", None
        advice = data.get("advice")
        if advice is not None and (not isinstance(advice, str) or len(advice) > 1000
                                   or re.search(r"[\x00-\x1f\x7f]", advice)):
            return "INVALID_RESPONSE", None
        if not winner_id and not advice and not known:
            return "NO_DATA", None
        side = "1" if winner_id == subject["home_team_id"] else "2" if winner_id == subject["away_team_id"] else None
        market = "DOUBLE_CHANCE" if side and double is True else "1X2" if side and double is False else None
        selection = ("1X" if side == "1" else "X2") if market == "DOUBLE_CHANCE" else side if market == "1X2" else None
        return "AVAILABLE", {"winner_id": winner_id, "win_or_draw": double, "market": market,
                             "selection": selection, "percent": values, "advice": advice,
                             "source": "API-Football", "generation_at": None,
                             "calibrated_for_shark": False, "can_publish": False}
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return "INVALID_RESPONSE", None


def ensure_schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
        fixture_id TEXT PRIMARY KEY, match_id TEXT NOT NULL, identity_json TEXT NOT NULL,
        received_at TEXT, status TEXT, forecast_json TEXT, payload_hash TEXT,
        next_due_at TEXT, lease_token TEXT, lease_until TEXT)""")


def prediction_defer_reason(conn, row, now):
    """Read-only precheck, never authority: sync_prediction rechecks under its lease."""
    from engines import api_usage_guard_engine as usage
    from engines.api_football_account_control import adaptive_allocation
    subject = canonical(conn, row.get("internal_match_id") or row.get("id"), now)
    if not subject:
        return "unverified_prematch_identity"
    previous = conn.execute(f"SELECT * FROM {TABLE} WHERE fixture_id=?", (subject["fixture_id"],)).fetchone()
    if previous and any((clock(previous[field]) or now) > now for field in ("next_due_at", "lease_until")):
        return "not_due_or_leased"
    if not previous and conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0] >= MAX_ROWS:
        return "store_capacity"
    budget = usage._budget("API_FOOTBALL_DAILY_CALL_BUDGET", usage.DEFAULT_API_FOOTBALL_DAILY_CALL_BUDGET, os.environ)
    allocation = adaptive_allocation(conn, os.environ, now, legacy_shared=budget)
    day = now.astimezone(usage.TZ).date().isoformat()
    if usage._recorded_estimate(conn, "api_football", day) >= allocation["shared"]:
        return "shared_budget"
    return None


def receipt_store_full(conn):
    """Bounded scheduling hint only; the writer still checks atomically."""
    return conn.execute(f"SELECT 1 FROM {TABLE} LIMIT 1 OFFSET ?", (MAX_ROWS-1,)).fetchone() is not None


def due_prediction_rows(path, candidates, *, now=None):
    """Bounded RO scheduling hint for the existing natural runner; no acquisition."""
    if type(candidates) not in (list, tuple) or len(candidates) > 160:
        return []
    at = clock(now) if now is not None else utc_now()
    if at is None or not Path(path).is_file():
        return []
    from engines.cron_request_budget import exhausted, CronTimeBudget
    selected = []
    for row in candidates:
        if exhausted():
            return []
        subject = native_match(row, at)
        if subject:
            selected.append((row, subject))
    if not selected:
        return []
    try:
        from engines.cron_request_budget import sqlite_busy_timeout
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True,
                                     timeout=sqlite_busy_timeout(500) / 1000)) as conn:
            conn.row_factory = sqlite3.Row
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
            full = bool(exists and receipt_store_full(conn))
            ids = tuple(dict.fromkeys(subject["fixture_id"] for _, subject in selected))
            previous = ({row["fixture_id"]: row for row in conn.execute(
                f"SELECT fixture_id,next_due_at,lease_until FROM {TABLE} WHERE fixture_id IN ("+
                ",".join("?" for _ in ids)+")", ids)} if exists else {})
        return [row for row, subject in selected if
            (subject["fixture_id"] in previous or not full) and
            (subject["fixture_id"] not in previous or not any(
                (clock(previous[subject["fixture_id"]][field]) or at) > at
                for field in ("next_due_at", "lease_until")))]
    except (sqlite3.Error, OSError, ValueError, TypeError, CronTimeBudget):
        return []


def sync_prediction(conn, row, transport, now):
    """Persist one forecast under the natural runner cap, shared guard and atomic lease."""
    from engines import api_usage_guard_engine as usage
    from engines.api_football_account_control import adaptive_allocation
    conn.execute("BEGIN IMMEDIATE")
    try:
        subject = canonical(conn, row.get("internal_match_id") or row.get("id"), now)
        if not subject:
            conn.rollback()
            return 0, None, {"requested": False, "reason": "unverified_prematch_identity", "external_calls": 0}
        previous = conn.execute(f"SELECT * FROM {TABLE} WHERE fixture_id=?", (subject["fixture_id"],)).fetchone()
        if previous and any((clock(previous[field]) or now) > now for field in ("next_due_at", "lease_until")):
            conn.rollback()
            return 0, None, {"requested": False, "reason": "not_due_or_leased", "external_calls": 0}
        if not previous and conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0] >= MAX_ROWS:
            conn.rollback()
            return 0, None, {"requested": False, "reason": "store_capacity", "external_calls": 0}
        budget = usage._budget("API_FOOTBALL_DAILY_CALL_BUDGET", usage.DEFAULT_API_FOOTBALL_DAILY_CALL_BUDGET, os.environ)
        allocation = adaptive_allocation(conn, os.environ, now, legacy_shared=budget)
        day = now.astimezone(usage.TZ).date().isoformat()
        if usage._recorded_estimate(conn, "api_football", day) >= allocation["shared"]:
            conn.rollback()
            return 0, None, {"requested": False, "reason": "shared_budget", "external_calls": 0}
        token = uuid.uuid4().hex
        conn.execute(f"INSERT INTO {TABLE}(fixture_id,match_id,identity_json,lease_token,lease_until) VALUES(?,?,?,?,?) "
                     "ON CONFLICT(fixture_id) DO UPDATE SET lease_token=excluded.lease_token,lease_until=excluded.lease_until",
                     (subject["fixture_id"], subject["match_id"], packed(subject), token, (now+timedelta(seconds=90)).isoformat()))
        reservation = conn.execute("INSERT INTO api_usage_guard(provider,window_key,job_key,estimated_calls,actual_calls,status,created_at) "
                                   "VALUES('api_football',?,'api_football_prediction',1,0,'ALLOWED',?)", (day, now.isoformat())).lastrowid
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    try:
        payload = transport("predictions", {"fixture": subject["fixture_id"]}, timeout=4)
    except BaseException as exc:
        # Only a transport's explicit pre-network proof permits a refund.
        from engines.api_football_account_control import AccountDeferred
        from engines.cron_request_budget import CronTimeBudget
        if isinstance(exc, (AccountDeferred, CronTimeBudget)) and exc.external_calls == 0:
            payload = {"ok": False, "external_calls": 0}
        else:
            conn.execute("UPDATE api_usage_guard SET actual_calls=1 WHERE id=?", (reservation,))
            conn.commit()
            raise
    actual = 0 if payload.get("external_calls") == 0 else 1
    status, forecast = parse_response(payload, subject)
    received = utc_now()
    body = packed({"contract": CONTRACT, "identity": subject, "forecast": forecast})
    if len(body.encode()) > MAX_BYTES:
        status, forecast = "INVALID_RESPONSE", None
        body = packed({"contract": CONTRACT, "identity": subject, "forecast": None})
    conn.execute("UPDATE api_usage_guard SET estimated_calls=?,actual_calls=? WHERE id=?", (actual, actual, reservation))
    persisted = 0
    if actual:
        written = conn.execute(f"UPDATE {TABLE} SET identity_json=?,received_at=?,status=?,forecast_json=?,payload_hash=?,"
                     "next_due_at=?,lease_token='',lease_until='' WHERE fixture_id=? AND lease_token=?",
                     (packed(subject), received.isoformat(), status, body, hashlib.sha256(body.encode()).hexdigest(),
                      (received+RECEIPT_TTL).isoformat(), subject["fixture_id"], token))
        persisted = int(status == "AVAILABLE" and written.rowcount == 1)
    else:
        conn.execute(f"UPDATE {TABLE} SET lease_token='',lease_until='' WHERE fixture_id=? AND lease_token=?", (subject["fixture_id"], token))
    response = payload.get("response")
    response_count = len(response) if actual and isinstance(response, list) else 0
    return persisted, None, {"requested": actual == 1, "external_calls": actual,
        "received": response_count,
        "fixture_id": subject["fixture_id"], "state": status, "received_at": received.isoformat() if actual else None,
        "clock_scope": "RECEIPT_ONLY", "persisted": persisted}


def _read_predictions_from_connection(conn, *, match_id=None, now, limit=6, native_reader=None,
                                      _composition_window=False, _receipt_rows=None):
    """Existing bounded projection on a caller-owned connection; no transaction ownership."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return []
    projection = '*'
    if native_reader is not None:
        # Scheduler hints only: retain the exact original top12 order, while
        # malformed/wide cached values never cross into Python unbounded.
        fields = []
        for name,bound in (('match_id',27),('received_at',64),('forecast_json',MAX_BYTES),
                           ('payload_hash',64),('identity_json',MAX_BYTES)):
            fields.append("CASE WHEN typeof("+name+")='text' AND length(CAST("+name+
                          " AS BLOB))<="+str(bound)+" THEN "+name+" END AS "+name)
        projection = ','.join(fields)
    scope, values = ("AND match_id=? ", (match_id,)) if match_id else ("", ())
    if _receipt_rows is not None:
        # Internal filter hints select only metadata/PKs. They grant no identity,
        # freshness, entitlement or quote authority; every receipt is checked below.
        if (native_reader is None or _composition_window is not True
                or not isinstance(_receipt_rows, tuple) or len(_receipt_rows) > 12
                or any(type(value) is not int for value in _receipt_rows)):
            raise ValueError('Invalid internal receipt window')
        if not _receipt_rows:
            return []
        scope += f"AND {TABLE}.rowid IN (" + ','.join('?' for _ in _receipt_rows) + ') '
        values += _receipt_rows
    rows = conn.execute(f"SELECT {projection} FROM {TABLE} WHERE status='AVAILABLE' " +
        scope + f"ORDER BY {TABLE}.received_at DESC LIMIT 12", values).fetchall()
    result = []
    for row in rows:
        received, subject = clock(row["received_at"]), (native_reader or canonical)(conn, row["match_id"], now)
        body = row["forecast_json"] or ""
        if (not received or not 0 <= (now-received).total_seconds() < RECEIPT_TTL.total_seconds()
                or not subject or len(body.encode()) > MAX_BYTES
                or hashlib.sha256(body.encode()).hexdigest() != row["payload_hash"]):
            continue
        data = json.loads(body)
        if data.get("contract") != CONTRACT or data.get("identity") != subject or packed(subject) != row["identity_json"]:
            continue
        result.append({**subject, **data["forecast"], "received_at": received.isoformat(), "clock_scope": "RECEIPT_ONLY"})
    # Internal native composers may assess the same already-read twelve
    # receipts before choosing six cards or scheduling hints. Other callers
    # retain their original six-result default and the SQL window never grows.
    bound = 12 if _composition_window is True and native_reader is not None else 6
    return result[:max(0, min(bound, limit))]


def read_predictions(path, *, match_id=None, now=None, limit=6):
    """Existing-file/RO only: no schema, provider, approval, or clock refresh."""
    now = clock(now) if now is not None else utc_now()
    target = Path(path).resolve()
    if not now or not target.is_file():
        return []
    try:
        with closing(sqlite3.connect(target.as_uri()+"?mode=ro", uri=True, timeout=.3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON");conn.execute("BEGIN")
            return _read_predictions_from_connection(conn,match_id=match_id,now=now,limit=limit)
    except (sqlite3.Error, ValueError, TypeError, KeyError, OSError):
        return []
