"""Bounded own-clock cached authority, never a new contract from missing fields."""
from datetime import datetime, timezone
from email.utils import formatdate
import sqlite3
import pytest
from test_api_football_account_control import account, headers, receipt
from engines import api_football_account_control as guard


def policy(a,t):
    with sqlite3.connect(a.path) as conn:
        conn.row_factory=sqlite3.Row
        return guard.adaptive_allocation(conn,{'API_FOOTBALL_KEY':'owned-test-credential'},t[0])


def test_opaque_success_does_not_erase_a_same_day_complete_authority_with_its_own_clock(account):
    a,t=account
    receipt(a,t[0])
    original=a.snapshot()
    t[0]+=329
    permit=a.reserve('live');a.start(permit)
    a.finish(permit,{'Date':formatdate(t[0],usegmt=True)},200)
    current=policy(a,t)
    assert current['mode']==guard.VERIFIED_CAPACITY
    assert current['feature']==500 and current['shared']==500+288+288
    assert current['numeric_capacity_observation']['observed_at_utc']==original['observed_at_utc']
    assert current['provider_usage']>=original['provider_used_upper']+1
    assert a.refund_before_network(permit) is False


def test_partial_minute_zero_is_a_restriction_even_without_other_quota_fields(account):
    a,t=account
    receipt(a,t[0])
    t[0]+=329
    permit=a.reserve('live');a.start(permit)
    a.finish(permit,{'Date':formatdate(t[0],usegmt=True),'X-RateLimit-Remaining':'0'},200)
    with pytest.raises(guard.AccountDeferred,match='PROVIDER_MINUTE'):
        a.reserve('warehouse')


def test_opaque_success_never_creates_a_baseline(account):
    a,t=account
    p=a.reserve('live');a.start(p);a.finish(p,{'Date':formatdate(t[0],usegmt=True)},200)
    observed=policy(a,t)
    assert observed['mode']=='UNKNOWN_LEGACY_CAPTURE' and observed['feature']==60
    assert observed['provider_usage'] is None


def test_opaque_receipts_cannot_extend_original_authority_expiry(account):
    a,t=account;initial=t[0]
    receipt(a,initial)
    for seconds in [899,901]:
        t[0]=initial+seconds
        p=a.reserve('live');a.start(p);a.finish(p,{'Date':formatdate(t[0],usegmt=True)},200)
        observed=policy(a,t)
        assert observed['numeric_capacity_observation']['observed_at_utc']==datetime.fromtimestamp(initial,timezone.utc).isoformat()
        assert observed['mode']==(guard.VERIFIED_CAPACITY if seconds==899 else 'UNKNOWN_LEGACY_CAPTURE')
    assert observed['feature']==60 and observed['shared']==600


@pytest.mark.parametrize('kind',['missing_date','invalid_date','future_date','malformed_quota','incomplete_quota','retry_hint'])
def test_ambiguous_or_partial_quota_evidence_stays_conservative(account,kind):
    a,t=account;receipt(a,t[0]);t[0]+=329
    h={'Date':formatdate(t[0],usegmt=True)}
    if kind=='missing_date':h={}
    if kind=='invalid_date':h={'Date':'not a clock'}
    if kind=='future_date':h={'Date':formatdate(t[0]+600,usegmt=True)}
    if kind=='malformed_quota':h['x-ratelimit-requests-limit']='not a limit'
    if kind=='incomplete_quota':h['x-ratelimit-requests-limit']='7500'
    if kind=='retry_hint':h['Retry-After']='60'
    p=a.reserve('live');a.start(p);a.finish(p,h,200)
    observed=policy(a,t)
    assert observed['mode']=='UNKNOWN_LEGACY_CAPTURE' and observed['feature']==60


