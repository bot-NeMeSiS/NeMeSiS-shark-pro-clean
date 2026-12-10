"""Frontend publication regressions, SIMULATED_QA only. Backend rules unchanged."""
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
import pytest
from jinja2 import ChoiceLoader, DictLoader
from test_design02_calendar_presentation import Structure

ROOT=Path(__file__).resolve().parents[1]


def first_content_groups(app_module, counts, favorites=()):
    from test_v940_calendar_sports_experience import _match
    days=[]
    for index,count in enumerate(counts):
        rows=[{**_match(app_module,index*10+j),'is_favorite':index in favorites} for j in range(count)]
        league={'anchor_id':f'first-content-league-{index}','label':f'Liga QA {index}','matches':rows}
        days.append({'date':app_module.today_iso(index),'anchor_id':f'first-content-day-{index}',
                     'matches_count':count,'league_sections':[{'kind':'country','key':'qa','label':'QA','count':1,'leagues':[league]}]})
    return days


def opened_calendar_leagues(html):
    return [node['attrs']['id'] for node in Structure(html).with_class('v940-calendar-league') if 'open' in node['attrs']]


def test_first_nonempty_group_across_days_is_open_and_empty_groups_do_not_consume_it(app_module):
    groups=first_content_groups(app_module,[0,1,1])
    html,_=render_calendar(app_module,day_groups=groups)
    assert opened_calendar_leagues(html)==['first-content-league-1']
    assert len(Structure(html).with_class('v933-match-card'))==2


def test_first_content_keeps_two_favorite_groups_open_without_opening_a_third_favorite(app_module):
    html,_=render_calendar(app_module,day_groups=first_content_groups(app_module,[1,1,1,1],favorites=(1,2,3)))
    assert opened_calendar_leagues(html)==['first-content-league-0','first-content-league-1','first-content-league-2']


@pytest.mark.parametrize('field',['q','league','team'])
def test_first_content_does_not_override_filtered_group_expansion(app_module,field):
    html,_=render_calendar(app_module,'?'+field+'=QA',day_groups=first_content_groups(app_module,[1,1,1]))
    assert opened_calendar_leagues(html)==['first-content-league-0','first-content-league-1','first-content-league-2']


def test_empty_calendar_does_not_invent_first_content(app_module):
    html,_=render_calendar(app_module,day_groups=first_content_groups(app_module,[0,0]))
    assert opened_calendar_leagues(html)==[]
    assert Structure(html).with_class('v933-match-card')==[]

def render_calendar(app_module, query='', language='es', facets=None, summary=None, day_groups=None):
    env=app_module.app.jinja_env.overlay(loader=ChoiceLoader([
        DictLoader({'base.html':'{% block content %}{% endblock %}'}),app_module.app.jinja_env.loader]))
    with app_module.app.test_request_context('/calendar'+query, headers={'Accept-Language':language}):
        calendar=app_module.v940_calendar_context(summary or {},app_module.request.args.get('lane','today'))
        if facets is not None: calendar['facets']=facets
        if day_groups is not None: calendar['day_groups']=deepcopy(day_groups)
        data={'calendar':calendar,'v925_calendar':{'has_real_data':False,'provider_status':'waiting_for_sync'}}
        params={'data':data};app_module.app.update_template_context(params)
        return env.get_template('calendar.html').render(**params), calendar

@pytest.mark.parametrize('language',['es','en','fr'])
def test_search_and_submit_are_always_outside_disclosures(app_module,language):
    html,_=render_calendar(app_module,language=language)
    dom=Structure(html)
    form,=dom.with_class('v940-calendar-filter-form')
    search,=[n for n in dom.nodes if 'data-v940-calendar-search' in n['attrs']]
    submit,=[n for n in dom.nodes if n['tag']=='button' and n['attrs'].get('type')=='submit' and form in n['parents']]
    for node in (search,submit):
        assert form in node['parents']
        assert not any(p['tag']=='details' for p in node['parents'])
    assert form['attrs']['method']=='get' and form['attrs']['action']=='/calendario'
    assert search['attrs']['maxlength']=='90'
    assert any(n['tag']=='label' and n['attrs'].get('for')==search['attrs']['id'] for n in dom.nodes)

