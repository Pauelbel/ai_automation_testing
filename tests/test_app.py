from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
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


def test_imports_codegen_without_running_python(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    scenario = parse_recording(SOURCE, DEMO, "Проверка")
    assert [s.action for s in scenario.steps] == ["goto", "click", "has_text"]
    assert scenario.steps[1].locator.name == "Включить проверку"
    with pytest.raises(ValueError, match="Строка"):
        parse_recording(SOURCE + "    __import__('os').system('never')\n", DEMO, "Проверка")
    result = parse_recording(SOURCE + "    page.get_by_label('Пароль').fill('secret')\n", DEMO, "Проверка", project_dir=tmp_path)
    assert result.steps[-1].value is None and result.steps[-1].password_token
    assert "secret" not in result.model_dump_json().replace('"secret"', "")


def test_password_is_bound_to_project_stand_and_form(tmp_path, monkeypatch):
    from qa_app.passwords import seal, unseal, PasswordError
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    login = "https://login.example.com"
    token = seal("test only", tmp_path, DEMO, login)
    assert unseal(token, tmp_path, DEMO, login) == "test only"
    for args in [(tmp_path / "other", DEMO, login), (tmp_path, login, login),
                 (tmp_path, DEMO, DEMO), (tmp_path, DEMO, login+":8443")]:
        with pytest.raises(PasswordError):
            unseal(token, *args)
    with pytest.raises(PasswordError):
        unseal(token[:-5], tmp_path, DEMO, login)
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "another-profile"))
    with pytest.raises(PasswordError):
        unseal(token, tmp_path, DEMO, login)


def test_refuses_cross_origin_jump_and_invalid_step():
    data = {"name":"demo", "url":DEMO, "steps":[
        {"title":"Открыть", "action":"goto", "value":"https://example.invalid"}
    ]}
    with pytest.raises(ValueError, match="стенда"):
        Scenario.model_validate(data)


def test_recorded_field_assertions():
    case = parse_recording(SOURCE + """
    expect(page.locator("#city")).to_have_value("Казань")
    expect(page.locator("#enabled")).to_be_checked()
    expect(page.locator("#off")).not_to_be_checked()
""", DEMO, "Поля")
    assert [(s.action,s.value) for s in case.steps[-3:]] == [
        ("has_value","Казань"), ("is_checked",None), ("is_unchecked",None)]


def test_edit_link_visit_and_destination_assertion(client):
    source = '''from qa_app.execution import click_and_observe
def test_recorded_scenario(page):
    # Открыть профиль
    destination = click_and_observe(page, page.get_by_role("link", name="Профиль"))
    # Проверить адрес профиля
    destination.check("https://social.example/team")
'''
    def parse(text):
        return client.post("/api/code/steps", json={"source":text, "url":DEMO})
    response = parse(source)
    assert response.status_code == 200, response.text
    click, check = response.json()["steps"]
    assert click["action"] == "click" and click["title"] == "Открыть профиль"
    assert check["action"] == "link_destination" and check["title"] == "Проверить адрес профиля"
    assert check["locator"] == click["locator"] and check["value"] == "https://social.example/team"
    assert client.post("/api/cases", json={"name":"Ссылка","url":DEMO,"steps":[click,check]}).status_code == 201
    for text in (
        source.replace("destination = click_and_observe(page,", "destination = other(page,"),
        source.replace("destination = click_and_observe(page,", "wrong = click_and_observe(page,"),
        source.replace("destination.check", "    page.locator('.other').click()\n    destination.check".lstrip()),
        source.replace('destination.check("https://social.example/team")', "pass"),
    ):
        assert parse(text).status_code == 422
    for steps in ([check], [click,{**check, "locator":{"by":"css","value":"#different"}}]):
        assert client.post("/api/cases", json={"name":"Ссылка","url":DEMO,"steps":steps}).status_code == 422
    for invalid in ("#fragment","about:blank","https://user@example.org/","https://example.org/?secret=1",
                    "https://example.org/#detail", "https://example.org/\npath"):
        with pytest.raises(ValueError):
            Scenario.model_validate({"name":"Ссылка","url":DEMO,"steps":[click, {**check,"value":invalid}]})


