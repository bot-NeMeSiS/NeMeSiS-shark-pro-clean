"""Persistent physical-request control for the existing DIRECT API-Football account.

No App import, credentials in output, background work, provider probes or sleeps.
An UNKNOWN provider balance is not zero. Legacy allocations remain separate.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from engines.cron_request_budget import CronTimeBudget, request_timeout, exhausted, sqlite_busy_timeout

CONTRACT = "API_FOOTBALL_ACCOUNT_CONTROL_V1"
RING = 512  # >300 admissions in the entire rolling60s window, including cancellations.
DAY_MAX, MINUTE_MAX, SECOND_MAX = 7500, 300, 5
VERIFIED_CAPACITY = "VERIFIED_NATURAL_CAPACITY"
CALLERS = frozenset({"live", "exploitation", "api_sports", "warehouse", "postmatch"})


class AccountDeferred(CronTimeBudget):
    def __init__(self, reason):
        super().__init__("LOCAL_ACCOUNT_" + reason, external_calls=0)
        self.reason_code = "LOCAL_ACCOUNT_" + reason


def _number(value):
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    return value if type(value) is int and 0 <= value <= 100_000_000 else None


def safe_headers(headers):
    """Closed numeric/date allowlist. Missing/invalid fields remain None."""
    try:
        items = {str(k).lower(): v for k, v in headers.items()}
    except (AttributeError, TypeError, ValueError):
        items = {}
    result = {field: _number(items.get(name)) for field, name in (
        ("daily_limit", "x-ratelimit-requests-limit"),
        ("daily_remaining", "x-ratelimit-requests-remaining"),
        ("minute_limit", "x-ratelimit-limit"),
        ("minute_remaining", "x-ratelimit-remaining"))}
    for field, name in (("date", "date"), ("retry_after", "retry-after")):
        value = items.get(name)
        result[field] = value if type(value) is str and len(value) <= 128 else None
    return result


def _date(value):
    try:
        d = parsedate_to_datetime(value)
        return d.timestamp() if d.tzinfo and d.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError, AttributeError):
        return None


def _iso(value):
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d.timestamp() if d.tzinfo and d.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _day(now):
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def _observation_stamp(value):
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value,timezone.utc).isoformat()
    except (ValueError,TypeError,OverflowError,OSError):
        return None


def _evidence_observations(state, row, now):
    """Numeric response headers do not verify a subscription name or document."""
    header_at=row.get("header_at")
    numeric_current=(type(header_at) in (int,float) and math.isfinite(header_at)
                     and row.get("last_complete")==1 and now-900 <= header_at <= now+1
                     and _day(header_at)==_day(now)
                     and row.get("daily_limit") is not None and row.get("minute_limit") is not None)
    observed=state.get("plan_observed")
    active=state.get("plan_active")
    until=state.get("plan_until")
    subscription_state="UNKNOWN"
    if observed is not None:
        if active==0:
            subscription_state="INACTIVE_OBSERVED"
        elif active==1:
            subscription_state=("EXPIRY_PASSED" if until is not None and until <= now else
                                "ACTIVE_EXPIRY_UNKNOWN" if until is None else "ACTIVE_OBSERVED")
    return {
        "numeric_capacity_observation":{
            "state":"CURRENT_NUMERIC_HEADERS" if numeric_current else "UNKNOWN_OR_NONCURRENT",
            "observed_at_utc":_observation_stamp(header_at),
            "daily_limit":row.get("daily_limit"),"minute_limit":row.get("minute_limit")},
        "subscription_observation":{
            "state":subscription_state,"observed_at_utc":_observation_stamp(observed),
            "expires_at_utc":_observation_stamp(until),
            "plan_name":None,"documentary_verified":False}}


def credential_id(key):
    if type(key) is not str or not key.strip():
        raise AccountDeferred("IDENTITY_UNKNOWN")
    return hashlib.sha256(("direct-api-football\0" + key.strip()).encode()).hexdigest()


def existing_ledger_path(env=None):
    env = os.environ if env is None else env
    raw = env.get("DB_PATH")
    if not raw and any(env.get(k) for k in ("RENDER", "RENDER_SERVICE_NAME", "RENDER_EXTERNAL_HOSTNAME")):
        raw = "/data/database.db"
    try:
        p = Path(raw).expanduser().resolve(strict=True) if raw else None
        return p if p and p.is_file() else None
    except (OSError, ValueError, TypeError):
        return None


def offline(env=None):
    env = os.environ if env is None else env
    flag = lambda k: str(env.get(k, "")).strip().lower() in {"1", "true", "yes", "on"}
    return flag("NEMESIS_OFFLINE_MODE") or (flag("NEMESIS_LOCAL_SAFE_MODE") and (
        str(env.get("NEMESIS_LOCAL_MODE", "OFFLINE_SAFE")).upper() != "INTEGRATION_TEST"
        or not flag("NEMESIS_LOCAL_EXTERNAL_AUTHORIZED")))


class Account:
    def __init__(self, path, key, *, clock=None):
        self.path = Path(path).resolve()
        self.identity = credential_id(key)
        self.clock = clock or time.time

    @contextmanager
    def _write(self):
        if not self.path.is_file():
            raise AccountDeferred("STORAGE_UNKNOWN")
        conn = None
        try:
            try:
                busy_ms=sqlite_busy_timeout(100)
            except CronTimeBudget:
                busy_ms=0  # Best-effort settlement cannot extend an exhausted parent.
            conn = sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True, timeout=busy_ms/1000)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout="+str(busy_ms))
            conn.execute("BEGIN IMMEDIATE")
            self._schema(conn)
            yield conn
            conn.commit()
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                conn.rollback()
            raise AccountDeferred("STORAGE_BUSY_OR_UNKNOWN") from None
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _schema(c):
        # Only this new bounded metadata namespace; never change legacy counters.
        c.execute("""CREATE TABLE IF NOT EXISTS af_account_state(
            credential_id TEXT PRIMARY KEY,seq INTEGER NOT NULL,last_at REAL NOT NULL,
            breaker_until REAL NOT NULL,plan_active INTEGER,plan_until REAL,plan_observed REAL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS af_account_days(
            credential_id TEXT NOT NULL,day_utc TEXT NOT NULL,admitted INTEGER NOT NULL,
            refunded INTEGER NOT NULL,completed INTEGER NOT NULL,legacy_carry INTEGER NOT NULL,
            upper_used INTEGER,daily_limit INTEGER,minute_limit INTEGER,header_at REAL,
            last_complete INTEGER NOT NULL,minute_remaining INTEGER,minute_at REAL,minute_anchor INTEGER,exhausted_at REAL,
            settled INTEGER NOT NULL DEFAULT 0,uncertain_inherited INTEGER NOT NULL DEFAULT 0,capture_anchor INTEGER NOT NULL DEFAULT 0,ceiling_guard_at REAL,prior_refunded_anchor INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(credential_id,day_utc))""")
        c.execute("""CREATE TABLE IF NOT EXISTS af_account_attempts(
            credential_id TEXT NOT NULL,slot INTEGER NOT NULL,token TEXT NOT NULL,
            seq INTEGER NOT NULL,day_utc TEXT NOT NULL,at REAL NOT NULL,completed_before INTEGER NOT NULL,prior_pending INTEGER NOT NULL,
            state TEXT NOT NULL,caller TEXT NOT NULL,http_status INTEGER,prior_refunded INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(credential_id,slot))""")

    def _day_row(self, c, now):
        day = _day(now)
        c.execute("INSERT OR IGNORE INTO af_account_state VALUES(?,0,?,0,NULL,NULL,NULL)",
                  (self.identity, now))
        state = dict(c.execute("SELECT * FROM af_account_state WHERE credential_id=?", (self.identity,)).fetchone())
        if now < state["last_at"]:
            raise AccountDeferred("CLOCK_REGRESSION")
        c.execute("UPDATE af_account_state SET last_at=? WHERE credential_id=?", (now, self.identity))
        row = c.execute("SELECT * FROM af_account_days WHERE credential_id=? AND day_utc=?",
                        (self.identity, day)).fetchone()
        prior_refunded = c.execute("SELECT COALESCE(SUM(refunded),0) FROM af_account_days WHERE credential_id=? AND day_utc<?", (self.identity,day)).fetchone()[0]
        if row is None:
            carry = 0  # Legacy API allocations only; physical prior-day pending is dynamic.
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_usage_guard'").fetchone():
                # Local allocation estimates only, NOT provider balance. Include
                # adjacent Madrid date conservatively; do not reset old ledgers.
                from zoneinfo import ZoneInfo
                madrid = datetime.fromtimestamp(now, timezone.utc).astimezone(ZoneInfo("Europe/Madrid")).date().isoformat()
                values = c.execute("SELECT estimated_calls FROM api_usage_guard "
                    "WHERE provider='api_football' AND status='ALLOWED' AND window_key IN (?,?)", (day, madrid))
                for value, in values:
                    if type(value) is not int or value < 0:
                        raise AccountDeferred("LEGACY_COUNTER_UNKNOWN")
                    carry += value
            previous = c.execute("SELECT daily_limit,minute_limit,header_at FROM af_account_days WHERE credential_id=? AND day_utc<? ORDER BY day_utc DESC LIMIT 1", (self.identity,day)).fetchone()
            c.execute("INSERT INTO af_account_days(credential_id,day_utc,admitted,refunded,completed,legacy_carry,upper_used,daily_limit,minute_limit,header_at,last_complete,minute_remaining,minute_at,minute_anchor,exhausted_at) VALUES(?,?,0,0,0,?,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,NULL)",
                      (self.identity, day, carry))
            if previous is not None:
                c.execute("UPDATE af_account_days SET daily_limit=?,minute_limit=?,header_at=? WHERE credential_id=? AND day_utc=?", (*previous,self.identity,day))
            c.execute("UPDATE af_account_days SET prior_refunded_anchor=? WHERE credential_id=? AND day_utc=?", (prior_refunded,self.identity,day))
            row = c.execute("SELECT * FROM af_account_days WHERE credential_id=? AND day_utc=?",
                            (self.identity, day)).fetchone()
        released = max(0,prior_refunded-row["prior_refunded_anchor"])
        if released:
            c.execute("UPDATE af_account_days SET upper_used=CASE WHEN upper_used IS NULL THEN NULL ELSE max(0,upper_used-?) END,prior_refunded_anchor=? WHERE credential_id=? AND day_utc=?", (released,prior_refunded,self.identity,day))
            row = c.execute("SELECT * FROM af_account_days WHERE credential_id=? AND day_utc=?", (self.identity,day)).fetchone()
        return state, dict(row)

    @staticmethod
    def _limits(state, row, now):
        expired = (state["plan_active"] == 0 or
                   state["plan_until"] is not None and state["plan_until"] <= now)
        current = row["last_complete"] == 1 and row["header_at"] is not None and now-900 <= row["header_at"] <= now+1 and _day(row["header_at"]) == _day(now)
        cached_same_day = row["header_at"] is not None and _day(row["header_at"]) == _day(now) and row["daily_limit"] is not None and row["minute_limit"] is not None
        last_day = row["daily_limit"]
        last_minute = row["minute_limit"]
        if cached_same_day and not expired:
            return min(DAY_MAX, last_day), min(MINUTE_MAX, last_minute), VERIFIED_CAPACITY if current else "UNKNOWN_LEGACY_CAPTURE"
        # No expansion while learning. Provider usage remains UNKNOWN, not0.
        return (min(100 if expired else 600, last_day if last_day is not None else 600),
                min(10 if expired else MINUTE_MAX, last_minute if last_minute is not None else MINUTE_MAX),
                "UNKNOWN_LEGACY_CAPTURE")

    def reserve(self, caller):
        if caller not in CALLERS:
            raise AccountDeferred("CALLER_UNKNOWN")
        now = float(self.clock())
        if not math.isfinite(now):
            raise AccountDeferred("CLOCK_UNKNOWN")
        with self._write() as c:
            state, day = self._day_row(c, now)
            daily, minute, mode = self._limits(state, day, now)
            if day["exhausted_at"] is not None:
                raise AccountDeferred("PROVIDER_DAILY_BALANCE")
            if state["breaker_until"] > now:
                raise AccountDeferred("RETRY_AFTER")
            rates = c.execute("SELECT SUM(at>?),SUM(at>?) FROM af_account_attempts "
                              "WHERE credential_id=? AND at>?", (now-1, now-60, self.identity, now-60)).fetchone()
            if (rates[0] or 0) >= SECOND_MAX or (rates[1] or 0) >= minute:
                raise AccountDeferred("ROLLING_RATE")
            if (day["minute_at"] is not None and day["minute_at"] > now-60
                    and day["minute_remaining"] is not None
                    and day["admitted"]-day["refunded"]-day["minute_anchor"] >= day["minute_remaining"]):
                raise AccountDeferred("PROVIDER_MINUTE")
            prior_pending,prior_refunded = c.execute("SELECT COALESCE(SUM(max(0,admitted-refunded-settled)),0),COALESCE(SUM(refunded),0) FROM af_account_days WHERE credential_id=? AND day_utc<?", (self.identity,day["day_utc"])).fetchone()
            capture_used = max(0,day["admitted"]-day["refunded"]-day["capture_anchor"])
            if day["upper_used"] is None:
                capture_used += day["legacy_carry"] + prior_pending
            if mode == "UNKNOWN_LEGACY_CAPTURE" and capture_used >= min(600,daily):
                raise AccountDeferred("UNKNOWN_CAPTURE_LIMIT")
            used = day["upper_used"] if day["upper_used"] is not None else day["legacy_carry"] + day["admitted"] - day["refunded"] + prior_pending
            if used >= daily:
                raise AccountDeferred("DAILY_CAP")
            seq = state["seq"] + 1
            token = uuid.uuid4().hex
            slot = seq % RING
            c.execute("UPDATE af_account_state SET seq=? WHERE credential_id=?", (seq, self.identity))
            c.execute("UPDATE af_account_days SET admitted=admitted+1,"
                      "upper_used=CASE WHEN upper_used IS NULL THEN NULL ELSE upper_used+1 END "
                      "WHERE credential_id=? AND day_utc=?", (self.identity, day["day_utc"]))
            c.execute("""INSERT INTO af_account_attempts VALUES(?,?,?,?,?,?,?,?,'RESERVED',?,NULL,?)
                ON CONFLICT(credential_id,slot) DO UPDATE SET token=excluded.token,seq=excluded.seq,
                day_utc=excluded.day_utc,at=excluded.at,completed_before=excluded.completed_before,
                prior_pending=excluded.prior_pending,state=excluded.state,caller=excluded.caller,http_status=NULL,prior_refunded=excluded.prior_refunded""",
                (self.identity, slot, token, seq, day["day_utc"], now, day["completed"], prior_pending, caller, prior_refunded))
            return {"slot":slot,"token":token,"mode":mode,"daily_cap":daily,"minute_cap":minute,
                    "provider_usage":day["upper_used"],"scope":"CONTROLLED_PLATFORM_CREDENTIAL"}

    def _attempt(self, c, permit):
        return c.execute("SELECT * FROM af_account_attempts WHERE credential_id=? AND slot=? AND token=?",
                         (self.identity, permit["slot"], permit["token"])).fetchone()

    def start(self, permit):
        with self._write() as c:
            row = self._attempt(c, permit)
            if row is None or row["state"] != "RESERVED":
                raise AccountDeferred("RESERVATION_CHANGED")
            c.execute("UPDATE af_account_attempts SET state='ATTEMPTED' WHERE credential_id=? AND slot=?",
                      (self.identity, permit["slot"]))

    def refund_before_network(self, permit):
        with self._write() as c:
            row = self._attempt(c, permit)
            if row is None or row["state"] != "RESERVED":
                return False
            c.execute("UPDATE af_account_attempts SET state='CANCELLED' WHERE credential_id=? AND slot=?",
                      (self.identity, permit["slot"]))
            c.execute("UPDATE af_account_days SET refunded=refunded+1,"
                      "upper_used=CASE WHEN upper_used IS NULL THEN NULL ELSE max(0,upper_used-1) END "
                      "WHERE credential_id=? AND day_utc=?", (self.identity,row["day_utc"]))
            return True

    def finish(self, permit, headers=None, status=None):
        now = float(self.clock())
        safe = safe_headers(headers)
        date = _date(safe["date"])
        with self._write() as c:
            row = self._attempt(c, permit)
            if row is None or row["state"] != "ATTEMPTED":
                return safe  # Repeated/stale callbacks cannot refund or raise balance.
            state, day = self._day_row(c, now)
            c.execute("UPDATE af_account_attempts SET state=?,http_status=? WHERE credential_id=? AND slot=?",
                      ("HTTP" if status is not None else "UNCERTAIN", status, self.identity,permit["slot"]))
            c.execute("UPDATE af_account_days SET settled=settled+1 WHERE credential_id=? AND day_utc=?",
                      (self.identity,row["day_utc"]))
            if status is None and row["day_utc"] != day["day_utc"]:
                c.execute("UPDATE af_account_days SET uncertain_inherited=uncertain_inherited+1 WHERE credential_id=? AND day_utc=?",
                          (self.identity,day["day_utc"]))
            if status is not None:
                c.execute("UPDATE af_account_days SET completed=completed+1 WHERE credential_id=? AND day_utc=?",
                          (self.identity,row["day_utc"]))
            if status == 429:
                delay = _number(safe["retry_after"])
                until = now + delay if delay is not None and delay > 0 else _date(safe["retry_after"])
                until = until if until is not None and until > now else now + 60
                c.execute("UPDATE af_account_state SET breaker_until=max(breaker_until,?) WHERE credential_id=?",
                          (until,self.identity))
            # Receipt Date must match its actual response UTC day and not precede
            # the request (one-second HTTP Date precision is accounted for).
            date_ok = date is not None and row["at"]-1 <= date <= now+1 and _day(date) == _day(now)
            dl, dr, ml, mr = (safe[k] for k in ("daily_limit","daily_remaining","minute_limit","minute_remaining"))
            if date_ok and status is not None and dr == 0:
                c.execute("UPDATE af_account_days SET exhausted_at=max(COALESCE(exhausted_at,0),?) WHERE credential_id=? AND day_utc=?",
                          (date,self.identity,day["day_utc"]))
            # A dated successful response with no quota fields says nothing
            # new about the last complete numerical cohort. Keep that cohort's
            # original clock; it still expires and cannot grant a new upgrade.
            try:
                quota_names = {"x-ratelimit-requests-limit", "x-ratelimit-requests-remaining",
                               "x-ratelimit-limit", "x-ratelimit-remaining", "retry-after"}
                opaque_success = (date_ok and status == 200 and
                                  not quota_names.intersection(str(k).lower() for k in headers.keys()))
            except (AttributeError, TypeError, ValueError):
                opaque_success = False
            complete = (date_ok and status in (200,429) and dl is not None
                        and dr is not None and dr <= dl and ml is not None
                        and mr is not None and mr <= ml)
            # Zero remaining is an explicit restriction even without the
            # companion limit fields. An older response cannot replace newer
            # minute evidence; this clock belongs to the minute restriction.
            if (date_ok and status is not None and mr == 0 and
                    date >= max(day["minute_at"] or 0, day["header_at"] or 0, day["ceiling_guard_at"] or 0)):
                c.execute("UPDATE af_account_days SET minute_remaining=0,minute_at=?,minute_anchor=? "
                          "WHERE credential_id=? AND day_utc=?",
                          (date,day["admitted"]-day["refunded"],self.identity,day["day_utc"]))
            restriction_at = date if date_ok else now+1
            authority_at = max(day["header_at"] or 0,day["ceiling_guard_at"] or 0)
            if not complete and status is not None and restriction_at >= authority_at:
                # Partial observations may restrict, never expand. Missing
                # companion headers must not hide a verified lower ceiling.
                lower_day = dl is not None and dl < (day["daily_limit"] if day["daily_limit"] is not None else 600)
                lower_minute = ml is not None and ml < (day["minute_limit"] if day["minute_limit"] is not None else MINUTE_MAX)
                if lower_day or lower_minute:
                    c.execute("UPDATE af_account_days SET daily_limit=?,minute_limit=?,last_complete=0,ceiling_guard_at=? WHERE credential_id=? AND day_utc=?",
                              (dl if lower_day else day["daily_limit"], ml if lower_minute else day["minute_limit"], max(day["ceiling_guard_at"] or 0,restriction_at), self.identity,day["day_utc"]))
            if not complete and not opaque_success and (day["header_at"] is None or row["at"] >= day["header_at"]):
                c.execute("UPDATE af_account_days SET last_complete=0 WHERE credential_id=? AND day_utc=?",
                          (self.identity,day["day_utc"]))
                return safe
            if not complete:
                return safe
            # Requests crossing midnight remain consumed on the admission day.
            # Do not invent knowledge of their inclusion on the new UTC day.
            if row["day_utc"] != day["day_utc"]:
                c.execute("UPDATE af_account_days SET last_complete=0 WHERE credential_id=? AND day_utc=?",
                          (self.identity,day["day_utc"]))
                return safe
            prior_refunded = c.execute("SELECT COALESCE(SUM(refunded),0) FROM af_account_days WHERE credential_id=? AND day_utc<?", (self.identity,day["day_utc"])).fetchone()[0]
            pending = max(0,row["prior_pending"]-max(0,prior_refunded-row["prior_refunded"]))
            unproven = max(0, day["admitted"]-day["refunded"]-row["completed_before"]-1) + pending + day["uncertain_inherited"]
            upper = max(day["upper_used"] or 0, dl-dr+unproven,
                        day["legacy_carry"]+day["admitted"]-day["refunded"]+day["uncertain_inherited"]+pending)
            authority_at = max(day["header_at"] or 0,day["ceiling_guard_at"] or 0)
            newer = date > authority_at
            same = date == authority_at
            if (complete and status == 200 and newer and dr > 0 and day["exhausted_at"] is not None
                    and date > day["exhausted_at"] and day["daily_limit"] is not None and dl > day["daily_limit"]):
                # Only a later verified capacity upgrade can supersede a
                # same-day exhausted balance. Same-capacity replays cannot.
                c.execute("UPDATE af_account_days SET exhausted_at=NULL WHERE credential_id=? AND day_utc=?",
                          (self.identity,day["day_utc"]))
            if newer or same:
                day_limit = dl if newer and status != 429 or day["daily_limit"] is None else min(day["daily_limit"],dl)
                minute_limit = ml if newer and status != 429 or day["minute_limit"] is None else min(day["minute_limit"],ml)
                coherent = day_limit == dl and minute_limit == ml
                minute_upgrade = newer and status == 200 and day["minute_limit"] is not None and ml > day["minute_limit"]
                minute_upgrade = minute_upgrade and (day["minute_at"] is None or date > day["minute_at"])
                minute_remaining = max(0,mr-unproven) if minute_upgrade or day["minute_at"] is None or day["minute_at"] <= now-60 else min(max(0,day["minute_remaining"]-(day["admitted"]-day["refunded"]-day["minute_anchor"])),max(0,mr-unproven))
                c.execute("UPDATE af_account_days SET upper_used=?,daily_limit=?,minute_limit=?,"
                          "header_at=?,last_complete=?,minute_remaining=?,minute_at=?,minute_anchor=?,capture_anchor=? "
                          "WHERE credential_id=? AND day_utc=?",
                          (upper,day_limit,minute_limit,date,int(coherent),minute_remaining,max(date, day["minute_at"] or date) if newer else day["minute_at"],day["admitted"]-day["refunded"],(day["admitted"]-day["refunded"] if coherent else day["capture_anchor"]),
                           self.identity,day["day_utc"]))
            else:
                c.execute("UPDATE af_account_days SET upper_used=max(COALESCE(upper_used,0),?) "
                          "WHERE credential_id=? AND day_utc=?", (upper,self.identity,day["day_utc"]))
        return safe

    def plan(self, permit, subscription, *, observed_at=None):
        """Only an actual bound status response may contribute its subscription."""
        if not isinstance(subscription, dict):
            return
        active = subscription.get("active")
        end = _iso(subscription.get("end"))
        if type(active) is not bool or type(observed_at) not in (int,float) or not math.isfinite(observed_at):
            return
        now=float(self.clock())
        if not math.isfinite(now) or _day(observed_at) != _day(now):
            return
        with self._write() as c:
            row = self._attempt(c, permit)
            if row is None or row["state"] != "HTTP" or row["http_status"] != 200:
                return
            if not row["at"]-1 <= observed_at <= now+1:
                return
            if state_row := c.execute("SELECT plan_observed,plan_active FROM af_account_state WHERE credential_id=?", (self.identity,)).fetchone():
                # Only subscription observations can supersede a subscription.
                # An ambiguous equal-time positive cannot clear a negative.
                if state_row[0] is not None and (observed_at < state_row[0] or
                        observed_at == state_row[0] and (active or state_row[1] == 0)):
                    return
            c.execute("UPDATE af_account_state SET plan_active=?,plan_until=?,plan_observed=? WHERE credential_id=?",
                      (int(active),end,observed_at,self.identity))

    def snapshot(self):
        now = float(self.clock())
        with self._write() as c:
            state, day = self._day_row(c, now)
            daily, minute, mode = self._limits(state,day,now)
            prior_pending=c.execute("SELECT COALESCE(SUM(max(0,admitted-refunded-settled)),0) FROM af_account_days WHERE credential_id=? AND day_utc<?", (self.identity,day["day_utc"])).fetchone()[0]
            return {"contract":CONTRACT,"provider":"api_football_direct","credential_identity":self.identity,
                    "provenance":"NATURAL_HTTP_HEADERS" if day["header_at"] is not None else "UNKNOWN",
                    "observed_at_utc":datetime.fromtimestamp(day["header_at"],timezone.utc).isoformat() if day["header_at"] is not None else None,
                    "mode":mode,"day_utc":day["day_utc"],
                    "daily_cap":daily,"minute_cap":minute,"second_cap":SECOND_MAX,
                    "provider_used_upper":day["upper_used"],"platform_admitted":day["admitted"],
                    "legacy_estimate_carried":day["legacy_carry"]+prior_pending,"can_expand":mode==VERIFIED_CAPACITY and day["exhausted_at"] is None,
                    "daily_balance_zero_observed":day["exhausted_at"] is not None,
                    "unknown_capture_limit":min(600,daily),
                    "unknown_capture_used":max(0,day["admitted"]-day["refunded"]-day["capture_anchor"])+(day["legacy_carry"]+prior_pending if day["upper_used"] is None else 0),
                    "account_external_consumers_complete":False,
                    **_evidence_observations(state,day,now)}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "DIRECT_REDIRECT_BLOCKED", headers, fp)


def _open_once(request, timeout):
    return urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout)


def _before_network_timeout(timeout):
    try:
        return request_timeout(timeout)
    except CronTimeBudget:
        raise AccountDeferred("TIME_BUDGET") from None


def guarded_urlopen(request, timeout, *, caller, path=None, env=None):
    env = os.environ if env is None else env
    if offline(env):
        raise AccountDeferred("LOCAL_SAFE")
    url = urllib.parse.urlsplit(request.full_url)
    if url.scheme != "https" or url.hostname != "v3.football.api-sports.io" or url.port not in (None,443):
        raise AccountDeferred("DIRECT_ORIGIN_UNKNOWN")
    key = request.get_header("X-apisports-key")
    ledger = path or existing_ledger_path(env)
    if ledger is None:
        raise AccountDeferred("STORAGE_UNKNOWN")
    account = Account(ledger,key)
    original_timeout=timeout
    timeout = _before_network_timeout(timeout)
    permit = account.reserve(caller)
    try:
        timeout = _before_network_timeout(timeout)
    except CronTimeBudget:
        account.refund_before_network(permit)
        raise
    account.start(permit)
    try:
        timeout = _before_network_timeout(timeout)
        response = _open_once(request,timeout=timeout)
    except urllib.error.HTTPError as exc:
        try: safe = account.finish(permit,getattr(exc,"headers",None),exc.code)
        except AccountDeferred: safe = safe_headers(getattr(exc,"headers",None))
        exc.account_quota = safe
        raise
    except BaseException as exc:
        try: account.finish(permit,None,None)
        except AccountDeferred: pass
        is_timeout=isinstance(exc,TimeoutError) or isinstance(getattr(exc,"reason",None),TimeoutError)
        if is_timeout and timeout < min(float(original_timeout),4.) and exhausted():
            raise CronTimeBudget(external_calls=1) from None
        raise
    try:
        status = getattr(response,"status",None)
        safe = account.finish(permit,getattr(response,"headers",None),status)
    except AccountDeferred:
        safe = safe_headers(getattr(response,"headers",None))
    response.account_quota = safe
    response.account_permit = permit
    response.account_controller = account
    response.account_status_endpoint = url.path == "/status"
    return response


def observe_status_plan(response, payload):
    account = getattr(response,"account_controller",None)
    if account is None or getattr(response,"account_status_endpoint",False) is not True or not isinstance(payload,dict) or payload.get("errors"):
        return
    body = payload.get("response")
    subscription = body.get("subscription") if isinstance(body,dict) else None
    observed_at=_date((getattr(response,"account_quota",None) or {}).get("date"))
    if observed_at is None:
        return
    try: account.plan(response.account_permit,subscription,observed_at=observed_at)
    except AccountDeferred: pass


def adaptive_allocation(conn, env, now, *, legacy_feature=60, legacy_shared=600):
    """Read existing evidence inside the caller transaction; no schema/HTTP.

    Demand ceilings retain the existing five-minute full rounds, two odds fixtures,
    batch statistics, at most one enabled forecast and feature cap500. LIVE-only
    minute ticks use the physical account and do not multiply this shared ledger.
    These are potential allocations, not used calls or account
    balances. Explicit operator overrides remain ceilings until removed/auto.
    """
    timestamp = now.timestamp() if isinstance(now,datetime) else float(now)
    key = next((str(env.get(k) or "").strip() for k in (
        "API_FOOTBALL_KEY","API_FOOTBALL_API_KEY","API_SPORTS_KEY","APISPORTS_KEY")
        if str(env.get(k) or "").strip()), "")
    fallback = {"feature":legacy_feature,"shared":legacy_shared,
                "mode":"UNKNOWN_LEGACY_ALLOCATION","provider_usage":None,
                **_evidence_observations({}, {}, timestamp)}
    if not key:
        return fallback
    identity = credential_id(key)
    try:
        def read_row(query, parameters):
            cursor=conn.execute(query,parameters)
            row=cursor.fetchone()
            return dict(zip((column[0] for column in cursor.description),row)) if row is not None else None
        state=read_row("SELECT * FROM af_account_state WHERE credential_id=?", (identity,))
        day=read_row("SELECT * FROM af_account_days WHERE credential_id=? AND day_utc=?", (identity,_day(timestamp)))
        if state is None or day is None:
            return fallback
        cap, minute, mode = Account._limits(state,day,timestamp)
        if day["exhausted_at"] is not None:
            return {**fallback,"feature":0,"shared":0,"mode":"NATURAL_DAILY_BALANCE_ZERO",
                    **_evidence_observations(state,day,timestamp)}
        if state["last_at"] > timestamp:
            return fallback
        def bounded(name, default, high):
            raw=str(env.get(name,default)).strip()
            try: return max(0,min(high,int(raw)))
            except (TypeError,ValueError,OverflowError): return default
        odds_per_tick=bounded("API_FOOTBALL_ODDS_FIXTURES_PER_TICK",2,5)
        stats_per_tick=(bounded("API_FOOTBALL_STATISTICS_INDIVIDUAL_LIMIT",2,4)
                        if env.get("API_FOOTBALL_STATISTICS_TRANSPORT","batch")=="individual" else 1)
        full_rounds_per_day=24*60//5
        feature_demand=min(500,odds_per_tick*full_rounds_per_day)
        # App admits at most one forecast in each existing full round, also
        # between detail refreshes. It uses this ledger; substituted H2H did not.
        forecast_enabled=str(env.get("ENABLE_API_FOOTBALL_PROVIDER", "true")).strip().lower() in {
            "1", "true", "yes", "on", "si", "sí"}
        forecast_demand=full_rounds_per_day if forecast_enabled else 0
        shared_demand=feature_demand+stats_per_tick*full_rounds_per_day+forecast_demand
        verified=mode==VERIFIED_CAPACITY
        feature=min(cap,feature_demand) if verified else min(cap,legacy_feature)
        shared=min(cap,shared_demand) if verified else min(cap,legacy_shared)
        # Manual caps are not silently erased by a plan upgrade.
        for name, field in (("API_FOOTBALL_ODDS_DAILY_CALL_BUDGET","feature"),
                            ("API_FOOTBALL_DAILY_CALL_BUDGET","shared")):
            if str(env.get(name,"auto")).strip().lower() not in {"","auto"}:
                value=bounded(name,legacy_feature if field=="feature" else legacy_shared,DAY_MAX)
                if field=="feature": feature=min(feature,value)
                else: shared=min(shared,value)
        return {"feature":feature,"shared":shared,"mode":mode,
                "provider_usage":day["upper_used"],"minute_cap":minute,
                "account_cap":cap,"demand_ceiling":shared_demand,
                **_evidence_observations(state,day,timestamp)}
    except (sqlite3.Error,ValueError,TypeError,KeyError):
        return fallback
