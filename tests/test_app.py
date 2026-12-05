from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from qa_app.main import create_app
from qa_app.recording import parse_recording
from qa_app import ollama
from qa_app.schema import Locator, Scenario, Suggestion

DEMO = "http://127.0.0.1:8765/demo"
SOURCE = """
from playwright.sync_api import Page, expect

def test_example(page: Page) -> None:
    page.goto("http://127.0.0.1:8765/demo")
    page.get_by_role("button", name="Включить проверку").click()
    expect(page.get_by_role("status")).to_have_text("Проверка включена")
"""


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as http:
        yield http


def test_imports_codegen_without_running_python():
    scenario = parse_recording(SOURCE, DEMO, "Проверка")
    assert [s.action for s in scenario.steps] == ["goto", "click", "has_text"]
    assert scenario.steps[1].locator.name == "Включить проверку"
    with pytest.raises(ValueError, match="Строка"):
        parse_recording(SOURCE + "    __import__('os').system('never')\n", DEMO, "Проверка")
    result = parse_recording(SOURCE + "    page.get_by_label('Пароль').fill('secret')\n", DEMO, "Проверка")
    assert result.steps[-1].value is None and result.steps[-1].secret == "QA_PASSWORD"
    assert "secret" not in result.model_dump_json().replace('"secret"', "")


def test_refuses_cross_origin_jump_and_invalid_step():
    data = {"name":"demo", "url":DEMO, "steps":[
        {"title":"Открыть", "action":"goto", "value":"https://example.invalid"}
    ]}
    with pytest.raises(ValueError, match="стенда"):
        Scenario.model_validate(data)


def test_persists_test_and_keeps_preconditions_separate(client):
    test = parse_recording(SOURCE, DEMO, "Тест").model_dump()
    before = {**test, "name":"Вход", "role":"precondition"}
    condition = client.post("/api/cases", json=before).json()["id"]
    saved = client.post("/api/cases", json={**test,"precondition":condition})
    assert saved.status_code == 201
    assert {case["role"] for case in client.get("/api/cases").json()} == {"test","precondition"}
    assert client.delete("/api/cases/"+condition).status_code == 422
    assert client.post("/api/runs", json={"tests":[condition]}).status_code == 422
    assert client.get("/api/runs/"+("a"*32)+"/report").status_code == 404


def test_local_api_blocks_cross_site_writes(client):
    bad = client.post("/api/demo-case", headers={"Origin":"https://example.invalid"}, json={})
    assert bad.status_code == 403
    assert not client.get("/api/cases").json()
    assert client.post("/api/demo-case", json={}).status_code == 201


def test_model_requires_explicit_installed_selection(client):
    data = {"url":DEMO, "locator":{"by":"role","value":"button"}, "description":"Включение"}
    assert client.post("/api/ollama/suggest", json=data).status_code == 409
    with patch.object(ollama,"models",return_value=["local-test"]):
        assert client.put("/api/ollama/model", json={"model":"nonexistent"}).status_code == 422
        assert client.put("/api/ollama/model", json={"model":"local-test"}).status_code == 200
        assert client.get("/api/ollama/models").json()["selected"] == "local-test"
    with patch.object(ollama,"propose",return_value=Locator(by="role",value="button",name="Включить проверку")), \
         patch("qa_app.main.verify_locator",return_value={"matches":1,"visible":True}):
        suggested = client.post("/api/ollama/suggest", json=data).json()
    assert suggested["verification"]["matches"] == 1
    assert client.get("/api/cases").json() == []


def test_ollama_contract_uses_fixed_local_endpoint():
    with patch.object(ollama,"models",return_value=["local-test"]), patch("qa_app.ollama.httpx.Client") as mock:
        reply = mock.return_value.__enter__.return_value.post.return_value
        reply.json.return_value = {"choices":[{"message":{"content":'{"by":"test_id","value":"start","exact":true}'}}]}
        result = ollama.propose("local-test", Suggestion.model_validate(
            {"url":DEMO,"locator":{"by":"role","value":"button"},"description":"Запуск"}))
    assert result.value == "start"
    assert mock.call_args.kwargs["base_url"] == "http://127.0.0.1:11434"
    assert mock.return_value.__enter__.return_value.post.call_args.args[0] == "/v1/chat/completions"
