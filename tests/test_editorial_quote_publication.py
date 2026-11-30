"""Owned fixture/quote records only: no provider requests or real publications."""
from datetime import timedelta
from pathlib import Path
import json
import sqlite3

import pytest
from test_combi_advisor_contract import db, NOW
from test_combi_match_catalogue import quotes, provider_quote_clock
from engines import client_combi_store as store
from engines.combi_advisor_engine import CombiError


@pytest.fixture
def prepared(db):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO users VALUES ('editor','ADMIN','ADMIN','')")
        for name, kind in [('match_date','TEXT'),('competition_key','TEXT'),('competition_name','TEXT'),
            ('pick_type','TEXT'),('confidence','REAL'),('stake_units','REAL'),('stake_euros_example','REAL'),
            ('risk_level','TEXT'),('legal_note','TEXT'),('reasoning','TEXT'),('warning_reason','TEXT'),
            ('created_at','TEXT'),('published_at','TEXT')]:
            conn.execute('ALTER TABLE picks ADD COLUMN '+name+' '+kind)
        conn.execute('CREATE UNIQUE INDEX qa_pick_id ON picks(id)')
        conn.execute('CREATE TABLE competitions(key TEXT PRIMARY KEY,name TEXT,country TEXT,source TEXT,external_id TEXT)')
        for name in ('competition_id','home_team_id','away_team_id','raw_json','country','season'):
            conn.execute('ALTER TABLE matches ADD COLUMN '+name+' TEXT')
        for i in (1,2):
            row=dict(zip([r[1] for r in conn.execute('PRAGMA table_info(matches)')],
                conn.execute('SELECT * FROM matches WHERE id=?',('m'+str(i),)).fetchone()))
            native=str(90000000+i)
            raw={'idEvent':native,'idLeague':'4335','idHomeTeam':'33','idAwayTeam':'44',
                'strHomeTeam':row['home_team'],'strAwayTeam':row['away_team'],
                'strTimestamp':row['kickoff_iso'],'strCountry':'Spain','strLeague':'Liga QA',
                'strSeason':'2026','strSport':'Soccer'}
            conn.execute('UPDATE matches SET external_id=?,competition_id=?,home_team_id=?,away_team_id=?,raw_json=?,country=?,season=? WHERE id=?',
                (native,'4335','33','44',json.dumps(raw),'Spain','2026','m'+str(i)))
    quotes(db)
    provider_quote_clock(db)
    return db


def choices(db, mid='m1', actor='editor', now=NOW):
    from engines.editorial_quote_publication import read_choices
    return read_choices(db, actor, mid, now=now)


def publish(db, choice=None, **kw):
    from engines.editorial_quote_publication import publish_choice
    choice=choice or choices(db)[0]
    return publish_choice(db, kw.pop('actor','editor'), choice['id'],
        kw.pop('revision',choice['review_revision']), kw.pop('reason','Revisión editorial documentada de este partido y sus limitaciones.'),
        now=kw.pop('now',NOW), **kw)


def test_editorial_selection_reaches_customer_combi_and_telegram(prepared):
    from engines.editorial_quote_publication import presentation
    from engines.telegram_message_formatter import format_pick_message
    first=publish(prepared)
    second=publish(prepared, choices(prepared,'m2')[0])
    with store.connection(prepared) as conn:
        row=dict(conn.execute('SELECT * FROM picks WHERE id=?',(first['id'],)).fetchone())
    shown={**row,**presentation(row)}
    assert row['status']=='published' and row['reasoning'].startswith('Revisión editorial')
    assert shown['confidence'] is None and shown['stake_units'] is None
    assert shown['odds_updated_at']==NOW.isoformat()
    assert shown['odds_source']=='The Odds API' and shown['bookmaker']=='Casa QA'
    preview=store.make_preview(prepared,'b',{'pick_ids':[first['id'],second['id']],'stake':'0.10'},now=NOW)
    assert preview['probability'] is None and preview['total_odds']=='3.2400'
    message=format_pick_message(shown)
    assert 'Casa QA' in message and 'Revisión editorial' in message
    assert 'No publicada' in message and 'No publicado' in message
    assert '60/100' not in message and '1 uds' not in message