@pytest.mark.parametrize('field,value', [('league','Liga ausente QA'),('country','País ausente QA'),('league','time'),('country','<img src=x onerror=alert(1)>')])
def test_selected_filter_survives_missing_facet_without_fabricated_count(app_module,field,value):
    from urllib.parse import urlencode
    html,cal=render_calendar(app_module,'?'+urlencode({field:value}),facets={'leagues':[],'countries':[]})
    dom=Structure(html)
    select,=[n for n in dom.nodes if n['tag']=='select' and n['attrs'].get('name')==field]
    options=[n for n in dom.nodes if n['tag']=='option' and select in n['parents'] and 'selected' in n['attrs']]
    assert len(options)==1
    assert options[0]['attrs']['value']==cal['filters'][field]
    assert options[0]['attrs'].get('data-v940-retained-selection')=='true'
    assert not any(n['tag']=='img' and n['attrs'].get('onerror') for n in dom.nodes)

@pytest.mark.parametrize('field,options_key,value',[('league','leagues','Liga QA'),('country','countries','España')])
def test_available_filter_is_not_duplicated(app_module,field,options_key,value):
    from urllib.parse import urlencode
    facets={options_key:[{'value':value,'label':value,'count':3}]}
    html,_=render_calendar(app_module,'?'+urlencode({field:value}),facets=facets)
    dom=Structure(html)
    select,=[n for n in dom.nodes if n['tag']=='select' and n['attrs'].get('name')==field]
    options=[n for n in dom.nodes if n['tag']=='option' and select in n['parents'] and n['attrs'].get('value')==value]
    assert len(options)==1 and 'selected' in options[0]['attrs']
    assert 'data-v940-retained-selection' not in options[0]['attrs']




@pytest.mark.parametrize('language',['es','en','fr'])
def test_clear_search_only_removes_search_and_keeps_context(app_module,language):
    html,cal=render_calendar(app_module,'?lane=week&date=2026-09-21&q=Club&league=Liga+QA&country=España&team=Club&status=Próximo&sort=time&with_pick=1',language)
    dom=Structure(html)
    link,=[n for n in dom.nodes if 'data-v940-clear-search' in n['attrs']]
    parsed=urlsplit(link['attrs']['href']); args=parse_qs(parsed.query)
    assert parsed.path=='/calendar' and not parsed.netloc
    assert 'q' not in args
    for key in ('lane','date','league','country','team','status','sort','with_pick'):
        assert args[key]==[cal['filters'][key]]


def test_form_fields_do_not_repeat_or_hide_the_query(app_module):
    html,cal=render_calendar(app_module,'?q=Club&team=Equipo&status=Próximo&sort=league&with_pick=1')
    dom=Structure(html); form,=dom.with_class('v940-calendar-filter-form')
    fields=[n for n in dom.nodes if form in n['parents'] and n['tag'] in ('input','select') and n['attrs'].get('name')]
    names=[n['attrs']['name'] for n in fields]
    assert len(names)==len(set(names))
    assert set(names)==set(app_module.V940_CALENDAR_STATE_KEYS)
    advanced,=dom.with_class('v940-calendar-advanced')
    assert form in advanced['parents']
    assert not any(n['tag']=='form' and form in n['parents'] for n in dom.nodes)


def test_selected_result_count_is_explicit_without_claiming_provider_coverage(app_module):
    html,cal=render_calendar(app_module)
    dom=Structure(html)
    count,=[n for n in dom.nodes if 'data-v940-visible-count' in n['attrs']]
    assert count['attrs']['data-v940-visible-count']==str(cal['counts']['visible'])
    assert 'data-calendar-empty="DATA_NOT_AVAILABLE"' in html


def test_calendar_preserves_non_search_contract_and_one_collection(app_module):
    html,_=render_calendar(app_module,'?q=QA')
    for marker in ['data-v940-calendar-experience','data-v940-calendar-context','data-v940-calendar-command','data-sports-contract','data-v940-calendar-collection']:
        assert marker in html
    assert html.count('data-v940-calendar-search')==1
    assert html.count('data-v940-calendar-collection')==1


@pytest.mark.parametrize(('language','expected'), [
    ('es','Tailandia'), ('en','Thailand'), ('fr','Thaïlande')])
