"""Actual App/SQLite/native fixture/auth/assets; autoplay intent, no provider on GET."""
import json
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from test_tipster_customer_journey import customer_cohort, open_owned_page, browser
from test_realtime_request_read_efficiency import _freeze
from test_home_featured_browser import (
    FEATURED, SLIDE, CARD, _visible_id, _arm_auto_by_native_mouse_exit,
)


def _client(p, path):
    if path == '/':
        return {**p, 'clients': {**p['clients'], 'elite': p['a'].app.test_client()}}
    return p


@contextmanager
def _home(p, browser, monkeypatch, path, *, width=390, height=700,
          reduced_motion='no-preference', initial_script=None):
    p = _client(p, path)
    # The public preprepared reader also uses bound engine datetime aliases.
    # Keep one original own-day clock across readers; duration clocks stay real.
    _freeze(p['a'], monkeypatch, p['current'][0])
    calls = (len(p['odds_attempts']), len(p['prediction_attempts']))
    context, page, requests, errors = open_owned_page(browser, p, url=path,
        width=width, height=height, assets_from_app=True, reduced_motion=reduced_motion,
        initial_script=initial_script)
    try:
        assert page.locator(FEATURED + ' ' + SLIDE).count() >= 2
        yield page, requests
        assert not errors and not p.get('unexpected_browser_requests')
        assert (len(p['odds_attempts']), len(p['prediction_attempts'])) == calls
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2')
    finally:
        context.close()


def _full_delay(page, current):
    page.clock.run_for(8999)
    assert _visible_id(page) == current
    page.clock.run_for(1)
    assert _visible_id(page) != current


def _visibility(page, hidden):
    if hidden:
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', {configurable:true, get:() => true});
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
    else:
        page.evaluate('delete document.hidden; document.dispatchEvent(new Event("visibilitychange"))')


@pytest.mark.parametrize('customer_cohort', [{'same_day': True}], indirect=True)
@pytest.mark.parametrize('path', ['/', '/app'])
@pytest.mark.parametrize('width,height', [(1345, 537), (390, 700)])
def test_actual_home_default_two_rotations_then_next_resumes_without_play(
        customer_cohort, browser, tmp_path, monkeypatch, path, width, height):
    with _home(customer_cohort, browser, monkeypatch, path, width=width, height=height) as (page, requests):
        root = page.locator(FEATURED)
        identities = root.locator(CARD).evaluate_all('nodes=>nodes.map(node=>node.dataset.v934MatchId)')
        links = root.locator('a[href^="/match/"]').evaluate_all('nodes=>nodes.map(node=>node.getAttribute("href"))')
        _arm_auto_by_native_mouse_exit(page)
        changes = [_visible_id(page)]
        for _ in range(2):
            page.clock.run_for(8999)
            assert _visible_id(page) == changes[-1]
            page.clock.run_for(1)
            changes.append(_visible_id(page))
            assert changes[-1] != changes[-2]
        root.locator('[data-home-featured-next]').click()
        chosen = _visible_id(page)
        # Leaving the control must resume the original intent, without Play.
        _arm_auto_by_native_mouse_exit(page)
        page.clock.run_for(8999)
        assert _visible_id(page) == chosen
        page.clock.run_for(1)
        assert _visible_id(page) != chosen
        assert root.locator(CARD).evaluate_all('nodes=>nodes.map(node=>node.dataset.v934MatchId)') == identities
        assert root.locator('a[href^="/match/"]').evaluate_all('nodes=>nodes.map(node=>node.getAttribute("href"))') == links
        expect(root.locator('[data-home-featured-playback-note]')).to_have_text('Automático')
        # Complete the existing finite CSS entrance for the static receipt;
        # virtual timer advancement is not a CSS animation-duration claim.
        page.screenshot(path=str(tmp_path / 'actual-home-autoplay.png'), animations='disabled')
        (tmp_path / 'actual-home-autoplay.json').write_text(json.dumps({
            'scope': 'OWNED actual App/native fixtures/normal actor/served assets',
            'path': path, 'viewport': [width, height], 'default_changes': changes,
            'manual_next_resumed_without_play': True, 'same_card_identity_and_links': True,
            'no_provider_on_render': True,
        }, indent=2), encoding='utf-8')