def test_read_is_bounded_and_does_not_write(prepared):
    before=open(prepared,'rb').read()
    result=choices(prepared)
    assert len(result)==3 and all(r['match_id']=='m1' for r in result)
    assert all(r['quote_clock_scope']=='PROVIDER_QUOTE_TIME' for r in result)
    assert open(prepared,'rb').read()==before


@pytest.mark.parametrize('actor',['a','b','f','missing',''])
def test_only_current_persisted_admin_can_review_or_publish(prepared, actor):
    choice=choices(prepared)[0]
    with pytest.raises(CombiError): choices(prepared,actor=actor)
    with pytest.raises(CombiError): publish(prepared,choice,actor=actor)


def test_changed_quote_requires_a_new_explicit_review(prepared):
    choice=choices(prepared)[0]
    with sqlite3.connect(prepared) as conn:
        conn.execute("UPDATE odds_snapshots SET home_price='2.25' WHERE id='q1'")
    with pytest.raises(CombiError,match='cambiado'): publish(prepared,choice)
    assert publish(prepared,choices(prepared)[0])['created']


@pytest.mark.parametrize('mutation',[
    "UPDATE matches SET status='LIVE' WHERE id='m1'",
    "UPDATE matches SET home_team='Otro equipo' WHERE id='m1'",
    "UPDATE odds_snapshots SET bookmaker='' WHERE id='q1'",
    "UPDATE odds_snapshots SET home_price='NaN' WHERE id='q1'",
    "DELETE FROM odds_snapshots WHERE id='q1'",
])
def test_recheck_fails_closed_without_writing_a_pick(prepared, mutation):
    choice=choices(prepared)[0]
    with sqlite3.connect(prepared) as conn: conn.execute(mutation)
    with pytest.raises(CombiError): publish(prepared,choice)
    with sqlite3.connect(prepared) as conn:
        assert conn.execute("SELECT count(*) FROM picks WHERE source='editorial_quote_review'").fetchone()[0]==0


def test_expired_quote_cannot_be_published(prepared):
    choice=choices(prepared)[0]
    with pytest.raises(CombiError): publish(prepared,choice,now=NOW+timedelta(minutes=16))


@pytest.mark.parametrize('reason',['','   ','x'*2001])
def test_reason_is_required_and_never_truncated_into_approval(prepared, reason):
    with pytest.raises(CombiError): publish(prepared,reason=reason)


def test_retry_is_idempotent_and_history_cannot_be_rewritten(prepared):
    first=publish(prepared)
    with store.connection(prepared) as conn:
        before=dict(conn.execute('SELECT * FROM picks WHERE id=?',(first['id'],)).fetchone())
    second=publish(prepared,reason='Otro motivo que no debe reemplazar una publicación existente.')
    assert first['created'] and not second['created'] and first['id']==second['id']
    with store.connection(prepared) as conn:
        assert dict(conn.execute('SELECT * FROM picks WHERE id=?',(first['id'],)).fetchone())==before
    with sqlite3.connect(prepared) as conn:
        conn.execute("UPDATE picks SET status='archived' WHERE id=?",(first['id'],))
    with pytest.raises(CombiError): publish(prepared)


def test_quote_receipt_without_provider_clock_is_not_an_editorial_price_time(prepared):
    with sqlite3.connect(prepared) as conn:
        conn.execute("UPDATE odds_snapshots SET payload_json='{}'")
    assert choices(prepared)==[]


def test_presentation_does_not_admit_foreign_quote_metadata(prepared):
    from engines.editorial_quote_publication import presentation
    saved=publish(prepared)
    with store.connection(prepared) as conn:
        row=dict(conn.execute('SELECT * FROM picks WHERE id=?',(saved['id'],)).fetchone())
    assert presentation(row)['prediction_method']=='Revisión editorial'
    row['odds']='9.9'
    assert presentation(row)=={}


@pytest.fixture
def actual_app(prepared, app_module, monkeypatch):
    # Only the expensive dashboard envelope is replaced. The real session,
    # CSRF policy, publication endpoint, normalization, and Jinja stay in place.
    monkeypatch.setattr(app_module, 'DB_PATH', prepared)
    monkeypatch.setattr(app_module, 'seed_core', lambda: None)
    monkeypatch.setattr(app_module, 'v932_safe_dashboard_data', lambda *a, **k: ({}, {}))
    monkeypatch.setattr(app_module, 'get_upcoming_matches', lambda *a, **k: [])
    from engines import editorial_quote_publication as pub
    read, write=pub.read_choices, pub.publish_choice
    monkeypatch.setattr(pub, 'read_choices', lambda *a, **k: read(*a, **{'now':NOW,**k}))
    monkeypatch.setattr(pub, 'publish_choice', lambda *a, **k: write(*a, **{'now':NOW,**k}))
    return app_module


