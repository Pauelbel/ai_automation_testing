import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import os
from pathlib import PurePosixPath
import subprocess
import sys
from threading import Thread
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from qa_app.main import create_app


EXPORT = "/api/export/tests.zip"
URL = "http://localhost/form"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    with TestClient(create_app(tmp_path / "data"), base_url="http://localhost") as http:
        yield http


def save_case(client, name, *, headers=None, url=URL, **fields):
    response = client.post("/api/cases", headers=headers, json={
        "name": name, "url": url, "steps": [{"action": "goto", "title": "Открыть", "value": url}], **fields,
    })
    response.raise_for_status()
    return response.json()["id"]


def download(client, headers=None):
    response = client.get(EXPORT, headers=headers)
    response.raise_for_status()
    assert response.headers["content-type"] == "application/zip"
    assert "attachment" in response.headers["content-disposition"]
    return ZipFile(BytesIO(response.content))


def test_export_requires_an_ordinary_test(client):
    assert client.get(EXPORT).status_code == 422
    save_case(client, "Вход", role="precondition", scope="all")
    save_case(client, "Выход", role="postcondition")
    assert client.get(EXPORT).status_code == 422


def test_export_includes_every_folder_and_page_of_selected_project(client):
    save_case(client, "Только в исходном проекте", url="http://localhost/private")
    project = client.post("/api/projects", json={"name": "Отдельный"}).json()["id"]
    headers = {"X-QA-Project": project}
    assert client.get(EXPORT, headers=headers).status_code == 422
    folder = client.post("/api/folders", headers=headers, json={"name": "Регрессия"}).json()["id"]
    names = [f"Сценарий {i}" for i in range(52)]
    for index, name in enumerate(names):
        save_case(client, name, headers=headers, group=folder if index else None)
    with download(client, headers) as archive:
        module = ast.parse(archive.read("test_project.py"))
        tests = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")]
        assert len({test.name for test in tests}) == len(names)
        assert {ast.get_docstring(test, clean=False) for test in tests} == set(names)
        assert all(b"/private" not in archive.read(path) for path in archive.namelist())


def test_export_escapes_python_literals_and_excludes_credentials(client, monkeypatch):
    api_key = "fake-provider-key-must-stay-local"
    token = "opaque_password_token_" + "x" * 60
    login = "private-user@example.org"
    monkeypatch.setenv("CUSTOM_PASSWORD", "must-not-read-this-value")
    client.put("/api/settings/ai", json={
        "base_url": "https://models.example/v1", "model": "local", "api_key": api_key,
    }).raise_for_status()
    label = 'Поле "Адрес" \\ дом'
    text = "Первая строка 'текста'\nВторая \\строка с \"кавычками\""
    locator = {"by": "label", "value": label}
    save_case(client, '../папка/тест """\nвторая строка', steps=[
        {"title": "Начать", "action": "goto", "value": URL, "wait_for_content": True},
        {"title": "Почта", "action": "fill", "locator": locator, "input_origin": URL, "value": login},
        {"title": "Пароль", "action": "fill", "locator": locator, "password_token": token},
        {"title": "Секрет", "action": "fill", "locator": locator, "secret": "CUSTOM_PASSWORD"},
        {"title": "Поле\nс переносом", "action": "fill", "locator": locator, "value": text},
    ])
    with download(client) as archive:
        files = set(archive.namelist())
        assert {"README.md", "requirements.txt", "test_project.py", "conftest.py", "settings.json"} <= files
        requirements = archive.read("requirements.txt").lower()
        assert b"pytest" in requirements and b"playwright" in requirements
        for name in files:
            path = PurePosixPath(name)
            assert not path.is_absolute() and ".." not in path.parts and "\\" not in name
            assert path.suffix in {".md", ".py", ".txt", ".json"}
            data = archive.read(name)
            for private in (api_key, token, login, os.environ["CUSTOM_PASSWORD"], "SQLite format 3"):
                assert private.encode() not in data
            if path.suffix == ".py":
                assert b"qa_app" not in data
                compile(data, name, "exec")
        module = ast.parse(archive.read("test_project.py"))
        literals = {node.value for node in ast.walk(module) if isinstance(node, ast.Constant)}
        assert {label, text} <= literals
        for variable in (b"QA_PASSWORD_1", b"QA_LOGIN_1", b"CUSTOM_PASSWORD"):
            assert variable in archive.read("README.md")
            assert variable in archive.read("test_project.py")