def test_nonempty_text_python_roundtrip(client):
    source = '''from qa_app.execution import expect_nonempty_text
def test_recorded_scenario(page):
    # Есть описание
    expect_nonempty_text(page.locator("#description"))
'''
    def parse(text):
        return client.post("/api/code/steps", json={"source":text, "url":DEMO})
    parsed = parse(source)
    assert parsed.status_code == 200, parsed.text
    step, = parsed.json()["steps"]
    assert (step["action"],step["title"],step["value"]) == ("nonempty_text","Есть описание",None)
    assert step["locator"]["value"] == "#description"
    assert client.post("/api/cases", json={"name":"Текст","url":DEMO,"steps":[step]}).status_code == 201
    assert parse(source.replace('("#description"))','("#description"), "expected")')).status_code == 422
    assert parse(source.replace('page.locator("#description")','page.evaluate("false")')).status_code == 422
    assert client.post("/api/cases",json={"name":"Текст","url":DEMO,"steps":[{**step,"value":"слово"}]}).status_code == 422


def test_page_url_assertion_python_roundtrip(client):
    source = f'def test_recorded_scenario(page):\n    expect(page).to_have_url("{DEMO}")'
    response = client.post("/api/code/steps", json={"source":source, "url":DEMO})
    assert response.status_code == 200, response.text
    step, = response.json()["steps"]
    assert (step["action"],step["locator"],step["value"]) == ("has_url",None,DEMO)
    assert client.post("/api/cases", json={"name":"Адрес","url":DEMO,"steps":[step]}).status_code == 201
    step["value"] += "?token=private"
    assert client.post("/api/cases", json={"name":"Адрес","url":DEMO,"steps":[step]}).status_code == 422


def test_edit_preview_steps_without_executing_source(client, tmp_path):
    source = f'''import os
from playwright.sync_api import expect

def test_recorded_scenario(page):
    # Открыть стенд
    page.goto("{DEMO}", wait_until="domcontentloaded")
    # Проверить карточку
    expect(page.locator("main").get_by_text("Тест", exact=True)).to_be_visible()
    page.locator("#login").fill(stored_value(1))
'''
    original = {"action":"fill","title":"Логин","value":"demo","input_origin":"https://login.example",
                "locator":{"by":"css","value":"#login"}}
    def parse(text):
        return client.post("/api/code/steps",json={"url":DEMO,"source":text,"originals":[original]})
    result = parse(source)
    assert result.status_code == 200, result.text
    steps = result.json()["steps"]
    assert [s["action"] for s in steps]==["goto","visible","fill"]
    assert steps[1]["title"]=="Проверить карточку" and steps[1]["locator"]["within"]["value"]=="main"
    assert steps[2]["input_origin"]==original["input_origin"] and steps[2]["value"]=="demo"
    for bad in [source+"    page.wait_for_timeout(1)\n", source.replace("stored_value(1)","stored_value(0)"),
                source+"    expect(\n", source+"    page.locator('#a').click(force=True)\n",
                "import pathlib\n"+source, source+f"\nopen({str(tmp_path/'marker')!r},'w')\n"]:
        rejected=parse(bad)
        assert rejected.status_code==422 and "Строка" in rejected.json()["detail"]
    assert not (tmp_path/"marker").exists() and not client.get("/api/cases").json()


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


def test_recording_uses_only_the_entry_url_and_selected_precondition(client):
    config = "/api/project/config"
    saved = client.put(config,json={"url":DEMO}).json()
    assert saved["url"] == DEMO and "login_origin" not in saved
    for bad in ("*", "https://user@example.test", "file:///tmp"):
        assert client.put(config,json={"url":bad}).status_code == 422
    login = "https://accounts.example.test/start"
    before = client.post("/api/cases",json={"name":"Вход","url":login,"role":"precondition",
        "steps":[{"action":"goto","value":login,"title":"Войти"}]}).json()
    with patch("qa_app.recording.BrowserRecorder.start") as start:
        client.post("/api/recording/start",json={"url":DEMO}).raise_for_status()
        assert start.call_args.args[0]==DEMO and start.call_args.kwargs=={"preconditions":[],"setup":[],"group":None,"open_after_setup":False}
        client.post("/api/recording/start",json={"url":DEMO,"precondition":before["id"]}).raise_for_status()
        assert start.call_args.args[0]==login
        assert start.call_args.kwargs=={"preconditions":[before["id"]],"setup":[before["id"]],"group":None,"open_after_setup":False}