@pytest.mark.parametrize('customer_cohort', [{'same_day': True}], indirect=True)
@pytest.mark.parametrize('path', ['/', '/app'])
@pytest.mark.parametrize('interruption', ['visibility', 'page_return'])
def test_actual_home_temporary_return_has_no_catchup_and_explicit_pause_persists(
        customer_cohort, browser, monkeypatch, path, interruption):
    with _home(customer_cohort, browser, monkeypatch, path) as (page, _requests):
        root = page.locator(FEATURED)
        toggle = root.locator('[data-home-featured-toggle]')
        _arm_auto_by_native_mouse_exit(page)
        current = _visible_id(page)
        page.clock.run_for(4500)
        if interruption == 'visibility':
            _visibility(page, True)
        else:
            page.evaluate('window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted:true}))')
        page.clock.run_for(27000)
        assert _visible_id(page) == current
        expect(toggle).to_have_attribute('aria-pressed', 'false')
        expect(root.locator('[data-home-featured-playback-note]')).to_have_text('En espera')
        if interruption == 'visibility':
            _visibility(page, False)
        else:
            page.evaluate('window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted:true}))')
        _full_delay(page, current)
        toggle.click()
        expect(toggle).to_have_attribute('aria-pressed', 'true')
        expect(root.locator('[data-home-featured-playback-note]')).to_have_text('Pausado')
        page.evaluate('document.activeElement.blur()')
        page.mouse.move(1, 1)
        current = _visible_id(page)
        _visibility(page, True)
        page.clock.run_for(18000)
        _visibility(page, False)
        for _ in range(2):
            page.clock.run_for(9000)
            assert _visible_id(page) == current
        expect(toggle).to_have_attribute('aria-pressed', 'true')


@pytest.mark.parametrize('customer_cohort', [{'same_day': True}], indirect=True)
@pytest.mark.parametrize('path', ['/', '/app'])
def test_actual_home_focus_dialog_and_motion_veto_preserve_intent(
        customer_cohort, browser, monkeypatch, path):
    with _home(customer_cohort, browser, monkeypatch, path) as (page, _requests):
        root = page.locator(FEATURED)
        toggle = root.locator('[data-home-featured-toggle]')
        _arm_auto_by_native_mouse_exit(page)
        current = _visible_id(page)
        page.evaluate("""() => {
          const input=document.createElement('input'); input.id='owned-writing';
          document.body.append(input); input.focus({preventScroll:true});
        }""")
        page.clock.run_for(18000)
        assert _visible_id(page) == current
        expect(root.locator('[data-home-featured-playback-note]')).to_have_text('En espera')
        page.evaluate('document.activeElement.blur()')
        _full_delay(page, current)
        page.evaluate('document.querySelector("#owned-writing").remove()')
        current = _visible_id(page)
        page.evaluate("""() => {
          const modal=document.createElement('dialog');modal.id='owned-modal';
          modal.textContent='OWNED dialog';document.body.append(modal);modal.showModal();
        }""")
        page.clock.run_for(18000)
        assert _visible_id(page) == current
        page.evaluate('document.querySelector("#owned-modal").close();document.querySelector("#owned-modal").remove()')
        _full_delay(page, current)
        page.emulate_media(reduced_motion='reduce')
        expect(toggle).to_be_disabled()
        current = _visible_id(page)
        page.clock.run_for(18000)
        assert _visible_id(page) == current
        page.emulate_media(reduced_motion='no-preference')
        expect(toggle).to_be_enabled()
        _arm_auto_by_native_mouse_exit(page)
        _full_delay(page, current)
        preferences = page.locator('[data-motion-preferences]')
        if preferences.get_attribute('open') is None:
            preferences.locator('summary').click()
        global_toggle = preferences.locator('[data-motion-toggle]')
        global_toggle.click()
        expect(global_toggle).to_have_attribute('aria-pressed', 'true')
        expect(toggle).to_be_disabled()
        current = _visible_id(page)
        page.clock.run_for(18000)
        assert _visible_id(page) == current
        global_toggle.click()
        expect(global_toggle).to_have_attribute('aria-pressed', 'false')
        _arm_auto_by_native_mouse_exit(page)
        _full_delay(page, current)


@pytest.mark.parametrize('customer_cohort', [{'same_day': True}], indirect=True)
@pytest.mark.parametrize('path', ['/', '/app'])
@pytest.mark.parametrize('initial_veto', ['hidden', 'reduced'])
def test_actual_home_initial_environment_veto_is_not_an_explicit_pause(
        customer_cohort, browser, monkeypatch, path, initial_veto):
    script = ('Object.defineProperty(document,"hidden",{configurable:true,get:()=>true});'
              if initial_veto == 'hidden' else None)
    with _home(customer_cohort, browser, monkeypatch, path,
               reduced_motion='reduce' if initial_veto == 'reduced' else 'no-preference',
               initial_script=script) as (page, _requests):
        root = page.locator(FEATURED)
        root.scroll_into_view_if_needed()
        page.clock.run_for(100)
        current = _visible_id(page)
        expect(root.locator('[data-home-featured-toggle]')).to_have_attribute('aria-pressed', 'false')
        expect(root.locator('[data-home-featured-playback-note]')).to_have_text('En espera')
        page.clock.run_for(18000)
        assert _visible_id(page) == current
        if initial_veto == 'hidden':
            _visibility(page, False)
        else:
            page.emulate_media(reduced_motion='no-preference')
        _arm_auto_by_native_mouse_exit(page)
        _full_delay(page, current)
