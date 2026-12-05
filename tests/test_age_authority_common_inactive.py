"""Synthetic signed receipts and server-owned revocation authority; no real issuer."""
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import hashlib
import hmac
import json
from pathlib import Path
import secrets

import pytest
from engines import age_authority_engine as age

NOW=datetime(2026,12,5,14,tzinfo=timezone.utc)
PROOF=b'OWNED_THRESHOLD_PROOF\0'
REVOCATION=b'OWNED_SERVER_REVOCATION\0'


def unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError('duplicate field')
        result[key]=value
    return result


class OwnedVerifier:
    def __init__(self):
        self.key=secrets.token_bytes(32)
        self.rev_key=secrets.token_bytes(32)
        self.calls=0
        self.proof=dict(issuer_id='OWNED',evidence_ref='owned-receipt-1',subject_ref='owned-account-A',
            threshold=18,assertion='OVER_18',issued_at=(NOW-timedelta(minutes=2)).isoformat(),
            expires_at=(NOW+timedelta(hours=1)).isoformat(),policy_revision='owned-v2')
        self.rev=dict(issuer_id='OWNED',policy_revision='owned-v2',subject_ref='owned-account-A',
            current_evidence_ref='owned-receipt-1',status='CURRENT',checked_at=NOW.isoformat(),
            expires_at=(NOW+timedelta(minutes=3)).isoformat())
    def signed(self,body,domain=PROOF):
        document=json.dumps(body,sort_keys=True).encode()
        key=self.key if domain==PROOF else self.rev_key
        return document,hmac.new(key,domain+document,hashlib.sha256).digest()
    def decode(self,signed,domain,key):
        if type(signed) is not tuple or len(signed)!=2:return None
        document,signature=signed
        if type(document) is not bytes or len(document)>4096 or type(signature) is not bytes:return None
        if not hmac.compare_digest(signature,hmac.new(key,domain+document,hashlib.sha256).digest()):return None
        value=json.loads(document,object_pairs_hook=unique)
        return value if type(value) is dict else None
    def verify(self,evidence,*,policy):
        self.calls+=1
        proof=self.decode(evidence,PROOF,self.key)
        # Current revocation state belongs to this server adapter. The claimant
        # cannot choose an older snapshot as part of the proof argument.
        rev=self.decode(self.signed(self.rev,REVOCATION),REVOCATION,self.rev_key)
        if not proof or not rev or rev['issuer_id']!=policy.issuer_id or rev['policy_revision']!=policy.revision:return None
        expected={'issuer_id','evidence_ref','subject_ref','threshold','assertion','issued_at','expires_at','policy_revision'}
        if set(proof)!=expected:return None
        data=dict(proof)
        for field in ('issued_at','expires_at'):data[field]=datetime.fromisoformat(data[field])
        return age.AuthenticatedReceipt(**data,revocation_status=rev['status'],
            revocation_checked_at=datetime.fromisoformat(rev['checked_at']),
            revocation_expires_at=datetime.fromisoformat(rev['expires_at']),
            revocation_subject_ref=rev['subject_ref'],current_evidence_ref=rev['current_evidence_ref'])


@pytest.fixture
def owned():
    verifier=OwnedVerifier()
    policy=age.AuthorityPolicy(enabled=True,issuer_id='OWNED',revision='owned-v2',
        valid_from=NOW-timedelta(days=1),valid_until=NOW+timedelta(days=1),
        max_evidence_age_seconds=7200,max_revocation_age_seconds=120)
    return policy,verifier


def resolve(owned,**kwargs):
    policy,verifier=owned
    return age.resolve_age_authority('owned-account-A',verifier.signed(verifier.proof),
        **dict(now=NOW,policy=policy,verifier=verifier,**kwargs))


def test_default_and_disabled_apply_no_client_gate_or_issuer_call(owned):
    policy,verifier=owned
    def forbidden(*args,**kwargs):pytest.fail('inactive called issuer')
    verifier.verify=forbidden
    for policy in (None,age.AuthorityPolicy(),replace(policy,enabled=False)):
        answer=age.resolve_age_authority('owned-account-A',{'paid':True,'role':'ADMIN','accepted_age':True},
            now=NOW,policy=policy,verifier=verifier)
        assert answer.state=='UNKNOWN' and answer.active is False
        assert age.surface_age_condition('combi_save','owned-account-A',None,
            now=NOW,policy=policy,verifier=verifier,entitled=True)=='NOT_APPLIED'


@pytest.mark.parametrize('field,value,expected',[
    ('issuer_id','foreign','UNKNOWN'),('policy_revision','old','UNKNOWN'),('threshold',True,'UNKNOWN'),
    ('subject_ref','owned-account-B','UNVERIFIABLE_OR_CONFLICTING'),
    ('assertion','UNDER_18','VERIFIED_UNDER_18'),('assertion','CONFLICT','UNVERIFIABLE_OR_CONFLICTING'),
    ('assertion','adult','UNKNOWN'),('issued_at',(NOW+timedelta(seconds=1)).isoformat(),'UNKNOWN'),
    ('expires_at',(NOW-timedelta(seconds=1)).isoformat(),'EXPIRED'),
    ('issued_at',NOW.replace(tzinfo=None).isoformat(),'UNKNOWN')])
def test_signed_receipt_partitions_are_not_role_or_boolean_authority(owned,field,value,expected):
    owned[1].proof[field]=value
    assert resolve(owned).state==expected


