"""Actual App and canonical dual-market modules on owned storage and users.
No external provider, production account or verified-adult admission claim.
"""
from pathlib import Path
import json,sqlite3,uuid
import pytest
from test_api_football_double_chance import consumers,store,acquire,NOW
from engines.security_engine import generate_csrf_token


@pytest.fixture
def app_bridge(app_module,consumers,store,monkeypatch):
    import blueprints.client_combis as routes
    a=app_module
    assert a.local_safe_mode_enabled() and Path(a.DB_PATH).resolve().is_relative_to(Path(a.LOCAL_SAFE_DATA_DIR).resolve())
    a.app.test_client().get('/combinadas')
    acquire(store,second=True)
    prefix='OWNED_DC_'+uuid.uuid4().hex
    users={plan:prefix+'_'+plan for plan in ('ELITE','FREE','OTHER')}
    with sqlite3.connect(a.DB_PATH) as c:
        for plan,user in users.items():
            c.execute('INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES(?,?,?,?,?,?)',
                (user,user+'@example.invalid','invalid-owned-session-hash','ELITE' if plan=='OTHER' else plan,'ELITE' if plan=='OTHER' else plan,NOW.isoformat()))
    with sqlite3.connect(store) as c:
        c.executemany('INSERT INTO users VALUES(?,?,?,?)',[(u,'ELITE' if p=='OTHER' else p,'ELITE' if p=='OTHER' else p,'') for p,u in users.items()])
    proposed=consumers['client_combi_store']
    for name in ('read_center','make_preview','save_draft','read_advice'):
        original=getattr(proposed,name)
        monkeypatch.setattr(proposed,name,lambda _path,*args,_f=original,**kw:_f(store,*args,**{**kw,'now':NOW}))
    assert routes.store is proposed
    assert routes.CombiError is consumers['combi_advisor_engine'].CombiError
    review=consumers['combi_draft_review'].review_draft
    monkeypatch.setattr(routes,'review_draft',lambda _path,*args,**kw:review(store,*args,**{**kw,'now':NOW}))
    a.app.jinja_env.cache.clear()
    try:yield a,users,proposed
    finally:
        with sqlite3.connect(a.DB_PATH) as c:c.executemany('DELETE FROM users WHERE id=?',[(u,) for u in users.values()])
        a.app.jinja_env.cache.clear()


def sign_in(client,user,plan):
    with client.session_transaction() as s:
        s.update(user_id=user,user_role=plan,membership=plan,user_membership=plan)
        return generate_csrf_token(s)


def test_owned_actual_app_mixed_markets_save_reopen_reprice_and_private_owner(app_bridge,store):
    a,users,proposed=app_bridge;c=a.app.test_client();token=sign_in(c,users['ELITE'],'ELITE')
    response=c.get('/combinadas?q=Granada');body=response.get_data(as_text=True)
    assert response.status_code==200 and 'Ver 1 casa y cuotas' in body and 'Doble oportunidad en Casa verificada' in body
    assert 'doble oportunidad (1X, X2, 12)' in body and 'sólo para un mercado 1X2 completo' in body
    assert 'private' in response.headers['Cache-Control'] and 'no-store' in response.headers['Cache-Control']
    catalogue=proposed.read_center(store,users['ELITE'],catalogue_filters={})['catalogue']
    by={(p['match_id'],p['market'],p['selection']):p for m in catalogue['matches'] for g in m['groups'] for p in g['choices']}
    legs=[by['af-501','1X2','1'],by['af-502','DOUBLE_CHANCE','1X']]
    values={'pick_ids':[x['id'] for x in legs],'stake':'0.10'}
    assert c.post('/api/client/combinadas/preview',json=values).status_code==403
    values['csrf_token']=token
    response=c.post('/api/client/combinadas/preview',json=values);assert response.status_code==200
    preview=response.get_json()['combi'];assert preview['total_odds']=='2.73' and preview['probability'] is None
    assert [l['market'] for l in preview['legs']]==['1X2','DOUBLE_CHANCE']
    values.update(revision=preview['revision'],request_id=uuid.uuid4().hex)
    response=c.post('/api/client/combinadas/save',json=values);assert response.status_code==201
    saved=response.get_json()['combi'];draft=saved['id']
    read=c.get('/api/client/combinadas/'+draft+'/review');assert read.status_code==200
    review=read.get_json()['review'];assert review['changed_count']==review['blocked_count']==0
    assert review['can_prepare'] is True and review['original_unchanged'] is True and review['external_calls']==0
    with sqlite3.connect(store) as conn:
        row=conn.execute('SELECT payload_json FROM odds_snapshots WHERE id=?',(legs[1]['quote_id'],)).fetchone()
        quote=json.loads(row[0]);quote['prices']['1X']='1.4'
        conn.execute('UPDATE odds_snapshots SET payload_json=? WHERE id=?',(json.dumps(quote),legs[1]['quote_id']))
    read=c.get('/api/client/combinadas/'+draft+'/review');assert read.status_code==200
    assert read.get_json()['review']['changed_count']==1 and read.get_json()['review']['blocked_count']==0
    assert proposed.read_center(store,users['ELITE'])['saved'][0]['payload']==preview
    sign_in(c,users['OTHER'],'ELITE')
    denied=c.get('/api/client/combinadas/'+draft+'/review')
    assert denied.status_code==404 and denied.get_json()['error']=='DRAFT_UNAVAILABLE'


@pytest.mark.parametrize('plan',['FREE','anonymous'])
def test_owned_actual_app_denied_plans_do_not_expose_dc_choices(app_bridge,plan):
    a,users,_=app_bridge;c=a.app.test_client()
    if plan=='FREE':token=sign_in(c,users['FREE'],'FREE')
    else:
        with c.session_transaction() as session:token=generate_csrf_token(session)
    response=c.get('/combinadas');assert response.status_code==200
    assert 'data-market-choice' not in response.get_data(as_text=True)
    response=c.post('/api/client/combinadas/preview',json={'csrf_token':token,'pick_ids':['unowned'],'stake':'0.10'})
    assert response.status_code==(403 if plan=='FREE' else 401)
