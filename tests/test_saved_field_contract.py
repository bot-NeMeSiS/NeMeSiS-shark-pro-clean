"""Own synthetic match snapshots only; no provider or productive browser access."""
from datetime import datetime,timedelta
import json
import socket
import pytest
from engines import v935_launch_trust_engine as truth
from engines.match_engine import real_time_state
from engines.live_engine import normalize_live_state,build_live_depth,build_match_detail
from engines.match_context_engine import build_match_context

NOW=datetime(2026,11,28,20,0,tzinfo=truth.MADRID_TZ)

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(truth,'madrid_now',lambda now=None:NOW if now is None else now)
    def deny(*a,**k):raise AssertionError('No external requests in field contract tests')
    monkeypatch.setattr(socket.socket,'connect',deny)
    monkeypatch.setattr(socket,'create_connection',deny)


def sample():
    kickoff=(NOW-timedelta(hours=1)).isoformat()
    events=[]
    for index,(kind,detail,side,minute) in enumerate([
        ('Goal','Normal Goal','home',0),('Card','Yellow Card','away',25),
        ('subst','Substitution','home',45),('Var','Goal cancelled','away',47),
        ('Goal','Penalty','away',49),('Card','Red Card','home',50),
        ('subst','Substitution','away',55),('Card','Second Yellow card','home',58)]):
        events.append({'time':{'elapsed':minute,'extra':2 if index==2 else None},
          'type':kind,'detail':detail,'team':{'id':10 if side=='home' else 20,'name':'Club Norte QA' if side=='home' else 'Club Sur QA'},
          'player':{'id':100+index,'name':'Jugador QA '+str(index)},'assist':{'id':200+index,'name':'Asistencia QA '+str(index)}})
    raw={'fixture':{'id':99001,'date':kickoff,'status':{'short':'2H','elapsed':58}},
      'league':{'id':140,'name':'Liga QA','country':'Spain','season':2026},
      'teams':{'home':{'id':10,'name':'Club Norte QA'},'away':{'id':20,'name':'Club Sur QA'}},
      'goals':{'home':1,'away':1},'events':events}
    return {'id':'af-99001','external_id':'99001','source':'api_football_live','sport_key':'soccer',
      'competition_id':'140','competition_name':'Liga QA','league_name':'Liga QA','country':'Spain','season':'2026',
      'home_team':'Club Norte QA','away_team':'Club Sur QA','home_team_id':'10','away_team_id':'20',
      'kickoff_iso':kickoff,'match_date':'2026-11-28','kickoff_time':'19:00',
      'status':'2H','minute':'58','home_score':1,'away_score':1,
      'last_synced_at':(NOW-timedelta(minutes=10)).isoformat(),'updated_at':(NOW-timedelta(minutes=10)).isoformat(),
      'raw_json':json.dumps(raw)}


def test_stale_never_falls_back_to_upcoming():
    row=sample()
    assert truth.match_status_truth(row)['lifecycle']=='STALE'
    assert real_time_state(row)['key']=='stale'
    assert normalize_live_state(row)['key']=='STALE'
    assert build_live_depth(row)['minute']==''
    assert build_match_detail(row)['timeline'][0]['title']!='Partido preparado'


def test_saved_native_events_reach_context_without_borrowing_fixture_clock():
    row=sample();detail=build_match_detail(row)
    context=build_match_context(detail,evaluation_time=NOW)
    assert context['lifecycle']['key']=='STALE' and not context['lifecycle']['is_live']
    events=context['event_summary']
    assert events['available'] and events['count']==8
    assert events['observed_at'] is None
    assert events['items'][0]['minute']==0
    assert events['items'][0]['minute_label']=="0'"
    assert {item['event_type'] for item in events['items']} >= {'goal','yellow_card','red_card','substitution','var'}


