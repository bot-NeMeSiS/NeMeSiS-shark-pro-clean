"""Actual LOCAL SAFE App/auth/router/admin templates over owned SQLite only.

Run through tools/check_local_candidate.py (the original process boundary).
No auth, router, renderer, provider or business-engine replacement is used.
Browser requests are served by this very WSGI App on loopback; only external
browser resources are blocked. The only successful POST is the real local login.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

import pytest

from browser_http_server import owned_http_server
from test_v1000_auth_layout_browser import auth_server
from test_admin_login_recovery import inspect
from test_combi_routes_and_browser import browser
from test_statistics_refresh_integration import fixture_payload
from engines import api_football_live_tracker_engine as live

ROOT = Path(__file__).resolve().parents[1]
DESTINATIONS = (
    "/admin/dashboard", "/admin/matches", "/admin/realtime-center", "/admin/picks",
    "/admin/telegram/command-center", "/admin/users", "/admin/memberships", "/admin/payments",
    "/admin/shark-center", "/admin/data-center", "/admin/automation-center", "/admin/sentinel-issues",
    "/admin/highlights-center", "/admin/system", "/admin/final-release", "/admin/dashboard#master-audit-title",
)
GROUPS = ("Deporte y contenido", "Clientes y planes", "Operación y seguridad", "Sistema")
TOKEN_BASE = "http://127.0.0.1"


class _Node:
    def __init__(self, tag="document", attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []

    def all(self, tag=None, attrs=None):
        found = []
        for child in self.children:
            if not isinstance(child, _Node):
                continue
            if (tag is None or child.tag == tag) and all(
                    key in child.attrs and (value is None or child.attrs[key] == value)
                    for key, value in (attrs or {}).items()):
                found.append(child)
            found.extend(child.all(tag, attrs))
        return found

    def first(self, tag=None, attrs=None):
        return next(iter(self.all(tag, attrs)), None)

    def text(self):
        return "".join(child.text() if isinstance(child, _Node) else child for child in self.children)


class _Document(HTMLParser):
    """Small stdlib HTML tree for assertions over the actual HTTP response."""
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = _Node()
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _get(client, url, *, follow_redirects=False):
    return client.get(url, base_url=TOKEN_BASE, follow_redirects=follow_redirects,
                      environ_overrides={"REMOTE_ADDR": "127.0.0.1"})


def _post(client, url, data):
    return client.post(url, base_url=TOKEN_BASE, data=data, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})


@pytest.fixture
def actual_admin(app_module, tmp_path, monkeypatch):
    assert Path(app_module.__file__).resolve() == ROOT / "app.py"
    assert app_module.local_safe_mode_enabled()
    original = Path(app_module.DB_PATH).resolve()
    path = tmp_path / "v1000-owned-admin.sqlite"
    assert original.is_relative_to(ROOT / "data/local_dev")
    assert path.resolve().is_relative_to(ROOT / "data/local_dev")
    with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(path)) as target:
            source.backup(target)
    monkeypatch.setattr(app_module, "DB_PATH", str(path))
    monkeypatch.setattr(app_module, "_SEEDED_DB_PATH", str(path))
    from engines.founder_os_engine import ensure_founder_os_schema
    ensure_founder_os_schema(path)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM founder_alerts")
        conn.execute("DELETE FROM founder_obligations")
        conn.execute("""INSERT INTO founder_alerts
            (id,fingerprint,severity,category,title,message,status,last_seen_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            ("v1000-owned-alert", "v1000-owned-fingerprint", "HIGH", "SYNTHETIC_QA",
             "QA: evidencia pendiente de revisión", "Alerta sintética retenida para verificar presentación.",
             "OPEN", "2026-10-26T17:30:00Z"))
    client = app_module.app.test_client()
    login = _get(client, "/admin-login")
    assert login.status_code == 200
    soup = _Document(login.get_data(as_text=True)).root
    token = soup.first("meta", {"name": "csrf-token"}).attrs["content"]
    response = _post(client, "/admin-login", {
        "login": os.environ["ADMIN_EMAIL"], "password": os.environ["ADMIN_PASSWORD"],
        "csrf_token": token, "next": "/admin/founder-os",
    })
    assert response.status_code == 302, response.get_data(as_text=True)[:300]
    assert urlsplit(response.location).path == "/admin/founder-os"
    cookie_name = app_module.app.config.get("SESSION_COOKIE_NAME", "session")
    cookie = client.get_cookie(cookie_name, domain="127.0.0.1")
    assert cookie is not None
    with client.session_transaction(base_url=TOKEN_BASE) as session:
        assert session.get("user_role") == "ADMIN"
        actor_id = session["user_id"]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT role FROM users WHERE id=?", (actor_id,)).fetchone()[0] == "ADMIN"
    return app_module, client, path, cookie_name, cookie.value