@pytest.mark.parametrize('change', ['signature','verified_dict','duplicate','oversize','revocation_domain'])
def test_real_owned_signature_and_closed_payload_required(owned,change):
    policy,verifier=owned
    document,signature=verifier.signed(verifier.proof)
    if change=='signature':signature=b'0'*32
    if change=='verified_dict':evidence={'verified':True,**verifier.proof}
    elif change=='duplicate':
        document=b'{"threshold":18,"threshold":18}'
        signature=hmac.new(verifier.key,PROOF+document,hashlib.sha256).digest()
        evidence=(document,signature)
    elif change=='oversize':evidence=(b'x'*4097,signature)
    elif change=='revocation_domain':evidence=verifier.signed(verifier.proof,REVOCATION)
    else:evidence=(document,signature)
    assert age.resolve_age_authority('owned-account-A',evidence,now=NOW,
        policy=policy,verifier=verifier).state=='UNKNOWN'


@pytest.mark.parametrize('field,value,expected',[
    ('status','REVOKED','REVOKED'),('status','UNKNOWN','UNKNOWN'),
    ('subject_ref','owned-account-B','UNVERIFIABLE_OR_CONFLICTING'),
    ('current_evidence_ref','newer-receipt','REVOKED'),
    ('checked_at',(NOW-timedelta(minutes=2)).isoformat(),'UNKNOWN'),
    ('expires_at',NOW.isoformat(),'UNKNOWN')])
def test_current_server_revocation_controls_old_proof_replay(owned,field,value,expected):
    owned[1].rev[field]=value
    assert resolve(owned).state==expected


def test_effective_expiry_and_reads_never_renew_original_evidence(owned):
    policy,verifier=owned
    result=resolve(owned)
    assert result.state=='VERIFIED_OVER_18' and result.valid_until==NOW+timedelta(seconds=120)
    assert result.evidence_digest and result.evidence_digest not in str(verifier.proof)
    later=age.resolve_age_authority('owned-account-A',verifier.signed(verifier.proof),
        now=NOW+timedelta(seconds=119),policy=policy,verifier=verifier)
    assert later.valid_until==result.valid_until
    expired=age.resolve_age_authority('owned-account-A',verifier.signed(verifier.proof),
        now=NOW+timedelta(seconds=120),policy=policy,verifier=verifier)
    assert expired.state=='UNKNOWN'


@pytest.mark.parametrize('surface',sorted(age.PROTECTED))
def test_every_protected_surface_rechecks_current_subject_and_authority(owned,surface):
    policy,verifier=owned
    kwargs=dict(now=NOW,policy=policy,verifier=verifier,entitled=True,
        recipient_account_ref='owned-account-A',audience='INDIVIDUAL')
    evidence=verifier.signed(verifier.proof)
    assert age.surface_age_condition(surface,'owned-account-A',evidence,**kwargs)=='AGE_CONDITION_MET_OTHER_GUARDS_REQUIRED'
    assert age.surface_age_condition(surface,'owned-account-B',evidence,**kwargs)=='NOT_MET'
    verifier.rev['status']='REVOKED'
    assert age.surface_age_condition(surface,'owned-account-A',evidence,**kwargs)=='NOT_MET'


def test_adult_evidence_grants_no_membership_and_no_shared_or_foreign_delivery(owned):
    policy,verifier=owned
    evidence=verifier.signed(verifier.proof)
    for entitled in (False,None,1,'PRO'):
        assert age.surface_age_condition('odds_double_chance','owned-account-A',evidence,
            now=NOW,policy=policy,verifier=verifier,entitled=entitled)=='NOT_MET'
    for audience,recipient in [('GROUP','owned-account-A'),('INDIVIDUAL','owned-account-B'),(None,None)]:
        assert age.surface_age_condition('telegram_recipient','owned-account-A',evidence,now=NOW,
            policy=policy,verifier=verifier,entitled=True,audience=audience,
            recipient_account_ref=recipient)=='NOT_MET'


@pytest.mark.parametrize('surface',sorted(age.SPORTS))
def test_free_sports_keep_their_own_access_rules_without_age_gate(surface):
    assert age.surface_age_condition(surface,None,None,now=NOW)=='NOT_APPLICABLE'


def test_no_production_caller_or_activation_added():
    root=Path(__file__).resolve().parents[1]
    for path in [root/'app.py',root/'gunicorn.conf.py',*sorted((root/'blueprints').rglob('*.py'))]:
        assert 'age_authority_engine' not in path.read_text(encoding='utf-8')


@pytest.mark.parametrize('field,value',[('assertion',[]),('assertion',{}),('evidence_ref','\ud800')])
def test_authenticated_malformed_values_are_unknown_not_exceptions(owned,field,value):
    owned[1].proof[field]=value
    assert resolve(owned).state=='UNKNOWN'


def test_missing_evidence_cannot_initiate_verification(owned):
    policy,verifier=owned
    assert age.resolve_age_authority('owned-account-A',None,now=NOW,
        policy=policy,verifier=verifier).state=='UNKNOWN'
    assert verifier.calls==0


def test_large_explicit_policy_cannot_overflow_or_extend_issuer_and_revocation_deadlines(owned):
    policy,verifier=owned
    policy=replace(policy,max_evidence_age_seconds=10**100,max_revocation_age_seconds=10**100)
    answer=age.resolve_age_authority('owned-account-A',verifier.signed(verifier.proof),
        now=NOW,policy=policy,verifier=verifier)
    assert answer.valid_until==NOW+timedelta(minutes=3)
