"""Replay real browser steps against a disposable site, without running the target."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
from threading import Thread
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from qa_app.main import create_app
from qa_app.schema import Locator


STABILIZE = "/api/locators/stabilize"
browser_required = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    with TestClient(create_app(tmp_path), base_url="http://localhost") as http:
        yield http


@pytest.fixture
def stand(client):
    browser = os.getenv("QA_BROWSER") or ("msedge" if os.name == "nt" else "chromium")
    client.put("/api/settings/browsers", json={
        "browser": browser, "locator_timeout_s": 1, "action_timeout_s": 2, "precondition_timeout_s": 3,
    }).raise_for_status()
    visits = []
    pages = {
        "/entry": '<a id="start" href="/login">Войти</a>',
        "/login": """
            <input id="user">
            <button id="submit" onclick="if(document.querySelector('#user').value==='qa-user') location='/catalog'">
                Продолжить
            </button>""",
        "/catalog": """
            <button id="order" data-testid="buy" onclick="location='/target'">Купить</button>
            <article id="bag"><button onclick="location='/bag'">Открыть</button></article>
            <article id="bike"><button onclick="location='/bike'">Открыть</button></article>""",
        "/products": "".join(
            f'<article><h2>Товар {i}</h2><span class="price">{i} ₽</span></article>' for i in range(6)
        ),
        "/popup": '<a href="/catalog" target="_blank">Каталог</a>',
        "/missing": '<button id="error">Купить</button>',
    }

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/favicon.ico":
                visits.append(self.path)
            body = pages.get(self.path, "Конец").encode()
            self.send_response(404 if self.path == "/missing" else 200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        thread = Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{site.server_port}", visits
        finally:
            site.shutdown()
            thread.join()


def click(selector, title):
    return {"action": "click", "title": title, "locator": {"by": "css", "value": selector}}


@browser_required
@pytest.mark.parametrize(("selector", "matches"), [("#old", 0), ("#order", 1)])
def test_replay_uses_conditions_and_current_variable_and_stops_before_target(client, stand, selector, matches):
    url, visits = stand

    def save(name, steps, **fields):
        return client.post("/api/cases", json={
            "name": name, "url": url, "steps": steps, **fields,
        }).raise_for_status().json()

    save("Открыть вход", [{"action": "goto", "title": "Начало", "value": url + "/entry"}],
         role="precondition", scope="all")
    login = save("Перейти к форме", [click("#start", "Войти")], role="precondition")
    cleanup = save("Выйти", [{"action": "goto", "title": "Выход", "value": url + "/cleanup"}],
                   role="postcondition")
    key = client.post("/api/variables", json={"name": "Логин", "value": "old"}).raise_for_status().json()["id"]
    saved = save("Заказ", [
        {"action": "fill", "title": "Логин", "locator": {"by": "css", "value": "#user"}, "variable_id": key},
        click("#submit", "Продолжить"),
        click(selector, "Нажать «Купить»"),
        {"action": "goto", "title": "Далее", "value": url + "/next"},
    ], preconditions=[login["id"]], postconditions=[cleanup["id"]])
    client.put("/api/variables/" + key, json={"name": "Логин", "value": "qa-user"}).raise_for_status()
    scenario = {k: v for k, v in saved.items() if k != "id"}
    response = client.post(STABILIZE, json={"scenario": scenario, "step_index": 2}).raise_for_status()
    result = response.json()
    assert result["originalMatches"] == matches
    assert all(option["matches"] == 1 and option["reason"] for option in result["options"])
    assert any(option["locator"]["by"] == "test_id" and option["locator"]["value"] == "buy"
               for option in result["options"])
    assert "qa-user" not in response.text
    assert visits == ["/entry", "/login", "/catalog"]
    assert client.get("/api/cases/" + saved["id"]).raise_for_status().json() == saved
    assert client.get("/api/runs").raise_for_status().json() == []


@browser_required
def test_ambiguous_first_step_returns_distinct_scopes_without_clicking(client, stand):
    url, visits = stand
    step = {"action": "click", "title": "Открыть", "locator": {"by": "role", "value": "button", "name": "Открыть"}}
    scenario = {"name": "Товары", "url": url + "/catalog", "steps": [step]}
    result = client.post(STABILIZE, json={"scenario": scenario, "step_index": 0}).raise_for_status().json()
    assert result["originalMatches"] == 2
    assert {option["locator"]["within"]["value"] for option in result["options"]} == {"#bag", "#bike"}
    assert all(option["matches"] == 1 for option in result["options"])
    assert visits == ["/catalog"]


@browser_required
def test_prefix_failure_identifies_step_instead_of_suggesting_a_locator(client, stand):
    url, visits = stand
    scenario = {"name": "Вход", "url": url, "steps": [
        {"action": "goto", "title": "Начало", "value": url + "/entry"},
        click("#missing", "Пропавшая кнопка"),
        click("#start", "Войти"),
    ]}
    response = client.post(STABILIZE, json={"scenario": scenario, "step_index": 2})
    assert response.status_code == 422
    assert re.search(r"\b2\b", response.json()["detail"])
    assert "options" not in response.json()
    assert visits == ["/entry"]


@browser_required
def test_six_prices_are_scoped_by_product_without_matching_the_expected_price(client, stand):
    url, visits = stand
    step = {"action": "has_text", "title": "Проверить цену", "value": "2 ₽",
            "locator": {"by": "css", "value": ".price"}}
    scenario = {"name": "Цена", "url": url + "/products", "steps": [step]}
    result = client.post(STABILIZE, json={"scenario": scenario, "step_index": 0}).raise_for_status().json()
    assert result["originalMatches"] == 6
    options = [option["locator"] for option in result["options"]]
    assert len(options) == 6
    assert {item["within"]["has"]["value"] for item in options} == {f"Товар {i}" for i in range(6)}
    assert all(item["value"] == ".price" for item in options)
    assert visits == ["/products"]


@browser_required
def test_popup_replays_into_the_new_tab_and_preserves_scope(client, stand):
    url, visits = stand
    step = click("#gone", "Нажать «Открыть»")
    step["locator"]["within"] = {"by": "css", "value": "#bike"}
    scenario = {"name": "Открыть", "url": url + "/popup", "steps": [
        click("a", "Каталог"), {"action": "switch_to_popup", "title": "Вкладка"}, step]}
    result = client.post(STABILIZE, json={"scenario": scenario, "step_index": 2}).raise_for_status().json()
    assert result["options"]
    assert all(option["locator"]["within"]["value"] == "#bike" for option in result["options"])
    assert visits == ["/popup", "/catalog"]


@browser_required
def test_matching_control_on_error_page_must_not_be_offered(client, stand):
    url, _ = stand
    scenario = {"name": "Каталог", "url": url + "/missing", "steps": [click("#error", "Купить")]}
    result = client.post(STABILIZE, json={"scenario": scenario, "step_index": 0})
    assert result.status_code == 422
    assert "404" in result.json()["detail"]


@browser_required
def test_ai_receives_only_selector_and_intent_and_verifies_after_replay(client, stand):
    url, visits = stand
    scenario = {"name": "Заказ", "url": url + "/login", "steps": [
        {"action": "fill", "title": "Имя", "value": "qa-user", "locator": {"by": "css", "value": "#user"}},
        click("#submit", "Продолжить"), click("#old", "Купить")]}
    with patch("qa_app.ollama.models", return_value=["local-test"]):
        client.put("/api/ollama/model", json={"model": "local-test"}).raise_for_status()
    with patch("qa_app.ollama.propose", return_value=Locator(by="test_id", value="buy")) as propose:
        response = client.post("/api/ollama/suggest", json={
            "url": scenario["url"], "locator": scenario["steps"][-1]["locator"], "description": "Купить",
            "replay": {"scenario": scenario, "step_index": 2},
        }).raise_for_status().json()
    assert response["verification"]["visible"] and response["verification"]["matches"] == 1
    prompt = propose.call_args.args[1].model_dump()
    assert "replay" not in prompt and "qa-user" not in str(prompt)
    assert visits == ["/login", "/catalog"]


@pytest.mark.parametrize("index", [-1, 0, 1])
def test_rejects_missing_steps_and_steps_without_a_locator(client, index):
    url = "http://localhost/demo"
    scenario = {"name": "Начало", "url": url, "steps": [{"action": "goto", "title": "Открыть", "value": url}]}
    response = client.post(STABILIZE, json={"scenario": scenario, "step_index": index})
    assert response.status_code == 422
