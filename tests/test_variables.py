from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from qa_app.main import create_app
from qa_app.passwords import PasswordError, unseal, unseal_variable
from qa_app.schema import RunRequest, Scenario
from qa_app.store import Store


URL = "http://localhost/demo"
FIELD = {"action": "fill", "title": "Заполнить поле", "locator": {"by": "css", "value": "#field"}}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    with TestClient(create_app(tmp_path), base_url="http://localhost") as http:
        yield http


def test_variable_metadata_and_encryption_are_project_scoped(client, tmp_path):
    value = "  Только для проверки 123  "
    response = client.post("/api/variables", json={"name": "  Пароль стенда  ", "value": value})
    assert response.status_code == 201
    key = response.json()["id"]
    assert UUID(key).hex == key
    metadata = {"id": key, "name": "Пароль стенда", "usage_count": 0}
    assert response.json() == metadata
    assert client.get("/api/variables").json() == [metadata]
    duplicate = client.post("/api/variables", json={"name": "ПАРОЛЬ Стенда", "value": value})
    assert duplicate.status_code == 409 and value.strip() not in duplicate.text
    other = client.post("/api/variables", json={"name": "Логин", "value": "user"}).json()["id"]
    path = "/api/variables/" + key
    assert client.put(path, json={"name": "логин", "value": "changed"}).status_code == 409
    assert client.put(path, json={"name": "Код"}).json() == dict(metadata, name="Код")

    store = Store(tmp_path / "index.sqlite3")
    with store.connect() as db:
        token, = db.execute("SELECT token FROM variables WHERE id=?", (key,)).fetchone()
    assert value.strip().encode() not in store.path.read_bytes()
    assert unseal_variable(token, tmp_path, key) == value
    for project, variable in [(tmp_path / "other", key), (tmp_path, other)]:
        with pytest.raises(PasswordError):
            unseal_variable(token, project, variable)
    project = client.post("/api/projects", json={"name": "Второй проект"}).json()
    headers = {"x-qa-project": project["id"]}
    assert client.get("/api/variables", headers=headers).json() == []
    assert client.put(path, headers=headers, json={"name": "Код"}).status_code == 404
    assert client.delete(path, headers=headers).status_code == 404
    case = {"name": "Тест", "url": URL, "steps": [dict(FIELD, variable_id=key)]}
    assert client.post("/api/cases", headers=headers, json=case).status_code == 422
    assert client.post("/api/variables", headers=headers, json={"name": "Код", "value": value}).status_code == 201


def test_variable_references_are_exclusive_and_count_scenarios(client):
    for invalid in ({"name": "  ", "value": "payload"}, {"name": "Я" * 65, "value": "payload"},
                    {"name": "Имя"}, {"name": "Имя", "value": ""}, {"name": "Имя", "value": "payload" * 300}):
        response = client.post("/api/variables", json=invalid)
        assert response.status_code == 422 and "payload" not in response.text
    key = client.post("/api/variables", json={"name": "Код", "value": "test"}).json()["id"]
    path = "/api/variables/" + key
    assert client.put(path, json={"name": "Код", "value": None}).status_code == 422
    step = dict(FIELD, variable_id=key)
    case = {"name": "Тест", "url": URL, "steps": [step, step]}
    for extra in ({"value": ""}, {"secret": "PASSWORD"}, {"password_token": "a" * 40},
                  {"action": "click"}, {"variable_id": "a" * 32}, {"variable_id": "invalid"}):
        assert client.post("/api/cases", json=dict(case, steps=[dict(step, **extra)])).status_code == 422
    saved = client.post("/api/cases", json=case).raise_for_status().json()
    assert client.get("/api/variables").json()[0]["usage_count"] == 1
    assert client.delete(path).status_code == 409
    edit = "/api/cases/" + saved["id"]
    assert client.put(edit, json=dict(case, steps=[dict(step, variable_id="b" * 32)])).status_code == 422
    assert client.get(edit).json() == saved
    updated = client.put(edit, json=dict(case, steps=[dict(FIELD, value="Обычный текст")])).json()
    assert "variable_id" not in updated["steps"][0]
    assert client.get("/api/variables").json()[0]["usage_count"] == 0
    assert client.delete(path).json() == {"deleted": True}
    assert client.delete(path).status_code == 404
    assert client.get("/api/variables").json() == []