def test_calendar_localizes_country_section_and_match_card_but_keeps_provider_value(
        app_module, language, expected):
    match={'id':'country-label-qa','competition_name':'Thai League QA','country':'Thailand',
           'home_team':'Home QA','away_team':'Away QA','source':'SIMULATED_QA',
           'status':'NS','kickoff_iso':'2026-10-21T18:00:00+02:00',
           'calendar_datetime_label':'21/10/2026 18:00'}
    league={'key':'thai-league-qa','label':'Thai League QA','country':'Thailand','matches':[match]}
    sections=app_module.competition_presentation_sections([league],collection_key='leagues')
    day={'date':'2026-10-21','context_label':'Hoy','anchor_id':'day-today',
         'matches_count':1,'leagues':[league],'league_sections':sections}
    app_module._v940_calendar_group_navigation([day])
    html,_=render_calendar(app_module,language=language,day_groups=[day])
    assert f'<h3>{expected}</h3>' in html
    card=html.split('data-v934-match-card="true"',1)[1].split('</article>',1)[0]
    assert f'<small>{expected}</small>' in card
    assert match['country']=='Thailand' and league['country']=='Thailand'


@pytest.mark.parametrize(('language','summary_text'),[
    ('es','Ver 79 competiciones más'),
    ('en','Show 79 more competitions'),
    ('fr','Voir 79 autres compétitions'),
])
def test_large_competition_navigation_keeps_every_target_in_native_overflow(app_module,language,summary_text):
    navigation=[{'label':f'Competición {i:02d}','href':f'#league-{i:02d}','count':1} for i in range(1,86)]
    groups=[{'date':'2026-10-21','context_label':'Hoy','anchor_id':'day-today','matches_count':85,
             'league_navigation':navigation,'league_sections':[]}]
    html,_=render_calendar(app_module,language=language,day_groups=groups)
    dom=Structure(html)
    primary,=dom.with_class('v959-calendar-primary-competition-nav')
    overflow,=dom.with_class('v959-calendar-more-competitions')
    overflow_nav,=dom.with_class('v959-calendar-overflow-competition-nav')
    primary_links=[node for node in dom.nodes if node['tag']=='a' and primary in node['parents']]
    overflow_links=[node for node in dom.nodes if node['tag']=='a' and overflow_nav in node['parents']]
    summary,=[node for node in dom.nodes if node['tag']=='summary' and overflow in node['parents']]
    assert len(primary_links)==6
    assert len(overflow_links)==79
    assert summary['attrs']['data-v959-competition-overflow-count']=='79'
    assert summary_text in html
    assert {
        'es':'Mostrar menos competiciones',
        'en':'Show fewer competitions',
        'fr':'Voir moins de compétitions',
    }[language] in html
    assert [node['attrs']['href'] for node in primary_links+overflow_links]==[item['href'] for item in navigation]
    assert all(overflow in node['parents'] for node in overflow_links)
    assert '<details class="v959-calendar-more-competitions"' in html


def test_competition_navigation_targets_rendered_country_grouped_sections_without_javascript(app_module):
    leagues=[
        {'key':'laliga','competition_id':'spain-1','label':'LaLiga','country':'España','matches':[]},
        {'key':'champions','competition_id':'uefa-1','label':'Champions League','country':'Europa','competition_type':'continental','matches':[]},
        {'key':'ligue-1','competition_id':'france-1','label':'Ligue 1','country':'Francia','matches':[]},
    ]
    group={'date':'2026-10-21','label':'Hoy','matches_count':3,'leagues':leagues}
    group['league_sections']=app_module.competition_presentation_sections(leagues,collection_key='leagues')
    day_groups=[group]
    app_module._v940_calendar_group_navigation(day_groups)

    html,_=render_calendar(app_module,day_groups=day_groups)
    dom=Structure(html)
    ids={node['attrs'].get('id') for node in dom.nodes if node['attrs'].get('id')}
    competition_links=[
        node for node in dom.nodes
        if node['tag']=='a' and 'data-v940-scroll-link' in node['attrs']
        and node['attrs'].get('href','').startswith('#v940-day-2026-10-21-league-')
    ]
    assert len(competition_links)==3
    assert all(node['attrs']['href'][1:] in ids for node in competition_links)


def test_short_competition_navigation_keeps_existing_compact_layout(app_module):
    navigation=[{'label':f'Competición {i:02d}','href':f'#league-{i:02d}','count':1} for i in range(1,6)]
    groups=[{'date':'2026-10-21','context_label':'Hoy','anchor_id':'day-today','matches_count':5,
             'league_navigation':navigation,'league_sections':[]}]
    html,_=render_calendar(app_module,day_groups=groups)
    dom=Structure(html)
    nav,=dom.with_class('v940-calendar-league-index')
    links=[node for node in dom.nodes if node['tag']=='a' and nav in node['parents']]
    assert len(links)==5
    assert not dom.with_class('v959-calendar-more-competitions')


