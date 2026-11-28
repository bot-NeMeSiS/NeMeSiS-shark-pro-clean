"""Pure projections of already saved field facts, never a collector or publisher."""
from __future__ import annotations
import json
from collections.abc import Mapping
from engines.fixture_realtime_projection import verify_native_fixture_owner
from engines.v935_launch_trust_engine import match_kickoff_madrid

MAX_PAYLOAD_CHARS=512*1024
MAX_EVENTS=256
KINDS=frozenset({'goal','card','subst','substitution','var'})


def _unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError('Duplicate saved field')
        result[key]=value
    return result


def _text(value,limit=180):
    return str(value).replace('\r',' ').replace('\n',' ').strip()[:limit] if value is not None else ''


def _identifier(value):
    if type(value) not in (str,int):return ''
    text=str(value)
    return text if text.isascii() and text.isdecimal() and 0<len(text)<=18 and text[0]!='0' else ''


def _minute(value,maximum):
    if type(value) is int:return value if 0<=value<=maximum else None
    if type(value) is str and value.isascii() and value.isdecimal():
        parsed=int(value) if len(value)<=3 else -1
        return parsed if 0<=parsed<=maximum else None
    return None


def saved_fixture_events(match):
    """Read original native events only after the same fixture's ownership proof.

    A fixture/sync clock is never an event receipt. Original API events have no
    receipt time here, so their observation time stays unknown. Their match
    minutes and known zero are retained; no provider event ID is fabricated.
    """
    result={'available':False,'items':[],'raw_count':None,'excluded_count':None,
            'source':'api_football','snapshot_kind':'persisted_fixture_payload',
            'observed_at':None,'truncated':False,'reason':'SECTION_UNAVAILABLE'}
    if not isinstance(match,Mapping):return result
    raw=match.get('raw_json')
    if isinstance(raw,str):
        if len(raw)>MAX_PAYLOAD_CHARS:return {**result,'reason':'PAYLOAD_LIMIT'}
        try:raw=json.loads(raw,object_pairs_hook=_unique)
        except (ValueError,TypeError,RecursionError):return {**result,'reason':'INVALID_PAYLOAD'}
    if not isinstance(raw,dict) or not isinstance(raw.get('events'),list):return result
    events=raw['events']
    result.update(raw_count=len(events),excluded_count=0,truncated=len(events)>MAX_EVENTS)
    owner=verify_native_fixture_owner({**match,'raw_json':raw},kickoff_for=match_kickoff_madrid)
    if not owner:return {**result,'reason':'FIXTURE_IDENTITY_UNVERIFIED','excluded_count':len(events)}
    sides={str(owner['home_team_id']):'home',str(owner['away_team_id']):'away'}
    items=[]
    for event in events[:MAX_EVENTS]:
        if not isinstance(event,dict):continue
        kind=_text(event.get('type'),40).casefold()
        team=event.get('team')
        if kind not in KINDS or not isinstance(team,dict):continue
        team_id=_identifier(team.get('id'));side=sides.get(team_id)
        if not side:continue
        clock=event.get('time') if isinstance(event.get('time'),dict) else {}
        minute=_minute(clock.get('elapsed'),180);extra=_minute(clock.get('extra'),45)
        player=event.get('player') if isinstance(event.get('player'),dict) else {}
        assist=event.get('assist') if isinstance(event.get('assist'),dict) else {}
        items.append({'event_type':kind,'minute':minute,
          'added_time':extra,'team':match.get(side+'_team'),'team_id':team_id,
          'player':_text(player.get('name')) or None,'player_id':_identifier(player.get('id')) or None,
          'related_player':_text(assist.get('name')) or None,'related_player_id':_identifier(assist.get('id')) or None,
          'detail':_text(event.get('detail'),220),'description':_text(event.get('detail'),220),
          'source':'api_football','source_timestamp':None,'captured_at':None,
          'observation_scope':'SAVED_NATIVE_FIXTURE_EVENT'})
    result.update(available=bool(items),items=items,excluded_count=len(events)-len(items),
                  reason='AVAILABLE' if items else 'NO_VERIFIED_EVENTS')
    return result


def statistics_api_projection(context):
    """Compatibility fields come from the same canonical Match Center snapshot."""
    stats=dict(context.get('statistics') or {})
    lifecycle=dict(context.get('lifecycle') or {})
    key=lifecycle.get('key') or 'INCOMPLETE'
    state_key={'HALFTIME':'HT','FINISHED':'FT','ARCHIVED':'FT',
      'POSTPONED':'SUSPENDED','CANCELLED':'SUSPENDED','ABANDONED':'SUSPENDED',
      'RESULT_PENDING':'SUSPENDED','INCOMPLETE':'SUSPENDED'}.get(key,key)
    minute=lifecycle.get('minute') if lifecycle.get('is_live') else None
    activity=dict(stats.get('activity_index') or {})
    available=activity.get('available') is True and activity.get('method')=='weighted_provider_statistics'
    momentum={**activity,'available':available,'value':None,'label':'Actividad estimada',
      'momentum_local':activity.get('home_pct') if available else None,
      'momentum_visitante':activity.get('away_pct') if available else None,
      'presion':None,'riesgo':None,'dominancia':None,'minute':minute,
      'stats_available':stats.get('available') is True,'provider_metric':False,'spatial_map_available':False}
    state={'state':state_key,'label':lifecycle.get('label'),
      'badge':{'STALE':'stale','LIVE':'live','HALFTIME':'half','UPCOMING':'upcoming','FINISHED':'done','ARCHIVED':'done'}.get(key,'suspended'),
      'minute':str(minute) if minute is not None else '',
      'score':(context.get('score') or {}).get('label'),'is_live':lifecycle.get('is_live') is True,
      'is_stale':lifecycle.get('is_stale') is True,'canonical_lifecycle':key,
      'momentum':None,'shark_momentum':momentum,'alerts':[]}
    return {'contract':'MATCH-CENTER-STATISTICS-READ-V2','state':state,
      'statistics':stats,'statistics_context':stats,'events':context.get('event_summary') or {},'momentum':momentum}
