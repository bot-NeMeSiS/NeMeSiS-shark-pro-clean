"""INACTIVE common authority contract; no issuer, App caller, I/O or activation.

Policy and verifier are trusted SERVER dependencies, never request fields. A
future admitted adapter must authenticate all receipt fields and obtain current
revocation authority independently of a claimant's replayable credential.
Typed results here do not themselves authenticate any real customer. The owned
tests use disposable signatures; no real supplier protocol is proposed.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re


STATES = frozenset({'UNKNOWN','VERIFIED_OVER_18','VERIFIED_UNDER_18',
                   'EXPIRED','REVOKED','UNVERIFIABLE_OR_CONFLICTING'})
PROTECTED = frozenset({'provider_forecast','odds_1x2','odds_double_chance',
    'combi_read','combi_preview','combi_save','combi_reopen','combi_copy',
    'shark_betting_context','telegram_recipient'})
SPORTS = frozenset({'sports_calendar','sports_results','sports_statistics'})


@dataclass(frozen=True)
class AuthorityPolicy:
    enabled: bool = False
    issuer_id: str | None = None
    revision: str | None = None
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    max_evidence_age_seconds: int | None = None
    max_revocation_age_seconds: int | None = None


@dataclass(frozen=True)
class AuthenticatedReceipt:
    issuer_id: str
    evidence_ref: str
    subject_ref: str
    threshold: int
    assertion: str
    issued_at: datetime
    expires_at: datetime
    policy_revision: str
    # These fields must originate from the adapter's independently authenticated
    # server revocation source, not a status embedded by an untrusted client.
    revocation_status: str
    revocation_checked_at: datetime
    revocation_expires_at: datetime
    revocation_subject_ref: str
    current_evidence_ref: str | None


@dataclass(frozen=True)
class AgeAuthority:
    state: str
    reason: str
    active: bool
    policy_revision: str | None = None
    valid_until: datetime | None = None
    evidence_digest: str | None = None


def _clock(value):
    try:
        if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    except (ValueError,TypeError,OverflowError):
        return None


def _label(value, limit=180):
    if type(value) is not str or not 0 < len(value) <= limit or re.search(r'[\x00-\x1f\x7f]',value):
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeError:
        return False


def resolve_age_authority(account_ref, evidence, *, now, policy=None, verifier=None):
    """Return authority only. Inactive is UNKNOWN and applies no client gate."""
    active = type(policy) is AuthorityPolicy and policy.enabled is True
    def result(state,reason,**fields):
        return AgeAuthority(state,reason,active,policy.revision if active else None,**fields)
    if not active:
        return result('UNKNOWN','CONTROL_INACTIVE')
    at, lower, upper = _clock(now),_clock(policy.valid_from),_clock(policy.valid_until)
    if (at is None or lower is None or upper is None or not lower <= at < upper
            or not _label(policy.issuer_id) or not _label(policy.revision)
            or type(policy.max_evidence_age_seconds) is not int or policy.max_evidence_age_seconds <= 0
            or type(policy.max_revocation_age_seconds) is not int or policy.max_revocation_age_seconds <= 0):
        return result('UNKNOWN','POLICY_NOT_ADMITTED_OR_CURRENT')
    if not _label(account_ref) or verifier is None or not callable(getattr(verifier,'verify',None)):
        return result('UNKNOWN','AUTHORITY_UNAVAILABLE')
    if evidence is None:
        return result('UNKNOWN','NO_EVIDENCE')
    try:
        receipt = verifier.verify(evidence, policy=policy)
    except Exception:
        return result('UNKNOWN','AUTHENTICITY_UNAVAILABLE')
    if type(receipt) is not AuthenticatedReceipt:
        return result('UNKNOWN','UNAUTHENTICATED')
    if (receipt.issuer_id != policy.issuer_id or receipt.policy_revision != policy.revision
            or type(receipt.threshold) is not int or receipt.threshold != 18
            or not _label(receipt.evidence_ref)):
        return result('UNKNOWN','RECEIPT_POLICY_MISMATCH')
    if receipt.subject_ref != account_ref or receipt.revocation_subject_ref != account_ref:
        return result('UNVERIFIABLE_OR_CONFLICTING','FOREIGN_ACCOUNT')
    issued, expires = _clock(receipt.issued_at),_clock(receipt.expires_at)
    observed, rev_expiry = _clock(receipt.revocation_checked_at),_clock(receipt.revocation_expires_at)
    if (issued is None or expires is None or observed is None or rev_expiry is None
            or not lower <= issued <= at or expires <= issued
            or not lower <= observed <= at or rev_expiry <= observed):
        return result('UNKNOWN','ORIGINAL_CLOCK_UNVERIFIABLE')
    # A known revocation/current-reference veto takes precedence over replay of
    # an older, otherwise signed credential. Reissue must be authoritative.
    if receipt.revocation_status == 'REVOKED' or (
            receipt.revocation_status == 'CURRENT' and receipt.current_evidence_ref != receipt.evidence_ref):
        return result('REVOKED','REVOCATION_OR_SUPERSESSION')
    if receipt.revocation_status != 'CURRENT':
        return result('UNKNOWN','REVOCATION_UNAVAILABLE')
    if (at >= expires or (at-issued).total_seconds() >= policy.max_evidence_age_seconds):
        return result('EXPIRED','EVIDENCE_EXPIRED')
    if at >= rev_expiry or (at-observed).total_seconds() >= policy.max_revocation_age_seconds:
        return result('UNKNOWN','REVOCATION_NOT_CURRENT')
    if receipt.assertion == 'CONFLICT':
        return result('UNVERIFIABLE_OR_CONFLICTING','AUTHENTIC_CONFLICT')
    if type(receipt.assertion) is not str or receipt.assertion not in {'OVER_18','UNDER_18'}:
        return result('UNKNOWN','THRESHOLD_UNVERIFIABLE')
    from datetime import timedelta
    end = min(expires,upper,rev_expiry)
    if (end-issued).total_seconds() > policy.max_evidence_age_seconds:
        end = issued+timedelta(seconds=policy.max_evidence_age_seconds)
    if (end-observed).total_seconds() > policy.max_revocation_age_seconds:
        end = observed+timedelta(seconds=policy.max_revocation_age_seconds)
    digest=hashlib.sha256((receipt.issuer_id+'\0'+receipt.evidence_ref).encode()).hexdigest()
    return result('VERIFIED_OVER_18' if receipt.assertion=='OVER_18' else 'VERIFIED_UNDER_18',
        'ADMITTED_THRESHOLD_RECEIPT',valid_until=end,evidence_digest=digest)


def surface_age_condition(surface, account_ref, evidence, *, now, policy=None, verifier=None,
                          entitled=False, recipient_account_ref=None, audience=None):
    """No permission grant: other account/market/editorial/send guards remain.

Nothing calls this mapper from App or Telegram. NOT_APPLIED does not suppress
existing clients; AGE_CONDITION_MET is not permission to publish, send or bet.
"""
    if type(surface) is not str:
        return 'UNKNOWN_SURFACE'
    if surface in SPORTS:
        return 'NOT_APPLICABLE'
    if surface not in PROTECTED:
        return 'UNKNOWN_SURFACE'
    # Resolve for this account/clock/current adapter source on every evaluation;
    # a cached AgeAuthority object cannot be transferred or replayed as a grant.
    authority = resolve_age_authority(account_ref,evidence,now=now,policy=policy,verifier=verifier)
    if authority.active is not True:
        return 'NOT_APPLIED'
    if authority.state != 'VERIFIED_OVER_18' or entitled is not True:
        return 'NOT_MET'
    if surface=='telegram_recipient' and (audience!='INDIVIDUAL' or not _label(account_ref)
            or recipient_account_ref!=account_ref):
        return 'NOT_MET'
    return 'AGE_CONDITION_MET_OTHER_GUARDS_REQUIRED'
