"""Own LOCAL SAFE storage: future writes must not manufacture recorded advice."""
from copy import deepcopy
import sqlite3
import pytest
from test_shark_selected_pick_boundary import shark_probe

@pytest.fixture
def writer(shark_probe,monkeypatch):
    a=shark_probe['a']
    monkeypatch.setattr(a,'safe_memory_call',lambda *args,**kwargs:None)
    def create(extra=None,ident='own-writer-pick'):
        payload={'id':ident,'match_id':shark_probe['draft_match'],'market':'1X2','selection':'1',
                 'odds':1.9,'source':'SIMULATED_QA','reasoning':'Fundamento propio documentado',**(extra or {})}
        before=deepcopy(payload)
        result=a.create_or_update_pick(payload,pick_id=ident)
        assert payload==before
        with sqlite3.connect(shark_probe['path']) as conn:
            conn.row_factory=sqlite3.Row
            saved=dict(conn.execute('SELECT * FROM picks WHERE id=?',(ident,)).fetchone())
        return result,saved
    return a,create

def test_missing_fields_are_saved_as_unknown_in_new_draft(writer):
    a,create=writer
    shown,saved=create()
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(None,None,None,None)
    assert saved['status']=='draft' and shown['confidence'] is None
    assert saved['warning_reason']==''

def test_explicit_zero_is_not_replaced_by_spanish_alias_or_defaults(writer):
    a,create=writer
    shown,saved=create({'confidence':0,'confianza':99,'stake_units':0,'stake':4,
      'stake_euros_example':0,'stake_euros':40,'risk_level':None,'riesgo':'ALTO'})
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(0,0,0,None)

def test_alias_only_input_preserves_recorded_values_without_currency_conversion(writer):
    a,create=writer
    shown,saved=create({'confianza':72.5,'stake':2.5,'stake_euros':0,'riesgo':'ALTO'})
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(72.5,2.5,0,'ALTO')

@pytest.mark.parametrize('field,value',[
 ('confidence',None),('confidence','bad'),('confidence',float('inf')),('confidence',float('nan')),
 ('confidence',True),('confidence',101),('confidence',-1),
 ('stake_units',False),('stake_units',-1),('stake_euros_example','bad')])
def test_explicit_invalid_input_does_not_gain_a_numeric_value(writer,field,value):
    a,create=writer
    shown,saved=create({field:value})
    assert saved[field] is None

def test_omitted_fields_of_existing_draft_keep_the_stored_originals(writer):
    a,create=writer
    create({'confidence':78,'stake_units':2.5,'stake_euros_example':0,'risk_level':'ALTO'})
    shown,saved=create({'reasoning':'Updated own note'})
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(78,2.5,0,'ALTO')

def test_explicit_clear_is_not_a_request_to_restore_defaults(writer):
    a,create=writer
    create({'confidence':78,'stake_units':2.5,'stake_euros_example':10,'risk_level':'ALTO'})
    shown,saved=create({'confidence':None,'stake_units':None,'stake_euros_example':None,'risk_level':None,
      'confianza':99,'stake':5,'stake_euros':50,'riesgo':'BAJO'})
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(None,None,None,None)

def test_omitting_values_does_not_reinterpret_historical_raw_fields(writer):
    a,create=writer
    create({'confidence':78})
    conn=a.db()
    conn.execute("UPDATE picks SET confidence=-7,risk_level='UNKNOWN' WHERE id='own-writer-pick'")
    conn.commit();conn.close()
    shown,saved=create({'reasoning':'Updated own note'})
    assert saved['confidence']==-7 and saved['risk_level']=='UNKNOWN'
    assert shown['confidence'] is None and shown['risk_level'] is None

@pytest.fixture
def candidate_writer(app_module,monkeypatch):
    calls=[]
    monkeypatch.setattr(app_module,'one',lambda *args,**kwargs:{})
    monkeypatch.setattr(app_module,'telegram_log',lambda *args,**kwargs:None)
    monkeypatch.setattr(app_module,'create_or_update_pick',lambda payload,**kwargs:(calls.append(payload) or {'id':'OWN-NOT-PERSISTED'}))
    return app_module,calls

def approved(**extra):
    return {'match_id':'own-fixture','selection':'1','odds_value':1.9,
            'can_publish':True,'decision':'BET','score':99,'risk':'BAJO',**extra}