def test_additional_stand_urls_are_scoped_and_updated_together(client):
    config = "/api/project/config"
    urls = [DEMO + "?env=stage", DEMO + "?env=dev"]
    client.put(config, json={"url": DEMO}).raise_for_status()
    client.put(config, json={"additional_urls": urls}).raise_for_status()
    client.put(config, json={"allure_template": "compact"}).raise_for_status()
    saved = client.get(config).json()
    assert saved == {"url": DEMO, "additional_urls": urls, "allure_template": "compact"}
    assert client.put(config, json={"url": urls[0], "additional_urls": ["file:///tmp"]}).status_code == 422
    assert client.get(config).json() == saved
    other = client.post("/api/projects", json={"name": "Другой"}).json()
    assert not client.get(config, headers={"X-QA-Project": other["id"]}).json().get("additional_urls")
    client.put(config, json={"additional_urls": []}).raise_for_status()
    assert client.get(config).json()["url"] == DEMO
    assert not client.get(config).json().get("additional_urls")


def test_stand_names_follow_urls_and_can_be_removed(client):
    config = "/api/project/config"
    second = DEMO + "?env=stage"
    names = {DEMO:"Разработка", second:"Приёмка"}
    client.put(config, json={"url":DEMO, "additional_urls":[second], "url_names":names}).raise_for_status()
    assert client.put(config, json={"allure_template":"compact"}).json()["url_names"] == names
    assert client.put(config, json={"url_names":{second:"Обучение"}}).json()["url_names"] == {second:"Обучение"}
    assert not client.put(config, json={"additional_urls":[], "url_names":{}}).json().get("url_names")


def test_last_stand_can_be_cleared_without_changing_the_template(client):
    path = "/api/project/config"
    client.put(path, json={"url":DEMO, "url_names":{DEMO:"Стенд"}, "allure_template":"compact"}).raise_for_status()
    assert client.put(path, json={"url":"broken"}).status_code == 422
    assert client.get(path).json()["url"] == DEMO
    client.put(path, json={"url":"", "additional_urls":[], "url_names":{}}).raise_for_status()
    assert client.get(path).json() == {"url":"", "additional_urls":[], "allure_template":"compact"}


def test_browser_discovery_does_not_keep_an_unused_project_busy(client):
    key = client.post("/api/projects", json={"name":"Временный"}).json()["id"]
    started, finish = Event(), Event()

    def slow_inventory():
        started.set()
        assert finish.wait(5)
        return []

    with patch("qa_app.main.inventory", side_effect=slow_inventory), ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.get, "/api/settings/browsers", headers={"X-QA-Project":key})
        try:
            assert started.wait(5)
            assert client.delete("/api/projects/" + key).status_code == 200
        finally:
            finish.set()
        assert pending.result(timeout=5).status_code == 404


def test_waits_are_project_specific_and_used_for_runs_and_recording(client):
    path = "/api/settings/browsers"
    other = {"X-QA-Project":client.post("/api/projects",json={"name":"Другой"}).json()["id"]}
    with patch("qa_app.main.inventory", return_value=[{"id":"chromium","installed":True}]):
        prefs = {"browser":"chromium"}
        defaults = {"launch_timeout_s":30,"navigation_timeout_s":30,"action_timeout_s":15,
                    "assertion_timeout_s":15,"locator_timeout_s":5,"precondition_timeout_s":30}
        original = client.put(path,json=prefs).json()
        assert defaults.items() <= original.items()
        custom = {name:40+i for i,name in enumerate(defaults)}
        for name in defaults:
            for invalid in (0, 301, 1.5, True):
                assert client.put(path,json={**prefs,name:invalid}).status_code == 422
        client.put(path,json={**prefs,**custom}).raise_for_status()
        assert custom.items() <= client.get(path).json().items()
        assert defaults.items() <= client.get(path,headers=other).json().items()
    case=client.post("/api/demo-case").json()
    with patch("qa_app.main.execute",return_value=[]) as run:
        client.post("/api/runs",json={"tests":[case["id"]]}).raise_for_status()
        assert custom.items() <= run.call_args.kwargs["waits"].model_dump().items()
    with patch("qa_app.recording.BrowserRecorder.browser_command",return_value={"matches":0}) as command:
        client.post("/api/recording/check-locator",json={"by":"css","value":"#late"}).raise_for_status()
        assert command.call_args.kwargs["locator_timeout_s"] == custom["locator_timeout_s"]


