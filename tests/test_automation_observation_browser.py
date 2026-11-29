"""Full server-rendered Admin table in isolated Chromium; static local assets only."""
import mimetypes
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest
from test_automation_observation_scope import admin_markup, summary_for, STAMP

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def observation_browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        launched = p.chromium.launch(headless=True, executable_path=os.getenv("NEMESIS_QA_CHROMIUM") or p.chromium.executable_path)
        yield launched
        launched.close()


@pytest.mark.parametrize("width", [320, 360, 390, 768, 1440])
def test_recorded_failure_is_readable_without_scripts_and_keyboard_scrolls(observation_browser, app_module, monkeypatch, tmp_path, width):
    summary = summary_for(app_module, {"time": STAMP, "result": {"status": "FAIL"}})
    markup = admin_markup(app_module, monkeypatch, summary)
    markup = re.sub(r"<script\b[^>]*>.*?</script>", "", markup, flags=re.S | re.I)
    context = observation_browser.new_context(viewport={"width": width, "height": 900}, reduced_motion="reduce", locale="es-ES")
    page = context.new_page()
    page.set_default_timeout(7000)
    provider_requests = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "nemesis-qa.invalid":
            provider_requests.append(url.netloc)
            route.abort()
            return
        if url.path == "/admin/automation-center":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=markup)
            return
        if url.path.startswith("/static/"):
            asset = (ROOT / url.path.lstrip("/")).resolve()
            if asset.is_relative_to(ROOT / "static") and asset.is_file():
                route.fulfill(status=200, content_type=mimetypes.guess_type(str(asset))[0] or "application/octet-stream", body=asset.read_bytes())
                return
        route.fulfill(status=404, body="")

    page.route("**/*", serve)
    try:
        page.goto("https://nemesis-qa.invalid/admin/automation-center", wait_until="networkidle")
        heading = page.get_by_role("heading", name="Tareas recurrentes reales", exact=True)
        section = heading.locator("xpath=../../..")
        table = section.locator("table")
        assert table.get_by_text("FAIL", exact=True).is_visible()
        assert table.get_by_text("No acreditada aquí", exact=True).is_visible()
        assert table.get_by_text("Requisitos presentes", exact=True).is_visible()
        assert table.get_by_text("Última observación Telegram", exact=True).is_visible()
        assert table.locator("tbody tr").count() == 1
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
        shell = table.locator("..")
        overflow = shell.evaluate("e => e.scrollWidth > e.clientWidth + 1")
        if overflow:
            found = False
            for _ in range(100):
                page.keyboard.press("Tab")
                if shell.evaluate("e => document.activeElement === e"):
                    found = True
                    break
            assert found, "The scrollable observations must be reachable with Tab"
            before = shell.evaluate("e => e.scrollLeft")
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(200)
            assert shell.evaluate("e => e.scrollLeft") > before
        assert not provider_requests, "No non-local browser request is permitted"
        if width == 390:
            page.screenshot(path=str(tmp_path / "admin-telegram-observation-390.png"), full_page=True)
    finally:
        context.close()
