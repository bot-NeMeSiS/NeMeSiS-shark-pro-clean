"""Closed, pure projection of an allocation already evaluated by a claim.

No clock reads, SQL, environment, account snapshots or provider calls. This
receipt describes allocation policy and a conservative usage bound, not paid
HTTP usage or a new provider observation.
"""
from datetime import datetime, timezone
import re

MODES = frozenset({"UNKNOWN", "UNKNOWN_LEGACY_ALLOCATION", "UNKNOWN_LEGACY_CAPTURE",
                   "VERIFIED_NATURAL_CAPACITY", "NATURAL_DAILY_BALANCE_ZERO"})
NUMERIC_STATES = frozenset({"CURRENT_NUMERIC_HEADERS", "UNKNOWN_OR_NONCURRENT"})
SUBSCRIPTION_STATES = frozenset({"UNKNOWN", "INACTIVE_OBSERVED", "EXPIRY_PASSED",
                                 "ACTIVE_EXPIRY_UNKNOWN", "ACTIVE_OBSERVED"})
USAGE_SCOPE = "CONSERVATIVE_UPPER_BOUND_INCLUDING_RESERVATIONS_AND_UNCERTAINTY"
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})\Z")
_PLAN_NAMES = frozenset({"Free", "Pro", "Ultra", "Mega", "FREE", "PRO", "ULTRA", "MEGA"})


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _stamp(value):
    if type(value) is not str or len(value) > 48 or not _STAMP.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value if parsed.tzinfo is not None else None
    except ValueError:
        return None


def sanitize_allocation_receipt(value):
    """Do not refresh, infer or combine evidence while projecting it."""
    raw = value if isinstance(value, dict) else {}
    at = _stamp(raw.get("claim_at_utc"))
    calculated = raw.get("state") == "CALCULATED_AT_CLAIM" and at is not None
    if not calculated:
        raw = {}
        at = None
    numeric = raw.get("numeric_capacity_observation")
    numeric = numeric if isinstance(numeric, dict) else {}
    subscription = raw.get("subscription_observation")
    subscription = subscription if isinstance(subscription, dict) else {}
    plan_name = subscription.get("plan_name")
    return {
        "state": "CALCULATED_AT_CLAIM" if calculated else "UNKNOWN",
        "claim_at_utc": at,
        "mode": raw.get("mode") if type(raw.get("mode")) is str and raw["mode"] in MODES else "UNKNOWN",
        **{key: _count(raw.get(key)) for key in (
            "feature_allocation", "shared_allocation", "account_usage_upper_bound",
            "minute_cap", "account_cap", "demand_ceiling")},
        "usage_scope": USAGE_SCOPE,
        "numeric_capacity_observation": {
            "state": numeric.get("state") if type(numeric.get("state")) is str
                     and numeric["state"] in NUMERIC_STATES else "UNKNOWN_OR_NONCURRENT",
            "observed_at_utc": _stamp(numeric.get("observed_at_utc")),
            "daily_limit": _count(numeric.get("daily_limit")),
            "minute_limit": _count(numeric.get("minute_limit"))},
        "subscription_observation": {
            "state": subscription.get("state") if type(subscription.get("state")) is str
                     and subscription["state"] in SUBSCRIPTION_STATES else "UNKNOWN",
            "observed_at_utc": _stamp(subscription.get("observed_at_utc")),
            "expires_at_utc": _stamp(subscription.get("expires_at_utc")),
            "plan_name": plan_name if type(plan_name) is str and plan_name in _PLAN_NAMES else None,
            "documentary_verified": subscription.get("documentary_verified")
                if type(subscription.get("documentary_verified")) is bool else None}}


def claim_allocation_receipt(allocation, claim_at):
    """Bind one already calculated allocation to the claim's existing clock."""
    if not isinstance(allocation, dict) or not isinstance(claim_at, datetime) or claim_at.tzinfo is None:
        return sanitize_allocation_receipt(None)
    return sanitize_allocation_receipt({
        "state": "CALCULATED_AT_CLAIM", "claim_at_utc": claim_at.astimezone(timezone.utc).isoformat(),
        "mode": allocation.get("mode"),
        "feature_allocation": allocation.get("feature"),
        "shared_allocation": allocation.get("shared"),
        "account_usage_upper_bound": allocation.get("provider_usage"),
        **{key: allocation.get(key) for key in ("minute_cap", "account_cap", "demand_ceiling",
            "numeric_capacity_observation", "subscription_observation")}})