def test_run_progress_and_latest_result_are_scoped_to_the_project(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    keys = [client.post("/api/demo-case").json()["id"] for _ in range(2)]
    other = {"X-QA-Project": client.post("/api/projects", json={"name":"Другой"}).json()["id"]}
    started, proceed = Event(), Event()
    def execute(*args, on_case_start, on_case_finish, **kwargs):
        on_case_start(keys[0])
        started.set()
        assert proceed.wait(5)
        results = []
        for key, status in zip(keys, ("passed", "failed")):
            on_case_start(key)
            item = {"case_id":key, "status":status}
            on_case_finish(item)
            results.append(item)
        return results

    with patch("qa_app.main.execute", side_effect=execute), patch("qa_app.main.render_report"), ThreadPoolExecutor() as pool:
        pending = pool.submit(client.post, "/api/runs", json={"tests":keys})
        try:
            assert started.wait(5)
            assert client.get("/api/runs/progress").json() == {keys[0]:"running", keys[1]:"queued"}
            assert client.get("/api/runs/progress", headers=other).json() == {}
        finally:
            proceed.set()
        run = pending.result().raise_for_status().json()
    assert client.get("/api/runs/progress").json() == {}
    assert client.get("/api/case-page").json()["last_statuses"] == dict(zip(keys, ("passed","failed")))
    client.delete("/api/runs/" + run["id"]).raise_for_status()
    assert client.get("/api/case-page").json()["last_statuses"] == {}


def test_interrupted_run_keeps_finished_results_and_clears_queue(client):
    keys = [client.post("/api/demo-case").json()["id"] for _ in range(3)]
    def interrupted(*args, on_case_start, on_case_finish, **kwargs):
        on_case_start(keys[0])
        on_case_finish({"case_id":keys[0], "status":"passed"})
        on_case_start(keys[1])
        raise OSError("Browser closed")

    with patch("qa_app.main.execute", side_effect=interrupted), patch("qa_app.main.render_report"):
        run = client.post("/api/runs", json={"tests":keys}).raise_for_status().json()
    assert run["error"] and [x["case_id"] for x in run["tests"]] == keys[:2]
    assert client.get("/api/runs/progress").json() == {}
    assert client.get("/api/case-page").json()["last_statuses"] == {keys[0]:"passed", keys[1]:"failed"}


def test_report_template_is_scoped_and_saved_with_the_run(client):
    config = "/api/project/config"
    other = {"X-QA-Project":client.post("/api/projects",json={"name":"Второй"}).json()["id"]}
    assert client.get(config).json() == {"url":"", "additional_urls":[], "allure_template":"awesome"}
    case = client.post("/api/demo-case").json()
    for template in ("allure2","classic","dashboard","awesome"):
        client.put(config,json={"allure_template":template}).raise_for_status()
        assert client.put(config,json={"url":DEMO}).json() == {"url":DEMO,"additional_urls":[],"allure_template":template}
        with patch("qa_app.main.execute", return_value=[{"status":"passed"}]), \
             patch("qa_app.main.render_report") as render:
            run = client.post("/api/runs",json={"tests":[case["id"]]}).json()
        assert run["report"] and run["allure_template"] == template
        assert render.call_args.args[1] == template
    assert {r["allure_template"] for r in client.get("/api/runs").json()} == {"allure2","classic","dashboard","awesome"}
    assert client.get(config,headers=other).json() == {"url":"", "additional_urls":[], "allure_template":"awesome"}
    assert client.put(config,json={"url":DEMO+"/other", "allure_template":"--help"}).status_code == 422
    assert client.get(config).json() == {"url":DEMO, "additional_urls":[], "allure_template":"awesome"}


def test_compact_report_is_self_contained_and_does_not_need_allure(client, tmp_path):
    import base64
    import json

    project = client.post("/api/projects", json={"name":"Магазин"}).json()
    headers = {"X-QA-Project":project["id"]}
    client.put("/api/project/config", headers=headers, json={"allure_template":"compact"}).raise_for_status()
    group = client.post("/api/groups", headers=headers, json={"name":"Корзина"}).json()
    case = client.post("/api/cases", headers=headers, json={
        "name":"</script><script>alert(1)</script>", "url":DEMO+"?token=private",
        "group":group["id"], "steps":[{"title":"Ввести имя","action":"fill",
            "locator":{"by":"label","value":"Имя"}, "value":"private-input"}],
    }).json()
    png, video = "a"*32+"-attachment.png", "b"*32+"-attachment.webm"

    def execute(folder, *args, **kwargs):
        root = folder / "allure-results"
        root.mkdir(parents=True)
        (root / png).write_bytes(b"fixture screenshot")
        (root / video).write_bytes(b"test video")
        (folder / png).write_bytes(b"outside report")
        step = {"name":"Вход", "status":"failed", "attachments":[
            {"type":"image/png", "source":png}, {"type":"image/png", "source":"../"+png}]}
        return [{"case_id":case["id"], "name":case["name"], "status":"failed",
                 "preconditions":[{"name":"Подготовка", "steps":[step]}], "steps":[],
                 "tags":["smoke"], "screenshot":png, "video":video, "error":"Не удалось войти"}]

    with patch("qa_app.main.execute", side_effect=execute), patch("qa_app.execution.find_allure") as allure:
        run = client.post("/api/runs", headers=headers, json={"tests":[case["id"]]}).json()
    allure.assert_not_called()
    assert run["report"] and run["allure_template"] == "compact"
    url = f"/api/runs/{run['id']}/report"
    html = client.get(url, headers=headers).text
    assert "private" not in html and case["name"] not in html
    assert base64.b64encode(b"outside report").decode() not in html
    for data in (b"fixture screenshot", b"test video"):
        assert html.count(base64.b64encode(data).decode()) == 1
    data = json.loads(html.split('<script id="run-data" type="application/json">')[1].split('</script>')[0])
    assert data["project"] == "Магазин" and data["id"] == run["id"][:8]
    assert data["tests"][0]["group"] == "Корзина" and data["tests"][0]["name"] == case["name"]
    assert client.get(url).status_code == 404
    assert "sandbox allow-scripts" in client.get(url+"/view", headers=headers).headers["content-security-policy"]


def test_find_allure_in_documented_user_folder(tmp_path, monkeypatch):
    from qa_app.execution import find_allure

    monkeypatch.delenv("QA_NODE", raising=False)
    monkeypatch.delenv("QA_ALLURE_JS", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with patch("qa_app.execution.shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="Node.js и Allure 3"):
            find_allure()
    with patch("qa_app.execution.shutil.which", return_value="node"):
        with pytest.raises(RuntimeError, match="Не найден Allure 3"):
            find_allure()
        cli = tmp_path / "qa-tools" / "node_modules" / "allure" / "cli.js"
        cli.parent.mkdir(parents=True)
        cli.touch()
        assert find_allure() == ("node", cli)
        explicit = tmp_path / "custom.js"
        explicit.touch()
        monkeypatch.setenv("QA_ALLURE_JS", str(explicit))
        assert find_allure() == ("node", explicit)
    with patch("qa_app.execution.shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="Не найден Node.js"):
            find_allure()


def test_failed_report_build_does_not_fail_the_run(client):
    case=client.post("/api/demo-case").json()
    with patch("qa_app.main.execute",return_value=[{"status":"passed"}]), \
         patch("qa_app.main.render_report",side_effect=RuntimeError("Allure недоступен")):
        run=client.post("/api/runs",json={"tests":[case["id"]]}).json()
    assert not run["error"] and not run["report"]
    assert run["report_error"]=="Allure недоступен"
    assert client.get("/api/runs").json()[0]==run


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


def test_suggest_checks_and_returns_the_new_selector_in_the_recorded_scope(client):
    with patch.object(ollama, "models", return_value=["local-test"]):
        client.put("/api/ollama/model", json={"model":"local-test"}).raise_for_status()
    filters = {"within":{"by":"css","value":"#work"}, "has":{"by":"css","value":"svg"},
               "has_text":"Сохранить"}
    original = {"by":"css", "value":"#old", **filters}
    replacement = Locator(by="role", value="button", name="Сохранить", exact=False)
    with patch.object(ollama, "propose", return_value=replacement), \
         patch("qa_app.main.verify_locator", return_value={"matches":0, "visible":False}) as verify:
        response = client.post("/api/ollama/suggest", json={
            "url":DEMO, "locator":original, "description":"Сохранить изменения"
        }).raise_for_status().json()
    expected = Locator(by="role", value="button", name="Сохранить", exact=False, **filters)
    assert verify.call_args.args[1] == expected
    assert response["candidate"] == expected.model_dump()
    assert response["verification"] == {"matches":0, "visible":False}


def test_project_prompts_are_used_for_both_model_calls_and_reset(client):
    url="/api/settings/prompts"
    originals={item["key"]:item for item in client.get(url).json()}
    assert set(originals)=={"live","repair","manual"}
    other={"X-QA-Project":client.post("/api/projects",json={"name":"Другой"}).json()["id"]}
    for key in originals:
        assert client.put(url+"/"+key,json={"text":"   "}).status_code==422
        edited=client.put(url+"/"+key,json={"text":"Свой "+key}).json()
        assert edited["text"]=="Свой "+key and edited["description"]
    assert client.put(url+"/unknown",json={"text":"test"}).status_code in (404,422)
    assert client.get(url,headers=other).json()==list(originals.values())
    with patch.object(ollama,"models",return_value=["local-test"]):
        client.put("/api/ollama/model",json={"model":"local-test"}).raise_for_status()
    with patch.object(ollama,"propose",return_value=Locator(by="text",value="Кнопка")) as repair, \
         patch("qa_app.main.verify_locator",return_value={"matches":1,"visible":True}):
        client.post("/api/ollama/suggest",json={"url":DEMO,"locator":{"by":"text","value":"Тест"},"description":"Нажать"}).raise_for_status()
        assert repair.call_args.kwargs["prompt"]=="Свой repair"
    with patch("qa_app.recording.BrowserRecorder.browser_command",return_value={"options":[{},{}],"token":"a"*32}), \
         patch.object(ollama,"locators_from_dom",return_value=[]) as live:
        client.post("/api/recording/locator-ai",json={"token":"b"*32}).raise_for_status()
        assert live.call_args.kwargs["prompt"]=="Свой live"
    for key,original in originals.items():
        assert client.put(url+"/"+key,json={"text":None}).json()==original


def test_ollama_contract_uses_fixed_local_endpoint():
    with patch.object(ollama,"models",return_value=["local-test"]), patch("qa_app.ollama.httpx.Client") as mock:
        reply = mock.return_value.__enter__.return_value.post.return_value
        reply.json.return_value = {"choices":[{"message":{"content":'{"by":"test_id","value":"start","exact":true}'}}]}
        result = ollama.propose("local-test", Suggestion.model_validate(
            {"url":DEMO,"locator":{"by":"role","value":"button"},"description":"Запуск"}))
    assert result.value == "start"
    assert mock.call_args.kwargs["base_url"] == "http://127.0.0.1:11434"
    assert mock.return_value.__enter__.return_value.post.call_args.args[0] == "/v1/chat/completions"

def test_ollama_proposes_from_dom_without_baseline_choices():
    import json
    context={"target":{"tag":"a","text":"Рейтинг"},"ancestors":[{"tag":"nav"}]}
    choices=[{"by":"role","value":"link","name":"Рейтинг","scope":"nav","reason":"По имени"},
             {"by":"css","value":"a >> text=test","name":"","scope":"","reason":"Недопустимая цепочка"}]
    with patch.object(ollama,"models",return_value=["local-test"]), patch("qa_app.ollama.httpx.Client") as mock:
        post=mock.return_value.__enter__.return_value.post
        post.return_value.json.return_value={"message":{"content":json.dumps({"locators":choices})}}
        proposals=ollama.locators_from_dom("local-test",context)
        assert len(proposals)==1 and proposals[0]["locator"]["within"]["value"]=="nav"
        assert post.call_args.args[0]=="/api/chat"
        assert post.call_args.kwargs["json"]["format"]["properties"]["locators"]["minItems"] >= 3
        assert json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])==context
        variants=[{"by":by,"value":value,"name":"","scope":"","reason":by} for by,value in (
            ("id","rating"),("xpath","//a[@id='rating']"),("xpath","/html/body/a[1]"),("id","tmp-123456"))]
        post.return_value.json.return_value={"message":{"content":json.dumps({"locators":variants})}}
        proposals=ollama.locators_from_dom("local-test",context)
        assert [p["locator"]["value"] for p in proposals]==["#rating","xpath=//a[@id='rating']"]
        post.return_value.json.return_value={"message":{"content":'{"locators":null}'}}
        with pytest.raises(RuntimeError):
            ollama.locators_from_dom("local-test",context)


def test_locator_search_can_decline_unrelated_candidates():
    context={"search":{"name":"Заказы"},"candidates":[{"tag":"a","text":"Справка"}]}
    with patch.object(ollama,"models",return_value=["local-test"]), patch("qa_app.ollama.httpx.Client") as mock:
        post=mock.return_value.__enter__.return_value.post
        post.return_value.json.return_value={"message":{"content":'{"locators":[]}'}}
        assert ollama.locators_from_dom("local-test",context)==[]
        assert post.call_args.kwargs["json"]["format"]["properties"]["locators"]["minItems"]==0


def test_locator_ai_refines_a_single_result_and_keeps_the_original(client):
    first={"locator":{"by":"test_id","value":"rating"},"reason":"По тестовому ID"}
    more={"locator":{"by":"text","value":"Рейтинг"},"reason":"По тексту"}
    def command(**params):
        if "inspect" in params:
            return {"target":{"tag":"a"}}
        return {"options":params["proposals"],"token":"a"*32,"rejected":[]}
    with patch.object(ollama,"models",return_value=["local-test"]), \
         patch("qa_app.recording.BrowserRecorder.browser_command",side_effect=command), \
         patch.object(ollama,"locators_from_dom",side_effect=[[first],[more],[first],RuntimeError()]) as propose:
        client.put("/api/ollama/model",json={"model":"local-test"}).raise_for_status()
        result=client.post("/api/recording/locator-ai",json={"token":"b"*32}).json()
        assert result["options"]==[first,more]
        assert propose.call_args.args[1]["alreadyVerified"]==[first["locator"]]
        result=client.post("/api/recording/locator-ai",json={"token":"b"*32}).json()
        assert result["options"]==[first]


def test_workspace_isolates_and_deletes_projects(client, tmp_path):
    default = client.get("/api/projects").json()[0]["id"]
    existing = client.post("/api/demo-case").json()
    item = client.post("/api/projects", json={"name":" Новый проект "}).json()
    scope = {"X-QA-Project": item["id"]}
    assert item["name"] == "Новый проект"
    assert client.get("/api/cases", headers=scope).json() == []
    group = client.post("/api/groups", json={"name":"Смоук"}, headers=scope).json()
    payload = {key: value for key, value in existing.items() if key != "id"}
    payload["group"] = group["id"]
    assert client.post("/api/cases", json=payload).status_code == 422
    scenario = client.post("/api/cases", json=payload, headers=scope)
    assert scenario.status_code == 201
    assert client.get("/api/groups").json() == []
    assert client.post("/api/runs", json={"tests":[existing["id"]]}, headers=scope).status_code == 422

    key = "a" * 32
    original_run = tmp_path / "runs" / key
    original_run.mkdir(parents=True)
    (original_run / "report.html").write_text("<html>Основной</html>", encoding="utf-8")
    url = f"/api/runs/{key}/report"
    assert client.get(url, params={"project":default}).status_code == 200
    assert client.get(url, params={"project":item["id"]}).status_code == 404
    view=client.get(url+"/view",params={"project":default})
    assert view.status_code==200 and view.headers["content-disposition"]=="inline"
    assert "sandbox allow-scripts;" in view.headers["content-security-policy"]
    assert "allow-same-origin" not in view.headers["content-security-policy"]
    assert client.get(url+"/view",params={"project":item["id"]}).status_code==404

    assert client.delete("/api/groups/"+group["id"], headers=scope).status_code == 200
    assert client.get("/api/cases", headers=scope).json()[0]["group"] is None
    assert client.delete("/api/projects/"+item["id"]).status_code == 200
    assert client.get("/api/cases", headers=scope).status_code == 404
    assert client.get("/api/cases").json()[0]["id"] == existing["id"]
    assert client.post("/api/projects/"+item["id"]+"/restore").status_code == 404
    assert not (tmp_path / "projects" / item["id"]).exists()
    assert client.delete("/api/projects/"+default).status_code == 200
    from qa_app.workspace import Workspace
    assert Workspace(tmp_path).list() == []
    assert not original_run.exists()


def test_delete_run_is_scoped_and_removes_only_its_files(client, tmp_path):
    from qa_app.store import Store
    case = client.post("/api/demo-case").json()
    project = client.post("/api/projects", json={"name":"Другой проект"}).json()
    scope = {"X-QA-Project":project["id"]}
    key, other = "a"*32, "b"*32
    url = "/api/runs/"+key
    store = Store(tmp_path/"index.sqlite3")
    for run_id in (key, other):
        store.save_run(run_id, {"tests":[]})
        root = tmp_path/"runs"/run_id
        (root/"allure-results").mkdir(parents=True)
        (root/"report.html").write_bytes(b"report")
        (root/"allure-results"/("c"*32+"-attachment.webm")).write_bytes(b"video")
        (root/"allure-results"/("d"*32+"-attachment.png")).write_bytes(b"image")
    assert client.delete(url,headers=scope).status_code == 404
    assert client.delete("/api/runs/invalid").status_code == 422
    with patch("shutil.rmtree",side_effect=PermissionError):
        assert client.delete(url).status_code == 503
    assert len(client.get("/api/runs").json()) == 2
    assert client.get(url+"/report").content == b"report"
    assert client.delete(url).status_code == 200
    assert client.delete(url).status_code == 404
    assert not (tmp_path/"runs"/key).exists()
    assert client.get(url+"/report").status_code == 404
    assert client.get("/api/runs/"+other+"/report").content == b"report"
    assert [r["id"] for r in client.get("/api/runs").json()] == [other]
    assert client.get("/api/cases").json() == [case]
    store.save_run(key, {"tests":[]})
    assert client.delete(url).status_code == 200


def test_workspace_migration_purges_only_deleted_projects(tmp_path):
    import sqlite3
    from qa_app.workspace import DEFAULT_PROJECT, Workspace

    gone, kept = "a"*32, "b"*32
    with sqlite3.connect(tmp_path / "workspace.sqlite3") as db:
        db.execute("CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, deleted INTEGER DEFAULT 0)")
        db.executemany("INSERT INTO projects VALUES (?,?,?)", [
            (DEFAULT_PROJECT,"Основной",1), (gone,"Удалённый",1), (kept,"Активный",0)])
    for folder in (tmp_path, tmp_path/"projects"/gone, tmp_path/"projects"/kept):
        folder.mkdir(parents=True, exist_ok=True)
        (folder/"index.sqlite3").write_bytes(b"project data")
        (folder/"runs").mkdir()
    workspace = Workspace(tmp_path)
    assert workspace.list() == [{"id":kept, "name":"Активный"}]
    assert not (tmp_path/"index.sqlite3").exists() and not (tmp_path/"runs").exists()
    assert not (tmp_path/"projects"/gone).exists()
    assert (tmp_path/"projects"/kept/"index.sqlite3").read_bytes() == b"project data"
    assert Workspace(tmp_path).list() == workspace.list()

def test_imports_nested_codegen_locator():
    source = """def test_example(page):
    page.goto("http://127.0.0.1:8765/demo")
    page.get_by_role("listitem").filter(has=page.get_by_role("heading", name="Один")).get_by_role("button", name="Старт").click()
    page.get_by_role("listitem").filter(has_text="Два").get_by_role("button", name="Старт").click()
"""
    case = parse_recording(source, DEMO, "Скопированный черновик")
    assert case.steps[-1].locator.within.has_text == "Два"
    result = case.steps[-2].locator
    assert result.name == "Старт"
    assert result.within.value == "listitem"
    assert result.within.has.name == "Один"


def test_python_locator_matching_and_nested_filters_survive_editing():
    source = """def test_recorded_scenario(page):
    page.get_by_role("button", name="Начать").click()
    expect(page.get_by_text("Тест")).to_be_visible()
    expect(page.get_by_alt_text("Фото", exact=True)).to_be_visible()
    page.locator("main").locator("section").locator("article").filter(has=page.get_by_text("Раздел")).filter(has_text="Товар").get_by_role("button").click()
"""
    steps = parse_recording(source, DEMO, "Тест", originals=[]).steps
    assert [step.locator.exact for step in steps[:3]] == [False, False, True]
    article = steps[3].locator.within
    assert article.has.value == "Раздел" and article.has_text == "Товар"


@pytest.mark.parametrize("locator", [
    'page.get_by_text("Текст", exact="False")',
    'page.get_by_test_id("send", exact=True)',
    'page.locator("button").filter(has_text="Один").filter(has_text="Два")',
    'page.locator("button").filter(has=page.locator("b")).filter(has=page.locator("i"))',
])
def test_python_editor_rejects_locators_it_cannot_reproduce(locator):
    with pytest.raises(ValueError, match="Строка 2"):
        parse_recording(f"def test_recorded_scenario(page):\n    {locator}.click()", DEMO, "Тест", originals=[])


def test_python_stored_value_ignores_unused_matching_modes(client):
    original = {"action":"fill", "title":"Адрес", "value":"Тула",
                "locator":{"by":"css", "value":"#city", "exact":False,
                           "within":{"by":"test_id", "value":"form", "exact":False}}}
    source = '''def test_recorded_scenario(page):
    page.get_by_test_id("form").locator("#city").fill(stored_value(1))
'''
    response = client.post("/api/code/steps", json={"source":source, "url":DEMO, "originals":[original]})
    assert response.raise_for_status().json()["steps"][0]["value"] == original["value"]