def test_actual_login_and_all_sixteen_destinations_preserve_every_href(actual_admin):
    module, client, path, _name, _value = actual_admin
    for href in DESTINATIONS:
        response = _get(client, href.split("#", 1)[0], follow_redirects=True)
        assert response.status_code == 200, (href, response.status_code)
        assert response.request.path != "/admin-login", href
        assert all(urlsplit(previous.location).path.startswith("/admin/")
                   for previous in response.history), href
        soup = _Document(response.get_data(as_text=True)).root
        nav = soup.first(attrs={"data-v1000-admin-directory": None})
        assert nav is not None, href
        assert {a.attrs["href"] for a in nav.all("a", {"data-v1000-admin-destination": None})} == set(DESTINATIONS)
        assert len(nav.all("a", {"data-v1000-admin-destination": None})) == 16
        assert [s.first("span").text().strip() for s in nav.all("summary")] == list(GROUPS)
        assert soup.first(attrs={"data-master-storage-lock": None}) is not None
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status FROM founder_alerts WHERE id='v1000-owned-alert'").fetchone()[0] == "OPEN"
        assert conn.execute("SELECT COUNT(*) FROM founder_obligations").fetchone()[0] == 0


def test_actual_founder_prioritizes_attention_and_keeps_dated_evidence_and_unknown_cost(actual_admin):
    _module, client, path, _name, _value = actual_admin
    response = _get(client, "/admin/founder-os")
    assert response.status_code == 200
    soup = _Document(response.get_data(as_text=True)).root
    founder = soup.first(attrs={"data-founder-os": "true"})
    ids = [s.attrs.get("id") for s in founder.children if isinstance(s, _Node) and s.tag == "section"]
    assert ids.index("inbox") < ids.index("overview")
    assert "QA: evidencia pendiente de revisión" in soup.first(attrs={"id": "inbox"}).text()
    assert soup.first(attrs={"data-v1000-founder-reading": None}).first("time", {"datetime": None}) is not None
    cost = next(a for a in soup.first(attrs={"id": "overview"}).all("article") if "Coste conocido/mes" in a.text())
    assert cost.first("strong").text().strip() == "No registrado"
    form = soup.first("form", {"action": "/admin/founder-os/alerts/v1000-owned-alert/ack"})
    assert form.first("input", {"name": "csrf_token"}) is not None
    denied = _post(client, "/admin/founder-os/alerts/v1000-owned-alert/ack", {})
    assert denied.status_code == 403
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status FROM founder_alerts WHERE id='v1000-owned-alert'").fetchone()[0] == "OPEN"


def test_anonymous_session_does_not_gain_admin_from_grouped_links(actual_admin):
    module, _client, _path, _name, _value = actual_admin
    visitor = module.app.test_client()
    for href in DESTINATIONS:
        response = _get(visitor, href.split("#", 1)[0])
        assert response.status_code in {302, 403}, (href, response.status_code)
        if response.status_code == 302:
            assert urlsplit(response.location).path == "/admin-login"


@pytest.mark.parametrize("query,destination", [
    ("finanzas", "/admin/finanzas"),
    ("costes", "/admin/finanzas"),
    ("gastos", "/admin/finanzas"),
    ("pagos", "/admin/payments"),
    ("stripe", "/admin/payments"),
    ("noticias", "/admin/newsroom"),
    ("redaccion", "/admin/newsroom"),
])
def test_actual_admin_directory_distinguishes_costs_payments_and_news_without_js(
    actual_admin, query, destination
):
    _module, client, _path, _name, _cookie = actual_admin
    response = _get(client, "/admin/explorar?q=" + query)
    assert response.status_code == 200
    document = _Document(response.get_data(as_text=True)).root
    panels = document.all(attrs={"data-app-explore": None})
    assert len(panels) == 2  # Desktop/dialog and native inline/mobile share it.
    for panel in panels:
        assert panel.first("a", {"href": destination}) is not None
    # The GET query belongs to the inline page. The unopened dialog starts
    # with its own empty query and filters when its user types.
    inline = next(panel for panel in panels
                  if panel.first("input", {"id": "explore-page-query"}))
    visible = {link.attrs["href"] for link in inline.all("a", {"data-explore-item": None})
               if "hidden" not in link.attrs}
    assert destination in visible
    if destination == "/admin/finanzas":
        assert "/admin/payments" not in visible
    if destination == "/admin/payments":
        assert "/admin/finanzas" not in visible


