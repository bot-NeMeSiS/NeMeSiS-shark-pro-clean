"""Prepared own-input tests for the next independent explanation change."""
from copy import deepcopy
import pytest
from engines.pick_analysis_experience_engine import pick_analysis_payload,enrich_pick_analysis
from engines.picks_quality_engine import enrich_pick_quality

@pytest.mark.parametrize('fields',[{}, {'confidence':99,'quality_score':99,'odds':2.1},
 {'confidence':0,'quality_score':0,'stake_units':0}, {'confidence':'nan','stake_units':'inf'}])
def test_explanation_never_derives_model_stake_or_risk_from_numeric_fields(fields):
    pick={'home_team':'QA Local','away_team':'QA Visitante','selection':'1',**fields}
    before=deepcopy(pick)
    result=pick_analysis_payload(pick)
    assert result['analysis_headline']=='Análisis registrado'
    assert result['analysis_badge']=='Análisis registrado'
    assert result['analysis_reasons']==[]
    assert result['analysis_risks']==[]
    assert pick==before

def test_only_explicit_reasons_and_risks_are_explained():
    result=pick_analysis_payload({'home_team':'QA Local','away_team':'QA Visitante',
      'selection':'1','reasoning':'Datos disponibles en la ficha del partido',
      'warning_reason':'Rotaciones documentadas en la convocatoria','confidence':99,'quality_score':99})
    assert result['analysis_reasons']==['Datos disponibles en la ficha del partido.']
    assert result['analysis_risks']==['Rotaciones documentadas en la convocatoria.']

def test_enrichment_does_not_create_a_reason_or_promote_metadata_to_a_model():
    pick={'id':'qa','model_name':'Nombre sin contrato','model_version':'qa-1','confidence':99,'stake_units':2}
    result=enrich_pick_analysis(pick)
    assert not result.get('reasoning')
    assert result['model_name']==pick['model_name'] and result['model_version']==pick['model_version']
    assert result['confidence']==99 and result['stake_units']==2
    assert result['analysis_reasons']==[]

def test_quality_projection_does_not_synthesize_a_documented_reason():
    result=enrich_pick_quality({'selection':'1','home_team':'QA Local','away_team':'QA Visitante'})
    assert not result.get('reasoning') and not result.get('warning_reason')

@pytest.mark.parametrize('field',['confidence','stake_units','stake_euros_example'])
@pytest.mark.parametrize('value',[None,'','bad','nan','inf'])
def test_real_normalization_keeps_absent_or_invalid_numeric_values_unknown(app_module,field,value):
    result=app_module.normalize_pick_row({'id':'own-qa','home_team':'QA Local','away_team':'QA Visitante',field:value})
    assert result[field] is None
    assert result['risk_level'] is None
    assert not result.get('reasoning')

@pytest.mark.parametrize('field',['confidence','stake_units','stake_euros_example'])
def test_real_normalization_keeps_explicit_zero(app_module,field):
    result=app_module.normalize_pick_row({'id':'own-qa','home_team':'QA Local','away_team':'QA Visitante',field:0})
    assert result[field]==0

def test_real_normalization_preserves_legitimate_recorded_values_and_input(app_module):
    pick={'id':'own-qa','home_team':'QA Local','away_team':'QA Visitante',
          'confidence':72,'stake_units':2,'stake_euros_example':0,'risk_level':'ALTO',
          'reasoning':'Fundamento documentado por su autor','warning_reason':'Riesgo específico documentado'}
    before=deepcopy(pick)
    result=app_module.normalize_pick_row(pick)
    assert (result['confidence'],result['stake_units'],result['stake_euros_example'],result['risk_level'])==(72,2,0,'ALTO')
    assert result['analysis_reasons']==['Fundamento documentado por su autor.']
    assert result['analysis_risks']==['Riesgo específico documentado.']
    assert pick==before

@pytest.mark.parametrize('field,value', [
 ('confidence',True), ('confidence',101), ('confidence',-1),
 ('stake_units',False), ('stake_units',-1), ('stake_euros_example',-1)])
def test_invalid_recorded_values_never_become_advice(app_module,field,value):
    result=app_module.normalize_pick_row({'id':'own-qa',field:value})
    assert result[field] is None

@pytest.mark.parametrize('value',[None,'','UNKNOWN',0,True])
def test_absent_or_unknown_risk_is_not_medium(app_module,value):
    result=app_module.normalize_pick_row({'id':'own-qa','risk_level':value})
    assert result['risk_level'] is None

