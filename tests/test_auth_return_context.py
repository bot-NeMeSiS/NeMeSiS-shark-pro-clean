"""Real isolated auth routes: cross-links retain only server-validated context."""
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from test_v1000_auth_layout_browser import auth_server


class Controls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links=[]
        self.inputs={}
        self.auth_secondary=False
        self.in_auth=False
        self.auth_forms=0
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag in {"footer","aside"} and {"v1000-auth-secondary","auth-side"}.intersection(attrs.get("class","").split()):
            self.auth_secondary=True
        if tag=="a" and self.auth_secondary: self.links.append(attrs.get("href",""))
        # The language preference form has its own next and CSRF fields.
        # Submit only controls belonging to the login or registration POST.
        if tag=="form":
            self.in_auth=attrs.get("action") in {"/cliente-login","/registro"}
            if self.in_auth:
                assert attrs.get("method","").lower()=="post"
                self.auth_forms+=1
        if self.in_auth and tag=="input" and attrs.get("name"):
            if attrs["name"]=="next":
                assert "next" not in self.inputs
            self.inputs[attrs["name"]]=attrs.get("value","")

    def handle_endtag(self,tag):
        if tag=="form": self.in_auth=False
        if tag in {"footer","aside"}: self.auth_secondary=False


def controls(response):
    assert response.status_code==200
    result=Controls()
    result.feed(response.get_data(as_text=True))
    assert result.auth_forms==1 and "next" in result.inputs
    return result


def cross_link(response,target):
    links=[href for href in controls(response).links if urlsplit(href).path==target]
    assert len(links)==1
    return links[0]


@pytest.mark.parametrize("route,target",[("/cliente-login","/registro"),("/registro","/cliente-login")])
@pytest.mark.parametrize("plan",[None,"PRO","ELITE"])
@pytest.mark.parametrize("destination",["/soporte?tema=cuotas&fecha=2026-12-01","/calendario?date=2026-12-02&competition=qa"])
def test_cross_link_keeps_explicit_validated_destination(auth_server,route,target,plan,destination):
    a,*_=auth_server
    client=a.app.test_client()
    query={"next":destination}
    if plan: query["plan"]=plan
    first=client.get(route+"?"+urlencode(query),base_url="http://127.0.0.1")
    href=cross_link(first,target)
    assert parse_qs(urlsplit(href).query)==dict({"next":[destination]},**({"plan":[plan]} if plan else {}))
    second=client.get(href,base_url="http://127.0.0.1")
    assert controls(second).inputs["next"]==destination
    back=cross_link(second,route)
    assert parse_qs(urlsplit(back).query)==parse_qs(urlsplit(href).query)


@pytest.mark.parametrize("route,target",[("/cliente-login","/registro"),("/registro","/cliente-login")])
@pytest.mark.parametrize("destination",["https://outside.invalid/x","//outside.invalid/x","/admin/users","relative"])
def test_cross_link_uses_sanitized_target_not_raw_input(auth_server,route,target,destination):
    a,*_=auth_server
    client=a.app.test_client()
    response=client.get(route+"?"+urlencode({"next":destination}),base_url="http://127.0.0.1")
    href=cross_link(response,target)
    assert parse_qs(urlsplit(href).query)=={"next":["/app"]}
    assert controls(response).inputs["next"]=="/app"
    assert controls(client.get(href,base_url="http://127.0.0.1")).inputs["next"]=="/app"


@pytest.mark.parametrize("route,target",[("/cliente-login","/registro"),("/registro","/cliente-login")])
def test_without_explicit_target_cross_link_keeps_ordinary_url(auth_server,route,target):
    a,*_=auth_server
    response=a.app.test_client().get(route,base_url="http://127.0.0.1")
    assert cross_link(response,target)==target
    assert controls(response).inputs["next"]=="/app"