def test_runs_and_recorder_resolve_only_referenced_steps_and_conditions(client, tmp_path, monkeypatch):
    def create(name, **fields):
        return client.post("/api/cases", json={"name": name, "url": URL, **fields}).raise_for_status().json()["id"]

    key = client.post("/api/variables", json={"name": "Пользователь", "value": "original"}).json()["id"]
    other = client.post("/api/variables", json={"name": "Прочее", "value": "unused"}).json()["id"]
    bound = dict(FIELD, variable_id=key)
    login = "https://login.example"
    before = create("Вход", role="precondition", scope="all", steps=[dict(bound, input_origin=login)])
    after = create("Выход", role="postcondition", steps=[bound])
    create("Не выбрано", role="precondition", steps=[dict(FIELD, variable_id=other)])
    case = create("Тест", steps=[bound, dict(FIELD, value="original")], postconditions=[after])
    store = Store(tmp_path / "index.sqlite3")
    with store.connect() as db:
        db.execute("UPDATE variables SET token='invalid' WHERE id=?", (other,))
    original = store.case(before)
    setup = store.resolve_variables(original)
    assert original.steps[0].variable_id == key and not original.steps[0].password_token
    assert unseal(setup.steps[0].password_token, tmp_path, URL, login) == "original"

    value = "updated-and-protected"
    result = client.put("/api/variables/" + key, json={"name": "Логин", "value": value})
    assert result.json() == {"id": key, "name": "Логин", "usage_count": 3}
    with patch("qa_app.main.execute", return_value=[]) as execute:
        response = client.post("/api/runs", json={"tests": [case]}).raise_for_status()
    (_, test, [pre], [post]), = execute.call_args.args[1]
    for scenario, form in [(test, URL), (pre, login), (post, URL)]:
        step = scenario.steps[0]
        assert step.variable_id is None and step.value is None
        assert unseal(step.password_token, tmp_path, URL, form) == value
    with pytest.raises(PasswordError):
        unseal(pre.steps[0].password_token, tmp_path, URL, URL)
    assert test.steps[1].value == "original" and test.steps[1].password_token is None
    assert store.case(before) == original
    assert store.case(case).steps[0].variable_id == key and store.case(after).steps[0].variable_id == key
    assert value.encode() not in store.path.read_bytes()
    assert value not in response.text
    for path in ("/api/cases", "/api/variables", "/api/conditions", "/api/case-page", "/api/runs"):
        body = client.get(path).raise_for_status().text
        assert value not in body and test.steps[0].password_token not in body

    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "other-profile"))
    with patch("qa_app.main.execute") as execute:
        response = client.post("/api/runs", json={"tests": [case]})
        assert response.status_code == 503 and value not in response.text
        execute.assert_not_called()


def test_run_reads_variables_from_one_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    store = Store(tmp_path / "index.sqlite3")
    with store.connect() as db:
        # Allow a second connection to commit while the run holds a read transaction.
        db.execute("PRAGMA journal_mode=WAL")
    key = store.save_variable("Код", "initial")["id"]
    fields = {"url": URL, "steps": [dict(FIELD, variable_id=key)]}
    before = store.save_case(Scenario(name="Вход", role="precondition", **fields))
    case = store.save_case(Scenario(name="Тест", preconditions=[before], **fields))

    def change_during_selection(token, project, variable):
        if read.call_count == 1:
            store.save_variable("Код", "updated", key)
        return unseal_variable(token, project, variable)

    request = RunRequest(tests=[case])
    with patch("qa_app.store.unseal_variable", side_effect=change_during_selection) as read:
        first = store.run_selection(request)
    for selection, expected in [(first, "initial"), (store.run_selection(request), "updated")]:
        (_, test, [setup], _), = selection
        for item in (setup, test):
            assert unseal(item.steps[0].password_token, tmp_path, URL, URL) == expected