def test_normalizer_and_explanation_do_not_open_store_or_provider(app_module,monkeypatch):
    import sqlite3,requests
    def forbidden(*a,**k): raise AssertionError('Read projection must not do IO')
    monkeypatch.setattr(sqlite3,'connect',forbidden)
    monkeypatch.setattr(requests.sessions.Session,'request',forbidden)
    result=app_module.normalize_pick_row({'id':'own-qa','home_team':'QA Local','away_team':'QA Visitante'})
    assert result['confidence'] is None and result['analysis_reasons']==[]

def rendered_card(app_module,confidence=None,score=None,stake=None,reason=None):
    from flask import render_template_string
    pick={'id':'own-pick','match_id':'own-match','home_team':'QA Local','away_team':'QA Visitante',
          'market':'1X2','selection':'1','odds':2.1,'status':'published','membership_required':'PRO',
          'confidence':confidence,'score':score,'stake':stake,'reasoning':reason}
    with app_module.app.test_request_context('/picks'):
        return render_template_string("{% from 'components/v933_ui.html' import pick_card with context %}{{ pick_card(pick,true) }}",pick=pick)

@pytest.mark.parametrize('confidence,score,expected',[(0,99,'0'),(None,99,'99'),(72,99,'72')])
def test_actual_card_binds_index_to_its_own_value(app_module,confidence,score,expected):
    markup=rendered_card(app_module,confidence,score)
    assert '<b>'+expected+'/100</b>' in markup
    assert 'no es probabilidad de acierto' in markup

def test_actual_card_does_not_print_none_or_create_units_or_reason(app_module):
    markup=rendered_card(app_module)
    assert 'None' not in markup
    assert 'Índice del análisis' not in markup
    assert 'Unidades orientativas' not in markup
    assert 'La explicación editorial todavía no está documentada.' in markup
    assert 'SHARK prioriza' not in markup

def test_actual_card_preserves_zero_units_and_escapes_recorded_reason(app_module):
    markup=rendered_card(app_module,stake=0,reason='<script>QA</script>')
    assert '<b>0</b>' in markup
    assert '&lt;script&gt;QA&lt;/script&gt;' in markup
    assert '<script>QA</script>' not in markup

from test_app_navigation_browser import browser
from pathlib import Path

@pytest.mark.parametrize('width',[320,360,390,768,1440])
def test_customer_brief_visible_with_honest_missing_fields_and_keyboard(browser,app_module,width):
    root=Path(__file__).resolve().parents[1]
    css=(root/'static/product-system.css').read_text('utf-8')
    markup=rendered_card(app_module,0,99,0,'Fundamento registrado en esta muestra propia.')
    context=browser.new_context(viewport={'width':width,'height':900},service_workers='block',reduced_motion='reduce')
    page=context.new_page();calls=[];errors=[]
    context.route('**/*',lambda route:(calls.append(route.request.url),route.abort()))
    page.on('pageerror',lambda error:errors.append(str(error)))
    try:
        page.set_content('<!doctype html><html lang="es"><head><meta name="viewport" content="width=device-width"><style>'+css+'</style></head><body class="ns-app"><main>'+markup+'</main></body></html>')
        assert page.get_by_role('region',name='Expediente profesional del pronóstico').is_visible()
        assert page.get_by_text('Fundamento registrado en esta muestra propia.',exact=True).is_visible()
        assert page.locator('.v933-pick-signals b').all_text_contents()==['0/100','0']
        link=page.get_by_role('link',name='Ver análisis',exact=True)
        link.focus()
        assert link.evaluate('el=>el===document.activeElement')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
        assert errors==[] and calls==[]
    finally:
        context.close()
@pytest.mark.parametrize('record,confidence,risk,odds',[
 ({},None,None,None),
 ({'confidence':0,'odds':0},0,None,0),
 ({'confidence':99,'odds':1.2},99,None,1.2),
 ({'confidence':72,'risk_level':'ALTO','odds':2.1,'reasoning':'Riesgo documentado por su autor'},72,'alto',2.1)])
def test_downstream_shark_risk_explanation_does_not_recreate_defaults(record,confidence,risk,odds):
    from engines.shark_engine import explain_pick_risk
    result=explain_pick_risk(record)
    assert (result['confidence'],result['risk'],result['odds'])==(confidence,risk,odds)
    assert '%' not in result['explanation']
    if record.get('reasoning'):
        assert record['reasoning'] in result['explanation']