@pytest.mark.parametrize("plan",[None,"PRO","ELITE"])
@pytest.mark.parametrize("mode",["register","client","admin"])
def test_real_post_after_switch_preserves_target_and_authority(auth_server,plan,mode):
    import secrets
    import sqlite3
    a,database,_origin,users,password,_observations=auth_server
    a.ensure_legal_compliance_schema()
    client=a.app.test_client()
    destination="/soporte?tema=cuotas&fecha=2026-12-01"
    query={"next":destination}
    if plan: query["plan"]=plan
    start,target=("/cliente-login","/registro") if mode=="register" else ("/registro","/cliente-login")
    first=client.get(start+"?"+urlencode(query),base_url="http://127.0.0.1")
    href=cross_link(first,target)
    form=controls(client.get(href,base_url="http://127.0.0.1")).inputs
    assert form["csrf_token"] and form["next"]==destination
    if mode=="register":
        token=secrets.token_hex(8)
        form.update(name="Owned registration",username="qa-return-"+token,
                    email="qa-return-"+token+"@example.invalid",password="Owned-register-password-42")
    else:
        form.update(login=users[mode]["email"],password=password,remember_device="0")
    response=client.post(target,data=form,base_url="http://127.0.0.1")
    assert response.status_code==302
    assert response.headers["Location"]==destination
    with client.session_transaction(base_url="http://127.0.0.1") as state:
        ident=state["user_id"]
        assert state["auth_session_id"]
    with sqlite3.connect(database) as conn:
        membership,role=conn.execute("SELECT membership,role FROM users WHERE id=?",(ident,)).fetchone()
        assert membership==("ADMIN" if mode=="admin" else "FREE")
        assert role==("ADMIN" if mode=="admin" else "FREE")
        # Choosing a paid plan never supplies the separate legal declaration.
        assert conn.execute("SELECT COUNT(*) FROM user_legal_acceptances WHERE user_id=? AND accepted_age=1",(ident,)).fetchone()[0]==0


@pytest.mark.parametrize("route,target",[("/cliente-login","/registro"),("/registro","/cliente-login")])
@pytest.mark.parametrize("width",[320,360,390,768,1440])
def test_keyboard_cross_link_on_local_http_keeps_context(auth_server,tmp_path,route,target,width):
    import os
    from playwright.sync_api import sync_playwright
    a,_database,origin,*_=auth_server
    destination="/soporte?tema=cuotas&fecha=2026-12-01"
    external=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ.get("NEMESIS_QA_CHROMIUM") or pw.chromium.executable_path)
        context=browser.new_context(viewport={"width":width,"height":900},java_script_enabled=False,
                                    reduced_motion="reduce",locale="es-ES",timezone_id="Europe/Madrid")
        def boundary(request):
            if request.request.url.startswith(origin+"/"): request.continue_()
            else:
                external.append(request.request.url.split("?")[0]);request.abort()
        context.route("**/*",boundary)
        page=context.new_page()
        try:
            assert page.goto(origin+route+"?"+urlencode({"next":destination}),wait_until="networkidle").status==200
            secondary=page.locator(".v1000-auth-secondary" if route=="/cliente-login" else ".auth-side")
            link=secondary.locator("a.btn").first
            assert urlsplit(link.get_attribute("href")).path==target
            link.focus()
            assert link.evaluate("el=>el===document.activeElement")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+2")
            if width in (320,1440): page.screenshot(path=str(tmp_path/("auth-return-"+str(width)+".png")),full_page=True)
            with page.expect_navigation(wait_until="networkidle"):
                page.keyboard.press("Enter")
            assert urlsplit(page.url).path==target
            assert parse_qs(urlsplit(page.url).query)=={"next":[destination]}
            assert page.locator("form[action='"+target+"'] input[name=next]").input_value()==destination
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+2")
            assert external==[]
        finally:
            context.close();browser.close()


@pytest.mark.parametrize("route,target",[("/cliente-login","/registro"),("/registro","/cliente-login")])
def test_error_form_keeps_validated_post_destination(auth_server,route,target):
    a,_database,_origin,users,_password,_observations=auth_server
    client=a.app.test_client()
    destination="/soporte?tema=cuotas&fecha=2026-12-01"
    form=controls(client.get(route+"?"+urlencode({"next":destination}),base_url="http://127.0.0.1")).inputs
    if route=="/cliente-login":
        form.update(login=users["client"]["email"],password="owned-incorrect-password")
    else:
        form.update(name="Owned invalid registration",username="qa-invalid-return",
                    email="qa-invalid-return@example.invalid",password="short")
    response=client.post(route,data=form,base_url="http://127.0.0.1")
    assert controls(response).inputs["next"]==destination
    assert parse_qs(urlsplit(cross_link(response,target)).query)=={"next":[destination]}