def test_scheduler_score_is_not_a_recorded_confidence_or_stake(candidate_writer):
    a,calls=candidate_writer
    result=a.ensure_auto_pick_from_recommendation(approved())
    assert result['created'] and len(calls)==1
    assert tuple(calls[0].get(k) for k in ('confidence','stake_units','stake_euros_example'))==(None,None,None)
    assert calls[0]['reasoning']=='' and calls[0]['warning_reason']==''

def test_scheduler_keeps_explicit_recorded_zero_and_own_risk(candidate_writer):
    a,calls=candidate_writer
    a.ensure_auto_pick_from_recommendation(approved(confidence=0,stake_units=0,stake_euros_example=0,
       risk_level='ALTO',reasoning='Motivo registrado',warning_reason='Riesgo registrado'))
    assert tuple(calls[0].get(k) for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(0,0,0,'ALTO')
    assert calls[0]['reasoning']=='Motivo registrado' and calls[0]['warning_reason']=='Riesgo registrado'

@pytest.mark.parametrize('decision,permission',[('WAIT',True),('NO_BET',True),('BET',False),('BET','true')])
def test_existing_nonpublication_decisions_still_never_reach_writer(candidate_writer,decision,permission):
    a,calls=candidate_writer
    assert a.ensure_auto_pick_from_recommendation(approved(decision=decision,can_publish=permission))['created'] is False
    assert calls==[]
@pytest.mark.parametrize('values,expected',[
 ({},(None,None)),
 ({'confidence':0,'stake_units':0,'stake':7},(0,0)),
 ({'confidence':72.5,'stake_units':2.5},(72.5,2.5)),
 ({'confidence':float('inf'),'stake_units':'bad'},(None,None))])
def test_decision_memory_keeps_unknown_separate_from_zero(shark_probe,values,expected):
    from engines.data_memory_engine import remember_pick_decision
    pick={'id':'own-memory-pick','match_id':shark_probe['draft_match'],'odds':1.9,**values}
    result=remember_pick_decision(str(shark_probe['path']),pick,decision='draft')
    with sqlite3.connect(shark_probe['path']) as conn:
        stored=conn.execute('SELECT confidence,stake FROM pick_decisions WHERE id=?',(result['decision_id'],)).fetchone()
    assert stored==expected
@pytest.mark.parametrize('value',[None,0])
def test_real_writer_and_decision_audit_agree_on_presence(shark_probe,monkeypatch,value):
    import json
    a=shark_probe['a']
    monkeypatch.setenv('DATA_MEMORY_ENABLED','true')
    ident='own-roundtrip-'+('unknown' if value is None else 'zero')
    result=a.create_or_update_pick({'id':ident,'match_id':shark_probe['draft_match'],
      'market':'1X2','selection':'1','odds':1.9,'source':'SIMULATED_QA',
      'confidence':value,'stake_units':value,'stake_euros_example':value},pick_id=ident)
    with sqlite3.connect(shark_probe['path']) as conn:
        raw=conn.execute('SELECT confidence,stake_units FROM picks WHERE id=?',(ident,)).fetchone()
        audit=conn.execute('SELECT confidence,stake,meta_json FROM pick_decisions WHERE pick_id=?',(ident,)).fetchone()
    assert raw==(value,value)
    assert audit is not None and audit[:2]==raw
    meta=json.loads(audit[2])
    assert meta['confidence']==value and meta['stake_units']==value
    assert result['confidence']==value and result['stake_units']==value

@pytest.mark.parametrize('route', ['v565', 'v808'])
@pytest.mark.parametrize('fields,expected', [
 ({}, (None,None,None)),
 ({'confidence':0,'stake_units':0,'stake_euros_example':0}, (0,0,0)),
 ({'confidence':72.5,'stake_units':2.5,'stake_euros_example':0}, (72.5,2.5,0)),
])
def test_other_admin_converters_do_not_turn_score_into_advice(candidate_writer,monkeypatch,route,fields,expected):
    a,calls=candidate_writer
    rec=approved(league_name='Own League',home_team='Own Home',away_team='Own Away',
      reason='',warning='',membership_required='PRO',**fields)
    monkeypatch.setattr(a,'is_admin_session',lambda:True)
    monkeypatch.setattr(a,'v565_recommendation_pool',lambda **kwargs:[rec])
    monkeypatch.setattr(a,'v566_template_recommendations',lambda **kwargs:[rec])
    url='/api/v565/convert-recommendation' if route=='v565' else '/api/betting/convert-to-pick'
    with a.app.test_request_context(url,method='POST',json={'match_id':'own-fixture','id':'own-fixture'}):
        response=(a.api_v565_convert_recommendation if route=='v565' else a.api_v808_betting_convert_to_pick)()
    assert response.status_code==200
    assert len(calls)==1
    assert tuple(calls[0].get(k) for k in ('confidence','stake_units','stake_euros_example'))==expected

@pytest.mark.parametrize('route', ['v565','v808'])
@pytest.mark.parametrize('allowed', [False,True])
def test_admin_converter_authority_and_evidence_guards_still_block(candidate_writer,monkeypatch,route,allowed):
    a,calls=candidate_writer
    monkeypatch.setattr(a,'is_admin_session',lambda:allowed)
    monkeypatch.setattr(a,'v565_recommendation_pool',lambda **kwargs:[approved(can_publish=False)])
    monkeypatch.setattr(a,'v566_template_recommendations',lambda **kwargs:[approved(can_publish=False)])
    url='/api/v565/convert-recommendation' if route=='v565' else '/api/betting/convert-to-pick'
    with a.app.test_request_context(url,method='POST',json={'match_id':'own-fixture','id':'own-fixture'}):
        response=(a.api_v565_convert_recommendation if route=='v565' else a.api_v808_betting_convert_to_pick)()
    status=response[1] if isinstance(response,tuple) else response.status_code
    assert status==(409 if allowed else 403)
    assert calls==[]


@pytest.mark.parametrize('component',['match_id','market','selection','home_team','away_team'])
def test_changed_subject_never_inherits_omitted_advice(writer,shark_probe,component):
    a,create=writer
    create({'confidence':78,'stake_units':2.5,'stake_euros_example':10,'risk_level':'ALTO'})
    changed={'match_id':shark_probe['published_match'],'market':'Double Chance','selection':'2','home_team':'Different own team','away_team':'Different own away'}
    shown,saved=create({component:changed[component]})
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(None,None,None,None)

def test_changed_subject_keeps_only_explicit_zero_and_decimal(writer):
    a,create=writer
    create({'confidence':78,'stake_units':2.5,'stake_euros_example':10,'risk_level':'ALTO'})
    shown,saved=create({'selection':'2','confidence':0,'stake_units':2.75})
    assert tuple(saved[k] for k in ('confidence','stake_units','stake_euros_example','risk_level'))==(0,2.75,None,None)

def test_canonical_market_and_outcome_alias_keep_same_subject_advice(writer):
    a,create=writer
    create({'confidence':78,'stake_units':0,'risk_level':'ALTO'})
    shown,saved=create({'market':' h2h ','selection':'Local'})
    assert (saved['confidence'],saved['stake_units'],saved['risk_level'])==(78,0,'ALTO')

def test_missing_current_fixture_cannot_attest_same_subject(writer,shark_probe):
    a,create=writer
    create({'confidence':78,'stake_units':2.5})
    with sqlite3.connect(shark_probe['path']) as c:c.execute('DELETE FROM matches WHERE id=?',(shark_probe['draft_match'],))
    shown,saved=create()
    assert saved['confidence'] is None and saved['stake_units'] is None

def test_published_identity_change_does_not_rewrite_saved_record(writer,shark_probe):
    a,create=writer
    create({'confidence':78,'status':'published'})
    with sqlite3.connect(shark_probe['path']) as c:before=c.execute("SELECT * FROM picks WHERE id='own-writer-pick'").fetchone()
    result=a.create_or_update_pick({'id':'own-writer-pick','match_id':shark_probe['draft_match'],'market':'1X2','selection':'2'},pick_id='own-writer-pick')
    assert result is None
    with sqlite3.connect(shark_probe['path']) as c:assert c.execute("SELECT * FROM picks WHERE id='own-writer-pick'").fetchone()==before

def test_failed_identity_edit_rolls_back_and_closes_writer_connection(writer,shark_probe,monkeypatch):
    a,create=writer
    create({'confidence':78,'stake_units':2.5})
    with sqlite3.connect(shark_probe['path']) as c:
        c.execute("CREATE TRIGGER own_fail BEFORE INSERT ON picks BEGIN SELECT RAISE(ABORT,'owned_rejection'); END")
    native=a.db;connections=[]
    def owned_connection():
        conn=native();connections.append(conn);return conn
    monkeypatch.setattr(a,'db',owned_connection)
    with pytest.raises(sqlite3.IntegrityError,match='owned_rejection'):
        a.create_or_update_pick({'match_id':shark_probe['draft_match'],'market':'1X2','selection':'2'},pick_id='own-writer-pick')
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError):conn.execute('SELECT 1')
    with sqlite3.connect(shark_probe['path']) as c:
        assert c.execute("SELECT selection,confidence,stake_units FROM picks WHERE id='own-writer-pick'").fetchone()==('1',78,2.5)


