"""Responsive client navigation. Run under the repository LOCAL_SAFE supervisor."""
from datetime import datetime, timedelta, timezone
import secrets
import sqlite3

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.security import generate_password_hash

from test_home_league_disclosure import fixture_rows, markup
from test_design02_calendar_presentation import Structure
from test_v1000_auth_layout_browser import auth_server
from test_directo_render_context import owned_directo
from test_v1000_match_header_browser import fixture_server
from test_v1000_home_motion_browser import _browser


def test_home_major_groups_precede_secondary_disclosure_without_losing_matches():
    html = markup(fixture_rows(2, 4))
    order = [n['attrs']['data-home-importance'] for n in Structure(html).nodes
             if 'data-home-importance' in n['attrs']]
    assert order == ['primary'] * 2 + ['secondary'] * 4
    assert html.rindex('data-home-importance="primary"') < html.index('data-home-more-leagues')
    other = markup(fixture_rows(0, 3))
    assert 'Sin ligas principales' not in other
    assert 'data-home-more-leagues' in other
    assert sum(n['attrs'].get('data-home-importance') == 'secondary' for n in Structure(other).nodes) == 3


def _check_nav(page, mobile):
    launcher = page.locator('[data-ns-assistant-open]')
    assert launcher.count() == 1 and launcher.is_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')
    box = launcher.bounding_box()
    assert box["height"] >= 44 and box["width"] >= 44
    assert launcher.evaluate("""el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
    }""")
    if mobile:
        header = page.locator('.v933-mobile-header:visible')
        assert header.count() == 1
        rect = header.bounding_box()
        assert box['y'] >= rect['y'] and box['y'] + box['height'] <= rect['y'] + rect['height'] + 1
        assert header.evaluate("""(header, x) => Array.from(header.querySelectorAll('a,summary'))
            .filter(e => e.getClientRects().length > 0 && !e.closest('details:not([open]) nav'))
            .every(e=>e.getBoundingClientRect().right <= x)""", box['x'])
        assert page.locator('.v933-mobile-bottom-nav:visible a').count() >= 4
        assert page.locator('.v933-mobile-bottom-nav:visible a').evaluate_all("""links =>
            links.every(el=>el.scrollWidth <= el.clientWidth+1) &&
            links.at(-1).getBoundingClientRect().right >= document.documentElement.clientWidth-16""")
    else:
        assert not page.locator('.v933-mobile-header').is_visible()


def _check_live_tabs(page):
    tabs = page.locator('.ns16-filter-strip .v933-filter-tabs')
    assert tabs.locator('a').count() == 3
    assert tabs.locator('a[aria-current="page"]').count() == 1
    assert tabs.evaluate("""nav => {
        const r=nav.getBoundingClientRect();
        return nav.scrollWidth <= nav.clientWidth + 1 && Array.from(nav.querySelectorAll('a')).every(el => {
            const b = el.getBoundingClientRect();
            return b.left >= r.left-1 && b.right <= r.right+1 && b.height >= 40 &&
                el.scrollWidth <= el.clientWidth+1 && el.scrollHeight <= el.clientHeight+1;
        });
    }""")
    tabs.locator('a').first.focus()
    page.keyboard.press('Tab')
    page.keyboard.press('Tab')
    assert tabs.locator('a').last.evaluate('el=>el===document.activeElement')


@pytest.mark.parametrize('tier', [None, 'ELITE'])
def test_sports_entrypoints_and_live_filters_are_reachable(fixture_server, tmp_path, tier):
    app, database, origin, _ = fixture_server
    if tier:
        ident = 'layout-' + secrets.token_hex(6)
        password = secrets.token_urlsafe(24)
        now = datetime.now(timezone.utc)
        with sqlite3.connect(database) as db:
            db.execute("""INSERT INTO users (id,name,username,email,password_hash,role,membership,
                       membership_source,membership_expires_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                       (ident, 'Cliente de prueba', ident, ident+'@example.invalid', generate_password_hash(password),
                        tier,tier,'admin_manual',(now+timedelta(days=5)).isoformat(),now.isoformat()))
    with sync_playwright() as pw:
        browser,context,_,external = _browser(pw,origin,390,reduced=True)
        page=context.new_page()
        try:
            if tier:
                page.goto(origin+'/cliente-login?next=/app')
                form=page.locator('form[action^="/cliente-login"]')
                form.locator('[name=login]').fill(ident+'@example.invalid')
                form.locator('[name=password]').fill(password)
                form.locator('[type=submit]').click()
                page.wait_for_url(origin+'/app')
                assert page.locator('.v933-client-mobile-header').is_visible()
            else:
                assert page.goto(origin+'/').status == 200
            for path in ('home','directo'):
                if path == 'directo':
                    assert page.goto(origin+'/directo').status == 200
                # Chrome can reserve another 15px for a scrollbar on a 320px viewport.
                for width,height in [(305,640),(320,640),(360,780),(390,844),(768,1024),(1360,638)]:
                    page.set_viewport_size(dict(width=width,height=height))
                    page.screenshot(path=str(tmp_path / f'{path}-{width}.png'))
                    if path=='directo':
                        _check_live_tabs(page)
                    _check_nav(page, width<=768)
            assert not external
        finally:
            context.close()
            browser.close()


def test_actual_mobile_live_match_link_without_javascript(owned_directo, auth_server, tmp_path):
    import os
    app, database, origin, *_ = auth_server
    assert app.local_safe_mode_enabled() and database == owned_directo[1]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ["NEMESIS_QA_CHROMIUM"])
        context = browser.new_context(viewport={'width':390,'height':844}, java_script_enabled=False,
                                      service_workers='block',locale='es-ES',timezone_id='Europe/Madrid')
        external = []
        def intercept(route):
            if route.request.url.startswith(origin + '/'):
                route.continue_()
            else:
                external.append(True)
                route.abort()
        context.route('**/*', intercept)
        try:
            page = context.new_page()
            assert page.goto(origin+'/directo').status == 200
            match = page.locator('#v936-live-board a[href^="/match/af-980000021"]')
            assert match.count() == 1
            for width,height in [(320,640),(390,844),(1360,638)]:
                page.set_viewport_size(dict(width=width,height=height))
                _check_live_tabs(page)
                _check_nav(page, width < 800)
                match.evaluate("e=>e.scrollIntoView({block:'center',behavior:'instant'})")
                match.focus()
                assert match.evaluate("""el => {
                    const r=el.getBoundingClientRect();
                    return el===document.activeElement && [.1,.5,.9].every(x=>
                        el.contains(document.elementFromPoint(r.left+x*r.width,r.top+r.height/2)));
                }""")
                page.screenshot(path=str(tmp_path / f'match-{width}.png'))
            assert not external
        finally:
            context.close()
            browser.close()