def test_statistics_api_uses_one_canonical_snapshot(app_module,monkeypatch):
    row=sample();detail=build_match_detail(row)
    stats_clock=(NOW-timedelta(minutes=4)).isoformat()
    cached={'available':True,'source':'api_football_stats_cache','updated_at':stats_clock,'items':[
      {'label':'Ball Possession','home':'33%','away':'67%'},
      {'label':'Shots on Goal','home':'2','away':'4'},
      {'label':'Red Cards','home':'0','away':'0'}]}
    monkeypatch.setattr(app_module,'APP_INITIALIZED',True)
    monkeypatch.setattr(app_module,'_SEEDED_DB_PATH',app_module.DB_PATH)
    monkeypatch.setattr(app_module,'match_detail',lambda *_:detail)
    monkeypatch.setattr(app_module,'_cached_match_statistics',lambda *_:cached)
    monkeypatch.setattr(app_module,'statistics_refresh_state_for_match',lambda *_:{'status':'AVAILABLE','last_success_at':stats_clock,'provider_observed_at':stats_clock})
    monkeypatch.setattr(app_module,'live_tracker_for_match',lambda *_:{})
    result=app_module.app.test_client().get('/api/matches/af-99001/statistics')
    assert result.status_code==200
    data=result.get_json()
    assert data['statistics']==data['statistics_context']
    assert data['statistics']['available'] and data['statistics']['item_count']==3
    assert data['statistics']['updated_at']==stats_clock
    assert data['state']['state']=='STALE' and not data['state']['is_live']
    assert data['events']['count']==8
    assert data['momentum']['available'] is False
    assert data['momentum']['stats_available'] is True
    assert data['momentum']['value'] is None
    assert data['momentum']['momentum_local'] is None


def test_event_freshness_does_not_inherit_match_clock():
    row=sample()
    row['updated_at']=row['last_synced_at']=NOW.isoformat()
    context=build_match_context(build_match_detail(row),evaluation_time=NOW)
    assert context['event_summary']['observed_at'] is None
    assert context['transparency']['timeline']['freshness']=='Frescura desconocida'


@pytest.mark.parametrize('change', ['fixture','home','league','source','kickoff'])
def test_foreign_native_payload_never_grants_events(change):
    from engines.saved_match_field import saved_fixture_events
    row=sample();raw=json.loads(row['raw_json'])
    if change=='fixture':raw['fixture']['id']=99002
    elif change=='home':raw['teams']['home']['id']=30
    elif change=='league':raw['league']['id']=141
    elif change=='source':row['source']='another_provider'
    elif change=='kickoff':raw['fixture']['date']=(NOW+timedelta(days=1)).isoformat()
    row['raw_json']=json.dumps(raw)
    result=saved_fixture_events(row)
    assert not result['available'] and result['items']==[]


@pytest.mark.parametrize('raw', ['{', '[]', '{"events":[],"events":[]}', '{"events":{}}', 'x'*524289])
def test_invalid_saved_payload_is_unavailable(raw):
    from engines.saved_match_field import saved_fixture_events
    assert saved_fixture_events({**sample(),'raw_json':raw})['items']==[]


@pytest.mark.parametrize('minute,expected', [(0,0),('0',0),(None,None),(False,None),(-1,None),(2.5,None),('?',None)])
def test_event_minutes_do_not_turn_missing_into_zero(minute,expected):
    from engines.saved_match_field import saved_fixture_events
    row=sample();raw=json.loads(row['raw_json']);raw['events']=raw['events'][:1]
    raw['events'][0]['time']['elapsed']=minute
    row['raw_json']=json.dumps(raw)
    result=saved_fixture_events(row)
    assert result['items'][0]['minute']==expected
    assert result['items'][0]['source_timestamp'] is None