def test_actual_unavailable_founder_read_does_not_turn_into_zero_incidents(actual_admin):
    _module, client, path, _name, _value = actual_admin
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE founder_alerts")
    response = _get(client, "/admin/founder-os")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    document = _Document(html).root
    assert "Sin recuento confirmado" in html
    assert "No equivale a cero incidencias" in html
    assert "0 alertas abiertas en el registro consultado" not in html
    assert document.first(attrs={"data-master-storage-lock": None}) is not None
    assert document.first(attrs={"id": "systems"}) is not None
    assert document.first("a", {"href": "/admin/backups"}) is not None


@pytest.mark.parametrize("language,groups,frequent,caption,explore", [
    ("es", GROUPS, "Accesos frecuentes", "Frecuentes", "Explorar todas las secciones"),
    ("en", ("Sport and content", "Customers and plans", "Operations and security", "System"),
     "Frequently used shortcuts", "Frequently used", "Explore all sections"),
    ("fr", ("Sport et contenu", "Clients et offres", "Opérations et sécurité", "Système"),
     "Raccourcis fréquents", "Accès fréquents", "Explorer toutes les sections"),
])
def test_actual_admin_navigation_localizes_new_groups_and_keeps_destinations(
        actual_admin, language, groups, frequent, caption, explore):
    _module, client, _path, _name, _cookie = actual_admin
    response = client.get("/admin/explorar", base_url=TOKEN_BASE,
        headers={"Accept-Language": language}, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
    assert response.status_code == 200
    assert response.headers.get("Content-Language") == language
    document = _Document(response.get_data(as_text=True)).root
    assert document.first("html").attrs["lang"] == language
    directory = document.first(attrs={"data-v1000-admin-directory": None})
    assert [summary.first("span").text().strip() for summary in directory.all("summary")] == list(groups)
    assert {link.attrs["href"] for link in directory.all("a")} == set(DESTINATIONS)
    shortcuts = document.first(attrs={"class": "v1000-admin-shortcuts"})
    assert shortcuts.attrs["aria-label"] == frequent
    assert shortcuts.first("span", {"class": "v1000-admin-caption"}).text().strip() == caption
    assert shortcuts.first("a", {"href": "/admin/explorar"}).text().strip() == explore
    # The inline page and dialog share translated headings and unchanged links.
    panels = document.all(attrs={"data-app-explore": None})
    assert len(panels) == 2
    for panel in panels:
        assert [section.first("h3").text().strip()
                for section in panel.all("section", {"data-explore-group": None})] == list(groups)
        assert set(DESTINATIONS) <= {link.attrs["href"]
                                   for link in panel.all("a", {"data-explore-item": None})}


@pytest.mark.parametrize("language,title,detail", [
    ("es", "Mis combinadas", "Borradores privados y revisión"),
    ("en", "My accumulators", "Private drafts and review"),
    ("fr", "Mes paris combinés", "Brouillons privés et vérification"),
])
def test_actual_account_combi_entry_localizes_without_changing_client_access(
        actual_admin, language, title, detail):
    from datetime import datetime, timezone
    import secrets
    from werkzeug.security import generate_password_hash

    module, _admin, path, _name, _cookie = actual_admin
    ident = "v1000-locale-" + secrets.token_hex(6)
    password = secrets.token_urlsafe(24)
    with sqlite3.connect(path) as connection:
        connection.execute("""INSERT INTO users
            (id,name,username,email,password_hash,role,membership,membership_source,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""", (ident, "Locale QA", ident, ident + "@example.invalid",
            generate_password_hash(password), "FREE", "FREE", "LOCAL_SAFE_QA",
            datetime.now(timezone.utc).isoformat()))
    client = module.app.test_client()
    login = _get(client, "/cliente-login")
    token = _Document(login.get_data(as_text=True)).root.first("meta", {"name": "csrf-token"}).attrs["content"]
    signed_in = _post(client, "/cliente-login", {
        "login": ident + "@example.invalid", "password": password,
        "csrf_token": token, "next": "/mi-cuenta",
    })
    assert signed_in.status_code == 302 and urlsplit(signed_in.location).path == "/mi-cuenta"
    response = client.get("/mi-cuenta", base_url=TOKEN_BASE,
        headers={"Accept-Language": language}, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
    assert response.status_code == 200 and response.headers.get("Content-Language") == language
    document = _Document(response.get_data(as_text=True)).root
    assert document.first("html").attrs["lang"] == language
    link = document.first("a", {"href": "/combinadas#combinadas-guardadas"})
    assert link.first("strong").text().strip() == title
    assert link.first("small").text().strip() == detail
    assert document.first(attrs={"data-v1000-admin-directory": None}) is None
    explorer = _get(client, "/explorar")
    assert explorer.status_code == 200
    client_directory = _Document(explorer.get_data(as_text=True)).root
    assert client_directory.first("a", {"href": "/admin/finanzas"}) is None
    assert client_directory.first("a", {"href": "/admin/newsroom"}) is None
    with client.session_transaction(base_url=TOKEN_BASE) as session:
        assert session["user_id"] == ident and session["user_role"] == "FREE"
    denied = _get(client, "/admin/explorar")
    assert denied.status_code in {302, 403}
    if denied.status_code == 302:
        assert urlsplit(denied.location).path == "/admin-login"


@pytest.fixture
def actual_http(actual_admin):
    module, client, path, cookie_name, cookie = actual_admin
    with owned_http_server(module.app) as server:
        yield f"http://127.0.0.1:{server.server_port}", cookie_name, cookie, path


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_actual_admin_browser_groups_disclosures_keyboard_and_founder_density(actual_http, tmp_path, width):
    from playwright.sync_api import sync_playwright
    base, cookie_name, cookie, path = actual_http
    requests = []
    errors = []
    with sync_playwright() as playwright:
        launch = {"headless": True, "args": ["--no-sandbox"]}
        if os.getenv("NEMESIS_QA_CHROMIUM"):
            launch["executable_path"] = os.environ["NEMESIS_QA_CHROMIUM"]
        browser = playwright.chromium.launch(**launch)
        context = browser.new_context(viewport={"width": width, "height": 900}, reduced_motion="reduce",
                                      locale="es-ES", timezone_id="Europe/Madrid")
        try:
            context.add_cookies([{"name": cookie_name, "value": cookie, "url": base, "httpOnly": True}])
            page = context.new_page()
            page.set_default_timeout(10000)
            def guard(route):
                requests.append((route.request.method, urlsplit(route.request.url).path))
                if route.request.url.startswith(base + "/"):
                    route.continue_()
                else:
                    route.abort()
            page.route("**/*", guard)
            page.on("pageerror", lambda error: errors.append(str(error)))
            result = page.goto(base + "/admin/founder-os", wait_until="networkidle")
            assert result.status == 200
            assert result.headers.get("content-language") == "es"
            assert page.locator("html").get_attribute("lang") == "es"
            assert page.locator(".founder-os h1").inner_text() == "Control fundador"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert page.locator("#inbox").bounding_box()["y"] < page.locator("#overview").bounding_box()["y"]
            if width > 980:
                nav = page.locator("[data-v1000-admin-directory]")
                assert nav.is_visible()
                assert set(nav.locator("a").evaluate_all("nodes=>nodes.map(n=>n.getAttribute('href'))")) == set(DESTINATIONS)
                summary = nav.locator("summary").first
                summary.focus()
                page.keyboard.press("Enter")
                assert not nav.locator("details").first.get_attribute("open")
                page.keyboard.press("Space")
                assert nav.locator("details").first.get_attribute("open") is not None
                page.locator(".v1000-admin-shortcuts [data-open-explore]").click()
            else:
                page.locator(".v933-admin-mobile-header [data-open-explore]").click()
            dialog = page.locator("#app-navigation-dialog")
            assert dialog.is_visible()
            assert [text.strip() for text in dialog.locator("[data-explore-group] h3").all_text_contents()] == list(GROUPS)
            links = dialog.locator("[data-explore-item]").evaluate_all("nodes=>nodes.map(n=>n.getAttribute('href'))")
            assert set(DESTINATIONS) <= set(links)
            assert {"/admin/backups", "/admin/operations-center", "/admin/founder-os"} <= set(links)
            dialog.locator("[data-explore-query]").fill("usuarios")
            assert dialog.locator("[data-explore-item]:visible").count() == 1
            assert dialog.locator("[data-explore-item]:visible").get_attribute("href") == "/admin/users"
            dialog.locator("[data-explore-query]").fill("clientes")
            assert set(dialog.locator("[data-explore-item]:visible").evaluate_all("nodes=>nodes.map(n=>n.getAttribute('href'))")) == {"/admin/users", "/admin/memberships", "/admin/payments"}
            dialog.locator("[data-explore-query]").fill("incidencias")
            assert dialog.locator("[data-explore-item]:visible").count() == 1
            assert dialog.locator("[data-explore-item]:visible").get_attribute("href") == "/admin/sentinel-issues"
            for query, destination in (("finanzas", "/admin/finanzas"),
                                       ("costes", "/admin/finanzas"),
                                       ("stripe", "/admin/payments"),
                                       ("redaccion", "/admin/newsroom")):
                dialog.locator("[data-explore-query]").fill(query)
                assert set(dialog.locator("[data-explore-item]:visible").evaluate_all(
                    "nodes=>nodes.map(n=>n.getAttribute('href'))")) == {destination}
            page.keyboard.press("Escape")
            assert not dialog.is_visible()
            page.screenshot(path=str(tmp_path / f"actual-admin-{width}.png"))
            assert not errors
            assert all(method == "GET" for method, _ in requests), requests
        finally:
            context.close()
            browser.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT status FROM founder_alerts WHERE id='v1000-owned-alert'").fetchone()[0] == "OPEN"


def test_actual_admin_explore_without_javascript_keeps_every_destination(actual_http):
    from playwright.sync_api import sync_playwright
    base, cookie_name, cookie, _path = actual_http
    with sync_playwright() as playwright:
        launch = {"headless": True, "args": ["--no-sandbox"]}
        if os.getenv("NEMESIS_QA_CHROMIUM"):
            launch["executable_path"] = os.environ["NEMESIS_QA_CHROMIUM"]
        browser = playwright.chromium.launch(**launch)
        context = browser.new_context(viewport={"width": 390, "height": 900}, java_script_enabled=False,
                                      locale="es-ES", timezone_id="Europe/Madrid")
        try:
            context.add_cookies([{"name": cookie_name, "value": cookie, "url": base}])
            page = context.new_page()
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            result = page.goto(base + "/admin/explorar", wait_until="networkidle")
            assert result.status == 200
            assert result.headers.get("content-language") == "es"
            assert page.locator("html").get_attribute("lang") == "es"
            links = page.locator("[data-app-explore] [data-explore-item]").evaluate_all("nodes=>nodes.map(n=>n.getAttribute('href'))")
            assert set(DESTINATIONS) <= set(links)
            assert page.locator("[data-app-explore] [data-explore-group]:visible").count() == 4
            for query, expected in (
                ("clientes", {"/admin/users", "/admin/memberships", "/admin/payments"}),
                ("incidencias", {"/admin/sentinel-issues"}),
                ("finanzas", {"/admin/finanzas"}),
                ("costes", {"/admin/finanzas"}),
                ("stripe", {"/admin/payments"}),
                ("redaccion", {"/admin/newsroom"}),
            ):
                result = page.goto(base + "/admin/explorar?q=" + query, wait_until="networkidle")
                assert result.status == 200
                assert set(page.locator("[data-explore-item]:visible").evaluate_all("nodes=>nodes.map(n=>n.getAttribute('href'))")) == expected
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        finally:
            context.close()
            browser.close()


@pytest.mark.parametrize("width", [390, 1024, 1440])
def test_actual_admin_appearance_controls_remain_reachable_beside_navigation(actual_http, tmp_path, width):
    """The optional controls must receive pointer input, not the fixed sidebar."""
    import json
    from playwright.sync_api import sync_playwright

    base, cookie_name, cookie, _path = actual_http
    requests, external, errors = [], [], []
    with sync_playwright() as playwright:
        launch = {"headless": True, "args": ["--no-sandbox"]}
        if os.getenv("NEMESIS_QA_CHROMIUM"):
            launch["executable_path"] = os.environ["NEMESIS_QA_CHROMIUM"]
        browser = playwright.chromium.launch(**launch)
        context = browser.new_context(viewport={"width": width, "height": 900}, reduced_motion="no-preference",
                                      locale="es-ES", timezone_id="Europe/Madrid")
        try:
            context.add_cookies([{"name": cookie_name, "value": cookie, "url": base, "httpOnly": True}])
            page = context.new_page()

            def boundary(route):
                requests.append((route.request.method, urlsplit(route.request.url).path))
                if route.request.url.startswith(base + "/"):
                    route.continue_()
                else:
                    external.append(urlsplit(route.request.url).netloc)
                    route.abort()

            page.route("**/*", boundary)
            page.on("pageerror", lambda error: errors.append(str(error)))
            result = page.goto(base + "/admin/founder-os", wait_until="networkidle")
            assert result.status == 200
            assert result.headers.get("content-language") == "es"
            assert page.locator("html").get_attribute("lang") == "es"
            preferences = page.locator("[data-motion-preferences]")
            preferences.locator("summary").click()
            toggle = preferences.locator("[data-motion-toggle]")
            toggle.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
            geometry = toggle.evaluate("""el => {
              const box = el.getBoundingClientRect();
              const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
              const preferences = el.closest('[data-motion-preferences]');
              const sidebar = document.querySelector('.v933-admin-sidebar');
              return {width: innerWidth, control: box.toJSON(), receivesPointer: el.contains(hit),
                hit: hit ? {tag: hit.tagName, classes: hit.className} : null,
                preferences: preferences.getBoundingClientRect().toJSON(),
                bottomPadding: getComputedStyle(preferences).paddingBottom,
                sidebar: sidebar ? sidebar.getBoundingClientRect().toJSON() : null};
            }""")
            (tmp_path / f"appearance-{width}.json").write_text(json.dumps(geometry, indent=2), encoding="utf-8")
            page.screenshot(path=str(tmp_path / f"appearance-{width}.png"))
            assert geometry["receivesPointer"], geometry
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            before = toggle.get_attribute("aria-pressed")
            toggle.click()
            assert toggle.get_attribute("aria-pressed") != before
            assert not external and not errors, (external, errors)
            assert all(method == "GET" for method, _ in requests), requests
        finally:
            context.close()
            browser.close()


# Admin · Pronósticos. Navigation, empty states and the current quote review.
def login(server, role='admin'):
    a, _, _, users, password, _ = server
    client = a.app.test_client()
    path = '/admin-login' if role == 'admin' else '/cliente-login'
    csrf = inspect(client.get(path)).fields['csrf_token']
    response = client.post(path, data={'login': users[role]['email'], 'password': password, 'csrf_token': csrf})
    assert response.status_code in (302, 303)
    return client


def fixture(server):
    a, db, *_ = server
    assert a.local_safe_mode_enabled()
    at = datetime.now(timezone.utc)
    live.ensure_live_tracker_schema(str(db))
    with closing(sqlite3.connect(db)) as conn, conn:
        row = fixture_payload(940422211, status='NS')
        row['league'].update(id=140, name='LaLiga', country='Spain', season=at.year)
        row['fixture'].update(date=(at+timedelta(hours=2)).isoformat(), status={'short':'NS','elapsed':None})
        row['goals'] = {'home':None,'away':None}
        row['teams']['home'].update(id=170001, name='Club Deportivo del Norte')
        row['teams']['away'].update(id=170002, name='Real Unión de la Costa')
        assert live._upsert_fixture(conn, row) == 1
    a.invalidate_v934_realtime_cache('v934:sports:')
    return 'af-940422211'


def record(server, name, result='pending', state='published', risk=None):
    a, db, *_ = server
    assert a.local_safe_mode_enabled()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""INSERT INTO picks
            (id,match_id,match_date,home_team,away_team,market,selection,odds,
             status,result_status,risk_level,confidence,stake_units,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, 'af-940422211', a.today_iso(), 'Club Deportivo del Norte', 'Real Unión de la Costa',
             '1X2', '1', 1.8, state, result, risk, 0, 0, datetime.now(timezone.utc).isoformat()))


def admin_page(server, browser, width, js):
    a, db, origin, users, password, _ = server
    ctx = browser.new_context(viewport={'width': width, 'height': 720}, java_script_enabled=js,
                              reduced_motion='reduce', service_workers='block', locale='es-ES')
    page = ctx.new_page()
    unexpected = []
    def boundary(route):
        if route.request.url.startswith(origin + '/'):
            return route.continue_()
        unexpected.append(route.request.resource_type)
        route.abort()
    page.route('**/*', boundary)
    page.goto(origin+'/admin-login?next=/admin/picks', wait_until='domcontentloaded')
    page.locator('input[name=login]').fill(users['admin']['email'])
    page.locator('input[name=password]').fill(password)
    with page.expect_navigation(wait_until='domcontentloaded') as result:
        page.locator('input[name=password]').press('Enter')
    assert result.value.status == 200 and page.url == origin+'/admin/picks'
    return ctx, page, unexpected

def get_screen(client, suffix=''):
    response = client.get('/admin/picks' + suffix)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_empty_loss_and_mixed_do_not_redefine_other_consumers(auth_server):
    a = auth_server[0]
    fixture(auth_server)
    c = login(auth_server)
    for result, expected in [('empty', None), ('pending', None), ('void', None), ('lost', 0), ('won', 50)]:
        if result != 'empty':
            record(auth_server, 'owned-' + result, result)
        body = get_screen(c)
        assert 'Visibles según plan' not in body
        assert 'Estado editorial' in body
        accuracy = body.split('Acierto</span><strong>')[1].split('</strong>')[0]
        if expected is None:
            assert accuracy == 'Sin resultados cerrados'
        else:
            assert accuracy.endswith(' %') and float(accuracy[:-2]) == expected
        with a.app.test_request_context('/'):
            normal = a.pick_stats()
            assert 'resolved_count' not in normal
            assert normal['winrate'] == (expected or 0)


@pytest.mark.parametrize("failure", ["dashboard", "listing", "indicators", "both"])
def test_read_failure_is_not_an_empty_record(auth_server, monkeypatch, tmp_path, failure):
    a = auth_server[0]
    fixture(auth_server)
    c = login(auth_server)
    original, stats = a.get_picks, a.pick_stats
    receipts = []

    # The real incident writers belong to this disposable run too. Restrict
    # only their output directory, without changing application reads.
    def owned_writer(writer):
        def write(*args, **kwargs):
            with monkeypatch.context() as log:
                log.setattr(a, "BASE_DIR", tmp_path)
                written = writer(*args, **kwargs)
            receipts.append((args[-1], written))
            return written
        return write

    for name in ("v931_record_client_route_issue", "v932_record_authenticated_issue"):
        monkeypatch.setattr(a, name, owned_writer(getattr(a, name)))

    def visible(*args, **kwargs):
        if kwargs.get('include_admin') and (failure == "dashboard" or (
                failure in ("listing", "both") and kwargs.get("limit") == 120 and not kwargs.get("status"))):
            raise RuntimeError('private cause omitted')
        return original(*args, **kwargs)

    def indicators(*args, **kwargs):
        if failure == "dashboard" or (kwargs.get('_admin_view') and failure in ("indicators", "both")):
            raise RuntimeError('private cause omitted')
        return stats(*args, **kwargs)

    monkeypatch.setattr(a, 'get_picks', visible)
    monkeypatch.setattr(a, 'pick_stats', indicators)
    body = get_screen(c)
    assert 'private cause omitted' not in body and 'Acierto</span><strong>0' not in body
    assert ('Listado de pronósticos no disponible' in body) is (failure != "indicators")
    assert ('Indicadores no disponibles' in body) is (failure != "listing")
    assert ('Sin resultados cerrados' in body) is (failure == "listing")
    assert ('Sin pronósticos guardados' in body) is (failure == "indicators")
    if failure != "indicators":
        assert 'Construir el primer borrador' not in body
    expected = {"dashboard": ["dashboard_data_schema_guard"] * 2,
                "listing": ["admin_picks"], "indicators": ["admin_pick_stats"],
                "both": ["admin_picks", "admin_pick_stats"]}
    assert receipts == [(cause, True) for cause in expected[failure]]


def test_access_and_csrf(auth_server):
    a = auth_server[0]
    fixture(auth_server)
    record(auth_server, 'owned-draft', state='draft')
    for client in (a.app.test_client(), login(auth_server, 'client')):
        r = client.get('/admin/picks')
        assert r.status_code in (302, 303, 403)
        assert b'data-admin-price-note' not in r.data
    c = login(auth_server)
    r = c.post('/admin/picks', data={'action': 'archive', 'pick_id': 'owned-draft'})
    assert r.status_code == 403
    assert 'data-filter-value="draft"' in get_screen(c)


def test_only_same_original_review_with_a_readable_quote(auth_server, monkeypatch):
    from engines import api_football_odds_engine as odds
    from engines import editorial_quote_publication as pub
    from engines.combi_advisor_engine import CombiError
    from test_api_football_odds_refresh import payload
    a, db, _, users, *_ = auth_server
    mid = fixture(auth_server)
    admin = users['admin']['id']
    at = datetime.now(timezone.utc) - timedelta(minutes=3)

    def offer(when, price):
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute('SELECT * FROM matches WHERE id=?', (mid,)).fetchone())
            row.update(fixture_id=mid[3:])
            event = payload(int(mid[3:]), update=when.isoformat())['response'][0]
            event['bookmakers'][0]['bets'][0]['values'][0]['odd'] = price
            odds._persist_fixture(conn, row, event, when)

    offer(at, '2.10')
    leg = next(x for x in pub.read_choices(db, admin, mid) if x['selection'] == '1')
    created = pub.publish_choice(db, admin, leg['id'], leg['review_revision'],
                                 'Revisión propia sobre precios de prueba con límites conocidos.')
    assert created['created']
    c = login(auth_server)
    target = '?editorial_match_id=' + mid
    ok = 'Cuota confirmada al revisar el partido.'
    assert 'Precio guardado. Vigencia sin comprobar.' in get_screen(c)
    body = get_screen(c, target)
    assert ok in body and leg['observed_at'] in body and 'Casa verificada' in body
    offer(at + timedelta(minutes=1), '2.28')
    updated = get_screen(c, target)
    assert 'La revisión no confirma esta cuota original.' in updated and ok not in updated
    assert 'Cuota 2.28' in updated and leg['observed_at'] in updated

    def unavailable(*args):
        raise CombiError('STORAGE_UNAVAILABLE', 'No se pudo leer.', 503)

    monkeypatch.setattr(pub, 'read_choices', unavailable)
    unavailable_body = get_screen(c, target)
    assert 'Revisión de cuotas no disponible' in unavailable_body and ok not in unavailable_body
    assert 'No hay selecciones' not in unavailable_body


