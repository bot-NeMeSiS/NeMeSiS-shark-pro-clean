"""Owned read scope and pure provider-card rendering; original supervisor only.

No production data, provider calls, generated picks or changed admission rules.
The App contracts use the existing protected auth_server fixture. Browser contracts
render the actual Jinja component with canonical CSS, not an authenticated App UI.
"""
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from test_v1000_auth_layout_browser import auth_server
from test_app_navigation_browser import browser

ROOT = Path(__file__).resolve().parents[1]


def match(a, number=1, *, quoted=False, quote_source="The Odds API", age_minutes=0, partial=False):
    now = datetime.now(a.TZ).replace(microsecond=0)
    start = (now + timedelta(days=2)).replace(hour=14, minute=0, second=0) + timedelta(seconds=number)
    observed = (now - timedelta(minutes=age_minutes)).isoformat()
    native = str(980000000 + number)
    home, away = str(100000 + number), str(200000 + number)
    raw = {"fixture": {"id": int(native), "date": start.isoformat(), "status": {"short": "NS"}},
           "league": {"id": 1, "season": start.year, "name": "Liga propia QA", "country": "Spain"},
           "teams": {"home": {"id": int(home), "name": "Local propio " + str(number)},
                     "away": {"id": int(away), "name": "Visitante propio " + str(number)}}}
    quote = {"home": 2.1, "source": quote_source, "bookmaker": "Casa propia QA", "last_update": observed}
    if not partial:
        quote.update(draw=3.2, away=4.0)
    return {"id": "af-" + native, "external_id": native, "sport_key": "soccer",
            "home_team": raw["teams"]["home"]["name"], "away_team": raw["teams"]["away"]["name"],
            "home_team_id": home, "away_team_id": away, "competition_id": "1", "season": str(start.year),
            "competition_key": "owned-scope", "competition_name": "Liga propia QA",
            "match_date": start.date().isoformat(), "kickoff_iso": start.isoformat(),
            "kickoff_time": start.strftime("%H:%M"), "status": "NS", "source": "api_football",
            "raw_json": json.dumps(raw), "updated_at": now.isoformat(), "last_synced_at": now.isoformat(),
            "bookmaker": "Casa propia QA" if quoted else "", "odds_source": quote_source if quoted else "",
            "odds_h2h_json": json.dumps(quote) if quoted else "", "odds_updated_at": observed if quoted else ""}


def fill_owned_database(a, database, rows):
    with sqlite3.connect(database) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(matches)")}
        names = [name for name in rows[0] if name in columns]
        conn.execute("DELETE FROM picks")
        conn.execute("DELETE FROM matches")
        conn.executemany("INSERT INTO matches (" + ",".join(names) + ") VALUES (" +
                         ",".join("?" for _ in names) + ")", [tuple(row[k] for k in names) for row in rows])


def test_read_scope_excludes_801st_quote_without_claiming_global_absence(auth_server):
    a, database, *_ = auth_server
    rows = [match(a, i, quoted=i == 801) for i in range(1, 802)]
    fill_owned_database(a, database, rows)
    summary = a._build_public_home_sports_summary()
    ready, cards = a.client_pick_readiness(summary)
    assert summary["raw_matches_count"] == 800
    assert rows[-1]["id"] not in {r["id"] for r in summary["valid_upcoming_matches"]}
    assert ready["state"] == "waiting_for_odds" and ready["upcoming_count"] == 800
    assert ready["fresh_odds_match_count"] == ready["complete_market_count"] == 0
    assert "de esta consulta" in ready["message"]
    assert len(cards) == 6 and ready["no_provider_call"] is True
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT odds_h2h_json FROM matches WHERE id=?", (rows[-1]["id"],)).fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 0


def test_included_quote_is_reported_without_publishing_a_pick(auth_server):
    a, database, *_ = auth_server
    rows = [match(a, i, quoted=i == 1) for i in range(1, 802)]
    fill_owned_database(a, database, rows)
    summary = a._build_public_home_sports_summary()
    ready, _ = a.client_pick_readiness(summary)
    assert summary["raw_matches_count"] == 800
    assert ready["state"] == "waiting_for_review"
    assert ready["fresh_odds_match_count"] == ready["complete_market_count"] == 1
    assert "en esta vista" in ready["message"]
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 0