def test_existing_normalizer_preserves_editorial_unknowns_and_own_clock(prepared, app_module):
    saved=publish(prepared)
    with store.connection(prepared) as conn:
        row=dict(conn.execute('SELECT * FROM picks WHERE id=?',(saved['id'],)).fetchone())
    normalized=app_module.normalize_pick_row(row)
    assert normalized['confidence'] is None and normalized['stake_units'] is None
    assert normalized['quality_score'] is None and normalized['risk_level'] is None
    assert normalized['odds_updated_at']==NOW.isoformat()
    assert normalized['analysis_badge']=='Revisión editorial'
    assert not any('modelo' in s.lower() for s in normalized['analysis_reasons'])
    assert 'reviewer_id' not in normalized['raw_json']
    row['odds']='9.9'
    rejected=app_module.normalize_pick_row(row)
    assert rejected['status']=='draft' and rejected['confidence'] is None


def test_generic_writes_cannot_rewrite_editorial_history(prepared, actual_app):
    saved=publish(prepared)
    assert actual_app.create_or_update_pick({'selection':'2','odds':9},pick_id=saved['id'],publish=True) is None
    assert actual_app.create_or_update_pick({'source':'editorial_quote_review','selection':'1'}) is None
    assert actual_app.update_pick_status(saved['id'],'draft') is None
    assert actual_app.update_pick_status(saved['id'],'archived')['status']=='archived'
    assert actual_app.update_pick_status(saved['id'],'published') is None


def test_normalized_editorial_card_and_review_form_share_bound_quote(prepared, app_module):
    saved=publish(prepared)
    with store.connection(prepared) as conn:
        row=dict(conn.execute('SELECT * FROM picks WHERE id=?',(saved['id'],)).fetchone())
    normalized=app_module.normalize_pick_row(row)
    normalized['v935_publishable']=True
    template=app_module.app.jinja_env.from_string(
        "{% from 'components/v933_ui.html' import pick_card %}{{ pick_card(pick, true) }}")
    with app_module.app.test_request_context('/picks'):
        card=template.render(pick=normalized)
        review=app_module.app.jinja_env.get_template('components/editorial_quote_review.html').render(
            data={'editorial_choices':choices(prepared),'editorial_match_id':'m1'},matches=[],csrf_token=lambda:'owned-token')
    assert 'Revisión editorial' in card and 'Casa QA' in card and 'The Odds API' in card
    assert '/combinadas?pick='+saved['id'] in card
    assert 'Hora original de cuota (Madrid)' in card
    assert '60/100' not in card and 'None' not in card
    assert review.count('name="action" value="publish_reviewed_quote"')==3
    assert 'name="csrf_token" value="owned-token"' in review
    assert 'name="editorial_reason" required' in review


def test_missing_quote_reason_does_not_gain_model_claim(prepared, app_module):
    from engines.pick_analysis_experience_engine import pick_analysis_payload
    reason=pick_analysis_payload({'prediction_method':'Revisión editorial','reasoning':'', 'confidence':99,'quality_score':99})
    assert reason['analysis_reasons']==[]
    assert reason['analysis_badge']=='Revisión editorial'


@pytest.mark.parametrize('mutation',[
    "UPDATE matches SET id='af-123', external_id='999', source='API-Football' WHERE id='m1'",
])
def test_contradictory_provider_identity_is_not_approved(prepared, mutation):
    with sqlite3.connect(prepared) as conn:
        conn.execute(mutation)
        conn.execute("UPDATE odds_snapshots SET match_id='af-123' WHERE id='q1'")
    assert choices(prepared,'af-123')==[]