@pytest.mark.parametrize('width,js,wide', [
    (320, False, False), (390, True, False), (1360, True, False), (320, False, True)])
def test_keyboard_targets_filters_and_real_zeroes(auth_server, browser, tmp_path, width, js, wide):
    fixture(auth_server)
    ctx, page, unexpected = admin_page(auth_server, browser, width, js)

    def jump(anchor, following):
        link = page.locator(f'a[href="#{anchor}"]').first
        link.focus()
        page.keyboard.press('Enter')
        target = page.locator('#' + anchor)
        page.wait_for_function('id => document.activeElement.id === id', arg=anchor, timeout=3000)
        assert target.locator('h2').first.evaluate("""el => {
            const r = el.getBoundingClientRect();
            const top = document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
            return top === el || el.contains(top);
        }""")
        assert target.evaluate("el => el.matches('section') && !!el.querySelector('h2')")
        page.keyboard.press('Tab')
        page.wait_for_function('sel => document.activeElement.matches(sel)', arg=following, timeout=3000)
        assert page.locator(following).first.evaluate("""el => {
            const r = el.getBoundingClientRect();
            const top = document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
            return top === el || el.contains(top);
        }""")
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")

    try:
        jump('v936-new-pick', '.v928-admin-form select[name=match_id]')
        risk = page.locator('select[name=risk_level]')
        assert risk.input_value() == ''
        page.screenshot(path=str(tmp_path/'initial-risk.png'))
        risk.select_option('MEDIO')
        assert risk.input_value() == 'MEDIO'
        page.screenshot(path=str(tmp_path/'new-pick.png'))
        record(auth_server, 'owned-one', risk='BAJO')
        record(auth_server, 'owned-two', state='draft')
        page.goto(auth_server[2] + '/admin/picks', wait_until='domcontentloaded')
        if wide:
            # Wider fallback fonts used to create two nested scrollports.
            # Only the test harness injects CSS. Page JavaScript remains off.
            page.evaluate("""() => {
                const style = document.createElement('style');
                style.textContent = 'body.ns-admin .v933-admin-picks * {font-family:monospace !important}';
                document.head.appendChild(style);
            }""")
        jump('v936-picks-table', '[data-admin-list-search]' if js else 'button[value=archive]')
        if not js:
            assert page.locator('button[value=archive]').first.evaluate("""el => {
                const shell = el.closest('.v933-table-shell').getBoundingClientRect();
                const r = el.getBoundingClientRect();
                return r.left >= shell.left && r.right <= shell.right
                    && r.top >= 0 && r.bottom <= window.innerHeight;
            }""")
            page.screenshot(path=str(tmp_path/'focused-archive.png'))
        assert risk.input_value() == ''
        rows = page.locator('[data-admin-filter-item]')
        assert rows.count() == 2
        item = page.locator('[data-filter-value=published]')
        assert item.locator('[data-admin-price-note]').inner_text() == 'Sin hora original de cuota verificada.'
        amounts = item.locator('td').nth(3).locator('strong').all_inner_texts()
        assert float(amounts[0]) == float(amounts[1]) == 0 and amounts[2] == 'BAJO'
        assert 'Sin dato' in page.locator('[data-filter-value=draft]').inner_text()
        controls = page.locator('[data-admin-filter-controls]')
        assert controls.is_visible() is js
        if js:
            search = controls.locator('input')
            controls.locator('select').select_option('published')
            assert item.is_visible() and not page.locator('[data-filter-value=draft]').is_visible()
            search.fill('unión')
            assert item.is_visible()
            search.fill('zzzz')
            assert not item.is_visible()
            controls.locator('button').press('Enter')
            assert page.locator('[data-admin-filter-item]:visible').count() == 2
        page.screenshot(path=str(tmp_path/'review.png'))
        rate = page.locator('.v933-admin-picks .v933-kpi strong').last
        rate.evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")
        assert rate.inner_text() == 'Sin resultados cerrados'
        assert rate.evaluate('el => el.scrollWidth <= el.clientWidth + 1')
        page.screenshot(path=str(tmp_path/'indicators.png'))
        assert not unexpected
    finally:
        ctx.close()

def test_invalid_price_is_not_zero_and_review_does_not_make_a_missing_market(auth_server):
    a, db, *_ = auth_server
    fixture(auth_server)
    record(auth_server, 'owned-missing')
    c = login(auth_server)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE picks SET odds=0 WHERE id='owned-missing'")
    body = get_screen(c)
    assert 'Falta una cuota válida.' in body
    assert 'Cuota media</span><strong>Sin dato</strong>' in body
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE picks SET market='', pick_type='', odds=2 WHERE id='owned-missing'")
    body = get_screen(c)
    assert 'Falta mercado o selección.' in body
    assert 'Cuota confirmada al revisar' not in body
