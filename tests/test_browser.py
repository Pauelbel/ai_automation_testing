"""Run with QA_BROWSER_SMOKE=1. Uses a new app/database, not the person's preview."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser and Allure 3")


@pytest.fixture
def server(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ,"QA_DATA_DIR":str(tmp_path),"PYTHONUTF8":"1"}
    with open(tmp_path / "server.log","wb") as log:
        proc = subprocess.Popen([sys.executable,"-m","uvicorn","qa_app.main:app","--host","127.0.0.1","--port",str(port)],
                                env=env,stdout=log,stderr=log)
        try:
            with httpx.Client(trust_env=False, timeout=1) as client:
                for _ in range(60):
                    if proc.poll() is not None:
                        pytest.fail((tmp_path / "server.log").read_text(encoding="utf-8"))
                    try:
                        if client.get(url+"/api/cases").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(.2)
                else:
                    pytest.fail("Test server did not start")
            yield url, tmp_path
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def test_full_browser_workflow(server):
    base, folder = server
    demo = base + "/demo"
    before = {"name":"Открыть стенд", "url":demo, "role":"precondition",
              "steps":[{"title":"Развернуть тестовую страницу","action":"goto","value":demo}]}
    broken = {"name":"Демо с ожидаемым падением", "url":demo,
              "steps":[{"title":"Проверить отсутствующую кнопку","action":"visible",
                        "locator":{"by":"role","value":"button","name":"Такой кнопки нет"}}]}
    with httpx.Client(base_url=base, trust_env=False, timeout=60) as client:
        before_res = client.post("/api/cases",json=before)
        before_res.raise_for_status()
        broken["precondition"] = before_res.json()["id"]
        client.post("/api/cases",json=broken).raise_for_status()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
            try:
                page = browser.new_page(viewport={"width":390,"height":850}, accept_downloads=True)
                page.goto(base, wait_until="domcontentloaded")
                page.get_by_role("button",name="Добавить демо").click()
                expect(page.get_by_text("Демо добавлено и выбрано для запуска.")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth") == 390
                page.get_by_role("checkbox",name="Выбрать Демо с ожидаемым падением").check()
                page.get_by_role("button",name="Запустить выбранные").click()
                expect(page.get_by_text("Прогон завершён.")).to_be_visible(timeout=55_000)
                expect(page.get_by_text("Демо с ожидаемым падением · Упал")).to_be_visible()
                page.get_by_text("Демо с ожидаемым падением · Упал").click()
                expect(page.get_by_text("Развернуть тестовую страницу · прошёл")).to_be_visible()
                expect(page.get_by_alt_text("Скриншот падения")).to_be_visible()
                with page.expect_download() as downloaded:
                    page.get_by_role("link",name="Скачать Allure HTML").click()
                assert downloaded.value.suggested_filename.endswith(".html")
                content = Path(downloaded.value.path()).read_text(encoding="utf-8")
                assert len(content) > 10000 and "https://www.googletagmanager.com/gtag/js" not in content
                page.route("**/api/ollama/suggest", lambda route: route.fulfill(json={
                    "candidate":{"by":"role","value":"button","name":"Включить проверку","exact":True},
                    "verification":{"matches":1,"visible":True},
                }))
                page.get_by_role("button",name="Подобрать локатор в Ollama").click()
                page.get_by_role("button",name="Предложить локатор").click()
                page.get_by_role("button",name="Открыть в редакторе").click()
                expect(page.get_by_label("Доступное имя")).to_have_value("Включить проверку")
                old_case = next(x for x in client.get("/api/cases").json() if x["name"]==broken["name"])
                assert old_case["steps"][0]["locator"]["name"] == "Такой кнопки нет"
                page.get_by_role("button",name="Сохранить тест").click()
                expect(page.get_by_text("Тест сохранён.")).to_be_visible()
                updated = next(x for x in client.get("/api/cases").json() if x["name"]==broken["name"])
                assert updated["steps"][0]["locator"]["name"] == "Включить проверку"
            finally:
                browser.close()

        first = client.get("/api/runs").json()[0]
        assert [x["status"] for x in first["tests"]].count("passed") == 1
        assert [x["status"] for x in first["tests"]].count("failed") == 1
        base_res = client.post("/api/runs",json={"tests":[next(x["case_id"] for x in first["tests"] if x["status"]=="passed")]})
        base_res.raise_for_status()
        second = base_res.json()
        assert second["report"] and len(second["tests"]) == 1
        for run, count in [(first, 2), (second, 1)]:
            artifact = folder / "runs" / run["id"] / "allure-results"
            files = list(artifact.glob("*-result.json"))
            assert len(files) == count
            histories = {json.loads(f.read_text(encoding="utf-8"))["historyId"] for f in files}
            assert len(histories) == count


def test_real_codegen_writes_a_recording(server, monkeypatch):
    from qa_app.recording import Recorder

    base, _ = server
    monkeypatch.setenv("PWTEST_CLI_IS_UNDER_TEST", "1")
    monkeypatch.setenv("PWTEST_CLI_HEADLESS", "1")
    monkeypatch.setenv("PWTEST_CLI_EXIT_AFTER_TIMEOUT", "2200")
    recorder = Recorder()
    try:
        recorder.start(base + "/demo", "msedge" if os.name == "nt" else "")
        assert recorder.process.wait(timeout=20) == 0
        test = recorder.finish("Запись Playwright")
        assert test.steps[0].action == "goto" and test.steps[0].value == base + "/demo"
    finally:
        if recorder.process is not None and recorder.process.poll() is None:
            recorder.process.terminate()
            recorder.process.wait(timeout=10)
        recorder.clear()