def test_seventh_quote_counts_even_with_six_observation_cards(auth_server):
    a, *_ = auth_server
    rows = [match(a, i, quoted=i == 7) for i in range(1, 8)]
    before = deepcopy(rows)
    ready, cards = a.client_pick_readiness({"valid_upcoming_matches": rows})
    assert ready["upcoming_count"] == 7 and len(cards) == 6
    assert ready["state"] == "waiting_for_review" and ready["complete_market_count"] == 1
    assert rows == before and not any("selection" in card for card in cards)


@pytest.mark.parametrize("options,fresh", [({"partial": True}, 1), ({"age_minutes": 2880}, 0),
                                          ({"quote_source": "Unknown owned source"}, 1)])
def test_partial_stale_and_unknown_quotes_keep_existing_veto(auth_server, options, fresh):
    a, *_ = auth_server
    row = match(a, quoted=True, **options)
    ready, cards = a.client_pick_readiness({"valid_upcoming_matches": [row]})
    assert ready["state"] == "waiting_for_odds" and ready["complete_market_count"] == 0
    assert ready["fresh_odds_match_count"] == fresh
    assert "de esta consulta" in ready["message"]
    assert a.v565_recommendation_for_match(row)["can_publish"] is False
    if options.get("quote_source"):
        assert a.v565_recommendation_for_match(row)["market_forecast"]["state"] == "UNVERIFIED_SOURCE"
    assert not {"selection", "odds", "confidence", "stake"} & cards[0].keys()


def test_membership_locked_retains_neutral_message(auth_server):
    a, *_ = auth_server
    ready, _ = a.client_pick_readiness({"valid_upcoming_matches": [match(a, quoted=True)]}, locked_count=1)
    assert ready["state"] == "membership_locked"
    assert ready["message"] == "Puedes seguir el calendario y los resultados deportivos disponibles."


def test_zero_and_active_readiness_are_scoped_without_changing_states(auth_server):
    a, *_ = auth_server
    empty, _ = a.client_pick_readiness({})
    active, _ = a.client_pick_readiness({}, active_count=2)
    assert empty["state"] == "waiting_for_matches" and "En esta consulta" in empty["message"]
    assert active["state"] == "available" and active["active_count"] == 2
    assert "En esta vista" in active["message"]


@pytest.mark.parametrize("membership", ["FREE", "ELITE"])
def test_actual_empty_picks_scopes_counts_for_existing_roles(auth_server, membership):
    a, database, _origin, users, password, *_ = auth_server
    fill_owned_database(a, database, [match(a, 1)])
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE users SET role=?,membership=? WHERE id=?",
                     (membership, membership, users["client"]["id"]))
    client = a.app.test_client()
    first = client.get("/cliente-login?next=/picks", base_url="http://127.0.0.1")
    token = re.search(r'name="csrf_token" value="([^"]+)"', first.get_data(as_text=True)).group(1)
    signed_in = client.post("/cliente-login?next=/picks", base_url="http://127.0.0.1", data={
        "csrf_token": token, "login": users["client"]["email"], "password": password})
    assert signed_in.status_code == 302
    response = client.get("/picks", base_url="http://127.0.0.1")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "No hay pronósticos SHARK disponibles en esta vista" in html
    assert 'data-picks-read-scope' in html and "no abarcan toda la agenda ni todas las casas" in html
    assert "En esta consulta" in html
    assert 'data-api-football-prediction' not in html
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 0


def test_partial_market_and_visible_provider_forecast_are_distinguished(auth_server, monkeypatch):
    a, database, _origin, users, password, *_ = auth_server
    fill_owned_database(a, database, [match(a, 1, quoted=True, partial=True)])
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE users SET role='ELITE',membership='ELITE' WHERE id=?", (users["client"]["id"],))
    # The paid page now reads the composed service; this presentation canary
    # still supplies a forecast with no quote, never a fabricated eligible leg.
    import engines.client_combi_store as service
    value=forecast()
    monkeypatch.setattr(service, "read_provider_service", lambda *args, **kwargs: {
        'provider_predictions':[value], 'provider_capabilities':{'can_build':True},
        'provider_opportunities':[{'forecast':value,'quotes':[],
            'match_url':'/match/'+value['match_id']}], 'provider_proposals':[],
        'provider_read_state':'OBSERVED','as_of':value['received_at']})
    client = a.app.test_client()
    first = client.get("/cliente-login?next=/picks", base_url="http://127.0.0.1")
    token = re.search(r'name="csrf_token" value="([^"]+)"', first.get_data(as_text=True)).group(1)
    logged_in = client.post("/cliente-login?next=/picks", base_url="http://127.0.0.1", data={
        "csrf_token": token, "login": users["client"]["email"], "password": password})
    assert logged_in.status_code == 302
    response = client.get("/picks", base_url="http://127.0.0.1")
    html = response.get_data(as_text=True)
    assert response.status_code == 200 and 'data-pick-readiness="waiting_for_odds"' in html
    assert "Sin las tres cuotas no se calculan los porcentajes implícitos del mercado ni se publica una selección SHARK" in html
    assert "No se mostrarán porcentajes" not in html
    assert 'data-api-football-prediction' in html and "45%" in html and "10%" in html
    assert "Doble oportunidad: 1X" in html and "Consejo original de API-Football (sin traducir)" in html
    assert "Con registro de cuota reciente" in html and "El mercado se valida aparte" in html
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 0