@pytest.mark.parametrize('value',['Selection pending','1\x00', 'A'*241])
def test_unresolved_or_truncated_selection_is_not_a_reusable_subject(writer,value):
    a,create=writer
    create({'selection':value,'confidence':78,'stake_units':2.5})
    shown,saved=create({'selection':value})
    assert saved['confidence'] is None and saved['stake_units'] is None

def test_same_non1x2_line_keeps_values_but_a_different_line_does_not(writer):
    a,create=writer
    create({'market':'Total goals 2.5','selection':'Over','confidence':72.5,'stake_units':0})
    shown,saved=create({'market':'Total goals 2.5','selection':'Over'})
    assert (saved['confidence'],saved['stake_units'])==(72.5,0)
    shown,saved=create({'market':'Total goals 3.5','selection':'Over'})
    assert saved['confidence'] is None and saved['stake_units'] is None

def test_fixture_binding_is_read_inside_the_write_transaction(writer,shark_probe,monkeypatch):
    a,create=writer;create({'confidence':78})
    native=a.db;trace=[]
    def connected():
        c=native();c.set_trace_callback(trace.append);return c
    monkeypatch.setattr(a,'db',connected)
    create({'reasoning':'Same subject, own revised note'})
    begin=next(i for i,q in enumerate(trace) if q=='BEGIN IMMEDIATE')
    match=next(i for i,q in enumerate(trace) if q.startswith('SELECT * FROM matches WHERE id='))
    write=next(i for i,q in enumerate(trace) if q.startswith('INSERT OR REPLACE INTO picks'))
    assert begin<match<write