@pytest.mark.parametrize('signal',['free_limit','daily_zero','inactive','429'])
def test_explicit_restrictions_override_previous_complete_authority(account,signal):
    a,t=account;receipt(a,t[0]);t[0]+=329
    p=a.reserve('live');a.start(p)
    h={'Date':formatdate(t[0],usegmt=True)}
    if signal=='free_limit':h.update({'x-ratelimit-requests-limit':'100','X-RateLimit-Limit':'10'})
    if signal=='daily_zero':h['x-ratelimit-requests-remaining']='0'
    a.finish(p,h,429 if signal=='429' else 200)
    if signal=='inactive':a.plan(p,{'active':False},observed_at=t[0])
    assert not a.snapshot()['can_expand']
    if signal=='free_limit':
        assert a.snapshot()['daily_cap']==100 and a.snapshot()['minute_cap']==10
    if signal in {'daily_zero','429'}:
        with pytest.raises(guard.AccountDeferred):a.reserve('warehouse')


def test_old_complete_response_cannot_shorten_a_newer_minute_zero_clock(account):
    a,t=account;receipt(a,t[0]);initial=t[0]
    t[0]=initial+329;old=a.reserve('live');a.start(old)
    t[0]=initial+331;zero=a.reserve('warehouse');a.start(zero)
    a.finish(zero,{'Date':formatdate(t[0],usegmt=True),'X-RateLimit-Remaining':'0'},200)
    zero_at=t[0]
    t[0]+=1;a.finish(old,headers(initial+329,remaining=6999),200)
    t[0]=zero_at+59
    with pytest.raises(guard.AccountDeferred,match='PROVIDER_MINUTE'):a.reserve('postmatch')
    t[0]=zero_at+61
    assert a.reserve('postmatch')


def test_opaque_response_cannot_revive_previous_utc_day_or_other_credential(account):
    a,t=account;receipt(a,t[0])
    t[0]=datetime(2026,11,30,0,0,1,tzinfo=timezone.utc).timestamp()
    p=a.reserve('live');a.start(p);a.finish(p,{'Date':formatdate(t[0],usegmt=True)},200)
    assert policy(a,t)['mode']=='UNKNOWN_LEGACY_CAPTURE'
    b=guard.Account(a.path,'another-owned-credential',clock=lambda:t[0])
    p=b.reserve('live');b.start(p);b.finish(p,{'Date':formatdate(t[0],usegmt=True)},200)
    assert b.snapshot()['provider_used_upper'] is None and not b.snapshot()['can_expand']


def test_real_odds_claim_with_64_prior_uses_retained_authority_without_http(account):
    from datetime import timedelta
    from engines import api_football_odds_engine as odds
    a,t=account;receipt(a,t[0]);t[0]+=329
    permit=a.reserve('live');a.start(permit)
    a.finish(permit,{'Date':formatdate(t[0],usegmt=True)},200)
    now=datetime.fromtimestamp(t[0],timezone.utc)
    env={'API_FOOTBALL_KEY':'owned-test-credential','API_FOOTBALL_ODDS_DAILY_CALL_BUDGET':'auto','API_FOOTBALL_DAILY_CALL_BUDGET':'auto'}
    with sqlite3.connect(a.path) as conn:
        conn.row_factory=sqlite3.Row
        odds._ensure_schema(conn)
        conn.execute('CREATE TABLE matches(id TEXT PRIMARY KEY,external_id TEXT,source TEXT,match_date TEXT,kickoff_iso TEXT,status TEXT,home_team TEXT,away_team TEXT)')
        kickoff=now+timedelta(days=1)
        conn.execute('INSERT INTO matches VALUES(?,?,?,?,?,?,?,?)',('af-501','501','API-Football',kickoff.date().isoformat(),kickoff.isoformat(),'NS','Owned home','Owned away'))
        conn.execute('INSERT INTO '+odds.DAILY_TABLE+' VALUES(?,?,?,?)',(now.date().isoformat(),64,64,now.isoformat()))
        conn.commit()
        candidates=odds._candidates(conn,now,14)
        evidence={}
        claim=odds._claim(conn,candidates,odds._settings(env,None),env,now,allocation_evidence=evidence)
        assert len(claim[0])==1 and claim[2] is None
        assert evidence['mode']==guard.VERIFIED_CAPACITY
        assert evidence['feature_allocation']==500
        assert conn.execute('SELECT estimated_calls FROM '+odds.DAILY_TABLE).fetchone()[0]==65
        assert conn.execute('SELECT actual_calls FROM api_usage_guard WHERE id=?',(claim[1],)).fetchone()[0]==0