def forecast(**changes):
    return {"match_id": "af-owned-forecast", "home": "Local propio QA", "away": "Visitante propio QA",
            "market": "DOUBLE_CHANCE", "selection": "1X", "received_at": "2026-12-02T22:01:00+00:00",
            "percent": {"home": "45%", "draw": "45%", "away": "10%"},
            "advice": "Combo Double chance: Local propio QA or draw and -3.5 goals", **changes}


def render_forecast(data):
    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape())
    env.filters["madrid_datetime_label"] = lambda value: "02/12/2026 23:01 Madrid"
    return env.get_template("components/api_football_prediction.html").render(provider_predictions=data)


def test_provider_component_keeps_original_values_market_and_clock():
    row = forecast()
    original = deepcopy(row)
    html = render_forecast([row])
    assert 'class="ns-match-odds"' in html and html.count("<dt>") == html.count("<dd>") == 3
    assert all(value in html for value in ("1 · Local", "X · Empate", "2 · Visitante", "45%", "10%"))
    assert "Doble oportunidad: 1X" in html and "Ganador estimado" not in html
    assert "Consejo original de API-Football (sin traducir)" in html and row["advice"] in html
    assert "Hora de generación no facilitada" in html and "23:01 Madrid" in html
    assert "no es una probabilidad calibrada de SHARK ni un pronóstico editorial aprobado" in html
    assert row == original and "can_publish" not in row


def test_provider_component_preserves_zero_unknown_and_escaping():
    html = render_forecast([forecast(percent={"home": "0%", "draw": None, "away": "100%"},
                                     advice='<script>owned()</script> & original')])
    assert "0%" in html and "No disponible" in html and "100%" in html
    assert "<script>owned" not in html and "&lt;script&gt;owned()&lt;/script&gt; &amp; original" in html
    assert render_forecast([]).strip() == ""
    assert "data-provider-original-advice" not in render_forecast([forecast(advice=None)])


@pytest.mark.parametrize("width", [320, 360, 390, 768, 1440])
@pytest.mark.parametrize("javascript", [True, False])
def test_provider_component_layout_keyboard_and_original_advice(browser, tmp_path, width, javascript):
    # Pure Jinja+canonical CSS contract, not production or an authenticated App journey.
    css = (ROOT / "static/product-system.css").read_text(encoding="utf-8")
    html = ("<!doctype html><html lang='es'><meta name='viewport' content='width=device-width'>"
            "<style>" + css + "</style><body class='ns-app' data-ns-design='core'>"
            "<main style='max-width:1100px;margin:auto;padding:12px'>"
            "<p>SIMULATED_QA · datos propios</p>" + render_forecast([forecast()]) + "</main></body></html>")
    context = browser.new_context(viewport={"width": width, "height": 900}, java_script_enabled=javascript,
                                  reduced_motion="reduce", locale="es-ES")
    page = context.new_page()
    context.route("**/*", lambda route: route.abort())
    try:
        page.set_content(html)
        cards = page.locator("[data-api-football-prediction] dl > div")
        assert cards.count() == 3
        boxes = [cards.nth(i).bounding_box() for i in range(3)]
        assert all(box and box["width"] > 55 for box in boxes)
        assert max(box["y"] for box in boxes) - min(box["y"] for box in boxes) <= 1
        assert boxes[0]["x"] < boxes[1]["x"] < boxes[2]["x"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
        summary = page.locator("[data-provider-original-advice] summary")
        summary.focus()
        assert summary.evaluate("el=>el===document.activeElement")
        page.keyboard.press("Enter")
        assert page.locator("[data-provider-original-advice]").get_attribute("open") is not None
        assert page.get_by_text(forecast()["advice"], exact=True).is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
        page.screenshot(path=str(tmp_path / f"forecast-{width}-{'js' if javascript else 'nojs'}.png"), full_page=True)
    finally:
        context.close()