def test_export_reuses_project_variables_and_masks_legacy_passwords(client):
    value = "project-value-that-must-stay-local"
    password = "legacy-password-that-must-stay-local"
    entry = client.post("/api/variables", json={"name":"Телефон", "value":value}).raise_for_status().json()
    for index in range(2):
        save_case(client, f"Проверка {index}", steps=[
            {"action":"fill", "title":value, "locator":{"by":"css","value":"#phone"}, "variable_id":entry["id"]},
            {"action":"fill", "title":password, "locator":{"by":"css","value":"#password"}, "value":password},
        ])
    with download(client) as archive:
        contents = b"".join(archive.read(name) for name in archive.namelist())
        assert all(text.encode() not in contents for text in (entry["id"], value, password))
        tree = ast.parse(archive.read("test_project.py"))
        variables = [node.args[1].value for node in ast.walk(tree) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Name) and node.func.id == "fill_from_env"]
        assert variables == ["QA_VAR_1", "QA_PASSWORD_1"] * 2
        assert "Телефон" in archive.read("README.md").decode()


@pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
def test_export_browser_smoke(client, tmp_path):
    visits = []
    status = "Готово"

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in {"/setup", "/cleanup"}:
                visits.append(self.path)
            html = f"""<label>Логин<input></label>
                       <section id="work"><label>Логин<input></label></section>
                       <label>Город<input></label>
                       <output>{status}</output>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    folder = tmp_path / "export"
    browser = os.getenv("QA_BROWSER") or ("msedge" if os.name == "nt" else "chromium")
    client.put("/api/settings/browsers", json={"browser": browser, "assertion_timeout_s": 1}).raise_for_status()
    env = {**os.environ, "QA_HEADLESS": "1", "QA_BROWSER": browser, "QA_LOGIN_1": "tester", "PYTHONUTF8": "1",
           "QA_VAR_1": "Москва", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    for key in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "QA_DATA_DIR", "QA_KEY_DIR"):
        env.pop(key, None)

    def run():
        return subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=folder, env=env, timeout=90,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as site:
        url = f"http://127.0.0.1:{site.server_port}"
        login = {"by": "label", "value": "Логин", "within": {"by": "css", "value": "#work"}}
        city = {"by": "label", "value": "Город"}
        variable = client.post("/api/variables", json={"name":"Город","value":"Казань"}).raise_for_status().json()
        save_case(client, "Подготовить", role="precondition", scope="all", url=url + "/setup", steps=[
            {"action": "fill", "title": "Ввести логин", "locator": login, "input_origin": url, "value": "recorded"},
            {"action": "fill", "title": "Ввести город", "locator": city, "variable_id": variable["id"]},
        ])
        cleanup = save_case(client, "Сбросить", role="postcondition", url=url + "/cleanup")
        save_case(client, "Проверить", url=url, postconditions=[cleanup], steps=[
            {"action": "has_value", "title": "Логин", "locator": login, "value": "tester"},
            {"action": "has_value", "title": "Город", "locator": city, "value": "Москва"},
            {"action": "nonempty_text", "title": "Статус заполнен", "locator": {"by": "css", "value": "output"}},
            {"action": "has_text", "title": "Статус", "locator": {"by": "css", "value": "output"}, "value": status},
        ])
        with download(client) as archive:
            archive.extractall(folder)
        thread = Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            success = run()
            assert success.returncode == 0 and "1 passed" in success.stdout, success.stdout
            assert visits == ["/setup", "/cleanup"]
            visits.clear()
            status = "Ошибка"
            failure = run()
            assert failure.returncode == 1 and "1 failed" in failure.stdout, failure.stdout
            assert "Ошибка" in failure.stdout and "ERROR at teardown" not in failure.stdout, failure.stdout
            assert visits == ["/setup", "/cleanup"]
        finally:
            site.shutdown()
            thread.join()
