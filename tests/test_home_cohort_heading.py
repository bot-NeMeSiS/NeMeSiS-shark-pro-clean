"""Own agenda -> real App filter/templates; no provider, database or production UI."""
from copy import deepcopy
from datetime import datetime, timedelta
from html.parser import HTMLParser
import re
from zoneinfo import ZoneInfo
import pytest
from test_home_canonical_consistency import data_for, row
from test_home_featured import _native_home_markup
from engines.home_preview import home_preview

class Surface(HTMLParser):
    def __init__(self, markup):
        super().__init__(); self.featured = []; self.ids = []; self.feed(markup)
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'data-home-featured' in attrs: self.featured.append(attrs)
        if tag == 'article' and 'data-v934-match-id' in attrs:
            self.ids.append(attrs['data-v934-match-id'])

def cohort(case):
    if case == 'mixed':
        return [row('live', 'LIVE'), row('next'), row('final', 'FINISHED')]
    if case == 'tomorrow':
        future = row('tomorrow')
        future['kickoff_iso'] = (datetime.fromisoformat(future['kickoff_iso']) + timedelta(days=1)).isoformat()
        return [future]
    if case == 'results': return [row('final', 'FINISHED')]
    if case == 'stale': return [row('old', 'LIVE', stale=True)]
    if case == 'conflict':
        match = row('conflict', 'LIVE')
        match['status_info']['status_conflict'] = True
        return [match]
    return []

@pytest.mark.parametrize('case', ['mixed', 'tomorrow', 'results', 'empty', 'stale'])
@pytest.mark.parametrize('role', ['public', 'FREE', 'ADMIN'])
def test_public_heading_describes_rendered_cohort_without_extra_io(app_module, monkeypatch, case, role):
    import requests, sqlite3
    def forbidden(*args, **kwargs): raise AssertionError('Home render must use its prepared snapshot')
    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    data = data_for(cohort(case)); before = deepcopy(data)
    user = None if role == 'public' else {'id': 'own-qa', 'membership': role, 'role': role}
    markup = _native_home_markup(app_module, 'home.html', data, user)
    surface = Surface(markup)
    expected = 'Grandes partidos de hoy' if case == 'mixed' else 'Partidos destacados'
    assert re.search(r'<h2 data-home-featured-title>\s*' + expected + r'\s*</h2>', markup)
    assert 'aria-label="Prioridad deportiva"' in markup
    assert [region['aria-label'] for region in surface.featured] == ([expected] if case == 'mixed' else [])
    assert len(surface.ids) == len(set(surface.ids))
    assert 'cached-expired' not in surface.ids and 'old' not in surface.ids
    assert data == before

@pytest.mark.parametrize('count', [1, 2, 8, 9, 17])
@pytest.mark.parametrize('role', ['FREE', 'ADMIN'])
def test_architecture_empty_live_panel_is_unreachable_in_current_mixed_reader(app_module, count, role):
    data = data_for([row('live-' + str(i), 'LIVE') for i in range(count)])
    selected = home_preview(data['home_matchday'], limit=12, featured_limit=8, mode='mixed_today')
    assert selected['featured_lane'] == 'mixed_today'
    assert selected['live']['total'] == count
    assert len(selected['featured_items']) == min(8, count)
    markup = _native_home_markup(app_module, 'client_app_center.html', data, {'id':'qa', 'membership':role})
    surface = Surface(markup)
    assert len(surface.ids) == min(12, count) == len(set(surface.ids))
    assert ('data-sports-priority="live-now"' in markup) is (count > 8)
    assert ('Mostrando 12 de 17 partidos disponibles.' in markup) is (count > 12)
    expected_ids = {m['id'] for m in selected['featured_items']}
    expected_ids.update(m['id'] for g in selected['live']['groups'] for m in g['matches'])
    assert set(surface.ids) == expected_ids

@pytest.mark.parametrize('case', ['tomorrow', 'results', 'empty', 'stale', 'conflict'])
def test_app_without_current_live_never_creates_empty_live_panel(app_module, case):
    markup = _native_home_markup(app_module, 'client_app_center.html', data_for(cohort(case)), {'id':'qa','membership':'FREE'})
    assert 'data-sports-priority="live-now"' not in markup

def test_home_and_featured_component_escape_fixture_and_label(app_module):
    from flask import render_template_string
    data = data_for([row('safe', 'LIVE')])
    data['home_matchday']['live']['groups'][0]['matches'][0]['home_team'] = '<img src=x onerror=alert(1)>'
    markup = _native_home_markup(app_module, 'home.html', data)
    assert '<img src=x onerror=alert(1)>' not in markup
    assert '&lt;img src=x onerror=alert(1)&gt;' in markup
    with app_module.app.test_request_context('/'):
        label = render_template_string("{% from 'components/home_featured.html' import home_featured with context %}{{ home_featured(matches, label) }}", matches=[row('safe', 'LIVE')], label='<script>QA</script>')
    assert 'aria-label="&lt;script&gt;QA&lt;/script&gt;"' in label
    assert '<script>QA</script>' not in label
from test_app_navigation_browser import browser
from pathlib import Path

@pytest.mark.parametrize('width', [320, 360, 390, 768, 1440])
@pytest.mark.parametrize('case', ['mixed', 'tomorrow'])
def test_real_home_heading_accessibility_keyboard_and_layout(browser, app_module, width, case):
    root = Path(__file__).resolve().parents[1]
    data = data_for(cohort(case))
    role = {'id':'qa', 'membership':'FREE'} if width in (360,768) else None
    markup = _native_home_markup(app_module, 'home.html', data, role)
    css = (root/'static/product-system.css').read_text('utf-8') + '\n' + (root/'static/home-featured.css').read_text('utf-8')
    context = browser.new_context(viewport={'width':width,'height':900}, service_workers='block', reduced_motion='reduce')
    page = context.new_page(); calls = []; errors = []
    context.route('**/*', lambda route: (calls.append(route.request.url), route.abort()))
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.set_content('<!doctype html><html lang="es"><head><meta name="viewport" content="width=device-width"><style>'+css+'</style></head><body class="ns-app">'+markup+'</body></html>')
        page.add_script_tag(content=(root/'static/platform-motion.js').read_text('utf-8'))
        board = page.get_by_role('complementary', name='Prioridad deportiva', exact=True)
        assert board.is_visible()
        title = 'Grandes partidos de hoy' if case == 'mixed' else 'Partidos destacados'
        assert board.get_by_role('heading', name=title, exact=True).is_visible()
        if case == 'mixed':
            region = board.get_by_role('region', name=title, exact=True)
            assert region.get_attribute('data-home-featured-motion') == 'false'
            next_button = region.get_by_role('button', name='Siguiente', exact=True)
            next_button.focus(); page.keyboard.press('Enter')
            assert region.locator('[data-home-featured-counter]').inner_text() == '2 / 2'
            assert next_button.evaluate('el=>document.activeElement===el')
            assert region.locator('[data-home-featured-slide]:not([hidden])').count() == 1
        else:
            assert board.locator('[data-home-featured]').count() == 0
            board.get_by_role('link', name='Ver próximos partidos', exact=True).focus()
            assert page.evaluate('document.activeElement.tagName') == 'A'
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+2')
        assert errors == [] and calls == []
    finally:
        context.close()