def test_current_fixture_team_change_does_not_reuse_prior_subject(writer,shark_probe):
    a,create=writer;create({'confidence':78,'stake_units':0})
    with sqlite3.connect(shark_probe['path']) as c:c.execute('UPDATE matches SET home_team=? WHERE id=?',('Own renamed fixture',shark_probe['draft_match']))
    shown,saved=create()
    assert saved['confidence'] is None and saved['stake_units'] is None

@pytest.mark.parametrize('plan',['FREE','PRO','ELITE','ADMIN'])
def test_real_update_http_keeps_roles_csrf_and_published_identity_protection(writer,shark_probe,plan):
    a,create=writer;create({'confidence':78,'status':'published'})
    if plan=='ADMIN':
        with sqlite3.connect(shark_probe['path']) as c:c.execute("UPDATE users SET role='ADMIN',membership='ADMIN' WHERE id=?",(shark_probe['users']['FREE'][0],))
    client,csrf=shark_probe['login']('FREE' if plan=='ADMIN' else plan)
    data={'id':'own-writer-pick','match_id':shark_probe['draft_match'],'market':'1X2','selection':'2','role':'ADMIN','membership':'ADMIN'}
    with sqlite3.connect(shark_probe['path']) as c:before=c.execute("SELECT * FROM picks WHERE id='own-writer-pick'").fetchone()
    response=client.post('/api/picks/update',json=data,base_url='http://127.0.0.1',headers={'X-CSRF-Token':csrf})
    assert response.status_code==(409 if plan=='ADMIN' else 403)
    if plan=='ADMIN':
        no_csrf=client.post('/api/picks/update',json=data,base_url='http://127.0.0.1')
        assert no_csrf.status_code==403
    with sqlite3.connect(shark_probe['path']) as c:assert c.execute("SELECT * FROM picks WHERE id='own-writer-pick'").fetchone()==before

def test_changed_draft_audit_also_records_unknown_instead_of_prior_advice(shark_probe,monkeypatch):
    a=shark_probe['a'];monkeypatch.setenv('DATA_MEMORY_ENABLED','true')
    common={'match_id':shark_probe['draft_match'],'market':'1X2','source':'SIMULATED_QA','odds':1.9}
    a.create_or_update_pick({**common,'selection':'1','confidence':78,'stake_units':2.5},pick_id='own-changed-audit')
    saved=a.create_or_update_pick({**common,'selection':'2'},pick_id='own-changed-audit')
    assert saved['confidence'] is None and saved['stake_units'] is None
    with sqlite3.connect(shark_probe['path']) as c:
        import json
        rows=c.execute("SELECT confidence,stake,meta_json FROM pick_decisions WHERE pick_id='own-changed-audit'").fetchall()
        changed=[row for row in rows if json.loads(json.loads(row[2]).get('raw_json') or '{}').get('selection')=='2']
        assert len(changed)==1 and changed[0][:2]==(None,None)
