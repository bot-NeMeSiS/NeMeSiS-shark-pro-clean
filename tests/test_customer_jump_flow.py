"""Real customer App/browser with disposable data and simulated feeds only."""
from datetime import timedelta
from urllib.parse import urlsplit
import pytest
from playwright.sync_api import expect
from test_forecast_filtered_window import customer_cohort, persisted, open_owned_page, browser


@pytest.mark.parametrize('customer_cohort',[{'same_day':True}],indirect=True)
@pytest.mark.parametrize('width,height,js',[(320,640,False),(390,844,True),(1360,638,True)])
def test_combi_jump_opens_original_proposals(customer_cohort,browser,tmp_path,width,height,js):
    p=customer_cohort
    calls=len(p['odds_attempts']),len(p['prediction_attempts'])
    before=persisted(p)
    context,page,reqs,errors=open_owned_page(browser,p,width=width,height=height,javascript=js,assets_from_app=True)
    try:
        for i in range(2):
            if i:
                assert page.goto('http://jornada-owned.test/picks',wait_until='networkidle').status==200
            assert page.locator('[data-provider-proposal]').count()==2
            jump=page.locator('.ns-jornada-jump')
            assert jump.count()==1 and jump.is_visible()
            assert 0<jump.bounding_box()['y']+jump.bounding_box()['height']<height-70
            assert page.locator('#ns-jornada-combinadas').count()==1
            if not i:page.screenshot(path=str(tmp_path/('picks-'+str(width)+'.png')))
            document=page.locator('html').element_handle()
            count=len(reqs)
            jump.focus()
            page.keyboard.press('Enter')
            page.wait_for_url('**/picks#ns-jornada-combinadas')
            if js:page.clock.fast_forward(750)
            heading=page.locator('#ns-jornada-combinadas')
            assert 78<=heading.bounding_box()['y']<height-160
            assert heading.evaluate('(e)=>e===document.activeElement')
            # Chromium can request the declared tab icon on a fragment jump.
            # Nothing else may be fetched and the original document must survive.
            assert document.evaluate('(root)=>root===document.documentElement')
            extra=reqs[count:]
            assert len(extra)<=1 and all(urlsplit(u).path=='/static/img/app-icons/app-icon.ico'
                                         for u in extra),extra
            if not i:page.screenshot(path=str(tmp_path/('jump-'+str(width)+'.png')))
            for route in ['picks','combinadas']:
                assert page.evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth')
                if width<800:
                    launcher=page.locator('.ns-assistant-launcher').first
                    if launcher.is_visible():
                        assert launcher.bounding_box()['y']<10
                        assert launcher.evaluate('e=>[...document.querySelectorAll(".v933-mobile-header-actions a")].every(a=>a.getBoundingClientRect().right<=e.getBoundingClientRect().left)')
                if route=='picks':
                    action=page.locator('[data-provider-proposal] a').nth(i)
                    action.focus()
                    with page.expect_navigation(wait_until='networkidle'):
                        page.keyboard.press('Enter')
                    assert urlsplit(page.url).path=='/combinadas'
            assert page.locator('#combi-manual-builder input[name=pick_ids]:checked').count()==i+2
        if js:
            assert page.goto('http://jornada-owned.test/picks',wait_until='networkidle').status==200
            expect(page.locator('.ns-jornada-jump')).to_be_visible()
            p['current'][0]+=timedelta(hours=4)
            page.clock.fast_forward(4*3600000)
            expect(page.locator('[data-provider-valid-until][href]')).to_have_count(0)
            expect(page.locator('.ns-jornada-jump')).to_be_hidden()
        assert calls==(len(p['odds_attempts']),len(p['prediction_attempts'])) and before==persisted(p)
        assert not errors and not p.get('unexpected_browser_requests')
    finally:
        context.close()


@pytest.mark.parametrize("customer_cohort", [{"same_day": True}], indirect=True)
@pytest.mark.parametrize("width, js", [(305, True), (320, False), (320, True)])
def test_compact_first_pick_clears_dock(customer_cohort, browser, tmp_path, width, js):
    p = customer_cohort
    before = persisted(p)
    calls = len(p["odds_attempts"]), len(p["prediction_attempts"])
    context, page, reqs, errors = open_owned_page(
        browser, p, width=width, height=640, javascript=js, assets_from_app=True)
    try:
        # 305 CSS pixels model a 320px browser with a 15px desktop scrollbar.
        card = page.locator(".ns-jornada-card").first
        action = card.locator(".ns-jornada-quote > a[href]")
        jump = page.locator(".ns-jornada-jump")
        filters = page.locator(".ns-jornada-filter-panel > summary")
        dock = page.locator(".v933-mobile-bottom-nav").bounding_box()["y"]
        assert page.evaluate("scrollY === 0 && document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        assert card.locator("time[datetime]").first.is_visible()
        assert "API-Football" in card.locator("header").text_content()
        assert card.locator(".ns-jornada-selection").is_visible()
        clock = card.locator(".ns-jornada-quote > small")
        assert "API-Football" in clock.inner_text()
        assert card.locator(".ns-jornada-quote > strong").is_visible()
        assert page.locator("[data-combi-refresh-status]").is_visible() == js
        tabs = page.locator("[data-picks-workspace-nav] a")
        assert tabs.count() == 4
        page.screenshot(path=str(tmp_path / f"picks-first-{width}-{js}.png"))
        for control in [action, filters, jump, *tabs.all()]:
            box = control.bounding_box()
            assert box and box["y"] > 0 and box["height"] >= 44
            assert box["y"] + box["height"] <= dock, (box, dock)
            assert control.evaluate("""e => {
              const r=e.getBoundingClientRect();
              return e.scrollWidth<=e.clientWidth+1 &&
                e.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2));
            }""")
        label = clock.bounding_box()
        print("PICKS_FOLD", width, js, action.bounding_box(), label, dock)
        assert label["y"] + label["height"] <= dock, (label, dock)
        original = action.get_attribute("href")
        filters.focus()
        page.keyboard.press("Enter")
        assert page.locator("[data-provider-service-form]").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        page.keyboard.press("Enter")
        assert not page.locator("[data-provider-service-form]").is_visible()
        page.keyboard.press("Tab")
        assert jump.evaluate("el => el === document.activeElement")
        assert action.get_attribute("href") == original
        assert calls == (len(p["odds_attempts"]), len(p["prediction_attempts"]))
        assert before == persisted(p)
        assert not errors and not p.get("unexpected_browser_requests")
    finally:
        context.close()
