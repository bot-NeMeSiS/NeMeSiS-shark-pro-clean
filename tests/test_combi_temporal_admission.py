"""Bounded temporal admission over exact A03 engines and owned SQLite only."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from test_combi_advisor_contract import db, fixture
from test_combi_match_catalogue import quotes,provider_quote_clock
from test_combi_bounded_admission import _insert
from engines import client_combi_store as store

NOW=datetime(2026,12,3,7,35,tzinfo=timezone.utc)
TARGET=999999


def population(path,count=2001,*,match_date=True,far_featured=False,display_mismatch=False):
    own=fixture(TARGET)
    near=datetime(2026,12,3,20,0,tzinfo=timezone.utc)
    own.update(home_team='Temporal Cercano QA',away_team='Rival Cercano QA',
               kickoff_iso=near.isoformat(),last_synced_at=NOW.isoformat())
    with sqlite3.connect(path) as conn:
        conn.execute('DELETE FROM picks');conn.execute('DELETE FROM matches')
        if match_date:conn.execute('ALTER TABLE matches ADD COLUMN match_date TEXT')
        if match_date:own['match_date']='2027-01-01' if display_mismatch else near.date().isoformat()
        _insert(conn,'matches',own)
        for index in range(count):
            value=fixture(index+1)
            future=NOW+timedelta(days=2,minutes=index)
            value.update(kickoff_iso=future.isoformat(),last_synced_at=NOW.isoformat())
            if far_featured:value['competition_name']='UEFA Champions League'
            if match_date:value['match_date']=NOW.date().isoformat() if display_mismatch else future.date().isoformat()
            _insert(conn,'matches',value)
    quotes(path,ids=(TARGET,),home_team=own['home_team'],away_team=own['away_team'],created_at=NOW.isoformat())
    provider_quote_clock(path,ids=(TARGET,),observed_at=NOW.isoformat())
    return own


def read(path,filters=None,user='a'):
    return store.read_center(path,user,now=NOW,catalogue_filters=filters or {})['catalogue']


def assert_current_target(cat):
    assert len(cat['matches'])==1 and cat['matches'][0]['id']=='m'+str(TARGET)
    choices=cat['matches'][0]['groups'][0]['choices']
    assert len(choices)==3 and all(c['eligible'] for c in choices)
    assert {c['selection'] for c in choices}=={'1','X','2'}
    assert all(c['quote_clock_scope']=='PROVIDER_QUOTE_TIME' for c in choices)
    assert all(c['observed_at']==NOW.isoformat() for c in choices)
    assert cat['external_calls']==0


def test_today_current_quote_is_not_displaced_by_two_thousand_later_fixtures(db,tmp_path):
    population(db)
    before=Path(db).read_bytes()
    explicit=read(db,{'q':'Temporal Cercano'})
    assert_current_target(explicit)
    default=read(db)
    proof={'schema':'OWNED_COMBI_TEMPORAL_ADMISSION_V1','synthetic_only':True,
           'engine_base':'A03patch87ba1f9c30dfbe9749959069fd04a8f1d3580d038199a00c397044d8c5c071f7 on3eeb',
           'future_records':2002,'matching_competition':'Liga QA','default_total':default['total'],
           'default_limit':default['scan_limit'],'default_truncated':default['truncated'],
           'default_first_ids':[r['id'] for r in default['matches']],
           'explicit_target_ids':[r['id'] for r in explicit['matches']],
           'explicit_target_eligible':True,'quote_provider_clock':NOW.isoformat(),
           'database_unchanged':Path(db).read_bytes()==before,
           'default_contains_target':any(r['id']=='m'+str(TARGET) for r in default['matches'])}
    (tmp_path/'temporal-admission-proof.json').write_text(json.dumps(proof,indent=2)+'\n',encoding='utf-8')
    assert default['scan_limit']==2000 and default['total']==2000 and default['truncated'] is True
    assert Path(db).read_bytes()==before
    assert proof['default_contains_target'] is True

def test_temporal_order_uses_canonical_kickoff_without_match_date_column(db):
    population(db,match_date=False)
    default=read(db)
    assert default['truncated'] is True and default['scan_limit']==2000
    assert default['matches'][0]['id']=='m'+str(TARGET)


def test_legacy_display_date_cannot_replace_the_canonical_kickoff(db):
    population(db,display_mismatch=True)
    default=read(db)
    assert default['truncated'] is True and default['matches'][0]['id']=='m'+str(TARGET)
    assert default['matches'][0]['kickoff'].startswith('2026-12-03T21:00:00')


def test_existing_featured_first_policy_is_not_changed_to_all_today_first(db):
    population(db,far_featured=True)
    default=read(db)
    assert default['truncated'] is True and default['total']==2000
    assert all(row['competition']=='UEFA Champions League' for row in default['matches'])
    assert 'm'+str(TARGET) not in {row['id'] for row in default['matches']}
    assert_current_target(read(db,{'q':'Temporal Cercano'}))


def test_explicit_target_uses_the_same_priority_before_the_bound(db):
    population(db,far_featured=True)
    result=read(db,{'target':'m'+str(TARGET)})
    assert result['truncated'] is True and result['scan_limit']==2000
    assert result['matches'][0]['id']=='m'+str(TARGET)
    assert all(choice['eligible'] for choice in result['matches'][0]['groups'][0]['choices'])


def test_ordering_does_not_grant_free_access_or_rejuvenate_old_quote(db):
    population(db,count=3)
    before=Path(db).read_bytes()
    free=read(db,{'q':'Temporal Cercano'},user='f')
    assert free['matches'][0]['groups'][0]['market_reading']['state']=='PLAN_LOCKED'
    assert all(not choice['eligible'] for choice in free['matches'][0]['groups'][0]['choices'])
    assert Path(db).read_bytes()==before
    provider_quote_clock(db,ids=(TARGET,),observed_at=(NOW-timedelta(days=1)).isoformat())
    before=Path(db).read_bytes()
    expired=read(db,{'q':'Temporal Cercano'})
    assert all(not choice['eligible'] for choice in expired['matches'][0]['groups'][0]['choices'])
    assert all(choice['observed_at']==(NOW-timedelta(days=1)).isoformat()
               for choice in expired['matches'][0]['groups'][0]['choices'])
    assert Path(db).read_bytes()==before