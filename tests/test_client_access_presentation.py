"""Real login layout and keyboard reachability against owned App only."""
from test_v1000_auth_layout_browser import auth_server
from test_combi_routes_and_browser import browser
from urllib.parse import urlsplit

import pytest


def test_client_login_first_view(auth_server,browser,tmp_path):
    a,database,origin,users,password,responses=auth_server
    for width,height in [(320,640),(390,844),(1360,638),(834,1000),(1440,900)]:
        context=browser.new_context(viewport={'width':width,'height':height},locale='es-ES',reduced_motion='reduce')
        ext=[]
        def block(route):
            if route.request.url.startswith(origin+'/'):return route.continue_()
            ext.append(True)
            return route.abort()
        context.route('**/*',block)
        try:
            page=context.new_page()
            assert page.goto(origin+'/cliente-login',wait_until='networkidle').status==200
            form=page.locator('form.auth-card')
            assert form.count()==1
            button=form.locator('button[type=submit]')
            page.screenshot(path=str(tmp_path/('login-'+str(width)+'.png')))
            assert page.evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth')
            entry=form.locator('#client-login-password')
            toggle=form.locator('.ns-login-eye')
            assert toggle.is_visible() and toggle.get_attribute('type')=='button'
            rect=button.bounding_box()
            print('BUTTON',width,round(rect['y']),round(rect['height']))
            assert rect['y']+rect['height']<height
            assert button.evaluate('(b)=>{let r=b.getBoundingClientRect();return b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}')
            assert entry.get_attribute('type')=='password'
            entry.focus()
            page.keyboard.press('Tab')
            assert toggle.evaluate('e=>e===document.activeElement')
            page.keyboard.press('Space')
            assert entry.get_attribute('type')=='text' and toggle.get_attribute('aria-pressed')=='true'
            page.keyboard.press('Enter')
            assert entry.get_attribute('type')=='password' and toggle.get_attribute('aria-pressed')=='false'
            page.keyboard.press('Space')
            assert entry.get_attribute('type')=='text'
            page.evaluate("window.dispatchEvent(new Event('pagehide'))")
            assert entry.get_attribute('type')=='password' and toggle.get_attribute('aria-pressed')=='false'
            assert form.locator('a[href="/forgot-password"]').is_visible()
            assert form.locator('a[href="/registro"]').is_visible()
            assert not ext and not responses
        finally:
            context.close()


@pytest.mark.parametrize("locale,required", [
    ("es-ES", ("seguir conectado al volver", "compartes el equipo", "desmárcala",
               "Mi cuenta", "Cerrar sesión", "confirma")),
    ("en-US", ("stay signed in when you return", "shared device", "uncheck it",
               "My account", "Sign out", "confirm")),
    ("fr-FR", ("rester connecté à votre retour", "appareil partagé", "décochez-la",
               "Mon compte", "Déconnexion", "confirmez")),
])
def test_client_login_without_script(auth_server,browser,locale,required):
    a,database,origin,users,password,responses=auth_server
    context=browser.new_context(viewport={'width':320,'height':640},java_script_enabled=False,locale=locale)
    try:
        page=context.new_page()
        context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        assert page.goto(origin+'/cliente-login?plan=PRO&next=/favoritos',wait_until='networkidle').status==200
        form=page.locator('form.auth-card')
        choice = form.locator('#client-remember-device')
        assert choice.is_checked() and choice.get_attribute('aria-describedby') == 'client-session-help'
        note = form.locator('#client-session-help').inner_text()
        assert form.locator('#client-session-help').is_visible()
        for text in required:
            assert text in note, (locale, text, note)
        choice.press('Space')
        assert not choice.is_checked()
        assert not form.locator('.ns-login-eye').is_visible()
        assert form.locator('#client-login-password').get_attribute('type')=='password'
        assert form.locator('input[name=next]').get_attribute('value')=='/favoritos'
        assert form.locator('input[name=plan]').get_attribute('value')=='PRO'
        assert form.locator('button[type=submit]').is_enabled()
        assert page.evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth')
        assert not responses
    finally:
        context.close()


def test_landscape_login_tab_targets_clear_fixed_navigation(auth_server, browser):
    _, _, origin, _, _, submissions = auth_server
    context = browser.new_context(viewport={'width': 844, 'height': 390},
                                  locale='es-ES', reduced_motion='reduce', service_workers='block')
    blocked = []

    def local_get(route):
        if route.request.url.startswith(origin + '/') and route.request.method == 'GET':
            return route.continue_()
        blocked.append(route.request.resource_type)
        return route.abort()

    context.route('**/*', local_get)
    try:
        page = context.new_page()
        assert page.goto(origin + '/cliente-login', wait_until='networkidle').status == 200
        assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert page.locator('.v933-mobile-bottom-nav').is_visible()
        order = ['#client-login-user', '#client-login-password', '.ns-login-eye',
                 '#client-remember-device', 'button[type=submit]', 'a[href="/forgot-password"]',
                 'a[href="/registro"]', 'a[href="/membresias"]']
        page.locator(order[0]).focus()
        for i, selector in enumerate(order + order[-2::-1]):
            if i:
                page.keyboard.press('Tab' if i < len(order) else 'Shift+Tab')
            # Observe the native focus scroll. Do not repair it from the test.
            page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
            target = page.locator('form.auth-card ' + selector)
            assert target.evaluate("""el => {
                const r = el.getBoundingClientRect();
                const at = document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
                return document.activeElement===el && !el.disabled && at && el.contains(at);
            }"""), (i, selector, target.bounding_box())
        assert not blocked and not submissions
    finally:
        context.close()
