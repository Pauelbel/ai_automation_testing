from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from qa_app.main import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as http:
        yield http


def example():
    return {"name":"Регистрация","before":"Открыта форма","after":"",
            "steps":[{"action":"Заполнить форму","data":"test@example.com","expected":"","checks":[]},
                     {"action":"Сохранить","data":"","expected":"Создано","checks":[3]}]}


def test_manual_creation_requires_autotest_and_revision(client):
    draft={"name":"Регистрация","before":"","after":"","source_id":None,"revision":None,
           "steps":[{"action":"Открыть форму","data":"","expected":""}]}
    assert client.post("/api/manual",json=draft).status_code==422
    draft["source_id"]=client.post("/api/demo-case").json()["id"]
    assert client.post("/api/manual",json=draft).status_code==422
    assert client.get("/api/manual").json()==[]


def test_manual_generation_lifecycle(client):
    url="https://internal.example.com/?secret=hidden"
    locator={"by":"css","value":"#private-selector"}
    before=client.post("/api/cases",json={"name":"Войти","url":url,"role":"precondition",
        "steps":[{"action":"goto","title":"Открыть стенд","value":url}]}).json()
    case={"name":"Регистрация","url":url,"precondition":before["id"],"steps":[
        {"action":"fill","title":"E-mail real@private.org","value":"real@private.org","locator":locator},
        {"action":"fill","title":"Пароль","password_token":"a"*60,"locator":locator},
        {"action":"has_text","title":"Статус","value":"Создано","locator":locator}]}
    key=client.post("/api/cases",json=case).json()["id"]
    path="/api/manual"
    lookup=f"{path}/by-source/{key}"
    assert client.get(lookup).json() is None
    generate=f"{path}/generate/{key}"
    assert client.post(generate).status_code==409
    client.put("/api/settings/ai",json={"base_url":"http://127.0.0.1:1234","model":"test"}).raise_for_status()
    client.put("/api/settings/prompts/manual",json={"text":"Наш стиль"}).raise_for_status()
    with patch("qa_app.manual.complete",return_value=example()) as mock:
        response=client.post(generate)
        response.raise_for_status()
        messages=mock.call_args.args[1]
        assert "Наш стиль" in messages[0]["content"]
        content=messages[-1]["content"]
        assert "Войти" in content and "Создано" in content
        for secret in ["real@private.org","a"*60,"private-selector","internal.example.com","hidden"]:
            assert secret not in content
        invalid=example()
        invalid["steps"][-1]["checks"]=[]
        mock.return_value=invalid
        assert client.post(generate).status_code==502
    draft=response.json()
    assert client.get(path).json()==[]
    assert draft["steps"][0]["data"]=="test@example.com"
    assert client.post(path,json={**draft,"source_id":before["id"]}).status_code==404
    saved=client.post(path,json=draft).json()
    assert client.get(lookup).json() == client.get(path).json()[0]
    assert client.post(path,json=draft).status_code==409
    record=path+"/"+saved["id"]
    assert client.put(record,json={**draft,"source_id":None}).status_code==422
    other={"X-QA-Project":client.post("/api/projects",json={"name":"Другой"}).json()["id"]}
    assert client.get(path,headers=other).json()==[]
    assert client.get(lookup,headers=other).json() is None
    assert client.delete(record,headers=other).status_code==404
    assert client.post(generate,headers=other).status_code==404
    draft["steps"][0]["data"]="Ручная правка"
    client.put(record,json=draft).raise_for_status()
    assert not client.get(path).json()[0]["stale"]
    before_key=before.pop("id")
    before["name"]="Войти администратором"
    client.put("/api/cases/"+before_key,json=before).raise_for_status()
    assert client.get(path).json()[0]["stale"]
    assert client.get(lookup).json()["stale"]
    client.delete("/api/cases/"+key).raise_for_status()
    kept=client.get(path).json()[0]
    assert client.get(lookup).json() is None
    assert kept["source_id"] is None and kept["steps"][0]["data"]=="Ручная правка"
    client.delete(record).raise_for_status()
    assert client.get(path).json()==[]


def test_manual_unverified_results_and_local_model(client):
    item=client.post("/api/demo-case").json()
    with patch("qa_app.ollama.models",return_value=["local"]):
        client.put("/api/ollama/model",json={"model":"local"}).raise_for_status()
    data=example()
    data["steps"][0]["expected"]="Форма принята"
    with patch("qa_app.ollama.models",return_value=["local"]), patch("qa_app.manual.complete",return_value=data) as mock:
        draft=client.post("/api/manual/generate/"+item["id"]).json()
        assert "Уточнить" in draft["steps"][0]["expected"]
        assert mock.call_args.args[0].base_url.endswith("/v1")
        assert "checks" not in draft["steps"][0]
        mock.return_value={"steps":[]}
        assert client.post("/api/manual/generate/"+item["id"]).status_code==502


def test_moved_test_keeps_preexisting_manual_revision(tmp_path):
    import json
    from qa_app.manual import snapshot_hash
    from qa_app.store import Store

    path = tmp_path / "index.sqlite3"
    store = Store(path)
    folder = store.save_group("Регистрация")["id"]
    old = {"name": "Открыть форму", "url": "https://example.org", "group": folder,
           "steps": [{"action": "goto", "title": "Открыть", "value": "https://example.org"}]}
    previous = snapshot_hash({"test": old, "before": None, "after": None})
    with store.connect() as db:
        db.execute("PRAGMA user_version=0")
        for key, rev in [("1" * 32, previous), ("2" * 32, "0" * 64)]:
            db.execute("INSERT INTO cases VALUES(?,?)", (key, json.dumps(old)))
            db.execute("INSERT INTO manual_cases VALUES(?,?,?,?)", (key, key, rev, '{"name":"Manual"}'))
    upgraded = Store(path)
    upgraded.move_tests(["1" * 32, "2" * 32], None)
    items = {item["source_id"]: item for item in upgraded.manuals()}
    assert not items["1" * 32]["stale"]
    assert items["2" * 32]["stale"]


def test_draft_masks_echoed_form_values_and_marks_missing_checks(client):
    with patch("qa_app.ollama.models",return_value=["local"]):
        client.put("/api/ollama/model",json={"model":"local"}).raise_for_status()
    case={"name":"Пользователь test_login_25","url":"https://example.com","steps":[
        {"action":"fill","title":"Заполнить","value":"test_login_25","locator":{"by":"label","value":"Логин"}},
        {"action":"click","title":"Сохранить test_login_25","locator":{"by":"role","value":"button","name":"Сохранить"}}]}
    key=client.post("/api/cases",json=case).json()["id"]
    data=example()
    data["steps"]=data["steps"][:1]
    with patch("qa_app.ollama.models",return_value=["local"]), patch("qa_app.manual.complete",return_value=data) as mock:
        draft=client.post("/api/manual/generate/"+key).json()
        content=mock.call_args.args[1][-1]["content"]
        assert "test_login_25" not in content and "Логин" in content
        assert "Уточнить" in draft["steps"][-1]["expected"]
    case["name"]="Другая версия"
    client.put("/api/cases/"+key,json=case).raise_for_status()
    assert client.post("/api/manual",json=draft).status_code==409
    assert client.get("/api/manual").json()==[]