def test_foreign_team_and_payload_limit_are_explicit():
    from engines.saved_match_field import saved_fixture_events
    row=sample();raw=json.loads(row['raw_json']);raw['events'][0]['team']['id']=999
    row['raw_json']=json.dumps(raw)
    result=saved_fixture_events(row)
    assert len(result['items'])==7 and result['excluded_count']==1
    raw['events']=[raw['events'][1]]*300;row['raw_json']=json.dumps(raw)
    result=saved_fixture_events(row)
    assert result['truncated'] and len(result['items'])==256 and result['excluded_count']==44


def test_existing_verified_timeline_takes_precedence():
    detail=build_match_detail(sample())
    clock=(NOW-timedelta(minutes=2)).isoformat()
    detail['timeline']=[{'event_type':'goal','minute':12,'team':'Club Norte QA',
      'player':'Otro jugador QA','source':'api_football','captured_at':clock}]
    context=build_match_context(detail,evaluation_time=NOW)
    assert context['event_summary']['count']==1
    assert context['event_summary']['observed_at']==clock
    assert 'saved_fixture_snapshot' not in context['event_summary']
    assert context['transparency']['timeline']['freshness']=='Instantánea observada'


def test_saved_events_render_as_saved_not_as_live(app_module):
    context=build_match_context(build_match_detail(sample()),evaluation_time=NOW)
    with app_module.app.test_request_context():
        template=app_module.app.jinja_env.from_string("{% from 'components/v944_match_center.html' import timeline %}{{ timeline(context) }}")
        html=template.render(context=context)
    assert html.count('data-canonical-timeline-event=')==8
    assert 'Eventos guardados de este partido; no indican actividad en directo.' in html
    assert 'Hora de observación no disponible.' in html
    with app_module.app.test_request_context('/admin/picks'):
        admin_html=template.render(context=context)
    assert 'Frescura desconocida' in admin_html
    assert "0&#39;" in html or "0'" in html


@pytest.mark.parametrize('key,expected,live,minute',[
 ('STALE','STALE',False,58),('UPCOMING','UPCOMING',False,None),
 ('LIVE','LIVE',True,0),('HALFTIME','HT',True,45),
 ('FINISHED','FT',False,90),('RESULT_PENDING','SUSPENDED',False,None)])
def test_api_compatibility_state_uses_canonical_lifecycle(key,expected,live,minute):
    from engines.saved_match_field import statistics_api_projection
    data=statistics_api_projection({'lifecycle':{'key':key,'is_live':live,'minute':minute},'statistics':{}})
    assert data['state']['state']==expected
    assert data['state']['minute']==(str(minute) if live else '')
    assert data['momentum']['value'] is None
    assert data['momentum']['presion'] is None


def test_qualified_activity_preserves_zero_without_claiming_provider_metric():
    from engines.saved_match_field import statistics_api_projection
    data=statistics_api_projection({'statistics':{'available':True,'activity_index':{
      'available':True,'method':'weighted_provider_statistics','home_pct':0,'away_pct':100,
      'observed_at':'2026-11-28T19:40:00Z'}}})
    assert data['momentum']['available']
    assert data['momentum']['momentum_local']==0
    assert data['momentum']['momentum_visitante']==100
    assert data['momentum']['observed_at']=='2026-11-28T19:40:00Z'
    assert not data['momentum']['provider_metric'] and not data['momentum']['spatial_map_available']


def test_saved_duplicate_events_do_not_become_duplicate_facts():
    row=sample();raw=json.loads(row['raw_json']);raw['events']*=2;row['raw_json']=json.dumps(raw)
    events=build_match_context(build_match_detail(row),evaluation_time=NOW)['event_summary']
    assert events['count']==8
    assert len({item['id'] for item in events['items']})==8


def test_stale_enum_reaches_sync_plan_without_becoming_live():
    from engines.match_engine import sync_plan
    plan=sync_plan([sample()],NOW.isoformat())
    assert plan['states']['stale']==1 and plan['states']['upcoming']==0
    assert plan['sync_status']=='standby' and plan['refresh_seconds']==90