@pytest.mark.parametrize('template',['favorites.html','unified_intelligence_hub.html'])
@pytest.mark.parametrize('confidence,score,expected',[(None,None,'Sin índice registrado'),(0,99,'0/100'),(72,99,'72/100')])
def test_secondary_pick_consumers_preserve_unknown_zero_and_index_semantics(app_module,template,confidence,score,expected):
    from jinja2 import ChoiceLoader,DictLoader
    from html.parser import HTMLParser
    class Index(HTMLParser):
        def __init__(self,markup):
            super().__init__();self.active=False;self.inrow=False;self.values=[];self.feed(markup)
        def handle_starttag(self,tag,attrs):
            attrs=dict(attrs)
            if tag=='a': self.inrow=attrs.get('href')=='/picks' and 'list-row' in attrs.get('class','').split()
            if tag=='strong' and self.inrow: self.active=True
        def handle_data(self,text):
            if self.active and text.strip(): self.values.append(text.strip())
        def handle_endtag(self,tag):
            if tag=='strong': self.active=False
            if tag=='a': self.inrow=False
    pick={'id':'own-pick','home_team':'QA Local','away_team':'QA Visitante','selection':'1','confidence':confidence,'score':score}
    data={'favorites':[],'favorite_feed':[],'favorite_bundle':{'matches':[],'live':[],'picks':[pick]},
          'favorite_insights':{'by_kind':{'team':[],'league':[],'match':[]}}}
    env=app_module.app.jinja_env.overlay(loader=ChoiceLoader([DictLoader({'base.html':'{% block content %}{% endblock %}'}),app_module.app.jinja_env.loader]))
    with app_module.app.test_request_context('/favoritos' if template=='favorites.html' else '/intelligence-hub'):
        markup=env.get_template(template).render(data=data,hub={'score':0,'lanes':[]},upcoming=[],picks=[pick],csrf_token=lambda:'owned-display-only')
    assert Index(markup).values==[expected]
    assert 'Índice interno de calidad del análisis; no es probabilidad de acierto.' in markup
@pytest.mark.parametrize('template',['favorites.html','unified_intelligence_hub.html'])
@pytest.mark.parametrize('width',[320,360,390,768,1440])
def test_secondary_pick_unknown_is_readable_without_js(browser,app_module,template,width):
    from jinja2 import ChoiceLoader,DictLoader
    root=Path(__file__).resolve().parents[1]
    pick={'id':'own-pick','home_team':'QA Local','away_team':'QA Visitante','selection':'1','confidence':None,'score':None}
    data={'favorites':[],'favorite_feed':[],'favorite_bundle':{'matches':[],'live':[],'picks':[pick]},
          'favorite_insights':{'by_kind':{'team':[],'league':[],'match':[]}}}
    env=app_module.app.jinja_env.overlay(loader=ChoiceLoader([DictLoader({'base.html':'{% block content %}{% endblock %}'}),app_module.app.jinja_env.loader]))
    with app_module.app.test_request_context('/favoritos' if template=='favorites.html' else '/intelligence-hub'):
        markup=env.get_template(template).render(data=data,hub={'score':0,'lanes':[]},upcoming=[],picks=[pick],csrf_token=lambda:'owned-display-only')
    css=(root/'static/product-system.css').read_text('utf-8')
    context=browser.new_context(viewport={'width':width,'height':900},service_workers='block',java_script_enabled=False,reduced_motion='reduce')
    page=context.new_page();calls=[]
    context.route('**/*',lambda route:(calls.append(route.request.url),route.abort()))
    try:
        page.set_content('<!doctype html><html lang="es"><head><meta name="viewport" content="width=device-width"><style>'+css+'</style></head><body class="ns-app"><main>'+markup+'</main></body></html>')
        row=page.locator('a.list-row[href="/picks"]')
        assert row.get_by_text('Sin índice registrado',exact=True).is_visible()
        row.focus()
        assert row.evaluate('el=>el===document.activeElement')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
        assert calls==[]
    finally:
        context.close()
@pytest.mark.parametrize('risk',['LOW','BAJO','CONTROLADO','SEGURO','HIGH','ALTO','AGRESIVO','MEDIUM','MEDIO','MEDIA'])
def test_recorded_risk_aliases_preserve_existing_canonical_contract(app_module,risk):
    result=app_module.normalize_pick_row({'id':'own-qa','risk_level':risk})
    assert result['risk_level']==app_module.normalize_risk(risk)