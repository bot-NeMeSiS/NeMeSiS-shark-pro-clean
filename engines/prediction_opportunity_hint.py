"""Bounded cached 1X2 hint for scheduling, never quote/forecast authority."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json

from engines.api_football_prediction_engine import clock
from engines.v935_launch_trust_engine import api_football_odds_fresh_seconds
from engines.client_competition_order import competition_display_rank


def _cache_clock(value):
    # Native writer clocks are short ISO strings. A malformed large legacy
    # column must not reach another datetime parser during this scheduling read.
    return clock(value) if type(value) is str and len(value) <= 100 else None


def _price(value):
    if type(value) not in (str, int, float) or len(str(value)) > 32:
        return False
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 1
    except InvalidOperation:
        return False


def cached_1x2_hint(row, now):
    """Recognize only the narrow cache projection of the native odds writer.

    The latest observation/closure is deliberately not reread here. Even a
    positive hint cannot authorize a price, double chance, publication or I/O.
    """
    raw = row.get("odds_h2h_json")
    if type(raw) is not str or len(raw) > 5000 or "\0" in raw:
        return False
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    if type(value) is not dict:
        return False
    book = row.get("bookmaker")
    if (type(book) is not str or not book.strip() or len(book) > 160
            or type(value.get("bookmaker")) is not str
            or book.strip().casefold() != value["bookmaker"].strip().casefold()
            or value.get("market") != "1X2"
            or value.get("source") != "API-Football"
            or value.get("provider") != "API-Football"
            or value.get("market_closed") is True
            or value.get("suspended") is True
            or not all(_price(value.get(side)) for side in ("home", "draw", "away"))):
        return False
    at = clock(now)
    original = _cache_clock(row.get("odds_updated_at"))
    if at is None or original is None:
        return False
    if any(_cache_clock(value.get(field)) != original for field in ("odds_updated_at", "last_update")):
        return False
    return 0 <= (at-original).total_seconds() <= api_football_odds_fresh_seconds()


def order_due_forecasts(ranked, now):
    """Apply existing country-scoped audience order, then legacy relevance/hint.

    Input is the original at-most-160 read, already filtered by the current
    due-reader. No SQLite/provider/history read, raw fixture parse or row change.
    Unknown/unpriced rows retain their existing relative order. Priced ties use
    the native kickoff; primary/detail selection occurs before this function.
    """
    def key(value):
        tier, lifecycle, competition, row = value
        hint = cached_1x2_hint(row, now)
        kickoff = _cache_clock(row.get("kickoff_iso")) if hint else None
        return (competition_display_rank(row), tier, lifecycle, competition, 0 if hint else 1,
                kickoff or datetime.max.replace(tzinfo=timezone.utc))
    return sorted(ranked, key=key)