def test_real_admin_action_with_csrf_and_customer_entitlements(app_module, monkeypatch):
    from datetime import datetime, timezone
    import secrets
    from engines.security_engine import generate_csrf_token
    from engines import editorial_quote_publication as pub
    client=app_module.app.test_client()
    client.get('/combis')
    now=datetime.now(timezone.utc)
    token=secrets.token_hex(8)
    admin_id='editor-'+token
    mids=['editorial-match-'+token+'-'+str(i) for i in (1,2)]
    with sqlite3.connect(app_module.DB_PATH) as conn:
        conn.execute('INSERT INTO users(id,email,password_hash,role,membership,created_at) VALUES (?,?,?,?,?,?)',
            (admin_id,admin_id+'@example.invalid','owned-invalid-password','ADMIN','ADMIN',now.isoformat()))
        for i,mid in enumerate(mids):
            home,away='Local editorial '+token+' '+str(i),'Visitante editorial '+token+' '+str(i)
            kickoff=(now+timedelta(hours=i+2)).isoformat()
            conn.execute('INSERT INTO matches(id,external_id,sport_key,home_team,away_team,competition_name,source,status,match_date,kickoff_iso,last_synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (mid,'event-'+token+'-'+str(i),'soccer',home,away,'Liga editorial','TheSportsDB API','NS',now.date().isoformat(),kickoff,now.isoformat()))
            native=str(91000000+i)
            raw={'idEvent':native,'idLeague':'4335','idHomeTeam':'33','idAwayTeam':'44',
                'strHomeTeam':home,'strAwayTeam':away,'strTimestamp':kickoff,
                'strCountry':'Spain','strLeague':'Liga editorial','strSeason':'2026','strSport':'Soccer'}
            conn.execute('UPDATE matches SET external_id=?,competition_id=?,home_team_id=?,away_team_id=?,raw_json=?,country=?,season=? WHERE id=?',
                (native,'4335','33','44',json.dumps(raw),'Spain','2026',mid))
            payload={'bookmakers':[{'title':'Casa editorial','key':'casa editorial','last_update':now.isoformat(),
                'markets':[{'key':'h2h','last_update':now.isoformat()}]}]}
            conn.execute('INSERT INTO odds_snapshots(id,match_id,market,bookmaker,source,home_team,away_team,home_price,draw_price,away_price,created_at,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                ('editorial-q-'+token+str(i),mid,'h2h','Casa editorial','The Odds API',home,away,1.8,3.2,4.5,now.isoformat(),json.dumps(payload)))
    monkeypatch.setattr(app_module,'v932_safe_dashboard_data',lambda *a,**k: ({},{}))
    with client.session_transaction() as sess:
        sess.update(user_id=admin_id,user_role='ADMIN',membership='ADMIN',user_membership='ADMIN')
        csrf=generate_csrf_token(sess)
    try:
        selected=pub.read_choices(app_module.DB_PATH,admin_id,mids[0])[0]
        payload={'action':'publish_reviewed_quote','choice_id':selected['id'],
            'review_revision':selected['review_revision'],'editorial_reason':'Fundamento editorial propio, con limitaciones documentadas.',
            'editorial_match_id':mids[0]}
        missing_csrf=client.post('/admin/picks',data=payload)
        assert missing_csrf.status_code==403
        response=client.post('/admin/picks',data={**payload,'csrf_token':csrf})
        # LOCAL_SAFE intentionally forbids all mutation routes; never bypass it.
        if app_module.local_safe_mode_enabled():
            assert response.status_code==403
            return
        assert response.status_code==200
        assert 'Pronóstico editorial publicado con su cuota original.' in response.get_data(as_text=True)
        saved_id='editorial-'+selected['review_revision'][:40]
        visible=app_module.get_picks(status='published',membership='PRO',include_admin=False)
        saved=next(p for p in visible if p['id']==saved_id)
        assert saved['confidence'] is None and saved['stake_units'] is None
        assert saved['bookmaker']=='Casa editorial' and saved['odds_source']=='The Odds API'
        context=app_module.get_safe_picks_context([saved])
        assert [p['id'] for p in context['picks']]==[saved_id]
        assert app_module.published_picks_for_user({'role':'FREE','membership':'FREE'})==[]
        assert app_module.create_or_update_pick({'selection':'2'},pick_id=saved_id) is None
        page=client.get('/admin/picks',query_string={'editorial_match_id':mids[1]})
        assert page.status_code==200 and 'data-editorial-choice' in page.get_data(as_text=True)
        with client.session_transaction() as sess: sess.clear()
        denied=client.post('/admin/picks',data={**payload,'csrf_token':csrf})
        assert denied.status_code in (302,401,403)
    finally:
        with sqlite3.connect(app_module.DB_PATH) as conn:
            conn.execute("DELETE FROM picks WHERE match_id IN (?,?)",mids)
            conn.execute("DELETE FROM odds_snapshots WHERE match_id IN (?,?)",mids)
            conn.execute("DELETE FROM matches WHERE id IN (?,?)",mids)
            conn.execute('DELETE FROM users WHERE id=?',(admin_id,))


@pytest.mark.parametrize('width',[320,390,768,1440])
def test_review_and_customer_card_fit_mobile_and_desktop(prepared,app_module,width,tmp_path):
    import os
    from playwright.sync_api import sync_playwright
    saved=publish(prepared)
    with store.connection(prepared) as conn:
        row=dict(conn.execute('SELECT * FROM picks WHERE id=?',(saved['id'],)).fetchone())
    shown=app_module.normalize_pick_row(row)
    shown['v935_publishable']=True
    template=app_module.app.jinja_env.from_string(
        "<!doctype html><html lang='es'><meta name='viewport' content='width=device-width'><body>"
        "<p>SIMULATED_QA · datos propios de prueba</p><main style='max-width:1100px;margin:auto;padding:12px'>"
        "{% include 'components/editorial_quote_review.html' %}"
        "{% from 'components/v933_ui.html' import pick_card %}{{ pick_card(pick, true) }}</main></body></html>")
    with app_module.app.test_request_context('/admin/picks'):
        html=template.render(data={'editorial_match_id':'m1','editorial_choices':choices(prepared)},
            matches=[],csrf_token=lambda:'owned-token',pick=shown)
    root=Path(__file__).resolve().parents[1]
    with sync_playwright() as pw:
        options={'headless':True}
        if os.getenv('NEMESIS_QA_CHROMIUM'): options['executable_path']=os.environ['NEMESIS_QA_CHROMIUM']
        browser=pw.chromium.launch(**options)
        page=browser.new_page(viewport={'width':width,'height':844})
        page.route('**/*',lambda route:route.abort())
        try:
            page.set_content(html)
            for name in ('product-system.css','v928-canonical.css','v933-product.css','admin-master-control.css'):
                page.add_style_tag(content=(root/'static'/name).read_text(encoding='utf-8'))
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            button=page.get_by_role('button',name='Publicar revisión: Gana Local 1',exact=True)
            assert button.bounding_box()['height']>=44
            reason=page.get_by_label('Fundamento editorial y limitaciones de esta selección').first
            reason.focus()
            page.keyboard.insert_text('Revisión de prueba accesible con teclado.')
            assert reason.input_value().startswith('Revisión de prueba')
            assert page.get_by_role('link',name='Revisar en combinada').get_attribute('href')=='/combinadas?pick='+saved['id']
            if width in (320,1440): page.screenshot(path=str(tmp_path/('editorial-review-'+str(width)+'.png')),full_page=True)
        finally:
            browser.close()


@pytest.mark.parametrize('change',["UPDATE users SET role='PRO',membership='PRO' WHERE id='editor'",
    "UPDATE users SET role='ADMIN',membership='ADMIN' WHERE id='missing'"])
def test_admin_revocation_is_rechecked_at_publication(prepared, change):
    selected=choices(prepared)[0]
    with sqlite3.connect(prepared) as conn:
        conn.execute(change)
        if 'missing' in change: conn.execute("DELETE FROM users WHERE id='editor'")
    with pytest.raises(CombiError): publish(prepared,selected)


def test_closed_market_and_cancelled_fixture_cannot_reuse_a_review(prepared):
    selected=choices(prepared)[0]
    with sqlite3.connect(prepared) as conn:
        raw=json.loads(conn.execute("SELECT payload_json FROM odds_snapshots WHERE id='q1'").fetchone()[0])
        raw['market_closed']=True
        conn.execute("UPDATE odds_snapshots SET payload_json=? WHERE id='q1'",(json.dumps(raw),))
    with pytest.raises(CombiError): publish(prepared,selected)


def test_canonical_league_does_not_hide_valid_native_proof(prepared):
    with sqlite3.connect(prepared) as conn:
        conn.execute("INSERT INTO competitions VALUES ('qa-liga','Liga QA','Spain','TheSportsDB','4335')")
    assert len(choices(prepared))==3


def test_new_publication_uses_no_synthetic_confidence_or_stake_in_stats(prepared, actual_app):
    with sqlite3.connect(prepared) as conn: conn.execute('DELETE FROM picks')
    saved=publish(prepared)
    stats=actual_app.pick_stats()
    assert stats['published']==1 and stats['avg_confidence'] is None


def test_publication_serializes_retry_without_duplicates(prepared):
    from concurrent.futures import ThreadPoolExecutor
    selected=choices(prepared)[0]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results=list(workers.map(lambda _:publish(prepared,selected),range(2)))
    assert sum(r['created'] for r in results)==1
    assert results[0]['id']==results[1]['id']


def test_editorial_client_record_preserves_bound_clock_without_defaults():
    from engines.editorial_quote_publication import CONTRACT, SOURCE, client_record
    row = {'id':'owned-editorial', 'match_id':'owned-fixture', 'home_team':'Home QA',
           'away_team':'Away QA', 'market':'1x2', 'selection':'1', 'bookmaker':'QA house',
           'odds':1.8, 'source':SOURCE, 'status':'published', 'confidence':99,
           'stake_units':1, 'risk_level':'MEDIO'}
    evidence = {**row, 'contract':CONTRACT, 'quote_clock_scope':'PROVIDER_QUOTE_TIME',
                'odds_updated_at':'2026-11-29T12:00:00+00:00',
                'observed_at':'2026-11-29T12:00:30+00:00', 'quote_id':'owned-quote',
                'odds_source':'API-Football', 'prediction_method':'Editorial QA',
                'reviewer_id':'OWNED_PRIVATE_STAFF'}
    row['raw_json'] = json.dumps(evidence)
    original = dict(row)
    projected = client_record(row)
    assert row == original and projected is not row
    assert projected['status'] == 'published'
    assert projected['odds_updated_at'] == evidence['odds_updated_at']
    assert projected['observed_at'] == evidence['observed_at']
    assert projected['odds_source'] == 'API-Football'
    assert projected['prediction_method'] == 'Editorial QA'
    assert projected['quote_clock_scope'] == 'PROVIDER_QUOTE_TIME'
    assert 'reviewer_id' not in json.loads(projected['raw_json'])
    assert all(projected[k] is None for k in ('confidence','stake_units','stake_euros_example','risk_level'))


@pytest.mark.parametrize('field,value', [
    ('id','different'), ('match_id','different'), ('home_team','different'),
    ('away_team','different'), ('market','different'), ('selection','2'),
    ('bookmaker','different'), ('odds',2.2),
    ('quote_clock_scope','RECEIVED_AT'), ('odds_updated_at',None),
])
def test_editorial_client_record_rejects_unbound_evidence_without_fallback(field,value):
    from engines.editorial_quote_publication import CONTRACT, SOURCE, client_record
    row = {'id':'owned-editorial', 'match_id':'owned-fixture', 'home_team':'Home QA',
           'away_team':'Away QA', 'market':'1x2', 'selection':'1', 'bookmaker':'QA house',
           'odds':1.8, 'source':SOURCE, 'status':'published',
           'updated_at':'2026-11-30T12:00:00+00:00'}
    raw = {**row, 'contract':CONTRACT, 'quote_clock_scope':'PROVIDER_QUOTE_TIME',
           'odds_updated_at':'2026-11-29T12:00:00+00:00', 'reviewer_id':'OWNED_PRIVATE_STAFF'}
    raw[field] = value
    row['raw_json'] = json.dumps(raw)
    projected = client_record(row)
    assert projected['status'] == 'draft'
    assert projected['odds_updated_at'] == 'unverified'
    assert projected['updated_at'] == row['updated_at']
    assert 'reviewer_id' not in json.loads(projected['raw_json'])
    assert row['status'] == 'published'


def test_editorial_client_record_keeps_non_editorial_recorded_zero_values():
    from engines.editorial_quote_publication import client_record
    row = {'id':'owned-other', 'source':'SIMULATED_QA', 'confidence':0,
           'stake_units':0, 'risk_level':None, 'raw_json':'{}'}
    assert client_record(row) == row
