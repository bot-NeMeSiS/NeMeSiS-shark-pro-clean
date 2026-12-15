"""Current Calendar HTTP keeps755subjects while counting32visible singleton teams."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
import sys

import pytest
from flask import template_rendered
from test_tipster_customer_journey import customer_cohort
from test_statistics_refresh_integration import fixture_payload
from test_realtime_request_read_efficiency import _freeze
from engines import api_football_live_tracker_engine as live
from engines.fixture_snapshot_read_model import PreparedFixtureSnapshot


@pytest.mark.parametrize('role',['anonymous','elite'])
def test_actual_finished_calendar_preserves755subjects_and_full_team_order(customer_cohort,monkeypatch,role):
    p=customer_cohort;a=p['a'];now=p['current'][0]
    competitions=[(140,'LaLiga EA Sports','Spain'),(141,'Segunda División','Spain'),
                  (190,'Liga F','Spain'),(435,'Primera Federación - Group 1','Spain'),
                  (999001,'Tercera División propia','Spain')]
    competitions += [(999002+i,'Competición propia '+str(i),'Spain' if i<22 else 'England' if i<90 else 'Germany')
                     for i in range(207)]
    ids=set();names=set()
    with closing(sqlite3.connect(p['db'])) as conn,conn:
        conn.execute('DELETE FROM matches')
        for index in range(755):
            lid,name,country=competitions[index%212];fid=p['fids'][0]+20000+index
            native=fixture_payload(fid,status='FT')
            native['league'].update(id=lid,name=name,country=country,season=now.year)
            native['fixture'].update(date=(now-timedelta(hours=2,minutes=index%60)).isoformat(),
                                     status={'short':'FT','elapsed':90})
            native['goals']={'home':1,'away':0}
            for side,offset in [('home',0),('away',1)]:
                label='Owned finished '+side+' '+str(index);names.add(label)
                native['teams'][side].update(id=71000+index*2+offset,name=label)
            assert live._upsert_fixture(conn,native)==1
            ids.add('af-'+str(fid))
    _freeze(a,monkeypatch,now);a.invalidate_v934_realtime_cache('v934:sports:')
    captured=[];team_counts=[];previous=sys.getprofile()
    def observe(sender,template,context,**kwargs):
        if template.name=='calendar.html':captured.append(context)
    def profile(frame,event,arg):
        if callable(previous):previous(frame,event,arg)
        if event=='call' and frame.f_code is PreparedFixtureSnapshot.count_rows.__code__:
            key=frame.f_back.f_locals.get('key')
            if isinstance(key,tuple) and key[0]=='teams':team_counts.append(key[1])
    before_calls=len(p['odds_attempts']),len(p['prediction_attempts'])
    client=a.app.test_client() if role=='anonymous' else p['clients'][role]
    template_rendered.connect(observe,a.app,weak=False);sys.setprofile(profile)
    try:response=client.get('/calendario?lane=finished')
    finally:sys.setprofile(previous);template_rendered.disconnect(observe,a.app)
    assert response.status_code==200 and len(captured)==1
    calendar=captured[0]['data']['calendar']
    assert {row['id'] for row in calendar['matches']}==ids
    assert calendar['counts']['visible']==calendar['counts']['all']==755
    expected=[{'label':label,'value':label,'count':1} for label in sorted(names)[:32]]
    assert calendar['facets']['teams']==expected
    assert sorted(team_counts)==sorted(names)[:32] and len(team_counts)==32
    assert calendar['facet_identity_state']==calendar['count_identity_state']=='PREPARED'
    assert (len(p['odds_attempts']),len(p['prediction_attempts']))==before_calls
    with closing(sqlite3.connect(p['db'])) as conn:
        assert conn.execute('SELECT COUNT(*) FROM matches').fetchone()[0]==755
    user=captured[0].get('current_user')
    assert (user or {}).get('id')==(None if role=='anonymous' else p['identities']['elite']['id'])
