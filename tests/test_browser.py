"""Run with QA_BROWSER_SMOKE=1. Uses a new app/database, not the person's preview."""
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from zipfile import ZipFile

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
    env = {**os.environ,"QA_DATA_DIR":str(tmp_path),"QA_KEY_DIR":str(tmp_path/"profile"),
           "PYTHONUTF8":"1", "QA_CAPTURE_TEST_HEADLESS":"1", "QA_CAPTURE_TEST_ACTIONS":"1"}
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
        demo_case = client.post("/api/demo-case")
        demo_case.raise_for_status()
        demo_name = demo_case.json()["name"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
            try:
                page = browser.new_page(viewport={"width":390,"height":850}, accept_downloads=True)
                page.goto(base, wait_until="domcontentloaded")
                scenarios = page.get_by_role("table", name="Тесты")
                expect(scenarios).to_be_visible()
                actions = page.locator(".case-grid .case-row-actions")
                expect(actions).to_have_count(3)
                for label in ("Править ", "Посмотреть код "):
                    control = scenarios.get_by_role("button", name=label+demo_name, exact=True)
                    expect(control).to_have_attribute("title", label+demo_name)
                    expect(control).to_have_text("")
                    expect(control.locator("svg")).to_be_visible()
                positions = actions.evaluate_all("""rows => rows.map(row => {
                  const {left,right} = row.parentElement.getBoundingClientRect();
                  const buttons = [...row.querySelectorAll('button')].map(b => b.getBoundingClientRect());
                  return {x:buttons.map(b=>b.left), fits:buttons.length===3 &&
                    buttons.every(b=>b.top===buttons[0].top && b.left>=left && b.right<=right)};
                })""")
                assert all(p["fits"] and p["x"] == positions[0]["x"] for p in positions)
                expect(page.locator("#bulk-actions")).to_be_hidden()
                recorder = page.locator("#project-top").get_by_role("button", name="Записать тест")
                expect(page.locator("#project-top").get_by_role("button", name="Удалить проект")).to_have_count(0)
                header = page.locator("#tests-heading")
                expect(header.get_by_role("heading",name="Тесты",exact=True)).to_be_visible()
                assert header.bounding_box()["y"] > page.locator(".project-tabs").first.bounding_box()["y"]
                expect(header.locator("#case-count")).to_have_text("3")
                expect(header.locator(".case-ring")).to_have_text(["2","1","0"])
                recorder.click()
                setup = page.get_by_role("dialog", name="Запись теста")
                expect(setup.get_by_label("URL стенда")).to_be_focused()
                setup.get_by_role("button", name="Закрыть").click()
                conditions = page.get_by_role("table", name="Предусловия")
                expect(conditions.get_by_role("row")).to_have_count(2)
                expect(conditions.get_by_role("checkbox")).to_have_count(0)
                expect(page.get_by_role("table", name="Постусловия")).to_be_visible()
                assert page.get_by_role("table").evaluate_all("(tables) => tables.map(t => t.getAttribute('aria-label'))") == ["Предусловия","Постусловия","Тесты"]
                page.get_by_role("checkbox", name="Выбрать "+demo_name, exact=True).check()
                expect(page.get_by_text("Выбрано: 1")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth") == 390
                expect(page.get_by_role("searchbox")).to_have_count(0)
                page.get_by_role("checkbox", name="Выбрать все видимые тесты").check()
                expect(page.get_by_text("Выбрано: 2")).to_be_visible()
                expect(page.get_by_role("checkbox",name="Выбрать Демо с ожидаемым падением")).to_be_checked()
                controls = page.locator("#folder-tests > .folder-heading + #bulk-actions")
                expect(controls).to_be_visible()
                expect(page.locator("#bulk-actions + #case-pages + #cases")).to_be_visible()
                expect(controls).to_have_css("position", "static")
                expect(controls.get_by_text("Выбрано: 2")).to_be_visible()
                controls.get_by_role("link", name="Настройки прогона").click()
                expect(page.locator("#browsers")).to_be_visible()
                tabs = page.get_by_role("navigation", name="Вкладки проекта")
                expect(tabs.get_by_role("link", name="Настройки", exact=True)).to_have_attribute("aria-current", "page")
                expect(page.locator("#recorder-entry")).to_be_hidden()
                tabs.get_by_role("link", name="Тесты", exact=True).click()
                expect(controls.get_by_text("Выбрано: 2")).to_be_visible()
                expect(recorder).to_be_visible()
                controls.get_by_role("button", name="Снять выбор").click()
                expect(controls).to_be_hidden()
                expect(scenarios.get_by_role("checkbox", checked=True)).to_have_count(0)
                page.get_by_role("checkbox", name="Выбрать все видимые тесты").check()
                controls.get_by_role("button",name="Запустить выбранные").click()
                expect(page.get_by_text("Прогон завершён.")).to_be_visible(timeout=55_000)
                expect(scenarios.get_by_role("img", name="Ошибка")).to_be_visible()
                page.get_by_role("link", name="Результаты", exact=True).click()
                expect(page.get_by_role("table", name="Прогоны")).to_be_visible()
                toggle = page.get_by_role("button", name="Подробности прогона от", exact=False)
                expect(toggle).to_have_attribute("aria-expanded", "true")
                toggle.click()
                expect(page.get_by_text("Демо с ожидаемым падением · Упал")).to_be_hidden()
                toggle.click()
                page.locator("#run-filter").select_option("passed")
                expect(page.get_by_text("Нет прогонов с таким статусом.")).to_be_visible()
                page.locator("#run-filter").select_option("failed")
                assert page.evaluate("document.documentElement.scrollWidth") == 390
                expect(page.get_by_text("Демо с ожидаемым падением · Упал")).to_be_visible()
                page.get_by_text("Демо с ожидаемым падением · Упал").click()
                expect(page.get_by_text("Развернуть тестовую страницу · прошёл")).to_be_visible()
                expect(page.get_by_alt_text("Скриншот падения")).to_be_visible()
                expect(page.locator(".test-result li img.capture")).to_be_visible()
                with page.expect_popup() as opened:
                    page.get_by_role("link",name="Открыть отчёт").click()
                report_page=opened.value
                expect(report_page.locator("body")).to_contain_text("UI-автотесты",timeout=12000)
                report_page.close()
                with page.expect_download() as downloaded:
                    page.get_by_role("link",name="Скачать Allure HTML").click()
                assert downloaded.value.suggested_filename.endswith(".html")
                content = Path(downloaded.value.path()).read_text(encoding="utf-8")
                assert len(content) > 10000 and "https://www.googletagmanager.com/gtag/js" not in content
                expect(page.get_by_role("button",name="Подобрать локатор",exact=False)).to_have_count(0)
                old_case = next(x for x in client.get("/api/cases").json() if x["name"]==broken["name"])
                assert old_case["steps"][0]["locator"]["name"] == "Такой кнопки нет"
            finally:
                browser.close()

        first = client.get("/api/runs").json()[0]
        assert [x["status"] for x in first["tests"]].count("passed") == 1
        assert [x["status"] for x in first["tests"]].count("failed") == 1
        assert all("repair" not in x for x in first["tests"])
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


def test_project_fixtures_and_selected_fixtures_share_state_during_recording_and_failure_cleanup(server):
    base, folder = server
    url = base + "/demo"
    click = {"title":"Включить", "action":"click", "locator":{"by":"role","value":"button","name":"Включить проверку"}}
    enabled = {"title":"Проверить состояние", "action":"has_text", "locator":{"by":"role","value":"status"},
               "value":"Проверка включена"}
    wrong = dict(enabled, value="Несуществующее состояние")
    with httpx.Client(base_url=base, trust_env=False, timeout=40) as client:
        def create(name, role, step, **extra):
            response = client.post("/api/cases", json={"name":name,"role":role,"url":url,"steps":[step],**extra})
            response.raise_for_status()
            return response.json()["id"]

        shared = create("Общая подготовка", "precondition", click, scope="all")
        selected = create("Личная подготовка", "precondition", enabled)
        cleanup = create("Личная уборка", "postcondition", wrong)
        final = create("Общая уборка", "postcondition", enabled, scope="all")
        group = client.post("/api/groups", json={"name":"Записи"}).json()["id"]
        prefs = client.get("/api/settings/browsers").json()
        client.put("/api/settings/browsers", json={"browser":prefs["browser"],"assertion_timeout_s":1}).raise_for_status()
        client.put("/api/project/config", json={"allure_template":"compact"}).raise_for_status()
        client.post("/api/recording/start", json={"url":url,"group":group,"preconditions":[shared,selected],
                    "with_conditions":True}).raise_for_status()
        marker = folder / "recording-draft" / "test-captured"
        for _ in range(120):
            if marker.exists():
                break
            time.sleep(.1)
        assert marker.exists()
        client.post("/api/recording/stop").raise_for_status()
        for _ in range(100):
            if client.get("/api/recording").json()["status"] == "finished":
                break
            time.sleep(.1)
        draft = client.get("/api/recording/draft").json()["case"]
        assert [s["action"] for s in draft["steps"]] == ["click"]
        assert draft["group"] == group and draft["preconditions"] == [shared, selected]
        display = draft.pop("recording_display")
        saved = client.post("/api/recording/save", json={**draft,"group":None}).raise_for_status().json()
        assert saved["group"] == group
        assert saved["recording_display"] == display
        edited = client.put("/api/cases/"+saved["id"], json={**draft,"name":"После правки"}).raise_for_status().json()
        assert edited["recording_display"] == display
        broken = create("Падение", "test", wrong, preconditions=[shared,selected], postconditions=[final,cleanup])
        response = client.post("/api/runs", json={"tests":[broken]})
        response.raise_for_status()
        result = response.json()["tests"][0]
        assert [s["name"] for s in result["preconditions"]] == ["Предусловие: Общая подготовка", "Предусловие: Личная подготовка"]
        assert [s["status"] for s in result["preconditions"]] == ["passed","passed"]
        assert result["steps"][0]["status"] == "failed"
        assert [s["name"] for s in result["postconditions"]] == ["Постусловие: Личная уборка", "Постусловие: Общая уборка"]
        assert [s["status"] for s in result["postconditions"]] == ["failed","passed"]


def test_real_codegen_writes_a_recording(server, monkeypatch):
    from qa_app.recording import parse_recording

    base, folder = server
    url = base + "/demo"
    output = folder / "recording.py"
    monkeypatch.setenv("PWTEST_CLI_IS_UNDER_TEST", "1")
    monkeypatch.setenv("PWTEST_CLI_HEADLESS", "1")
    monkeypatch.setenv("PWTEST_CLI_EXIT_AFTER_TIMEOUT", "2200")
    args = [sys.executable, "-m", "playwright", "codegen", "--target", "python-pytest", "--output", str(output)]
    if os.name == "nt":
        args.extend(["--channel", "msedge"])
    subprocess.run([*args, "--", url], check=True, timeout=20, stdin=subprocess.DEVNULL)
    test = parse_recording(output.read_text(encoding="utf-8-sig"), url, "Запись Playwright")
    assert test.steps[0].action == "goto" and test.steps[0].value == url


@pytest.mark.parametrize("width", [390, 1280])
def test_recorder_controls_align(server, width):
    base, _ = server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page(viewport={"width": width, "height": 850})
            page.goto(base, wait_until="domcontentloaded")
            trigger=page.locator("#open-recorder")
            expect(trigger).to_have_text("Записать тест")
            expect(page.get_by_role("dialog")).to_have_count(0)
            trigger.click()
            modal=page.get_by_role("dialog",name="Запись теста")
            modal.get_by_label("URL стенда").fill(base+"/demo")
            modal.get_by_role("button",name="Начать запись").click()
            stop=modal.get_by_role("button",name="Остановить",exact=True)
            save=modal.get_by_role("button",name="Сохранить тест")
            expect(stop).to_be_enabled()
            expect(save).to_be_enabled(timeout=15000)
            assert stop.bounding_box()["y"] == pytest.approx(save.bounding_box()["y"])
            assert page.evaluate("document.documentElement.scrollWidth") == width
            modal.get_by_role("textbox",name="Название",exact=True).fill("Быстрое сохранение")
            save.click()
            expect(modal).to_be_hidden(timeout=12000)
            expect(page.get_by_role("button",name="Быстрое сохранение",exact=True)).to_be_visible()
        finally:
            browser.close()

@pytest.mark.parametrize("width", [320, 1280])
def test_recording_displays_full_names_and_locators(server, width):
    base, _ = server
    title = "Проверка" * 22
    selector = "#" + "элемент" * 140
    step = {"action":"click","title":title,"locator":{"by":"css","value":selector}}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page(viewport={"width":width,"height":750})
            state = {"status":"recording","workflow":"draft","steps":[step]}
            page.route("**/api/recording",lambda route:route.fulfill(json=state))
            page.route("**/api/recording/draft",lambda route:route.fulfill(json={
                "case":{"name":title,"url":base,"steps":[step]},"skipped":0}))
            page.goto(base)
            page.get_by_role("button",name="Вернуться к записи").click()
            dialog = page.get_by_role("dialog",name="Запись теста")
            name = dialog.get_by_role("textbox",name="Название",exact=True)
            name.fill(title)
            fits = "e => e.scrollHeight <= e.clientHeight+1 && e.scrollWidth <= e.clientWidth+1"
            assert name.evaluate(fits)
            row = dialog.get_by_role("row").filter(has_text=title)
            expect(row.get_by_text("CSS: "+selector,exact=True)).to_be_visible()
            assert row.locator("td span,td code").evaluate_all(
                "(nodes) => nodes.every(e => e.scrollWidth <= e.clientWidth+1 && e.scrollHeight <= e.clientHeight+1)")
            assert dialog.locator(".table-wrap").evaluate(fits)
            row.get_by_role("button",name="Править шаг 1").click()
            field = page.get_by_role("textbox",name="Название шага")
            assert field.evaluate(fits)
            page.get_by_role("button",name="Применить",exact=True).click()
            state["status"]="finished"
            dialog=page.get_by_role("dialog",name="Черновик теста")
            row=dialog.locator("#step-list .step-row")
            expect(row).to_contain_text(selector)
            expect(row.locator(".step-title")).to_have_text(title)
            assert dialog.locator("#step-list").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
            row.get_by_role("button",name="Править шаг 1",exact=True).click()
            step=page.locator("#step-dialog")
            assert step.get_by_label("Описание в отчёте").evaluate(fits)
            assert step.get_by_role("textbox", name="Локатор", exact=True).evaluate(fits)
        finally:
            browser.close()


def test_guided_table_gives_long_css_room(server):
    base, _ = server
    selector = "header:nth-of-type(1) > div:nth-of-type(1) > div:nth-of-type(2) > nav:nth-of-type(1) > a:nth-of-type(2)"
    step = {"action":"click", "title":"Нажать ссылку «Рейтинг»", "locator":{"by":"css","value":selector}}
    state = {"status":"recording", "workflow":"draft", "steps":[step],
             "guided":{"phase":"pending","number":1,"text":step["title"]}}
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
            page = browser.new_page(viewport={"width":784, "height":945})
            page.route("**/api/recording", lambda route:route.fulfill(json=state))
            page.goto(base)
            page.get_by_role("button", name="Вернуться к записи").click()
            table = page.get_by_role("table", name="Шаги записи")
            cells = table.locator("tbody td")
            expect(cells.nth(2)).to_have_text("CSS: "+selector)
            assert cells.nth(2).bounding_box()["width"] >= table.bounding_box()["width"] * .5
            assert cells.nth(1).bounding_box()["width"] >= 210
            assert cells.nth(2).bounding_box()["height"] < 80
            page.set_viewport_size({"width":390,"height":845})
            assert cells.nth(2).bounding_box()["y"] > cells.nth(1).bounding_box()["y"]


@pytest.mark.parametrize("already_paused", [False, True])
def test_pencil_with_running_older_recorder(server, already_paused):
    base, _ = server
    step = {"action":"has_text","title":"Проверить текст","value":"Products","locator":{"by":"css","value":"#header"}}
    inspector = {"paused":already_paused,"version":"a"*32}
    state = {"status":"recording","workflow":"draft","steps":[step],"inspector":inspector,
             "guided":{"phase":"paused" if already_paused else "pending","number":2,"text":"Проверить текст"}}
    commands = []

    def tool(route):
        body = route.request.post_data_json
        if "version" in body:
            route.fulfill(status=422,json={"detail":"Проверьте поля: "})
            return
        commands.append(body["mode"])
        inspector["paused"] = body["mode"] == "pause"
        state["guided"]["phase"] = "paused" if inspector["paused"] else "pending"
        route.fulfill(json={"inspector":inspector})

    def save(route):
        body = route.request.post_data_json
        assert body["version"] == inspector["version"] and body["index"] == 0
        step["title"] = body["title"]
        inspector["version"] = "b"*32
        route.fulfill(json={"updated":True})

    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.route("**/api/recording",lambda route:route.fulfill(json=state))
        page.route("**/api/recording/tool",tool)
        page.route("**/api/recording/edit-step",save)
        page.route("**/api/recording/locator-options",lambda route:route.fulfill(json={"token":"base","options":[]}))
        page.goto(base)
        page.get_by_role("button",name="Вернуться к записи").click()
        page.get_by_role("button",name="Править шаг 1").click()
        dialog = page.locator("#live-step-dialog")
        dialog.get_by_label("Название шага").fill("Проверить заголовок")
        dialog.get_by_role("button",name="Применить").click()
        expect(dialog).to_be_hidden()
        expect(page.locator("#live-steps")).to_contain_text("Проверить заголовок")
        assert commands == (["pause"] if already_paused else ["pause","record"])


def test_manual_locator_keeps_the_selected_scope_and_filters_across_tabs(server):
    base, _ = server
    step = {"action":"click","title":"Сохранить","locator":{"by":"css","value":"#old"}}
    state = {"status":"recording","workflow":"draft","steps":[step]}
    selected = {"by":"role","value":"button","name":"Сохранить","exact":False,
                "within":{"by":"css","value":"#work"},"has":{"by":"css","value":"svg"},"has_text":"Сохранить"}
    checked = []

    def check(route):
        checked.append(route.request.post_data_json)
        route.fulfill(json={"matches":1, "visible":True, "highlighted":True})

    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page(viewport={"width":320,"height":680})
        page.route("**/api/recording", lambda route: route.fulfill(json=state))
        page.route("**/api/recording/locator-options", lambda route: route.fulfill(json={
            "token":"base", "options":[{"locator":selected,"matches":1}]}))
        page.route("**/api/recording/check-locator", check)
        page.goto(base)
        page.get_by_role("button", name="Вернуться к записи").click()
        page.get_by_role("button", name="Править шаг 1").click()
        dialog = page.locator("#live-step-dialog")
        dialog.get_by_role("radio", name="#work").check()
        manual = dialog.get_by_role("tab", name="Ручной")
        manual.click()
        field = dialog.get_by_label("Ручной локатор")
        expect(field).to_have_value('role=button[name="Сохранить"]', timeout=2000)
        expect(dialog.locator(".locator-scope")).to_contain_text("#work")
        field.fill("text=Сохранить")
        dialog.get_by_role("button", name="Проверить локатор").click()
        expect(dialog.locator("#live-step-result")).to_contain_text("подсвечен")
        dialog.get_by_role("tab", name="Базовый").click()
        dialog.get_by_role("radio", name="Текущий").check()
        manual.click()
        dialog.get_by_role("button", name="Применить").click()
        expect(dialog).to_be_hidden()
        expected = {**selected, "by":"text", "value":"Сохранить", "name":None}
        assert checked == [expected, expected]
        expect(page.locator("#live-code-output")).to_contain_text(
            'page.locator("#work").get_by_text("Сохранить", exact=False).filter(has=page.locator("svg")).filter(has_text="Сохранить")')


def test_locator_tabs_keep_actions_and_counts_with_the_visible_list(server):
    base, _ = server
    original = {"by":"css","value":"#rating"}
    alternative = {"by":"css","value":"nav a"}
    step = {"action":"click","title":"Рейтинг","locator":original}
    state = {"status":"recording","workflow":"draft","steps":[step]}
    requests = []
    pending = []
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page = browser.new_page(viewport={"width":950,"height":720})
            page.route("**/api/recording", lambda r:r.fulfill(json=state))
            page.route("**/api/recording/locator-options", lambda r:r.fulfill(json={
                "model":"test","token":"base","options":[{"locator":original,"matches":1}]}))
            def suggest(route):
                requests.append(route.request.post_data_json["token"])
                pending.append(route)
            page.route("**/api/recording/locator-ai", suggest)
            page.route("**/api/recording/locator-choice", lambda r:r.fulfill(json={
                "matches":2,"highlighted":False,"visible":False,"stale":True}))
            page.goto(base)
            page.get_by_role("button",name="Вернуться к записи").click()
            page.get_by_role("button",name="Править шаг 1").click()
            dialog = page.locator("#live-step-dialog")
            toolbar = dialog.locator(".locator-toolbar")
            options = dialog.get_by_role("radiogroup")
            expect(options).to_have_count(1)
            expect(options).to_contain_text("#rating")
            top = toolbar.bounding_box()["y"]
            expect(toolbar.get_by_role("tab")).to_have_count(3)
            assert not requests
            ai_tab=toolbar.get_by_role("tab",name="ИИ",exact=True)
            ai_tab.click()
            loading=dialog.get_by_text("ИИ обрабатывает запрос",exact=False)
            expect(loading).to_be_visible()
            toolbar.get_by_role("tab",name="Базовый").click()
            expect(options).to_contain_text("#rating")
            ai_tab.click()
            expect(loading).to_be_visible()
            payload={"token":"ai","options":[{"locator":alternative,"matches":1}]}
            pending.pop().fulfill(json=payload)
            expect(options).to_contain_text("nav a")
            expect(options).to_have_count(1)
            expect(options.locator(".locator-count")).to_have_text("Совпадений: 1")
            options.get_by_role("button",name="Проверить").click()
            expect(options.locator(".locator-count")).to_have_text("Совпадений: 2")
            expect(dialog.locator("#live-step-result")).to_contain_text("Страница изменилась")
            toolbar.get_by_role("tab",name="Базовый").click()
            expect(options).to_contain_text("#rating")
            ai_tab.click()
            expect(options.locator(".locator-count")).to_have_text("Совпадений: 2")
            assert requests == ["base"]
            toolbar.get_by_role("button",name="Обновить").click()
            expect(loading).to_be_visible()
            pending.pop().fulfill(json=payload)
            expect(options).to_contain_text("nav a")
            expect(options.locator(".locator-count")).to_have_text("Совпадений: 1")
            assert requests == ["base","base"]
            toolbar.get_by_role("tab",name="Ручной").click()
            expect(options).to_have_count(0)
            assert toolbar.bounding_box()["y"] == pytest.approx(top)
            dialog.get_by_label("Ручной локатор").fill("#ignore")
            page.set_viewport_size({"width":320,"height":650})
            for name in ("Ручной","ИИ","Базовый"):
                toolbar.get_by_role("tab",name=name).click()
                assert dialog.locator("#live-step-body").evaluate("e=>e.scrollWidth<=e.clientWidth")
            dialog.get_by_role("button",name="Применить",exact=True).click()
            expect(page.locator("#live-code-output")).to_contain_text("#rating")


@pytest.mark.parametrize("width", [320, 390, 768, 1024, 1440])
def test_project_navigation_stays_in_place(server, width):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        case = client.post("/api/demo-case").raise_for_status().json()
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(base)
        tabs = page.get_by_role("navigation", name="Вкладки проекта")
        links = tabs.get_by_role("link")
        expect(links).to_have_text(["Тесты", "Результаты", "Настройки"])
        def tab(key):
            return tabs.locator(f'[data-tab="{key}"]')
        expect(tab("settings")).to_have_attribute("href", "#browsers")
        expect(tab("tests")).to_have_attribute("aria-current", "page")
        expect(page.locator("#test-count")).to_have_text("1")
        def positions():
            return links.evaluate_all(
                "links => links.map(a => { const r = a.getBoundingClientRect(); return [r.x,r.y,r.width,r.height] })")
        original = positions()
        assert len({y for _, y, _, _ in original}) == 1
        page.get_by_role("checkbox", name="Выбрать " + case["name"], exact=True).check()
        controls = page.locator("#bulk-actions")
        expect(controls).to_be_visible()
        assert controls.evaluate("""panel => {
            const bounds = panel.getBoundingClientRect();
            return bounds.top >= document.querySelector('#condition-tables').getBoundingClientRect().bottom &&
                   bounds.bottom <= document.querySelector('#cases').getBoundingClientRect().top &&
                   panel.scrollWidth <= panel.clientWidth;
        }""")
        # Selecting a row may scroll a small viewport. Compare navigation from its original scroll position.
        page.evaluate("window.scrollTo(0, 0)")
        assert positions() == original
        for key in ("runs", "settings", "tests", "tests"):
            tab(key).click()
            expect(tab(key)).to_have_attribute("aria-current", "page")
            expect(tabs.locator('[aria-current="page"]')).to_have_count(1)
            heading = "#project-settings h1" if key == "settings" else f"#{key} .project-heading"
            expect(page.locator(heading)).to_be_visible()
            assert positions() == original
            assert links.evaluate_all("links => links.every(a => a.scrollWidth <= a.clientWidth)")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(controls).to_be_visible()


def test_project_tabs_keep_runs_separate(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        client.post("/api/demo-case").raise_for_status()
        client.post("/api/projects", json={"name":"Другой стенд"}).raise_for_status()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page(viewport={"width":1280,"height":850})
            page.goto(base, wait_until="domcontentloaded")
            expect(page.get_by_role("table", name="Тесты")).to_be_visible()
            page.get_by_role("button", name="Другой стенд", exact=True).click()
            expect(page.get_by_text("Тестов пока нет. Нажми «Записать тест».")).to_be_visible()
            expect(page.locator("#group-filter, #new-group, #case-search")).to_have_count(0)
            tabs = page.get_by_role("navigation", name="Вкладки проекта")
            tabs.get_by_role("link", name="Результаты").click()
            expect(page.get_by_text("Прогонов пока нет.")).to_be_visible()
            page.get_by_role("button", name="Основной", exact=True).click()
            expect(tabs.get_by_role("link", name="Тесты", exact=True)).to_have_attribute("aria-current","page")
            expect(page.get_by_role("table", name="Тесты")).to_be_visible()
        finally:
            browser.close()


def test_export_download_in_project_settings(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        project = client.post("/api/projects", json={"name":"Экспортируемый проект"}).json()
        headers = {"X-QA-Project":project["id"]}
        client.post("/api/cases", headers=headers, json={
            "name":"Тест из второго проекта", "url":base + "/demo",
            "steps":[{"action":"goto","title":"Открыть стенд","value":base + "/demo"}],
        }).raise_for_status()
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page(viewport={"width":390, "height":850}, accept_downloads=True)
        page.goto(base + "/#export")
        download = page.get_by_role("button", name="Скачать ZIP")
        expect(download).to_be_disabled()
        expect(page.locator("#export-count")).to_contain_text("нет автотестов")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name=project["name"], exact=True).click()
        page.get_by_role("link", name="Настройки", exact=True).click()
        page.get_by_role("link", name="Экспорт", exact=True).click()
        expect(download).to_be_enabled()
        expect(page.locator("#export-count")).to_have_text("Автотестов в проекте: 1")
        page.route("**/api/export/tests.zip", lambda route:route.fulfill(
            status=422, json={"detail":"Ошибка сборки тестов."}), times=1)
        download.click()
        expect(page.locator("#notice")).to_have_text("Ошибка сборки тестов.")
        expect(download).to_be_enabled()
        with page.expect_download() as result:
            download.click()
        expect(page.locator("#notice")).to_be_hidden()
        assert result.value.suggested_filename == "playwright-tests.zip"
        with ZipFile(result.value.path()) as archive:
            assert "Тест из второго проекта" in archive.read("test_project.py").decode("utf-8")
        expect(download).to_be_enabled()


def test_folder_workflow_with_paging_conditions_and_run(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False, timeout=30) as client:
        url = base + "/demo"
        def create(name, **kwargs):
            return client.post("/api/cases", json={"name": name, "url": url,
                "steps": [{"action":"goto", "title":name, "value":url}], **kwargs}).raise_for_status().json()
        for index in range(51):
            create(f"Страница {index}")
        first, second = create("Форма"), create("Корзина")
        shared = create("Общий вход", role="precondition", scope="all")
        assigned = create("Подготовка заказа", role="precondition")
        client.put("/api/project/config", json={"url":url, "allure_template":"compact"}).raise_for_status()
        with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
            page = browser.new_page(viewport={"width":1280, "height":900})
            requested = []
            page.on("request", lambda request: requested.append(request.url))
            page.goto(base)
            sidebar = page.locator(".sidebar")
            page.get_by_role("checkbox", name="Выбрать все видимые тесты").check()
            expect(page.locator("#run-selection-limit")).to_be_visible()
            expect(page.locator("#start-run")).to_be_disabled()
            expect(page.locator("#move-selected")).to_be_enabled()
            expect(page.locator("#assign-selected")).to_be_enabled()
            page.locator("#clear-selection").click()
            page.locator("#case-pages").get_by_role("button", name="Далее").click()
            expect(page.locator("#case-pages").get_by_label("Страница")).to_have_value("2")
            expect(page.get_by_role("checkbox", name="Выбрать Страница 0", exact=True)).to_be_visible()
            for action, name in [("Создать папку","Каталог"), ("Создать подпапку","Оформление")]:
                sidebar.locator(".project-item[aria-pressed=true]" if action == "Создать папку" else ".folder-link[aria-pressed=true]").hover()
                sidebar.get_by_role("button", name=action, exact=True).click()
                page.locator("#dialog-input").fill(name)
                page.locator("#dialog-submit").click()
                expect(page.locator("#folder-heading")).to_have_text(name)
            folders = {f["name"]: f for f in client.get("/api/folders").json()}
            target = folders["Оформление"]["id"]
            assert folders["Оформление"]["parent_id"] == folders["Каталог"]["id"]
            sidebar.locator(".project-item[aria-pressed=true]").click()
            for item in (first, second):
                page.get_by_role("checkbox", name="Выбрать " + item["name"], exact=True).check()
            page.locator("#assign-selected").click()
            page.locator("#assign-condition").select_option(assigned["id"])
            page.locator("#operation-submit").click()
            expect(page.locator("#folder-operation")).to_be_hidden()
            page.locator("#move-selected").click()
            page.locator("#folder-destination").select_option(target)
            page.locator("#operation-submit").click()
            expect(page.locator("#folder-operation")).to_be_hidden()
            sidebar.get_by_role("button", name="Оформление", exact=True).click()
            expect(page.locator("#cases tbody tr")).to_have_count(2)
            for info in page.locator("#cases .case-info").all():
                expect(info.locator(".case-inherited")).to_contain_text("Общий вход")
                expect(info.locator(".case-source")).to_have_text("Наследуется от проекта")
                expect(info.get_by_role("combobox")).to_have_value(assigned["id"])
                expect(info.locator("option:checked")).to_have_text("Подготовка заказа")
            page.get_by_role("button", name="Править Форма", exact=True).click()
            expect(page.locator("#case-condition-summary")).to_contain_text("От проекта: Общий вход")
            expect(page.locator("#case-condition-summary")).to_contain_text("Назначены тесту: Подготовка заказа")
            page.locator("#editor").get_by_role("button", name="Закрыть", exact=True).click()
            page.locator("#run-folder").click()
            expect(page.locator("#notice")).to_contain_text("Прогон завершён",timeout=60_000)
            expect(page.locator("#cases").get_by_role("img", name="Пройден")).to_have_count(2)
            run = client.get("/api/runs").json()[0]
            assert {test["case_id"] for test in run["tests"]} == {first["id"], second["id"]}
            assert all(test["status"] == "passed" for test in run["tests"])
            page.get_by_role("link", name="Тесты", exact=True).click()
            grip = page.get_by_role("button", name="Переместить Корзина", exact=True)
            grip.drag_to(sidebar.get_by_role("button", name="Каталог", exact=True))
            expect(page.locator("#cases tbody tr")).to_have_count(1)
            moved = client.get("/api/cases/" + second["id"]).json()
            assert moved["group"] == folders["Каталог"]["id"] and moved["preconditions"] == [assigned["id"]]
            assert shared["id"] not in moved["preconditions"]
            assert base + "/api/cases" not in requested


def test_long_conditions_fit_under_the_test_name(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        def create(name, role, **fields):
            return client.post("/api/cases", json={"name":name, "role":role, "url":base+"/demo",
                "steps":[{"title":"Открыть стенд", "action":"goto", "value":base+"/demo"}],
                **fields}).raise_for_status().json()["id"]

        shared = create("Вход", "precondition", scope="all")
        long_name = "Подготовить заказ " + "А" * 110
        other = create(long_name, "precondition")
        first = create("Убрать товар", "postcondition")
        second = create("Выйти", "postcondition")
        key = create("Карточка заказа", "test", preconditions=[shared,other], postconditions=[first,second])

    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page(viewport={"width":780, "height":850})
        page.route("**/api/runs/progress", lambda route: route.fulfill(json={key:"queued"}))
        page.goto(base + "/#tests")
        info = page.locator("#cases .case-info")
        expect(info.locator(".case-inherited")).to_have_text("Предусловие: Вход Наследуется от проекта")
        picker = info.get_by_role("combobox", name="Предусловие для Карточка заказа")
        expect(picker).to_have_value(other)
        expect(picker.locator("option")).to_have_text(["Нет", long_name])
        expect(info.get_by_role("combobox", name="Постусловие для Карточка заказа")).to_have_attribute(
            "title", "Постусловие: Убрать товар, Выйти")
        expect(page.locator("#cases .case-status")).to_have_text("В очереди")
        for width in (780, 960, 1280):
            page.set_viewport_size({"width":width, "height":850})
            assert page.locator(".case-grid").evaluate_all("grids => grids.every(g => g.scrollWidth <= g.clientWidth)")
            assert page.locator(".case-condition").evaluate_all("""fields => fields.every(field =>
                field.scrollHeight <= field.clientHeight + 1 && field.scrollWidth <= field.clientWidth + 1)""")

        picker.select_option(label="Нет")
        expect(page.get_by_text("Предусловие снято.", exact=True)).to_be_visible()
        expect(page.locator("#folder-operation")).to_be_hidden()
        page.reload()
        expect(picker).to_have_value("")
        expect(picker.locator("option:checked")).to_have_text("Нет")
        expect(info.locator(".case-inherited")).to_have_text("Предусловие: Вход Наследуется от проекта")
        saved = page.request.get(base + "/api/cases/" + key).json()
        assert saved["preconditions"] == [shared]
        assert saved["postconditions"] == [first, second]


def test_table_shows_folder_and_live_test_results(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
         pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        client.put("/api/project/config", json={"allure_template":"compact"}).raise_for_status()
        parent = client.post("/api/folders", json={"name":"Магазин"}).raise_for_status().json()
        child = client.post("/api/folders", json={"name":"Заказы", "parent_id":parent["id"]}).raise_for_status().json()
        passed = client.post("/api/demo-case").raise_for_status().json()
        failed = client.post("/api/cases", json={"name":"Несуществующий заказ", "url":base+"/demo",
            "steps":[{"title":"Найти заказ", "action":"visible", "locator":{"by":"text","value":"Нет такого заказа"}}]}).raise_for_status().json()
        page = browser.new_page()
        page.goto(base)
        table = page.get_by_role("table", name="Тесты", exact=True)
        good = table.get_by_role("row").filter(has=page.get_by_role("button", name=passed["name"], exact=True))
        bad = table.get_by_role("row").filter(has=page.get_by_role("button", name=failed["name"], exact=True))
        path = good.get_by_role("button", name="Сменить папку теста", exact=False)
        expect(path).to_have_text("В корне проекта")
        expect(table.get_by_role("columnheader", name="Статус", exact=True)).to_be_visible()
        expect(table.locator(".case-status")).to_have_text(["Не запускался", "Не запускался"])
        expect(table.get_by_role("combobox")).to_have_count(0)
        path.click()
        dialog = page.get_by_role("dialog", name="Переместить в папку")
        expect(dialog).to_be_visible()
        dialog.get_by_role("combobox", name="Папка", exact=True).select_option(child["id"])
        page.locator("#operation-submit").click()
        expect(path).to_have_text("Магазин / Заказы")
        path.click()
        expect(page.locator("#folder-destination")).to_have_value(child["id"])
        page.locator("#operation-cancel").click()
        good.get_by_role("checkbox").check()
        bad.get_by_role("checkbox").check()
        page.locator("#start-run").click()
        expect(good.get_by_role("img", name="Пройден")).to_be_visible(timeout=20_000)
        expect(bad.get_by_role("img", name="Выполняется")).to_be_visible()
        page.reload()
        expect(bad.get_by_role("img", name="Выполняется")).to_be_visible()
        expect(bad.get_by_role("img", name="Ошибка")).to_be_visible(timeout=30_000)
        page.reload()
        expect(good.get_by_role("img", name="Пройден")).to_have_text("Пройден")
        expect(bad.get_by_role("img", name="Ошибка")).to_have_text("Ошибка")
        expect(path).to_have_text("Магазин / Заказы")
        for width in (390, 1440):
            page.set_viewport_size({"width": width, "height": 850})
            for row in (good, bad):
                grip, info, status = row.locator(".case-title > *, td:nth-child(3) .case-status").evaluate_all("""items => items.map(item => {
                    const rect = item.getBoundingClientRect();
                    return rect.top + rect.height / 2;
                })""")
                assert abs(grip - info) < 1 and abs(status - info) < 1


@pytest.mark.parametrize("with_conditions", [False, True])
def test_recording_uses_selected_project_url(server, with_conditions):
    base, _ = server
    primary, target = base + "/demo", base + "/demo?env=stage"
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
         pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        if with_conditions:
            client.post("/api/cases", json={"name":"Подготовить стенд", "role":"precondition",
                "url":primary, "steps":[{"action":"goto", "title":"Подготовка", "value":primary}]}).raise_for_status()
        page = browser.new_page()
        page.goto(base + "/#project-main")
        expect(page).to_have_url(base + "/#variables")
        expect(page.locator("#variables #project-config")).to_be_visible()
        expect(page.get_by_role("link", name="Переменные", exact=True)).to_have_attribute("aria-current", "page")
        page.get_by_label("Название основного стенда").fill("Разработка")
        page.get_by_label("Основной URL стенда").fill(primary)
        page.locator("#save-project-config").click()
        cards = page.locator("#stand-list li")
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text(primary)
        page.get_by_role("button", name="Добавить URL").click()
        page.get_by_label("Название дополнительного стенда").fill("Приёмка")
        page.get_by_label("Дополнительный URL").fill(target)
        # Another session changed the report template after the address form was loaded.
        client.put("/api/project/config", json={"allure_template": "compact"}).raise_for_status()
        page.locator("#save-project-config").click()
        expect(cards).to_have_count(2)
        expect(page.locator("#notice")).to_contain_text("Адреса стендов сохранены.")
        assert client.get("/api/project/config").json()["allure_template"] == "compact"
        page.reload()
        expect(cards).to_have_count(2)
        expect(page.locator("#stand-url")).to_be_hidden()
        for card, name, url in [(cards.first, "Разработка", primary), (cards.last, "Приёмка", target)]:
            expect(card).to_be_visible()
            expect(card).to_contain_text(name)
            expect(card).to_contain_text(url)
        for width in (390, 1440):
            page.set_viewport_size({"width":width, "height":900})
            assert page.locator("#variables .panel").bounding_box()["width"] == pytest.approx(
                page.locator("#variables").bounding_box()["width"], abs=1)
            assert cards.evaluate_all("items => items.every(card => card.scrollWidth <= card.clientWidth)")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("link", name="Тесты", exact=True).click()
        page.locator("#choose-before" if with_conditions else "#open-recorder").click()
        choice = page.get_by_label("Стартовая страница")
        expect(choice).to_have_value("" if with_conditions else primary)
        assert client.get("/api/recording").json()["status"] == "idle"
        choice.select_option(label="Приёмка — " + target)
        page.locator("#record-before-form").get_by_role("button", name="Начать запись").click()
        expect(page.locator("#live-steps tbody tr")).to_have_count(2, timeout=20_000)
        page.locator("#stop-record").click()
        expect(page.get_by_role("dialog", name="Черновик теста")).to_be_visible(timeout=15_000)
        page.locator("#save-edit").click()
        expect(page.locator("#notice")).to_contain_text("Тест сохранён")
        case = next(item for item in client.get("/api/cases").json() if item["role"] == "test")
        assert case["url"] == target
        assert [(step["action"], step["value"]) for step in case["steps"]] == [("goto", target), ("click", None)]
        assert bool(case["preconditions"]) == with_conditions


def test_recording_with_project_conditions_resumes_in_original_folder(server):
    base, _ = server
    url = base + "/demo"
    with httpx.Client(base_url=base, trust_env=False, timeout=30) as client:
        folder = client.post("/api/folders", json={"name":"Покупки"}).raise_for_status().json()
        client.post("/api/cases", json={"name":"Включить режим", "role":"precondition", "scope":"all",
            "url":url, "steps":[{"action":"click", "title":"Подготовить стенд",
                "locator":{"by":"role", "value":"button", "name":"Включить проверку"}}]}).raise_for_status()
        individual = client.post("/api/cases", json={"name":"Проверить режим", "role":"precondition",
            "url":url, "steps":[{"action":"has_text", "title":"Проверить подготовку", "value":"Проверка включена",
                "locator":{"by":"role","value":"status"}}]}).raise_for_status().json()
        with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
            page = browser.new_page()
            page.goto(base)
            page.get_by_role("button", name="Покупки", exact=True).click()
            page.locator("#choose-before").click()
            expect(page.locator("#before-inherited")).to_contain_text("Включить режим")
            page.locator("#before-choice").get_by_role("checkbox",name="Проверить режим").check()
            page.locator("#record-before-form").get_by_role("button", name="Начать запись").click()
            expect(page.locator("#live-steps tbody tr")).to_have_count(1, timeout=20_000)
            page.locator("#stop-record").click()
            expect(page.get_by_role("dialog", name="Черновик теста")).to_be_visible(timeout=15_000)
            page.reload()
            page.locator("#project-list .project-item[aria-pressed=true]").click()
            page.get_by_role("button", name="Открыть черновик", exact=True).click()
            page.locator("#case-name").fill("Запись из папки")
            page.locator("#save-edit").click()
            expect(page.locator("#notice")).to_contain_text("Тест сохранён")
            page.get_by_role("button", name="Покупки", exact=True).click()
            expect(page.locator("#cases")).to_contain_text("Запись из папки")
            items = client.get("/api/case-page", params={"folder":folder["id"]}).json()["items"]
            assert len(items) == 1 and items[0]["preconditions"] == [individual["id"]]
            assert [step["action"] for step in items[0]["steps"]] == ["click"]


def test_jump_to_last_page_of_large_folder(server):
    import sqlite3

    base, directory = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        folder = client.post("/api/folders", json={"name":"Каталог"}).raise_for_status().json()
    url = base + "/demo"
    template = {"url":url, "group":folder["id"], "role":"test",
                "steps":[{"title":"Открыть","action":"goto","value":url}]}
    with sqlite3.connect(directory / "index.sqlite3") as db:
        db.execute("""WITH RECURSIVE numbers(n) AS (
            SELECT 1 UNION ALL SELECT n+1 FROM numbers WHERE n<150000
        ) INSERT INTO cases(id,content)
          SELECT printf('%032x',n),json_set(?, '$.name', 'Case '||n) FROM numbers""", (json.dumps(template),))
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        requests = []
        page.on("request",lambda request: requests.append(request.url))
        page.goto(base)
        page.locator(".sidebar").get_by_role("button",name="Каталог",exact=True).click()
        pager = page.locator("#case-pages")
        number = pager.get_by_label("Страница")
        expect(number).to_have_attribute("max","3000")
        number.fill("3000")
        with page.expect_response(lambda response: "/api/case-page?" in response.url and "page=3000" in response.url) as loaded:
            number.press("Enter")
        assert len(loaded.value.json()["items"]) == 50
        expect(page.locator("#cases tbody tr")).to_have_count(50)
        expect(page.get_by_role("checkbox",name="Выбрать Case 1",exact=True)).to_be_visible()
        expect(pager.get_by_role("button",name="Далее")).to_be_disabled()
        assert base + "/api/cases" not in requests


def test_keyboard_selection_across_pages_and_shared_assignment(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        url = base + "/demo"
        def create(name, **fields):
            return client.post("/api/cases", json={"name":name, "url":url, **fields,
                "steps":[{"title":"Открыть стенд","action":"goto","value":url}]}).raise_for_status().json()
        condition = create("Вход", role="precondition", scope="all")
        entries = [create(f"Проверка {i}") for i in range(51)]
        chosen = [entries[0], entries[-1]]
        client.post("/api/conditions/"+condition["id"]+"/assign",
                    json={"tests":[x["id"] for x in chosen], "assigned":True}).raise_for_status()
        with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page = browser.new_page(viewport={"width":1024,"height":800})
            page.goto(base)
            pick = lambda entry: page.get_by_role("checkbox", name="Выбрать "+entry["name"], exact=True)
            pick(chosen[1]).press("Space")
            pager = page.locator("#case-pages")
            pager.get_by_role("button",name="Далее").press("Enter")
            expect(pager.get_by_role("button", name="Назад")).to_be_focused()
            pick(chosen[0]).press("Space")
            expect(page.locator("#selected-count")).to_have_text("Выбрано: 2")
            pager.get_by_role("button",name="Назад").press("Enter")
            expect(pick(chosen[1])).to_be_checked()
            number = pager.get_by_label("Страница")
            number.fill("3")
            number.press("Enter")
            assert not number.evaluate("field => field.validity.valid")
            expect(pick(chosen[1])).to_be_checked()
            number.fill("2")
            number.press("Enter")
            expect(pick(chosen[0])).to_be_checked()
            expect(number).to_be_focused()
            number.fill("1")
            pager.get_by_role("button",name="Перейти").click()
            expect(pick(chosen[1])).to_be_checked()
            edit = page.get_by_role("button",name="Править "+chosen[1]["name"],exact=True)
            edit.press("Enter")
            card = page.locator("#case-condition-summary")
            expect(card).to_contain_text("Назначены тесту: Вход (также от проекта)")
            page.keyboard.press("Escape")
            page.locator("#assign-selected").press("Enter")
            expect(page.locator("#assign-mode")).to_have_value("remove")
            page.locator("#operation-submit").press("Enter")
            expect(page.locator("#folder-operation")).to_be_hidden()
            edit.press("Enter")
            expect(card).to_contain_text("От проекта: Вход")
            expect(card).to_contain_text("Назначены тесту: нет")
            for item in chosen:
                assert client.get("/api/cases/"+item["id"]).json()["preconditions"] == []


def test_sidebar_resizes_and_remembers_desktop_width(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        client.post("/api/demo-case").raise_for_status()
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page(viewport={"width":1280,"height":800})
        page.goto(base+"/#tests")
        handle = page.get_by_role("separator", name="Ширина бокового меню")
        sidebar = page.locator(".sidebar")
        expect(handle).to_be_visible(timeout=2000)
        original = sidebar.bounding_box()["width"]
        page.mouse.move(original, 250)
        page.mouse.down()
        page.mouse.move(original + 96, 300, steps=5)
        page.mouse.up()
        expect(sidebar).to_have_css("width", f"{original+96:g}px")
        page.reload()
        expect(sidebar).to_have_css("width", f"{original+96:g}px")
        handle.press("ArrowLeft")
        expect(sidebar).to_have_css("width", f"{original+86:g}px")
        page.set_viewport_size({"width":720,"height":800})
        expect(page.locator(".desk")).to_have_css("width", "480px")
        page.set_viewport_size({"width":390,"height":800})
        expect(handle).to_be_hidden()
        expect(sidebar).to_have_css("width","390px")
        page.set_viewport_size({"width":1280,"height":800})
        expect(sidebar).to_have_css("width", f"{original+86:g}px")
        row = page.locator(".case-grid tr[draggable=true]").first
        row.scroll_into_view_if_needed()
        y = row.bounding_box()["y"] + 14
        page.mouse.move(sidebar.bounding_box()["width"], y)
        page.mouse.down()
        page.mouse.move(50, y, steps=4)
        page.mouse.up()
        expect(sidebar).to_have_css("width", "170px")
        handle.dblclick()
        expect(sidebar).to_have_css("width", f"{original:g}px")
        page.reload()
        expect(sidebar).to_have_css("width", f"{original:g}px")


def test_successful_run_with_unavailable_allure_stays_passed(server):
    from qa_app.store import Store
    base, folder=server
    store=Store(folder/"index.sqlite3")
    for day in (1,2):
        data={"date":f"2026-11-0{day}T12:00:00Z","report":False,"error":None,
              "tests":[{"name":"Успешный тест","status":"passed","preconditions":[],"steps":[]}]}
        data["error" if day==1 else "report_error"]="Ошибка сборки HTML"
        store.save_run(str(day)*32,data)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page=browser.new_page()
        page.goto(base+"/#runs")
        page.locator("#run-filter").select_option("passed")
        expect(page.locator(".run-row").get_by_text("Пройден",exact=True)).to_have_count(2)
        page.get_by_text("Отчёт не собран",exact=True).first.click()
        expect(page.get_by_text("Ошибка сборки HTML").first).to_be_visible()
        page.locator("#run-filter").select_option("failed")
        expect(page.get_by_text("Нет прогонов с таким статусом.")).to_be_visible()


def test_delete_single_run_from_results(server):
    from qa_app.store import Store
    base, folder = server
    store = Store(folder/"index.sqlite3")
    for day in (1,2):
        store.save_run(str(day)*32, {"date":f"2026-11-0{day}T12:00:00Z","tests":[],"report":False,"error":"Ошибка запуска"})
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page=browser.new_page()
        page.goto(base+"/#runs")
        page.locator("#run-filter").select_option("failed")
        rows=page.get_by_role("button",name="Подробности прогона от")
        expect(rows).to_have_count(2)
        date=rows.first.inner_text()
        remove=page.get_by_role("button",name="Удалить прогон от "+date,exact=True)
        expect(remove).to_have_css("opacity","0",timeout=1500)
        rows.first.hover()
        expect(remove).to_have_css("opacity","1")
        remove.click()
        dialog=page.get_by_role("dialog",name="Удалить прогон от "+date+"?",exact=True)
        dialog.get_by_role("button",name="Отмена").click()
        expect(remove).to_be_focused()
        expect(rows).to_have_count(2)
        rows.first.click()
        remove.click()
        dialog.get_by_role("button",name="Удалить",exact=True).click()
        expect(rows).to_have_count(1)
        expect(page.locator("#run-filter")).to_have_value("failed")
        page.reload()
        expect(rows).to_have_count(1)
        expect(remove).to_have_count(0)
        rows.first.hover()
        page.get_by_role("button",name="Удалить прогон от").click()
        page.get_by_role("dialog").get_by_role("button",name="Удалить",exact=True).click()
        expect(page.get_by_text("Прогонов пока нет.",exact=False)).to_be_visible()


def test_workspace_dialogs_run_without_browser_prompts(server):
    base, _ = server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page(viewport={"width":390,"height":850})
            page.add_init_script("""for (const name of ['prompt', 'confirm', 'alert']) {
                window[name] = () => { throw new Error(name + '() is not supported.'); };
            }""")
            page.goto(base, wait_until="domcontentloaded")
            expect(page.get_by_role("button", name="Основной", exact=True)).to_be_visible()
            add = page.get_by_role("button", name="Добавить проект")
            add.click()
            dialog = page.get_by_role("dialog", name="Новый проект")
            title = dialog.get_by_label("Название проекта")
            expect(title).to_be_focused()
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            expect(add).to_be_focused()
            add.click()
            title.fill("  ")
            dialog.get_by_role("button", name="Создать").click()
            expect(dialog.get_by_role("alert")).to_have_text("Введи название.")
            title.fill("Проект без prompt")
            title.press("Enter")
            expect(dialog).to_be_hidden()
            created = page.get_by_role("button", name="Проект без prompt", exact=True)
            expect(created).to_have_attribute("aria-pressed","true")
            expect(page).to_have_url(base + "/#variables")
            expect(page.locator("#variables #project-config")).to_be_visible()

            remove = page.locator("#project-list").get_by_role("button", name="Удалить проект «Проект без prompt»",exact=True)
            original = page.get_by_role("button", name="Основной", exact=True)
            original_remove = page.get_by_role("button", name="Удалить проект «Основной»", exact=True)
            create_folder=page.locator(".project-row").filter(has=created).get_by_role("button",name="Создать папку")
            add.hover()
            expect(create_folder).to_have_css("opacity","0")
            expect(remove).to_have_css("opacity","0",timeout=1500)
            created.hover()
            expect(create_folder).to_have_css("opacity","1")
            expect(remove).to_have_css("opacity","1")
            expect(original_remove).to_have_css("opacity","0")
            remove.hover()
            expect(remove).to_have_css("opacity","1")
            add.hover()
            expect(remove).to_have_css("opacity","0")
            created.press("Tab")
            expect(create_folder).to_be_focused()
            expect(create_folder).to_have_css("opacity","1")
            create_folder.press("Tab")
            expect(remove).to_be_focused()
            expect(remove).to_have_css("opacity","1")
            remove.click()
            dialog = page.get_by_role("dialog", name="Удалить проект «Проект без prompt»?", exact=True)
            dialog.get_by_role("button", name="Отмена").click()
            expect(remove).to_be_focused()
            expect(created).to_have_attribute("aria-pressed","true")
            original.click()
            page.get_by_role("link", name="Настройки", exact=True).click()
            page.get_by_role("link", name="Переменные", exact=True).click()
            url = page.get_by_label("Основной URL стенда",exact=True)
            url.fill("https://example.org/unsaved")
            created.hover()
            remove.click()
            expect(page.get_by_role("button",name="Основной",exact=True)).to_have_attribute("aria-pressed","true")
            dialog.get_by_role("button", name="Удалить", exact=True).click()
            expect(created).to_be_hidden()
            expect(url).to_have_value("https://example.org/unsaved")
            page.reload()
            expect(page.get_by_role("button", name="Основной", exact=True)).to_be_visible()
            expect(created).to_have_count(0)
            expect(page.get_by_text("Корзина проектов", exact=True)).to_have_count(0)
            original.hover()
            original_remove.click()
            page.get_by_role("dialog", name="Удалить проект «Основной»?").get_by_role("button", name="Удалить", exact=True).click()
            expect(page.locator("#empty-workspace")).to_be_visible()
            expect(page.locator("#project-top")).to_be_hidden()
            expect(page.locator("#project-list button")).to_have_count(0)
        finally:
            browser.close()

def test_fields_use_one_focus_border_and_matching_selects(server):
    base, _ = server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page()
            page.goto(base, wait_until="domcontentloaded")
            page.get_by_role("link",name="Результаты",exact=True).click()
            select = page.locator("#run-filter")
            expect(select).to_be_visible()
            expect(select).to_have_css("border-top-left-radius", "7px")
            expected = page.evaluate("CSS.supports('appearance', 'base-select') && CSS.supports('selector(::picker(select))') ? 'base-select' : 'none'")
            expect(select).to_have_css("appearance", expected)
            select.focus()
            if expected == "base-select":
                page.keyboard.press("Space")
            page.keyboard.press("ArrowDown")
            if expected == "base-select":
                page.keyboard.press("Enter")
            expect(select).to_have_value("passed")
            expect(select).to_have_css("outline-style", "none")
            expect(select).to_have_css("border-top-color", "rgb(80, 80, 80)")
            page.get_by_role("button", name="Добавить проект").click()
            field = page.get_by_role("dialog").get_by_label("Название проекта")
            expect(field).to_be_focused()
            expect(field).to_have_css("outline-style", "none")
            expect(field).to_have_css("border-top-color", "rgb(80, 80, 80)")
            page.emulate_media(forced_colors="active")
            expect(field).to_have_css("outline-offset", "-2px")
        finally:
            browser.close()

def test_recording_uses_native_window_size(server, monkeypatch, tmp_path):
    from qa_app import capture_worker, execution
    from qa_app.recording import BrowserRecorder
    base, _ = server
    monkeypatch.setenv("QA_CAPTURE_TEST_HEADLESS", "1")
    monkeypatch.delenv("QA_CAPTURE_TEST_ACTIONS", raising=False)
    observed = []
    measure = "() => [innerWidth, innerHeight, screen.width, screen.height, devicePixelRatio]"

    def inspect_window(folder, page, select_tool, options):
        assert page.viewport_size is None
        observed.append(page.evaluate(measure))
        (folder / "stop").touch()

    monkeypatch.setattr(capture_worker, "service_browser_command", inspect_window)
    capture_worker.capture(tmp_path, base+"/demo", "msedge" if os.name=="nt" else "chromium")
    case, _ = BrowserRecorder(tmp_path).draft()
    replayed = []
    original = execution.sequence

    def inspect_replay(page, *args, **kwargs):
        replayed.append(page.evaluate(measure))
        return original(page, *args, **kwargs)

    monkeypatch.setattr(execution, "sequence", inspect_replay)
    results = execution.execute(tmp_path / "run", [("case", case, [])], "firefox", None)
    assert results[0]["status"] == "passed"
    assert results[0]["browser"] == case.recording_display.browser
    assert results[0]["headless"] and observed == replayed


def test_recording_honors_custom_precondition_timeout(server, monkeypatch):
    from qa_app.capture_worker import capture
    from qa_app.schema import BrowserSettings, Scenario
    from qa_app.store import Store

    base, root = server
    url = base + "/demo"
    channel = "msedge" if os.name == "nt" else "chromium"
    store = Store(root / "index.sqlite3")
    prefs = BrowserSettings(browser=channel, precondition_timeout_s=1)
    store.set_setting("browsers", prefs.model_dump_json())
    before = store.save_case(Scenario(name="Вход", url=url, role="precondition", steps=[
        {"action":"goto", "title":"Открыть стенд", "value":url},
        {"action":"fill", "title":"Логин", "locator":{"by":"css","value":"#missing-login"}, "value":"test"},
    ]))
    folder = root / "recording-draft"
    folder.mkdir(exist_ok=True)
    monkeypatch.setenv("QA_CAPTURE_TEST_HEADLESS", "1")
    capture(folder, url, channel, before)
    draft = json.loads((folder / "draft.json").read_text(encoding="utf-8"))
    assert not draft["steps"]
    assert "шаг 2" in draft["error"] and "(1 с)" in draft["error"] and "Ожидания" in draft["error"]


@pytest.mark.parametrize("start_at_login", [True, False])
def test_record_login_redirect_and_replay_with_new_sessions(request, monkeypatch, tmp_path, start_at_login):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from qa_app import capture_worker
    from qa_app.recording import BrowserRecorder

    sessions, submitted = [], []
    class Site(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/start?app=qa":
                sessions.append(f"session-{len(sessions)}")
                self.send_response(302)
                self.send_header("Location", login + "/signin?state=" + sessions[-1])
                self.end_headers()
                return
            if self.path.startswith("/signin?state="):
                state = self.path.split("=")[1]
                html = (f'<form method="post" action="/login/{state}"><input name="username">'
                        '<input type="password" name="password"><button>Sign in</button></form>')
                if start_at_login and state in {"session-4", "session-5"}:
                    # The login app mounts its form after DOMContentLoaded, beyond the old 5 s limit.
                    html = f'<script>setTimeout(() => document.body.innerHTML = {json.dumps(html)}, 6100)</script><body></body>'
            elif self.path.startswith("/relay"):
                html = f'<script>setTimeout(()=>location.replace("{stand}/callback?code={sessions[-1]}"),150)</script>'
            elif self.path.startswith("/callback"):
                html = ('<h1>Welcome</h1><button>Готово</button><button>Включить проверку</button>'
                        '<a href="/private">Account details</a>')
            elif self.path == "/private" and "logged=yes" in self.headers.get("Cookie",""):
                html = "<h1>Account</h1>"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            if self.path.startswith("/callback"):
                self.send_header("Set-Cookie","logged=yes; Path=/; HttpOnly")
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode())

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path != "/login/"+sessions[-1] or body != b"username=tester&password=sample-pass":
                self.send_error(403)
                return
            submitted.append(sessions[-1])
            self.send_response(303)
            self.send_header("Location", (relay if len(submitted)%2 else login) + "/relay?code=" + sessions[-1])
            self.end_headers()

    with (ThreadingHTTPServer(("127.0.0.1",0),Site) as app,
          ThreadingHTTPServer(("127.0.0.1",0),Site) as auth,
          ThreadingHTTPServer(("127.0.0.1",0),Site) as gateway):
        stand, login, relay = [f"http://127.0.0.1:{s.server_port}" for s in (app,auth,gateway)]
        for site in (app,auth,gateway):
            Thread(target=site.serve_forever,daemon=True).start()
        try:
            def sign_in(folder, page, select_tool, options):
                page.locator("[name=username]").fill("tester")
                page.locator("[name=password]").press_sequentially("sample-pass")
                page.get_by_role("button").click()
                expect(page.get_by_text("Welcome")).to_be_visible()
                page.get_by_role("button",name="Готово").click()
                (folder/"stop").touch()

            monkeypatch.setenv("QA_CAPTURE_TEST_HEADLESS","1")
            monkeypatch.delenv("QA_PASSWORD", raising=False)
            monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
            monkeypatch.setattr(capture_worker,"service_browser_command",sign_in)
            channel = "msedge" if os.name=="nt" else "chromium"
            url = (login if start_at_login else stand)+"/start?app=qa"
            draft = tmp_path / "recording-draft"
            draft.mkdir()
            capture_worker.capture(draft,url,channel)
            case, skipped = BrowserRecorder(draft).draft()
            assert skipped==0 and [s.action for s in case.steps]==["goto","fill","fill","click","click"]
            assert case.steps[-1].locator.name=="Готово"
            assert case.url==case.steps[0].value==url and case.steps[1].value=="tester"
            assert case.steps[2].secret is None and case.steps[2].password_token and case.steps[2].value is None
            assert case.steps[1].input_origin == case.steps[2].input_origin == login
            raw=(draft/"draft.json").read_text(encoding="utf-8")
            assert all(x not in raw for x in ("sample-pass","session-","/callback","/signin","/relay"))
            from qa_app.execution import execute
            from qa_app.schema import Scenario
            test=Scenario(name="Account",url=url,steps=[
                {"action":"click","title":"Open","locator":{"by":"role","value":"link","name":"Account details"}},
                {"action":"visible","title":"Check","locator":{"by":"role","value":"heading","name":"Account"}}])
            selection=[("a"*32,test,case,None)]
            for i in range(2):
                result=execute(tmp_path/str(i),selection,channel,False,project_dir=tmp_path)
                assert result[0]["status"]=="passed", result
                assert all(b"sample-pass" not in p.read_bytes() for p in (tmp_path/str(i)).rglob("*.json"))
            assert submitted==["session-0","session-1","session-2"]
            original_login=login
            login=relay
            blocked=execute(tmp_path/"blocked",selection,channel,False,project_dir=tmp_path)
            login=original_login
            assert blocked[0]["status"]=="failed" and len(submitted)==3

            base, _ = request.getfixturevalue("server")
            with httpx.Client(base_url=base,trust_env=False,timeout=60) as client, \
                 sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as b:
                page=b.new_page(viewport={"width":1050,"height":800})
                page.goto(base+"/#variables")
                page.locator("#stand-url").fill(url)
                expect(page.locator("#login-origin")).to_have_count(0)
                page.locator("#save-project-config").click()
                expect(page.get_by_text("Адреса стендов сохранены.")).to_be_visible()
                page.reload()
                expect(page.locator("#stand-list li")).to_be_visible()
                expect(page.locator("#stand-list li")).to_contain_text(url)
                page.get_by_role("link",name="Тесты",exact=True).click()
                page.get_by_role("button",name="Открыть черновик",exact=True).click()
                page.locator("#case-name").fill("Авторизация")
                page.locator("#step-list").get_by_role("button",name="Править шаг 3",exact=True).click()
                step_dialog=page.locator("#step-dialog")
                expect(step_dialog.get_by_text("Пароль сохранён локально",exact=False)).to_be_visible()
                assert "sample-pass" not in page.content()
                step_dialog.locator("#cancel-step").click()
                if start_at_login:
                    # End on submit itself, while the async redirect is still pending.
                    page.get_by_role("button",name="Удалить шаг 5",exact=True).click()
                page.get_by_role("button",name="Сохранить тест",exact=True).click()
                table=page.get_by_role("table",name="Предусловия",exact=True)
                page.get_by_role("button",name="Авторизация",exact=True).drag_to(table)
                expect(table.get_by_role("button",name="Авторизация",exact=True)).to_be_visible()
                before=client.get("/api/cases").json()[0]
                assert before["role"]=="precondition"
                page.get_by_role("button",name="Посмотреть код Авторизация").click()
                page.locator("#edit-code").click()
                source=page.locator("#code-source")
                text=source.input_value()
                assert "stored_value(3)" in text and "sample-pass" not in text and "tester" not in text
                source.fill(text.replace("Открыть страницу","Открыть страницу входа"))
                page.locator("#apply-code").click()
                expect(page.locator("#code-hint")).to_contain_text("Изменения сохранены")
                page.locator("#close-code").click()
                page.get_by_role("button",name="Записать с предусловием").click()
                expect(page.locator("#before-choice input:checked")).to_have_value(before["id"])
                page.get_by_role("button",name="Начать запись",exact=True).click()
                expect(page.locator("#live-steps")).to_contain_text("Включить проверку",timeout=15000)
                expect(page.locator("#live-steps tbody tr")).to_have_count(1)
                preview=page.locator("#live-code-output").inner_text()
                assert "getpass(" in preview and "sample-pass" not in preview and "QA_PASSWORD" not in preview
                page.get_by_role("button",name="Сохранить тест",exact=True).click()
                expect(page.get_by_text("Тест сохранён.",exact=True)).to_be_visible(timeout=10000)
                saved=next(item for item in client.get("/api/cases").json() if item["role"]=="test")
                assert saved["precondition"]==before["id"]
                assert saved["url"]==url
                assert [s["action"] for s in saved["steps"]]==["click"]
                result=client.post("/api/runs",json={"tests":[saved["id"]]}).json()
                assert result["tests"][0]["status"]=="passed", result
                assert len(submitted)==5 and len(set(submitted))==5
                assert "sample-pass" not in client.get("/api/cases").text
                assert b"sample-pass" not in (tmp_path/"index.sqlite3").read_bytes()
        finally:
            app.shutdown()
            auth.shutdown()
            gateway.shutdown()


def test_picker_outline_tracks_layout_after_window_resize():
    from qa_app.capture_worker import SCRIPT
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page=browser.new_page()
        page.set_content("""<button style="display:block;margin:100px auto;width:100px">Рейтинг</button>
            <i style="display:block;width:8px;height:8px;background:#ffd400"></i>""")
        page.evaluate(SCRIPT)
        page.evaluate("window.__qaSetTool('visible')")
        link=page.get_by_role("button")
        link.hover()
        page.set_viewport_size({"width":900,"height":600})
        page.wait_for_function("innerWidth===900")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        # A font or a responsive layout can change the target again after the resize event.
        link.evaluate("node => node.style.width='180px'")
        rect=link.bounding_box()
        swatch=page.locator("i").bounding_box()
        def pixel(x,y):
            return page.screenshot(clip={"x":int(x),"y":int(y),"width":1,"height":1})
        yellow=pixel(swatch["x"]+3,swatch["y"]+3)
        assert pixel(rect["x"]-4,rect["y"]+10)==yellow


def test_capture_disambiguates_links_in_named_navigation():
    from qa_app.capture_worker import SCRIPT
    from qa_app.execution import locate
    from qa_app.schema import Locator

    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
            page=browser.new_page()
            events=[]
            page.expose_binding("__qaCapture",lambda source,data:events.append(data))
            page.set_content('<nav aria-label="Меню"><a href="#quizzes">Викторины</a></nav>'
                             '<a href="#catalog">Викторины</a><button id="ok">Понятно</button>')
            page.evaluate(SCRIPT)
            page.get_by_role("navigation").get_by_role("link").click()
            page.get_by_role("button").click()
            link,button=events
            assert link["targetRole"]=="link"
            assert link["locator"]["within"]=={"by":"role","value":"navigation","name":"Меню"}
            expect(locate(page,Locator.model_validate(link["locator"]))).to_have_attribute("href","#quizzes")
            assert button["targetRole"]=="button" and button["locator"]=={"by":"css","value":"#ok"}
            from qa_app.locator_options import LiveOptions
            page.locator('a[href="#catalog"]').evaluate("a=>a.remove()")
            options=LiveOptions()
            batch=options.collect(page,Locator.model_validate(link["locator"]))
            items=[item["locator"] for item in batch["options"]]
            assert any(item["value"]=='nav a[href="#quizzes"]' for item in items)
            assert not any(item["by"] in {"role","text"} and not item.get("within") for item in items)
            assert options.inspect(batch["token"])["recordedScope"]["name"]=="Меню"
            proposals=[{"locator":{"by":"role","value":"link","name":"Викторины"}}]
            assert not options.verify_proposals(page,batch["token"],proposals)["options"]


def test_recorder_ignores_hidden_menu_caption_but_keeps_real_repeated_names():
    from qa_app.capture_worker import SCRIPT
    from qa_app.execution import locate
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        events = []
        page.expose_binding("__qaCapture", lambda source,data: events.append(data))
        page.set_content("""<nav><a href="#orders"><span>Заказы</span><div style="visibility:hidden;position:absolute">Заказы</div></a></nav>
          <button><span>Отчёты</span><span aria-hidden="true">Отчёты</span></button>
          <button>ДаДа</button><button aria-label="Сохранить">Иконка</button>""")
        page.evaluate(SCRIPT)
        for i, name in enumerate(["Заказы","Отчёты","ДаДа","Сохранить"]):
            page.locator("a, button").nth(i).click()
            assert events[-1]["targetName"] == name
            loc = Locator.model_validate(events[-1]["locator"])
            assert loc.by == "role" and loc.name == name
            assert locate(page,loc).count() == 1


def test_recorder_keeps_the_same_control_when_a_duplicate_tooltip_disappears():
    from qa_app.capture_worker import SCRIPT
    from qa_app.execution import locate
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        events = []
        page.expose_binding("__qaCapture",lambda source,data:events.append(data))
        page.set_content("""<style>.tip { position:absolute; visibility:hidden; pointer-events:none }
          :hover > .tip { visibility:visible }</style>
          <nav><a href="#orders"><span>Заказы</span><div class="tip">Заказы</div></a>
          <a href="#mine">Мои заказы</a></nav>
          <button><span>Печать</span><span class="tip">Печать</span></button>
          <button><span>Да</span><span>Да</span></button>""")
        page.evaluate(SCRIPT)
        for selector,name in [('a[href="#orders"]',"Заказы"),("button:first-of-type","Печать"),("button:last-of-type","ДаДа")]:
            control=page.locator(selector)
            control.click()
            assert events[-1]["targetName"]==name
            recorded=locate(page,Locator.model_validate(events[-1]["locator"]))
            for hover in (True,False):
                if not hover:
                    page.mouse.move(600,400)
                assert recorded.count()==1 and recorded.evaluate("(node,selector)=>node.matches(selector)", selector)


def test_picker_suppresses_site_actions_and_protects_values():
    from qa_app.capture_worker import SCRIPT
    from qa_app.execution import apply_step
    from qa_app.schema import Step
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
            page=browser.new_page()
            events=[]
            page.expose_binding("__qaCapture",lambda source,data:events.append(data))
            page.set_content('<a href="#ratings"><span>Рейтинг</span></a><input id="city" value="Казань">'
                             '<input type="password" value="do-not-copy"><input id="flag" type="checkbox" checked>'
                             '<button onclick="this.remove()">Закрыть</button><div id="label">Готово</div>')
            page.evaluate(SCRIPT)
            def choose(mode, selector):
                page.evaluate("mode => window.__qaSetTool(mode)",mode)
                page.locator(selector).hover()
                page.locator(selector).click()
                page.wait_for_function("!document.querySelector('qa-picker-overlay')")
                return events[-1]
            picked=choose("pick","a span")
            assert picked["action"]=="pick" and picked["locator"]["name"]=="Рейтинг"
            assert "#" not in page.url
            for mode,selector,expected in [("visible","button","visible"),("has_text","#label","has_text"),
                                           ("has_value","#city","has_value"),("has_value","#flag","is_checked")]:
                data=choose(mode,selector)
                assert data["action"]==expected
                apply_step(page,Step(title="Проверка",action=expected,locator=data["locator"],value=data.get("value")))
            expect(page.locator("#flag")).to_be_checked()
            page.evaluate("window.__qaSetTool('has_value')")
            page.locator("[type=password]").click()
            assert len(events)==5 and "do-not-copy" not in str(events)
            page.keyboard.press("Escape")
            page.locator("button").click()
            expect(page.locator("button")).to_have_count(0)
            assert [event["action"] for event in events[-2:]]==["cancel","click"]


def test_recording_waits_for_locator_beyond_old_command_deadline(server):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    class SlowPage(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("""<button onclick="setTimeout(()=>document.querySelector('#later').hidden=false,5200)">
                Включить проверку</button><button id="later" hidden>Готово</button>""".encode())

    base, folder = server
    with ThreadingHTTPServer(("127.0.0.1",0),SlowPage) as site, httpx.Client(base_url=base,trust_env=False,timeout=20) as client:
        Thread(target=site.serve_forever,daemon=True).start()
        url=f"http://127.0.0.1:{site.server_port}/"
        prefs={"browser":"msedge" if os.name=="nt" else "chromium","locator_timeout_s":8}
        client.put("/api/settings/browsers",json=prefs).raise_for_status()
        client.post("/api/recording/start",json={"url":url}).raise_for_status()
        try:
            deadline=time.monotonic()+12
            while not (folder/"recording-draft"/"test-captured").exists():
                assert time.monotonic()<deadline
                time.sleep(.05)
            result=client.post("/api/recording/check-locator",json={"by":"css","value":"#later"})
            assert result.json()=={"matches":1,"visible":True,"highlighted":True}
        finally:
            client.post("/api/recording/stop").raise_for_status()
            site.shutdown()


def test_delayed_locator_and_independent_step_waits():
    from qa_app.capture_worker import highlight_locator
    from qa_app.execution import sequence
    from qa_app.schema import Locator, Scenario, WaitSettings

    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        button = Locator(by="css", value="#later")
        page.set_content("""<button id="later" hidden>Wait</button>
            <script>setTimeout(()=>document.querySelector('button').hidden=false,350)</script>""")
        assert highlight_locator(page,button,timeout_s=2)["highlighted"]
        page.set_content("""<div id="status">pending</div><script>
            setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<button id="later">Go</button>'),1250)
            document.onclick=()=>setTimeout(()=>document.querySelector('#status').textContent='ok',1250)
        </script>""")
        scenario = Scenario(name="Тест",url="http://localhost",steps=[
            {"action":"click","title":"Нажать","locator":button},
            {"action":"has_text","title":"Текст","locator":{"by":"css","value":"#status"},"value":"ok"}])
        waits=WaitSettings(action_timeout_s=3,assertion_timeout_s=3,precondition_timeout_s=1)
        assert sequence(page,scenario,[],waits=waits) is None
        page.set_content('<div id="status">pending</div>')
        waits.action_timeout_s=1
        failed, message=sequence(page,scenario,[],waits=waits)
        assert failed.action=="click" and "1 с" in message
        page.set_content('<button id="later">Go</button><div id="status">pending</div>')
        waits.assertion_timeout_s=1
        failed, message=sequence(page,scenario,[],waits=waits)
        assert failed.action=="has_text" and "1 с" in message


def test_locator_check_paints_yellow_border_over_modal():
    from qa_app.capture_worker import highlight_locator
    from qa_app.schema import Locator

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page()
            page.set_content("""<dialog style="padding:30px"><button>Target</button>
                <i style="display:block;width:8px;height:8px;background:#ffd400"></i></dialog>""")
            page.locator("dialog").evaluate("dialog => dialog.showModal()")
            target = page.get_by_role("button", name="Target")
            rect = target.bounding_box()
            swatch = page.locator("i").bounding_box()

            def pixel(x, y):
                return page.screenshot(clip={"x":int(x), "y":int(y), "width":1, "height":1})

            yellow = pixel(swatch["x"] + 3, swatch["y"] + 3)
            center = rect["x"] + rect["width"] / 2
            result = highlight_locator(page, Locator(by="role", value="button", name="Target"))
            assert result == {"matches":1, "visible":True, "highlighted":True}
            assert yellow in [pixel(center, rect["y"] + offset) for offset in (-1, 1)]
            missing = highlight_locator(page, Locator(by="text", value="Missing"))
            assert missing == {"matches":0, "visible":False, "highlighted":False}
            assert all(pixel(center, rect["y"] + offset) != yellow for offset in (-1, 1))
        finally:
            browser.close()


def test_nonempty_text_requires_rendered_text_and_waits_for_content():
    from qa_app.execution import apply_step
    from qa_app.schema import Step

    step = Step(action="nonempty_text", title="Есть описание", locator={"by":"css","value":"#text"})
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        for content in ('<p id="text" hidden>Скрыто</p>', '<p id="text"> \n &nbsp; </p>',
                        '<p id="text" style="height:20px"><span hidden>Скрыто</span></p>'):
            page.set_content(content)
            with pytest.raises(AssertionError):
                apply_step(page, step, timeout_ms=200)
        page.set_content('<p id="text" hidden></p><script>setTimeout(()=>{'
                         'text.hidden=false; text.textContent="Описание"}, 250)</script>')
        apply_step(page, step, timeout_ms=2_000)


def test_ai_receives_relevant_branches_for_ambiguous_matches():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.set_content("""<article><h2>Черновики</h2><button data-testid="first">Удалить</button></article>
          <table><tr><th scope="row">Отправленные</th><td><button>Удалить</button></td></tr></table>
          <article><h2>Посторонняя карточка</h2><input value="private"></article>""")
        options = LiveOptions()
        batch = options.collect(page, Locator(by="test_id", value="first"), step_title="Удалить черновик")
        context = options.inspect(batch["token"])
        assert context["stepTitle"] == "Удалить черновик"
        assert any(item["value"]=="first" for item in context["basicLocators"])
        broad = {"locator":{"by":"role","value":"button","name":"Удалить"}}
        rejection = options.verify_proposals(page, batch["token"], [broad])["rejected"][0]
        branches = rejection["matchingBranches"]
        assert [(b["heading"], b["candidateIndex"]) for b in branches] == [("Черновики",0),("Отправленные",-1)]
        assert "private" not in str(branches) and "Посторонняя карточка" not in str(branches)
        scoped = {**broad["locator"], "within":{"by":"css","value":'article:has(h2:text-is("Черновики"))'}}
        refined = options.verify_proposals(page, batch["token"], [{"locator":scoped}])
        assert options.resolve(page, refined["token"], 0) == scoped
        batch = options.collect(page, Locator.model_validate(broad["locator"]))
        assert [c["branch"]["heading"] for c in options.inspect(batch["token"])["candidates"]] == ["Черновики","Отправленные"]


def test_locator_stability_prefers_semantics_and_accepts_anchored_xpath():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page=browser.new_page()
            page.set_content('<button id="save-changes" data-testid="save">Сохранить</button>')
            options=LiveOptions()
            batch=options.collect(page,Locator(by="role",value="button",name="Сохранить"))
            items=[item["locator"] for item in batch["options"]]
            assert [item["by"] for item in items[:2]]==["test_id","role"]
            assert any(item["value"]=="#save-changes" for item in items)
            assert any(item["value"].startswith("xpath=//") for item in items)
            choices=options.verify_proposals(page,batch["token"],[
                {"locator":{"by":"css","value":"button:nth-child(1)"},"reason":"Позиция"},
                {"locator":{"by":"css","value":"xpath=//button[@id='save-changes']"},"reason":"XPath"},
                {"locator":{"by":"css","value":"#save-changes"},"reason":"ID"},
                {"locator":{"by":"test_id","value":"save"},"reason":"Тестовый ID"}])
            assert [i["reason"] for i in choices["options"]]==["Тестовый ID","ID","XPath"]
            page.set_content('<button id="tmp-123456">Отправить</button>')
            batch=options.collect(page,Locator(by="role",value="button",name="Отправить"))
            assert not any("tmp-123456" in i["locator"]["value"] for i in batch["options"])


def test_live_locator_options_are_unique_and_bound_to_the_original_node():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    from qa_app.execution import locate
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page=browser.new_page()
            page.set_content('<nav aria-label="Меню"><a href="#rating" id="rating" data-testid="rank">Рейтинг</a></nav>'
                             '<footer><a href="#rating">Рейтинг</a></footer><input type="password" value="private" id="pwd">')
            options=LiveOptions()
            result=options.collect(page, Locator(by="css",value="#rating"))
            items=result["options"]
            assert 2 <= len(items) <= 5 and items[0]["locator"]["by"]=="test_id"
            assert len({json.dumps(item["locator"],sort_keys=True) for item in items})==len(items)
            for item in items:
                found=locate(page,Locator.model_validate(item["locator"]))
                assert found.count()==item["matches"]==1 and found.get_attribute("id")=="rating" and item["reason"]
            assert any(item["locator"].get("within") for item in items)
            assert options.resolve(page,result["token"],0)["by"]=="test_id"
            dom=options.inspect(result["token"])
            assert dom["target"]["text"]=="Рейтинг" and dom["ancestors"][-1]["tag"]=="nav"
            choices=options.verify_proposals(page,result["token"],[
                {"locator":{"by":"css","value":"a"},"reason":"Неоднозначный"},
                {"locator":{"by":"css","value":"footer a"},"reason":"Другой элемент"},
                {"locator":{"by":"css","value":"nav a"},"reason":"Верный"}])
            assert len(choices["options"])==1 and options.resolve(page,choices["token"],0)["value"]=="nav a"
            alternatives=options.verify_proposals(page,result["token"],[
                {"locator":{"by":"css","value":selector},"reason":"CSS"}
                for selector in ("nav a","nav a","#rating","a#rating","nav > a")])
            assert len(alternatives["options"])==3
            assert all(item["matches"]==1 for item in alternatives["options"])
            assert alternatives["options"][0]["locator"]["value"]=="#rating"
            nav_index=next(i for i,item in enumerate(alternatives["options"]) if item["locator"]["value"]=="nav a")
            page.locator("nav").evaluate("nav=>nav.append(document.createElement('a'))")
            assert options.check_choice(page,alternatives["token"],nav_index)==(None,2)
            with pytest.raises(ValueError):
                options.resolve(page,alternatives["token"],nav_index)
            page.locator("nav a").last.evaluate("a=>a.remove()")
            assert options.resolve(page,alternatives["token"],2)["value"]=="a#rating"
            assert options.resolve(page,result["token"],0)["by"]=="test_id"
            page.locator("#rating").evaluate("a=>a.replaceWith(a.cloneNode(true))")
            assert options.check_choice(page,result["token"],0)==(None,1)
            with pytest.raises(ValueError):
                options.resolve(page,result["token"],0)
            page.locator("#rating").evaluate("a=>a.removeAttribute('data-testid')")
            assert options.check_choice(page,result["token"],0)==(None,0)
            with pytest.raises(ValueError):
                options.resolve(page,result["token"],0)
            password=options.collect(page,Locator(by="css",value="#pwd"))
            assert "private" not in json.dumps(password)
            assert "private" not in json.dumps(options.inspect(password["token"]))
            with pytest.raises(ValueError):
                options.resolve(page,result["token"],0)
            for selector in ["a",".missing"]:
                with pytest.raises(ValueError):
                    options.collect(page,Locator(by="css",value=selector))


def test_missing_recorded_name_recovers_the_visible_link_and_keeps_scope():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    from qa_app.execution import locate
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.set_content("""<nav aria-label="Меню"><a href="/orders"><span>Заказы</span>
          <div style="visibility:hidden">Заказы</div></a><a href="/other">Отчёты</a></nav>
          <footer><a href="/other-orders">Заказы</a></footer>""")
        original = Locator(by="role", value="link", name="ЗаказыЗаказы",
                           within=Locator(by="role", value="navigation", name="Меню"))
        options = LiveOptions()
        batch = options.collect(page, original)
        assert batch["originalMatches"] == 0 and len(batch["options"]) >= 2
        assert locate(page,original).count() == 0
        for i,item in enumerate(batch["options"]):
            locator = Locator.model_validate(options.resolve(page,batch["token"],i))
            found = locate(page,locator)
            assert item["matches"] == found.count() == 1 and found.get_attribute("href")=="/orders"
        context = options.inspect(batch["token"])
        assert context["target"]["text"] == "Заказы" and context["recordedScope"]["name"] == "Меню"
        assert context["search"]["name"] == "ЗаказыЗаказы"
        ai = options.verify_proposals(page, batch["token"], [
            {"locator":{"by":"css","value":s}} for s in ['footer a','nav a[href="/other"]','nav a[href="/orders"]']])
        assert len(ai["options"]) == 1
        assert options.resolve(page,ai["token"],0)["value"]=='nav a[href="/orders"]'
        page.locator("nav a").first.evaluate("n=>n.replaceWith(n.cloneNode(true))")
        for token in [batch["token"],ai["token"]]:
            assert options.check_choice(page,token,0) == (None,1)


def test_recovery_keeps_menu_scope_for_hidden_duplicate_and_ignores_empty_boxes():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.set_content("""<nav aria-label="Меню">
          <button><span>Заказы</span><span aria-hidden="true">Заказы</span></button>
          <button style="height:0;width:0;padding:0;border:0;overflow:hidden">Заказы</button></nav>""")
        options = LiveOptions()
        scope = Locator(by="role",value="navigation",name="Меню")
        original = Locator(by="role",value="button",name="ЗаказыЗаказы",within=scope)
        batch = options.collect(page,original)
        assert len(options.inspect(batch["token"])["candidates"]) == 1
        assert not any(item["locator"]["by"] in ("text","role") and not item["locator"].get("within")
                       for item in batch["options"])
        page.locator("button").last.evaluate("n=>n.remove()")
        batch = options.collect(page,original)
        corrected = Locator(by="role",value="button",name="Заказы",within=scope)
        assert any(Locator.model_validate(item["locator"])==corrected for item in batch["options"])
        global_name = {"by":"role","value":"button","name":"Заказы"}
        assert not options.verify_proposals(page,batch["token"],[{"locator":global_name}])["options"]


def test_recovery_uses_the_recorded_caption_after_id_changes_and_omits_field_values():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.set_content("""<label>Примечание<textarea>private</textarea></label>
            <button data-testid="new">Заказы</button><button>Удалить</button>""")
        options = LiveOptions()
        batch = options.collect(page,Locator(by="test_id",value="old"),step_title="Нажать кнопку «Заказы»")
        assert batch["options"][0]["locator"]["value"]=="new"
        batch = options.collect(page,Locator(by="css",value="#old"),step_title="Заполнить")
        assert "private" not in json.dumps(options.inspect(batch["token"]))


def test_ambiguous_live_click_lists_distinct_visible_targets_and_rejects_retargeting():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.set_content("""<nav><a href="/mine" data-testid="mine">Заказы</a></nav>
          <footer><a href="/all" data-testid="all">Заказы</a></footer>
          <a hidden href="/hidden">Заказы</a>""")
        options = LiveOptions()
        batch = options.collect(page, Locator(by="role",value="link",name="Заказы"),step_title="Нажать ссылку «Заказы»")
        assert batch["originalMatches"] == 2
        assert options.inspect(batch["token"])["search"]["role"] == "link"
        assert [o["locator"]["value"] for o in batch["options"]] == ["mine","all"]
        for i in range(2):
            assert options.check_choice(page,batch["token"],i)[1]==1
        page.evaluate("""() => {
            document.querySelector('nav a').dataset.testid='all';
            document.querySelector('footer a').dataset.testid='mine';
        }""")
        assert options.check_choice(page,batch["token"],0)==(None,1)
        assert options.check_choice(page,batch["token"],1)==(None,1)
        refreshed = options.collect(page, Locator(by="role",value="link",name="Заказы"))
        assert [o["locator"]["value"] for o in refreshed["options"]] == ["all","mine"]


def test_missing_link_replaced_by_button_and_empty_page_are_handled():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        options = LiveOptions()
        original = Locator(by="role", value="link", name="Заказы")
        page.set_content('<button>Заказы</button><button>Удалить</button>')
        batch = options.collect(page,original, step_title="Нажать ссылку «Заказы»")
        assert batch["originalMatches"]==0 and batch["options"][0]["locator"]["value"]=="button"
        assert [item["text"] for item in options.inspect(batch["token"])["candidates"]]==["Заказы"]
        page.set_content('<input type="password" value="private"><button hidden>Заказы</button>')
        with pytest.raises(ValueError,match="Совпадений: 0"):
            options.collect(page,original,step_title="Нажать ссылку «Заказы»")
        with pytest.raises(ValueError):
            options.inspect(batch["token"])


def test_ai_can_search_visible_candidates_without_a_basic_match():
    from qa_app.locator_options import LiveOptions
    from qa_app.schema import Locator
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.set_content("""<nav><a href="/catalog?key=private">Каталог</a>
          <a data-testid="purchases" href="/orders">Мои покупки</a></nav>
          <a hidden href="/hidden">Скрытая ссылка</a><input type=password value="private">
          <div contenteditable>private</div><button>Удалить</button>""")
        options = LiveOptions()
        original = Locator(by="role",value="link",name="Заказы")
        batch = options.collect(page,original)
        assert batch["originalMatches"] == 0 and not batch["options"]
        context = options.inspect(batch["token"])
        assert context["search"]["name"] == "Заказы"
        assert {item["text"] for item in context["candidates"]} == {"Каталог","Мои покупки"}
        assert "private" not in json.dumps(context) and "/hidden" not in json.dumps(context)
        ai = options.verify_proposals(page,batch["token"],[
            {"locator":{"by":"css","value":s}} for s in ["button","a","a[hidden]","[data-testid=purchases]"]])
        assert len(ai["options"]) == 1
        assert options.resolve(page,ai["token"],0)["value"] == "[data-testid=purchases]"
        page.locator("[data-testid]").evaluate("a=>a.replaceWith(a.cloneNode(true))")
        assert options.check_choice(page,ai["token"],0) == (None,1)
        refreshed = options.collect(page,Locator(by="css",value="#old"),step_title="Нажать ссылку «Мои покупки»")
        assert refreshed["options"][0]["locator"]["value"]=="purchases"
        with pytest.raises(ValueError):
            options.resolve(page,ai["token"],0)


def test_live_recovery_checks_alternatives_and_refreshes_ai_when_basic_is_empty(server):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    base, folder = server
    requests = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['content-length'])))
            requests.append(json.loads(payload["messages"][-1]["content"]))
            choices = [{"by":kind,"name":name,"value":value,"scope":"","reason":"Кнопка проверки"}
                       for kind,value,name in [("role","button","Включить проверку"),("css","main button",""),
                                               ("css","main","")]]
            reply = {"choices":[{"message":{"content":json.dumps({"locators":choices})}}]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    with ThreadingHTTPServer(("127.0.0.1",0), Model) as model, httpx.Client(base_url=base,trust_env=False,timeout=20) as client, \
            sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        Thread(target=model.serve_forever,daemon=True).start()
        client.put("/api/settings/ai",json={"base_url":f"http://127.0.0.1:{model.server_port}","model":"test"}).raise_for_status()
        client.put("/api/settings/browsers",json={"browser":"msedge" if os.name=="nt" else "chromium",
                                                  "locator_timeout_s":1}).raise_for_status()
        client.post("/api/recording/start",json={"url":base+"/demo"}).raise_for_status()
        try:
            deadline=time.monotonic()+12
            while not (folder/"recording-draft"/"test-captured").exists():
                assert time.monotonic()<deadline
                time.sleep(.05)
            result = client.post("/api/recording/locator-options",json={"by":"css","value":"#old",
                  "step_title":"Нажать кнопку «Включить проверку»"})
            result.raise_for_status()
            assert result.json()["originalMatches"] == 0 and result.json()["options"]
            state=client.get("/api/recording").json()
            state["steps"][-1]["locator"]={"by":"role","value":"button","name":"Начать"}
            state["steps"][-1]["title"]="Нажать кнопку «Начать»"
            page=browser.new_page()
            page.route("**/api/recording",lambda r:r.fulfill(json=state))
            page.goto(base)
            page.get_by_role("button",name="Вернуться к записи").click()
            page.get_by_role("button",name="Править шаг 2").click()
            dialog = page.locator("#live-step-dialog")
            expect(dialog.get_by_role("tabpanel",name="Базовый").get_by_text("Совпадений: 0",exact=True)).to_be_visible()
            assert not requests
            dialog.get_by_role("tab",name="ИИ",exact=True).click()
            rows = dialog.get_by_role("radiogroup").get_by_role("radio")
            expect(rows).to_have_count(2)
            assert len(requests)==1 and requests[0]["search"]["name"]=="Начать"
            assert requests[0]["candidates"][0]["text"]=="Включить проверку"
            dialog.get_by_role("button",name="Обновить").click()
            expect(rows).to_have_count(2)
            assert len(requests)==2
            expect(rows.first).not_to_be_checked()
            dialog.get_by_role("button",name="Проверить",exact=True).first.click()
            expect(dialog.get_by_text("Элемент подсвечен в браузере записи.")).to_be_visible()
            rows.first.check()
            dialog.get_by_role("button",name="Применить").click()
            expect(dialog).to_be_hidden()
            expect(page.locator("#live-code-output")).to_contain_text('name="Включить проверку"')
        finally:
            client.post("/api/recording/stop").raise_for_status()
            model.shutdown()


def test_edit_python_in_live_recording_draft_and_saved_case(server):
    base, _ = server
    with httpx.Client(base_url=base,trust_env=False,timeout=60) as client, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        client.put("/api/project/config",json={"url":base+"/demo"}).raise_for_status()
        page=browser.new_page(viewport={"width":1050,"height":800})
        page.set_default_timeout(8000)
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.goto(base+"/#tests")
        page.locator("#open-recorder").click()
        expect(page.locator("#live-steps tbody tr")).to_have_count(2,timeout=15000)
        page.locator("#edit-live-code").click()
        source=page.locator("#code-source")
        expect(source).to_be_visible()
        assert client.get("/api/recording").json()["inspector"]["paused"]
        initial=source.input_value()
        expect(page.locator("#code-colors .py-keyword").first).to_be_visible()
        source.press("Control+End")
        source.press("ArrowLeft")
        source.press("Enter")
        assert source.input_value().endswith("\n    \n")
        source.fill(initial+'    print("unsupported")\n')
        page.locator("#apply-code").click()
        expect(page.locator("#code-error")).to_contain_text("Строка")
        assert "unsupported" in source.input_value()
        source.fill(initial+'    # Проверить статус\n    expect(page.locator("#state")).to_have_text("Проверка включена")\n')
        page.locator("#apply-code").click()
        expect(page.locator("#live-steps tbody tr")).to_have_count(3)
        expect(page.locator("#record-state")).to_contain_text("Идёт запись")
        page.locator("#stop-record").click()
        expect(page.locator("#step-list .step-row")).to_have_count(3)
        page.locator("#edit-live-code").click()
        source.fill(source.input_value().replace("Проверить статус","Сверить результат"))
        page.locator("#apply-code").click()
        expect(page.locator("#step-list .step-title").last).to_contain_text("Сверить результат")
        page.locator("#save-edit").click()
        page.get_by_role("button",name="Посмотреть код Новый UI-тест").click()
        page.locator("#edit-code").click()
        source.fill("oops")
        source.press("Escape")
        expect(page.locator("#code-output")).to_contain_text("Сверить результат")
        page.locator("#edit-code").click()
        source.fill(source.input_value().replace('page.locator("#state")','page.get_by_role("status")'))
        page.locator("#apply-code").click()
        expect(page.locator("#code-hint")).to_contain_text("Изменения сохранены")
        case=client.get("/api/cases").json()[0]
        assert case["steps"][-1]["locator"]["by"]=="role"
        result=client.post("/api/runs",json={"tests":[case["id"]]}).json()
        assert result["tests"][0]["status"]=="passed" and not errors


def test_alt_text_locator_survives_python_preview_and_edit(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        case = {"name":"Логотип", "url":base+"/demo", "steps":[
            {"action":"visible", "title":"Проверить логотип", "locator":{"by":"alt", "value":"Лого"}}
        ]}
        stored = client.post("/api/cases",json=case).raise_for_status().json()
        page = browser.new_page()
        page.goto(base+"/#tests")
        page.get_by_role("button",name="Посмотреть код Логотип").click()
        expect(page.locator("#code-output")).to_contain_text('page.get_by_alt_text("Лого", exact=True)')
        page.locator("#edit-code").click()
        page.locator("#apply-code").click()
        expect(page.locator("#code-hint")).to_contain_text("Изменения сохранены")
        assert client.get("/api/cases/"+stored["id"]).json()["steps"] == stored["steps"]


def test_link_destination_editor_and_generated_python_roundtrip(server):
    base, _ = server
    loc = {"by":"css","value":"#profile"}
    case = {"name":"Социальная ссылка","url":base+"/demo","steps":[
        {"action":"click","locator":loc,"title":"Открыть профиль"},
        {"action":"link_destination","locator":loc,"value":"https://social.example/team","title":"Проверить адрес"},
        {"action":"nonempty_text","locator":{"by":"css","value":"#description"},"title":"Проверить описание"},
    ]}
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        key = client.post("/api/cases",json=case).raise_for_status().json()["id"]
        page = browser.new_page()
        page.goto(base+"/#tests")
        page.get_by_role("button", name=case["name"], exact=True).click()
        steps = page.locator("#step-list")
        step = page.locator("#step-dialog")
        steps.get_by_role("button",name="Править шаг 1",exact=True).click()
        step.get_by_role("textbox",name="Локатор",exact=True).fill("#social-profile")
        step.locator("#apply-step").click()
        steps.get_by_role("button",name="Править шаг 2",exact=True).click()
        expect(step.get_by_role("textbox",name="Локатор",exact=True)).to_have_count(0)
        step.get_by_label("Ожидаемый адрес перехода").fill("https://social.example/company")
        step.locator("#apply-step").click()
        page.locator("#save-edit").click()
        expect(page.locator("#notice")).to_contain_text("Тест сохранён.")
        page.get_by_role("button",name="Посмотреть код "+case["name"]).click()
        preview = page.locator("#code-output").inner_text()
        assert 'click_and_observe(page, page.locator("#social-profile"))' in preview
        assert 'destination.check("https://social.example/company")' in preview
        assert 'expect_nonempty_text(page.locator("#description"))' in preview
        page.locator("#edit-code").click()
        source = page.locator("#code-source")
        source.fill(source.input_value().replace("https://social.example/company","https://social.example/about"))
        page.locator("#apply-code").click()
        expect(page.locator("#code-hint")).to_contain_text("Изменения сохранены")
        click, check, description = client.get("/api/cases/"+key).json()["steps"]
        assert click["action"] == "click" and check["action"] == "link_destination"
        assert check["locator"] == click["locator"] and check["value"] == "https://social.example/about"
        assert description["action"] == "nonempty_text" and description["value"] is None


def test_recording_uses_one_browser_then_edits_before_saving(server):
    base, folder = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page(viewport={"width":960,"height":850})
            page.goto(base, wait_until="domcontentloaded")
            expect(page.get_by_role("button", name="Добавить демо")).to_have_count(0)
            expect(page.get_by_role("button", name="Создать тест", exact=True)).to_have_count(0)
            page.get_by_role("link", name="Настройки", exact=True).click()
            page.get_by_role("link", name="Переменные", exact=True).click()
            page.get_by_label("Основной URL стенда", exact=True).fill(base+"/demo")
            page.locator("#save-project-config").click()
            expect(page.get_by_text("Адреса стендов сохранены.")).to_be_visible()
            page.reload()
            expect(page.locator("#stand-list li")).to_be_visible()
            expect(page.locator("#stand-list li")).to_contain_text(base+"/demo")
            page.get_by_role("link",name="Тесты",exact=True).click()
            page.get_by_role("button",name="Записать тест").click()
            modal=page.get_by_role("dialog",name="Запись теста")
            expect(modal.get_by_role("button",name="Остановить",exact=True)).to_be_visible()
            expect(modal.get_by_role("button",name="Сохранить тест")).to_be_visible()
            # This marker is written after the worker's real Playwright click.
            marker = folder / "recording-draft" / "test-captured"
            deadline = time.monotonic() + 15
            while not marker.is_file() and time.monotonic() < deadline:
                page.wait_for_timeout(100)
            assert marker.is_file()
            live=page.get_by_role("table",name="Шаги записи")
            expect(live.get_by_text("Нажать кнопку «Включить проверку»",exact=True)).to_be_visible(timeout=12000)
            tools=modal.get_by_role("group",name="Инструменты записи")
            expect(tools).to_be_visible(timeout=2500)
            expect(modal.get_by_role("heading",name="Шаги записи")).to_have_count(0)
            assert abs(tools.bounding_box()["x"]-live.bounding_box()["x"])<2
            assert tools.bounding_box()["y"]<live.bounding_box()["y"]
            expect(modal.get_by_text("Alt + клик",exact=False)).to_have_count(0)
            for name,mode in [("Локатор","pick"),("Видимость","visible"),("Текст","has_text"),("Значение","has_value")]:
                tool=tools.get_by_role("button",name=name,exact=True)
                tool.click()
                expect(tool).to_have_attribute("aria-pressed","true")
                assert client.get("/api/recording").json()["inspector"]["tool"]==mode
            tools.get_by_role("button",name="Значение",exact=True).click()
            expect(tools.get_by_role("button",name="Значение",exact=True)).to_have_attribute("aria-pressed","false")
            tools.get_by_role("button",name="Пауза",exact=True).click()
            expect(modal.get_by_text("Запись на паузе",exact=True)).to_be_visible()
            tools.get_by_role("button",name="Продолжить",exact=True).click()
            expect(modal.get_by_text("Запись на паузе",exact=True)).to_be_hidden()
            expect(live.locator("details")).to_have_count(0)
            preview=page.locator("#live-code-output")
            expect(preview).to_contain_text('name="Включить проверку"')
            compile(preview.text_content(), "recording-preview", "exec")
            colors = {
                preview.get_by_text(token, exact=True).first.evaluate("node => getComputedStyle(node).color")
                for token in ("def", "get_by_role", '"Включить проверку"', "True", "# Открыть страницу")
            }
            assert len(colors) == 5
            live.get_by_role("button",name="Править шаг 2").click()
            quick=page.get_by_role("dialog",name="Шаг 2 · Нажать")
            expect(quick).to_be_visible()
            title=quick.get_by_role("textbox",name="Название шага")
            title.fill('Проверить <b>текст</b> и "#"')
            expect(preview.get_by_text('# Проверить <b>текст</b> и "#"', exact=True)).to_have_count(0)
            expect(preview.locator("b")).to_have_count(0)
            by_text=quick.locator(".locator-option").filter(has_text="page.get_by_text")
            by_text.get_by_role("radio").check()
            quick.get_by_role("button",name="Отмена").click()
            expect(preview).to_contain_text('name="Включить проверку"')
            live.get_by_role("button",name="Править шаг 2").click()
            expect(title).not_to_have_value('Проверить <b>текст</b> и "#"')
            expect(by_text.get_by_role("radio")).not_to_be_checked()
            basic=quick.get_by_role("tab",name="Базовый")
            custom=quick.get_by_role("tab",name="Ручной")
            expect(basic).to_have_attribute("aria-selected","true")
            expect(by_text.locator(".locator-count")).to_have_text("Совпадений: 1")
            custom.click()
            manual=quick.get_by_role("textbox",name="Ручной локатор",exact=True)
            expect(by_text).to_be_hidden()
            manual.fill("#missing")
            basic.click()
            expect(by_text).to_be_visible()
            basic.press("ArrowRight")
            expect(manual).to_have_value("#missing")
            quick.get_by_role("button",name="Проверить локатор",exact=True).click()
            expect(quick.get_by_text("Проверяю…",exact=True)).to_be_visible()
            # The browser now searches for five seconds before reporting zero matches.
            expect(quick.get_by_text("Элемент не найден на открытой странице.")).to_be_visible(timeout=8500)
            expect(quick.get_by_text("Совпадений: 0",exact=True)).to_be_visible()
            manual.fill("main > *")
            quick.get_by_role("button",name="Проверить локатор",exact=True).click()
            expect(quick.get_by_text("Совпадений: 3",exact=True)).to_be_visible()
            manual.fill("//main/button")
            quick.get_by_role("button",name="Проверить локатор",exact=True).click()
            expect(quick.locator(".locator-toolbar .locator-count")).to_have_text("Совпадений: 1")
            expect(quick.get_by_text("Элемент подсвечен в браузере записи.")).to_be_visible()
            title.fill("Не сохранять")
            page.keyboard.press("Escape")
            expect(quick).to_be_hidden()
            expect(preview).not_to_contain_text("//main/button")
            live.get_by_role("button",name="Править шаг 2").click()
            expect(by_text).to_be_visible()
            custom.click()
            manual.fill("//main/button")
            quick.get_by_role("button",name="Применить",exact=True).click()
            expect(live.get_by_text("XPath: //main/button",exact=True)).to_be_visible()
            expect(preview).to_contain_text('page.locator("//main/button")')
            live.get_by_role("button",name="Править шаг 2").click()
            expect(title).not_to_have_value("Не сохранять")
            title.fill("Включить демо-проверку")
            by_text.get_by_role("button",name="Проверить").click()
            expect(quick.get_by_text("Элемент подсвечен в браузере записи.")).to_be_visible()
            by_text.get_by_role("radio").check()
            expect(preview).to_contain_text('page.locator("//main/button")')
            quick.get_by_role("button",name="Применить",exact=True).click()
            expect(live.get_by_text("Текст: Включить проверку",exact=True)).to_be_visible()
            expect(preview).to_contain_text("# Включить демо-проверку")
            expect(preview).to_contain_text('.get_by_text("Включить проверку"')
            live.get_by_role("button",name="Удалить шаг 1").click()
            removal=page.get_by_role("dialog",name="Удалить шаг 1?")
            removal.get_by_role("button",name="Отмена").click()
            expect(live.get_by_text("Открыть страницу",exact=True)).to_be_visible()
            live.get_by_role("button",name="Удалить шаг 1").click()
            removal.get_by_role("button",name="Удалить",exact=True).click()
            expect(live.get_by_text("Открыть страницу",exact=True)).to_have_count(0)
            expect(preview).not_to_contain_text("# Открыть страницу")
            expect(preview).to_contain_text("page.goto(")
            modal.get_by_role("button",name="Остановить",exact=True).click()
            modal=page.get_by_role("dialog",name="Черновик теста")
            expect(modal.get_by_role("button",name="Добавить шаг")).to_be_visible(timeout=10000)
            expect(modal.get_by_role("button",name="Остановить",exact=True)).to_have_count(0)
            expect(modal.locator("#live-code-output")).to_contain_text("# Включить демо-проверку")
            assert client.get("/api/cases").json() == []
            draft = client.get("/api/recording/draft").json()["case"]
            assert [step["action"] for step in draft["steps"]] == ["goto", "click"]
            page.locator("#case-name").fill("Готовый сценарий")
            page.get_by_role("button",name="Сохранить тест").click()
            expect(page.get_by_text("Тест сохранён.")).to_be_visible()
            expect(page.locator("#open-recorder")).to_have_text("Записать тест")
            expect(page.locator("#draft-notice")).to_be_hidden()
            saved = client.get("/api/cases").json()[0]
            assert saved["name"] == "Готовый сценарий"
            assert len(saved["steps"]) == 1
            assert saved["steps"][0]["title"] == "Включить демо-проверку"
            assert saved["steps"][0]["locator"]["by"] == "text"
            assert client.get("/api/recording").json()["status"] == "idle"
        finally:
            browser.close()

def test_locator_verification_does_not_accept_a_match_on_an_error_page(server):
    from qa_app.execution import verify_locator
    from qa_app.schema import BrowserSettings, Locator

    base, _ = server
    prefs = BrowserSettings(browser="msedge" if os.name == "nt" else "chromium")
    target = Locator(by="css", value="body")
    assert verify_locator(base + "/demo", target, prefs) == {"matches":1, "visible":True}
    assert verify_locator(base + "/missing", target, prefs) == {"matches":None, "visible":False}


def test_locator_assistance_lives_by_the_step_and_prefills_context(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw:
        saved = client.post("/api/demo-case").json()
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page()
            page.goto(base, wait_until="domcontentloaded")
            page.get_by_role("link", name="Настройки", exact=True).click()
            page.get_by_role("link", name="Модели ИИ", exact=True).click()
            expect(page.get_by_role("heading", name="Подключение")).to_be_visible()
            expect(page.get_by_role("button", name="Предложить локатор")).to_have_count(0)
            page.get_by_role("navigation", name="Вкладки проекта").get_by_role("link", name="Тесты", exact=True).click()
            trigger=page.get_by_role("button",name=saved["name"],exact=True)
            trigger.click()
            editor=page.get_by_role("dialog",name="Редактор теста")
            expect(editor).to_be_visible()
            expect(editor.get_by_label("Группа",exact=True)).to_have_count(0)
            assert editor.evaluate("(node) => node.matches(':modal')")
            page.keyboard.press("Escape")
            expect(editor).to_be_hidden()
            expect(trigger).to_be_focused()
            trigger.click()
            row = page.locator("#step-list .step-row").nth(1)
            row.get_by_role("button",name="Править шаг 2",exact=True).click()
            step = page.locator("#step-dialog")
            step.get_by_role("button",name="Подобрать локатор").click()
            dialog = page.get_by_role("dialog",name="Подобрать локатор")
            expect(dialog).to_be_visible()
            expect(dialog.get_by_text("Текущий локатор (JSON)")).to_have_count(0)
            def inject(route):
                request = route.request.post_data_json
                assert request["url"] == base + "/demo"
                assert request["locator"]["name"] == "Включить проверку"
                route.fulfill(json={"candidate":{"by":"role","value":"button","name":"Новый","exact":True},
                                    "verification":{"matches":2,"visible":False}})
            page.route("**/api/ollama/suggest", inject)
            dialog.get_by_role("button",name="Предложить локатор").click()
            expect(dialog.get_by_text("Найдено несколько элементов: 2.")).to_be_visible()
            expect(dialog.get_by_role("button",name="Подставить в шаг")).to_have_count(0)
            page.unroute("**/api/ollama/suggest", inject)
            page.route("**/api/ollama/suggest", lambda route: route.fulfill(json={
                "candidate":{"by":"role","value":"button","name":"Новый","exact":True},
                "verification":{"matches":1,"visible":True}}))
            dialog.get_by_role("button",name="Предложить локатор").click()
            dialog.get_by_role("button",name="Подставить в шаг").click()
            expect(dialog).to_be_hidden()
            expect(step.get_by_role("textbox", name="Локатор", exact=True)).to_have_value('role=button[name="Новый"]')
            step.locator("#apply-step").click()
            expect(step).to_be_hidden()
            expect(row).to_contain_text("Новый")
            assert client.get("/api/cases").json()[0]["steps"][1]["locator"]["name"] == "Включить проверку"
        finally:
            browser.close()

def test_single_locator_field_detects_selectors_and_preserves_scope(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw:
        case=client.post("/api/demo-case").json()
        case["steps"][1]["locator"]["within"]={"by":"css","value":"main"}
        client.put("/api/cases/"+case.pop("id"), json=case).raise_for_status()
        with pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page=browser.new_page(viewport={"width":390,"height":800})
            page.goto(base)
            trigger=page.get_by_role("button",name=case["name"],exact=True)
            trigger.click()
            edit=page.locator("#step-list").get_by_role("button",name="Править шаг 2",exact=True)
            edit.click()
            step=page.locator("#step-dialog")
            field=step.get_by_role("textbox",name="Локатор",exact=True)
            mode=step.get_by_role("combobox",name="Совпадение",exact=True)
            expect(field).to_have_value('role=button[name="Включить проверку"]')
            expect(mode).to_be_visible()
            for value,kind in [("#rating","ID"),("id=rating","ID"),(".nav a","CSS"),("//a[@id='rating']","XPath"),
                               ("(//a)[1]","XPath"),("xpath=//a","XPath"),("test_id=rating","Test ID")]:
                field.fill(value)
                expect(step.locator(".locator-detected")).to_contain_text(kind)
                expect(mode).to_be_hidden()
                assert step.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
            field.fill("text=Рейтинг")
            mode.select_option("partial")
            step.locator("#apply-step").click()
            page.get_by_role("button",name="Сохранить тест").click()
            expect(page.locator("#editor")).to_be_hidden()
            current=client.get("/api/cases").json()[0]["steps"][1]["locator"]
            assert current["by"]=="text" and current["exact"] is False and not current.get("name")
            trigger.click()
            edit.click()
            expect(mode).to_have_value("partial")
            field.fill('role=link[name="Рейтинг"]')
            step.locator("#apply-step").click()
            page.get_by_role("button",name="Сохранить тест").click()
            expect(page.locator("#editor")).to_be_hidden()
            saved=client.get("/api/cases").json()[0]["steps"][1]["locator"]
            assert saved["within"]["value"]=="main" and saved["name"]=="Рейтинг" and saved["value"]=="link"
            trigger.click()
            edit.click()
            field.fill("(//a)[1]")
            step.locator("#apply-step").click()
            page.get_by_role("button",name="Сохранить тест").click()
            expect(page.locator("#editor")).to_be_hidden()
            saved=client.get("/api/cases").json()[0]["steps"][1]["locator"]
            assert saved["value"]=="xpath=(//a)[1]" and saved["by"]=="css" and not saved["name"]


def test_reorder_and_remove_editor_steps(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw:
        case = client.post("/api/demo-case").json()
        first, second, third = case["steps"]
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page()
            page.goto(base)
            page.get_by_role("button", name=case["name"], exact=True).click()
            editor = page.get_by_role("dialog", name="Редактор теста")
            rows = editor.locator(".step-row")
            expect(rows).to_have_count(3)
            expect(editor.get_by_text("Посмотреть и изменить JSON шагов")).to_have_count(0)
            expect(editor.locator("#steps-json, #load-json")).to_have_count(0)
            expect(rows.locator("details")).to_have_count(0)
            expect(editor.get_by_role("button", name="Поднять шаг 1")).to_have_count(0)
            expect(editor.get_by_role("button", name="Опустить шаг 1")).to_have_count(0)
            step = page.locator("#step-dialog")
            edit = rows.first.get_by_role("button", name="Править шаг 1", exact=True)
            expect(edit.locator("svg")).to_be_visible()
            edit.click()
            title = step.get_by_label("Описание в отчёте")
            title.fill("Не применять")
            step.locator("#cancel-step").click()
            expect(rows.first.locator(".step-title")).to_have_text(first["title"])
            edit.click()
            expect(title).to_have_value(first["title"])
            title.fill("Открыть стенд")
            step.locator("#apply-step").click()
            first["title"] = "Открыть стенд"
            editor.get_by_role("button", name="Переместить шаг 1").drag_to(rows.nth(2))
            expect(rows.nth(2).locator(".step-title")).to_have_text(first["title"])
            editor.get_by_role("button", name="Сохранить тест").click()
            expect(editor).to_be_hidden()
            assert client.get("/api/cases").json()[0]["steps"] == [second, third, first]
            page.get_by_role("button", name=case["name"], exact=True).click()
            rows.nth(2).get_by_role("button", name="Править шаг 3", exact=True).click()
            expect(title).to_have_value(first["title"])
            step.locator("#cancel-step").click()
            editor.get_by_role("button", name="Переместить шаг 3").drag_to(rows.nth(0))
            expect(rows.first.locator(".step-title")).to_have_text("Открыть стенд")
            expect(edit).to_be_visible()
            editor.get_by_role("button", name="Переместить шаг 3").press("ArrowUp")
            expect(editor.get_by_role("button", name="Переместить шаг 2")).to_be_focused()
            page.set_viewport_size({"width": 390, "height": 780})
            remove = editor.get_by_role("button", name="Удалить шаг 3")
            expect(remove.locator("svg")).to_be_visible()
            assert editor.evaluate("e => e.scrollWidth <= e.clientWidth")
            remove.click()
            expect(rows).to_have_count(2)
            edit.click()
            expect(title).to_have_value(first["title"])
            assert step.evaluate("e => e.scrollWidth <= e.clientWidth")
            step.locator("#cancel-step").click()
            editor.get_by_role("button", name="Сохранить тест").click()
            expect(editor).to_be_hidden()
            assert client.get("/api/cases").json()[0]["steps"] == [first, third]
        finally:
            browser.close()


def test_drag_scenario_between_tables_and_delete(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw:
        scenario = client.post("/api/demo-case").json()
        name = scenario["name"]
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        try:
            page = browser.new_page(viewport={"width":1280, "height":900})
            page.goto(base)
            tests, before, after = [page.get_by_role("table", name=title, exact=True)
                                    for title in ("Тесты", "Предусловия", "Постусловия")]
            def title(table):
                return table.get_by_role("button", name=name, exact=True)

            tests.get_by_role("checkbox", name="Выбрать "+name, exact=True).check()
            title(tests).drag_to(before)
            expect(title(before)).to_be_visible()
            expect(page.locator(".case-ring")).to_have_text(["0","1","0"])
            expect(page.locator("#bulk-actions")).to_be_hidden()
            before.get_by_role("button", name="Переместить "+name, exact=True).drag_to(after)
            expect(title(after)).to_be_visible()
            expect(page.locator(".case-ring")).to_have_text(["0","0","1"])
            page.reload()
            expect(title(after)).to_be_visible()
            saved = client.get("/api/cases").json()[0]
            assert saved["role"] == "postcondition" and saved["steps"] == scenario["steps"]
            after.get_by_role("button", name="Переместить "+name, exact=True).press("Enter")
            page.get_by_role("dialog").get_by_role("button", name="Тесты", exact=True).click()
            expect(title(tests)).to_be_visible()
            remove = tests.get_by_role("button", name="Удалить сценарий «"+name+"»", exact=True)
            expect(remove.locator("svg")).to_be_visible()
            remove.click()
            dialog = page.get_by_role("dialog", name="Удалить сценарий?")
            expect(dialog.get_by_role("button")).to_have_text(["Отмена", "Удалить"])
            dialog.get_by_role("button", name="Отмена").click()
            remove.click()
            dialog.get_by_role("button", name="Удалить").click()
            expect(title(tests)).to_have_count(0)
            expect(page.locator("#case-count")).to_have_text("0")
            expect(page.locator(".case-ring")).to_have_text(["0","0","0"])
            assert client.get("/api/cases").json() == []
        finally:
            browser.close()


def test_test_properties_code_and_browser_settings(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False, timeout=60) as client, sync_playwright() as pw:
        def make_case(name,role):
            return client.post("/api/cases",json={"name":name,"role":role,"url":base+"/demo",
                "steps":[{"action":"goto","title":"Открыть стенд","value":base+"/demo"}]}).json()
        before=make_case("Подготовить данные","precondition")
        after=make_case("Убрать данные","postcondition")
        scenario=client.post("/api/demo-case").json()
        browser=pw.chromium.launch(channel="msedge" if os.name=="nt" else None)
        try:
            page=browser.new_page(viewport={"width":960,"height":850})
            page.goto(base,wait_until="domcontentloaded")
            test_table = page.get_by_role("table",name="Тесты",exact=True)
            expect(test_table.get_by_role("checkbox",name="Выбрать "+scenario["name"],exact=True)).to_be_visible()
            info = test_table.locator(".case-info")
            picker = info.get_by_role("combobox",name="Предусловие для "+scenario["name"],exact=True)
            post = info.get_by_role("combobox",name="Постусловие для "+scenario["name"],exact=True)
            for select, condition in ((picker, before), (post, after)):
                expect(select.locator("option")).to_have_text(["Нет", condition["name"]])
                expect(select).to_have_value("")
                expect(select.locator("option:checked")).to_have_text("Нет")
            picker.select_option(before["id"])
            expect(page.get_by_text("Предусловие сохранено.")).to_be_visible()
            assert next(item for item in client.get("/api/cases").json() if item["id"]==scenario["id"])["role"] == "test"
            page.reload()
            expect(picker).to_have_value(before["id"])
            post.select_option(after["id"])
            expect(page.get_by_text("Постусловие сохранено.")).to_be_visible()
            expect(post.locator("option")).to_have_text(["Нет", after["name"]])
            post.select_option(label="Нет")
            expect(page.get_by_text("Постусловие снято.", exact=True)).to_be_visible()
            expect(page.locator("#folder-operation")).to_be_hidden()
            page.reload()
            expect(post).to_have_value("")
            expect(post.locator("option:checked")).to_have_text("Нет")
            expect(picker).to_have_value(before["id"])
            post.select_option(after["id"])
            expect(page.get_by_text("Постусловие сохранено.")).to_be_visible()
            page.reload()
            expect(post).to_have_value(after["id"])
            expect(picker).to_have_value(before["id"])
            before_table = page.get_by_role("table",name="Предусловия",exact=True)
            before_table.get_by_role("button",name=before["name"],exact=True).drag_to(test_table)
            expect(page.get_by_text("Сначала отвяжите это условие от тестов.")).to_be_visible()
            test_table.get_by_role("button",name=scenario["name"],exact=True).drag_to(before_table)
            move = page.get_by_role("dialog",name="Переместить сценарий")
            expect(move.get_by_text("Связи этого теста",exact=False)).to_be_visible()
            move.get_by_role("button",name="Отмена").click()
            expect(post).to_have_value(after["id"])
            expect(picker).to_have_value(before["id"])
            expect(page.get_by_role("table",name="Предусловия").get_by_role("button",name="Подготовить данные",exact=True)).to_be_visible()
            expect(page.get_by_role("table",name="Постусловия").get_by_role("button",name="Убрать данные",exact=True)).to_be_visible()
            page.get_by_role("button",name="Посмотреть код "+scenario["name"]).click()
            output=page.get_by_label("Код Python")
            expect(output.get_by_text("finally", exact=True)).to_be_visible()
            code=output.text_content()
            compile(code,"<preview>","exec")
            assert "# Предусловие" in code and "# Постусловие" in code and "finally:" in code
            output.press("ControlOrMeta+a")
            assert page.evaluate("window.getSelection().toString()") == code
            page.get_by_role("dialog",name="Код теста").get_by_role("button",name="Закрыть").click()
            page.get_by_role("link",name="Настройки",exact=True).click()
            expect(page.get_by_role("heading",name="Playwright")).to_be_visible()
            prefs=client.get("/api/settings/browsers").json()
            wait=page.locator("#precondition-timeout")
            expect(wait).to_have_value("30")
            wait.fill("45")
            page.locator("#action-timeout").fill("17")
            page.locator("#assertion-timeout").fill("9")
            page.locator("#locator-timeout").fill("8")
            page.locator("#navigation-timeout").fill("36")
            page.locator("#launch-timeout").fill("31")
            available={item["id"] for item in prefs["options"] if item["installed"]}
            if "firefox" not in available:
                pytest.skip("This test needs installed Playwright Firefox")
            page.locator("#qa-browser").select_option("firefox")
            page.get_by_role("switch",name="Сохранять видео при падении").check()
            page.get_by_role("switch",name="Сохранять скриншот при падении").uncheck()
            toggle = page.get_by_role("switch", name="Запускать прогон в фоне")
            toggle.focus()
            toggle.press("Space")
            expect(toggle).not_to_be_checked()
            toggle.press("Space")
            expect(toggle).to_be_checked()
            page.get_by_role("button",name="Сохранить",exact=True).click()
            expect(page.get_by_text("Настройки браузеров сохранены.")).to_be_visible()
            page.reload()
            expect(wait).to_have_value("45")
            for name, value in [("action","17"),("assertion","9"),("locator","8"),("navigation","36"),("launch","31")]:
                expect(page.locator(f"#{name}-timeout")).to_have_value(value)
            page.get_by_role("button",name="Сбросить ожидания").click()
            expect(wait).to_have_value("30")
            expect(page.locator("#action-timeout")).to_have_value("15")
            expect(page.locator("#qa-browser")).to_have_value("firefox")
            expect(page.locator("#run-video")).to_be_checked()
            assert client.get("/api/settings/browsers").json()["precondition_timeout_s"]==45
            run=client.post("/api/runs",json={"tests":[scenario["id"]]}).json()
            assert run["browser"]=="Firefox (Playwright)" and run["headless"]
            assert "video" not in run["tests"][0] and "screenshot" not in run["tests"][0]
            result=run["tests"][0]
            assert result["status"]=="passed"
            assert result["preconditions"][0]["status"]=="passed"
            assert result["postconditions"][0]["status"]=="passed"
        finally:
            browser.close()


def test_manual_editor_compact_fields_and_multiline_save(server):
    from qa_app.manual import revision

    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        case = client.post("/api/demo-case").raise_for_status().json()
        key = case.pop("id")
        client.post("/api/manual", json={
            "source_id": key, "revision": revision({"test": case, "before": None, "after": None}),
            "name": "Проверка списка", "before": "", "after": "",
            "steps": [{"action": "Открыть список", "data": "", "expected": ""}],
        }).raise_for_status()
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(base + "/#manual")
        expect(page).to_have_url(base + "/#tests")
        edit = page.get_by_role("button", name="Править " + case["name"], exact=True)
        dialog = page.locator("#editor")
        manual = dialog.locator("#manual-form")
        switch = dialog.get_by_role("button", name="Ручной тест-кейс", exact=True)
        edit.click()
        switch.click()
        expect(manual.get_by_label("Название", exact=True)).to_have_value("Проверка списка")
        action = manual.get_by_label("Действие 1")
        expect(action).to_have_value("Открыть список")
        for field in manual.get_by_role("textbox").all():
            expect(field).to_have_css("resize", "none")
        short_height = action.bounding_box()["height"]
        assert short_height <= 42

        steps = "Открыть список\nВыбрать строку\nИзменить название\nСохранить"
        action.fill(steps)
        assert action.bounding_box()["height"] > short_height
        assert action.evaluate("e => e.scrollHeight <= e.clientHeight + 1")
        expected = manual.get_by_label("Ожидаемый результат 1")
        details = "\n".join(f"Строка {i} доступна для проверки" for i in range(1, 41))
        expected.fill(details)
        page.set_viewport_size({"width": 1280, "height": 400})
        manual.get_by_label("Постусловия").scroll_into_view_if_needed()
        save = manual.get_by_role("button", name="Сохранить", exact=True)
        expect(save).to_be_in_viewport(ratio=0.98)
        expect(dialog.get_by_role("button", name="Закрыть")).to_be_in_viewport(ratio=0.98)
        save.click()
        expect(manual.locator("#manual-status")).to_have_text("Ручной тест сохранён.")
        expect(manual).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        page.reload()
        edit.click()
        switch.click()
        expect(action).to_have_value(steps)
        expect(expected).to_have_value(details)
        page.set_viewport_size({"width":390, "height":720})
        manual.get_by_role("button", name="Добавить шаг").click()
        expect(manual.get_by_label("Действие 2")).to_be_focused()
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
        manual.get_by_role("button", name="Удалить шаг 2").click()
        expect(action).to_be_focused()
        expect(expected).to_have_value(details)


def test_manual_case_preview_save_and_detach(server):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    base,_=server
    calls=[]
    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            payload=json.loads(self.rfile.read(int(self.headers["content-length"])))
            calls.append(payload["messages"])
            draft={"name":"Проверка режима","before":"Открыта страница","after":"","steps":[
                {"action":"Включить проверку","data":"Пример","expected":"Проверка включена","checks":[3]}]}
            reply={"choices":[{"message":{"content":json.dumps(draft)}}]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())
    with ThreadingHTTPServer(("127.0.0.1",0), Model) as model, httpx.Client(base_url=base,trust_env=False) as client, \
            sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        Thread(target=model.serve_forever,daemon=True).start()
        try:
            case=client.post("/api/demo-case").json()
            client.put("/api/settings/ai",json={"base_url":f"http://127.0.0.1:{model.server_port}","model":"test"}).raise_for_status()
            client.put("/api/settings/prompts/manual",json={"text":"Наш стиль"}).raise_for_status()
            key = case.pop("id")
            page = browser.new_page()
            manual_reads = []
            page.on("request", lambda req: manual_reads.append(req.url) if req.method == "GET" else None)
            page.goto(base)
            edit = page.get_by_role("button", name="Править " + case["name"], exact=True)
            dialog = page.locator("#editor")
            auto = dialog.get_by_role("button", name="Автотест", exact=True)
            manual = dialog.get_by_role("button", name="Ручной тест-кейс", exact=True)
            auto_form = dialog.locator("#edit-case")
            form = dialog.locator("#manual-form")
            auto_name = auto_form.get_by_label("Название", exact=True)
            data = form.get_by_label("Тестовые данные 1")
            second = form.get_by_label("Действие 2")
            status = form.locator("#manual-status")
            create = dialog.get_by_role("button", name="Создать ручной тест", exact=True)

            edit.click()
            expect(auto).to_have_attribute("aria-pressed", "true")
            expect(manual).to_have_attribute("aria-pressed", "false")
            expect(form).to_be_hidden()
            auto_name.fill("Несохранённая правка")
            manual.click()
            expect(auto).to_have_attribute("aria-pressed", "false")
            expect(manual).to_have_attribute("aria-pressed", "true")
            expect(auto_form).to_be_hidden()
            expect(form).to_be_visible()
            expect(page.locator("dialog[open]")).to_have_count(1)
            expect(create).to_be_visible()
            expect(form.locator("#manual-fields")).to_be_hidden()
            assert not calls
            create.click()
            expect(form.get_by_label("Название", exact=True)).to_have_value("Проверка режима")
            assert len(calls) == 1 and "Наш стиль" in calls[0][0]["content"]
            assert client.get("/api/manual").json() == []
            data.fill("Изменено")
            form.get_by_role("button", name="Добавить шаг").click()
            second.fill("Проверить список")
            auto.click()
            expect(auto_form).to_be_visible()
            expect(form).to_be_hidden()
            expect(auto_name).to_have_value("Несохранённая правка")
            auto_form.locator("#save-edit").click()
            expect(dialog.locator("#editor-notice")).to_contain_text("Сначала сохрани")
            manual.click()
            expect(data).to_have_value("Изменено")
            expect(second).to_have_value("Проверить список")
            expect(page.locator("dialog[open]")).to_have_count(1)
            assert len(calls) == 1
            form.get_by_role("button", name="Сохранить", exact=True).click()
            expect(status).to_have_text("Ручной тест сохранён.")
            expect(form).to_be_visible()
            saved = client.get("/api/manual/by-source/" + key).raise_for_status().json()
            assert saved["source_id"] == key and saved["steps"][0]["data"] == "Изменено"
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()

            assert base + "/api/manual" not in manual_reads
            manual_reads.clear()
            page.reload()
            edit.click()
            expect(auto_name).to_have_value(case["name"])
            manual.click()
            expect(data).to_have_value("Изменено")
            expect(second).to_have_value("Проверить список")
            expect(create).to_be_hidden()
            assert len(calls) == 1
            assert base + "/api/manual/by-source/" + key in manual_reads
            assert base + "/api/manual" not in manual_reads
            form.get_by_role("button", name="Сгенерировать заново").click()
            expect(data).to_have_value("Пример")
            assert len(calls) == 2
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()

            case["name"] = "Обновлённый"
            client.put("/api/cases/" + key, json=case).raise_for_status()
            page.set_viewport_size({"width": 390, "height": 850})
            page.reload()
            page.get_by_role("button", name="Править " + case["name"], exact=True).click()
            manual.click()
            expect(status).to_contain_text("Автотест изменён")
            expect(data).to_have_value("Изменено")
            expect(second).to_have_value("Проверить список")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            client.delete("/api/cases/" + key).raise_for_status()
            page.reload()
            expect(page.locator("#cases")).to_contain_text("Тестов пока нет")
            expect(page.get_by_role("link", name="Ручные тесты")).to_have_count(0)
            expect(page.get_by_role("button", name="Пустой тест")).to_have_count(0)
            expect(page.locator("#manual-list, #unlinked-manual, #manual-dialog")).to_have_count(0)
            expect(page.get_by_text("Проверка режима", exact=True)).to_have_count(0)
            detached, = client.get("/api/manual").raise_for_status().json()
            assert detached["source_id"] is None and detached["id"] == saved["id"]
            assert detached["steps"] == saved["steps"]
            assert len(calls) == 2
        finally:
            model.shutdown()


def test_system_prompt_edit_save_cancel_and_restore(server):
    base, _ = server
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page=browser.new_page(viewport={"width":390,"height":850})
        page.goto(base)
        page.get_by_role("link",name="Настройки",exact=True).click()
        page.get_by_role("link",name="Системные промпты").click()
        forms=page.locator(".prompt-editor")
        expect(forms).to_have_count(3)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        original=forms.first.get_by_role("textbox").input_value()
        for i in range(3):
            form=forms.nth(i)
            field=form.get_by_role("textbox")
            field.fill("   ")
            expect(form.get_by_text("Сохранить",exact=True)).to_be_disabled()
            field.fill("Промпт "+str(i))
            form.get_by_text("Сохранить",exact=True).click()
            expect(form.get_by_role("status")).to_contain_text("Сохранено")
        page.reload()
        expect(forms.first.get_by_role("textbox")).to_have_value("Промпт 0")
        expect(page.locator('[data-tab="settings"]')).to_have_attribute("aria-current", "page")
        expect(page.locator("#recorder-entry")).to_be_hidden()
        forms.first.get_by_text("Вернуть исходный текст").click()
        forms.first.get_by_text("Отменить").click()
        expect(forms.first.get_by_role("textbox")).to_have_value("Промпт 0")
        forms.first.get_by_text("Вернуть исходный текст").click()
        forms.first.get_by_text("Сохранить",exact=True).click()
        expect(forms.first.get_by_role("status")).to_contain_text("Сохранено")
        page.reload()
        expect(forms.first.get_by_role("textbox")).to_have_value(original)
        expect(forms.nth(1).get_by_role("textbox")).to_have_value("Промпт 1")
        expect(forms.last.get_by_role("textbox")).to_have_value("Промпт 2")


def test_compatible_model_settings_are_project_specific(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        client.post("/api/projects",json={"name":"Другой стенд"}).raise_for_status()
    with sync_playwright() as pw:
        with pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page=browser.new_page(viewport={"width":390,"height":850})
            page.route("**/api/ollama/models", lambda r:r.fulfill(json={"models":["local"],"selected":None}))
            page.goto(base+"/#ollama")
            provider=page.get_by_label("Провайдер")
            provider.select_option("openai")
            page.get_by_label("Базовый URL").fill("http://192.168.1.23:1234/v1")
            tls=page.get_by_label("Проверять сертификат сервера")
            expect(tls).to_be_hidden()
            expect(page.locator("#ai-tls-warning")).to_contain_text("HTTP")
            def discover(route):
                data=route.request.post_data_json
                if "other" in data["base_url"]:
                    assert not data["api_key"]
                    return route.fulfill(status=503,json={"detail":"Список недоступен."})
                selected="local/chat" if data["api_key"]=="ui-test-key" else "other/chat"
                route.fulfill(json={"models":["other/chat","local/chat"],"selected":selected})
            page.route("**/api/settings/ai/models",discover)
            key=page.locator("#ai-key")
            key.fill("ui-test-key")
            choices=page.get_by_label("Имя модели",exact=True)
            expect(choices).to_have_value("local/chat")
            expect(page.locator("#ai-models option")).to_have_count(2)
            choices.fill("other/chat")
            page.get_by_role("button",name="Найти модели").click()
            expect(page.locator("#ai-models option")).to_have_count(2)
            expect(choices).to_have_value("other/chat")
            choices.fill("local/chat")
            def probe(route):
                assert route.request.post_data_json["model"]=="local/chat"
                route.fulfill(json={"ok":True})
            page.route("**/api/settings/ai/probe",probe)
            page.get_by_role("button",name="Проверить модель").click()
            expect(page.locator("#ai-model-state")).to_contain_text("Модель ответила")
            expect(page.locator("#ai-state")).not_to_contain_text("local/chat")
            page.get_by_role("button",name="Сохранить подключение").click()
            expect(page.locator("#ai-state")).to_contain_text("local/chat")
            expect(key).to_have_value("")
            page.reload()
            expect(provider).to_have_value("openai")
            expect(key).to_have_value("")
            expect(page.get_by_label("Удалить ключ")).to_be_visible()
            expect(choices).to_have_value("local/chat")
            key.fill("temporary-test")
            page.get_by_label("Базовый URL").fill("https://other.example/v1")
            expect(key).to_have_value("")
            expect(choices).to_be_visible()
            expect(page.locator("#ai-model-state")).to_contain_text("Список недоступен")
            expect(tls).not_to_be_checked()
            expect(page.locator("#ai-tls-warning")).to_be_visible()
            tls.check()
            expect(page.locator("#ai-tls-warning")).to_be_hidden()
            choices.fill("Manual Chat 7B")
            page.get_by_role("button",name="Сохранить подключение").click()
            expect(page.locator("#ai-state")).to_contain_text("Manual Chat 7B")
            page.reload()
            expect(provider).to_have_value("openai")
            expect(tls).to_be_checked()
            expect(page.locator("#ai-tls-warning")).to_be_hidden()
            saved=page.get_by_role("complementary", name="Сохранённые модели")
            expect(saved.get_by_role("button")).to_have_count(2)
            local=saved.get_by_role("button",name="local/chat http://192.168.1.23:1234/v1")
            remote=saved.get_by_role("button",name="Manual Chat 7B https://other.example/v1")
            expect(remote).to_have_attribute("aria-pressed","true")
            local.press("Enter")
            expect(choices).to_have_value("local/chat")
            expect(local).to_be_focused()
            expect(local).to_have_attribute("aria-pressed","true")
            expect(remote).to_have_attribute("aria-pressed","false")
            expect(page.get_by_label("Удалить ключ")).to_be_visible()
            expect(key).to_have_value("")
            page.reload()
            expect(choices).to_have_value("local/chat")
            remote.click()
            expect(choices).to_have_value("Manual Chat 7B")
            expect(tls).to_be_checked()
            page.get_by_label("Базовый URL").fill("https://other.example/second/v1")
            expect(tls).to_be_checked()
            expect(page.locator("#ai-tls-warning")).to_be_hidden()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            page.get_by_role("button",name="Другой стенд",exact=True).click()
            page.goto(base+"/#ollama")
            expect(provider).to_have_value("ollama")
            expect(page.get_by_label("Модель Ollama")).to_be_visible()
            expect(saved.get_by_role("button")).to_have_count(0)
            expect(saved).to_contain_text("Сохрани подключение")


def test_centered_settings_and_saved_model_menu(server):
    base, _ = server
    models = [{"id":1,"model":"Chat","base_url":""},
              {"id":2,"model":"Chat","base_url":"https://models.example/v1"},
              {"id":3,"model":"m"*180,"base_url":"https://models.example/"+"x"*120}]
    saved = [models[0], *({"id":n,"model":f"Local {n}","base_url":""} for n in range(4,9)), *models[1:]]
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page(viewport={"width":1600,"height":920})
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        def settings(index):
            item = models[index]
            return {"saved_models":saved, "provider":"openai" if item["base_url"] else "ollama",
                    "model":item["model"], "base_url":item["base_url"], "verify_tls":True}
        page.route("**/api/settings/ai", lambda route: route.fulfill(json=settings(0)))
        page.route("**/api/ollama/models", lambda route: route.fulfill(json={"models":["Chat"],"selected":"Chat"}))
        page.route("**/api/settings/ai/models", lambda route: route.fulfill(json={"models":["Chat"]}))
        page.route("**/api/settings/ai/saved/2", lambda route: route.fulfill(json=settings(1)))
        page.route("**/api/settings/ai/saved/2", lambda route: route.fulfill(
            status=503,json={"detail":"Не удалось сменить модель"}), times=1)
        page.goto(base+"/#browsers")
        def check_center(selector):
            panel = page.locator(selector).bounding_box()
            workspace = page.locator("#workspace").bounding_box()
            assert panel["x"]+panel["width"]/2 == pytest.approx(workspace["x"]+workspace["width"]/2,abs=1)
        check_center("#browser-settings")
        page.get_by_role("link",name="Модели ИИ",exact=True).click()
        menu = page.get_by_role("complementary",name="Сохранённые модели")
        editor = page.get_by_role("region",name="Подключение")
        local = menu.get_by_role("button",name="Chat Ollama")
        remote = menu.get_by_role("button",name="Chat https://models.example/v1",exact=True)
        expect(local).to_have_attribute("aria-pressed","true")
        check_center("#ollama .model-layout")
        remote.click()
        expect(page.locator("#notice")).to_contain_text("Не удалось сменить модель")
        expect(local).to_have_attribute("aria-pressed","true")
        expect(page.get_by_label("Провайдер")).to_have_value("ollama")
        remote.click()
        expect(remote).to_have_attribute("aria-pressed","true")
        expect(page.locator("#ai-url")).to_have_value(models[1]["base_url"])
        expect(page.locator("#notice")).to_be_hidden()
        for width in (1440,1024,768,320):
            page.set_viewport_size({"width":width,"height":900})
            left, right = menu.bounding_box(), editor.bounding_box()
            if width >= 1024:
                assert left["x"]+left["width"] <= right["x"]+1
            else:
                assert left["y"]+left["height"] <= right["y"]+1
            expect(remote).to_be_in_viewport(ratio=0.98)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert menu.evaluate("menu => menu.scrollWidth <= menu.clientWidth")
        assert not errors


@pytest.mark.parametrize("width", [390, 1280])
def test_navigation_from_settings_to_project(server, width):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        client.post("/api/projects", json={"name":"Другой стенд"}).raise_for_status()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        page = browser.new_page(viewport={"width":width,"height":850})
        page.route("**/api/ollama/models", lambda route: route.fulfill(json={"models":[],"selected":None}))
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
        expect(page.locator("#tests")).to_be_visible()
        grids = page.locator(".case-grid table")
        expect(grids).to_have_count(3)
        column_widths = grids.evaluate_all("(tables) => tables.map(t => [...t.rows[0].cells].map(c => c.getBoundingClientRect().width))")
        assert len(column_widths[0]) == 5 and column_widths[0] == column_widths[1] == column_widths[2]
        project_tabs = page.get_by_role("navigation", name="Вкладки проекта")
        sections = page.get_by_role("navigation", name="Вкладки настроек")
        settings = project_tabs.get_by_role("link", name="Настройки", exact=True)
        results = project_tabs.get_by_role("link", name="Результаты")
        recorder = page.locator("#recorder-entry")
        expect(page.locator("#sidebar").get_by_role("link", name="Настройки", exact=True)).to_have_count(0)
        results.click()
        expect(page.locator("#runs")).to_be_visible()
        expect(recorder).to_be_hidden()
        original = project_tabs.bounding_box()

        def check_settings(section):
            expect(page.locator("#" + section)).to_be_visible()
            expect(page).to_have_url(base + "/#" + section)
            expect(settings).to_have_attribute("aria-current", "page")
            expect(project_tabs.locator('[aria-current="page"]')).to_have_count(1)
            expect(sections.locator('[aria-current="page"]')).to_have_attribute("href", "#" + section)
            expect(page.locator("#project-settings h1")).to_have_text("Настройки")
            expect(page.locator("#crumb")).to_have_text("Основной")
            expect(recorder).to_be_hidden()
            expect(page.get_by_role("link", name="К проекту")).to_have_count(0)
            assert project_tabs.bounding_box() == original
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")

        settings.click()
        check_settings("browsers")
        picker = page.locator("#qa-browser")
        expect(page.locator("#locator-timeout")).to_have_value("5")
        if page.evaluate("CSS.supports('appearance', 'base-select') && CSS.supports('selector(::picker(select))')"):
            picker.focus()
            picker.press("Space")
            expect(picker).to_have_css("appearance","base-select")
            assert picker.evaluate("(node) => getComputedStyle(node, '::picker(select)').borderRadius") == "7px"
            picker.press("Escape")
        sections.get_by_role("link", name="Системные промпты").click()
        check_settings("prompts")
        sections.get_by_role("link", name="Модели ИИ", exact=True).click()
        check_settings("ollama")
        settings.click()
        check_settings("ollama")
        skip = page.get_by_role("link", name="К содержимому")
        skip.focus()
        skip.press("Enter")
        expect(page.locator("#workspace")).to_be_focused()
        expect(page.locator("#ollama")).to_be_visible()
        # Skip-link focus may scroll the workspace. Keep the original scroll position in history.
        page.evaluate("window.scrollTo(0, 0)")
        results.click()
        expect(page.locator("#runs")).to_be_visible()
        expect(results).to_have_attribute("aria-current", "page")
        expect(page.locator("#project-settings")).to_be_hidden()
        expect(recorder).to_be_hidden()
        page.go_back()
        check_settings("ollama")
        other = page.get_by_role("button", name="Другой стенд", exact=True)
        other.click()
        expect(page.locator("#tests")).to_be_visible()
        expect(page.locator("#crumb")).to_have_text("Другой стенд")
        expect(project_tabs.get_by_role("link", name="Тесты", exact=True)).to_have_attribute("aria-current", "page")
        settings.click()
        expect(page.locator("#browsers")).to_be_visible()
        expect(page.locator("#crumb")).to_have_text("Другой стенд")
        other.click()
        expect(page.locator("#tests")).to_be_visible()
        expect(recorder).to_be_visible()
        page.reload()
        expect(page.locator("#crumb")).to_have_text("Другой стенд")
        assert not errors
        browser.close()


def test_existing_draft_is_visible_and_scoped_to_project(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client:
        project = client.post("/api/projects", json={"name":"С черновиком"}).json()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        page = browser.new_page()
        def fake_recording(route):
            has_draft = route.request.headers.get("x-qa-project") == project["id"]
            route.fulfill(json={"status":"finished" if has_draft else "idle","workflow":"draft"})
        page.route("**/api/recording", fake_recording)
        page.route("**/api/recording/draft",lambda route:route.fulfill(json={"skipped":0,
            "case":{"name":"Черновой тест","url":base+"/demo","steps":[
                {"title":"Вход","action":"goto","value":base+"/demo"},
                {"title":"Проверить форму","action":"visible","locator":{"by":"css","value":"#login"}}]}}))
        page.goto(base)
        recorder = page.locator("#open-recorder")
        expect(page.get_by_role("dialog")).to_have_count(0)
        with page.expect_response("**/api/recording"):
            page.get_by_role("button", name="С черновиком", exact=True).click()
        expect(page.get_by_role("dialog")).to_have_count(0)
        expect(recorder).to_have_text("Открыть черновик",timeout=1800)
        expect(page.locator("#draft-notice")).to_contain_text("Чтобы начать новую запись")
        recorder.click()
        modal=page.get_by_role("dialog",name="Черновик теста")
        expect(modal.get_by_role("textbox",name="Название",exact=True)).to_have_value("Черновой тест")
        expect(modal.get_by_text("Посмотреть и изменить JSON шагов")).to_have_count(0)
        expect(modal.locator("#steps-json, #load-json")).to_have_count(0)
        modal.get_by_role("button", name="Переместить шаг 2").click()
        modal.get_by_role("button", name="Переместить шаг 1").click()
        first = modal.locator("#step-list .step-row").first
        expect(first.get_by_role("button", name="Править шаг 1", exact=True)).to_be_visible()
        expect(first.locator(".step-title")).to_have_text("Проверить форму")
        expect(first).to_contain_text("#login")
        expect(modal.locator("#live-code-output")).to_contain_text("Проверить форму")
        code=modal.locator("#live-code-output").inner_text()
        assert code.index("Проверить форму") < code.index("Вход")
        modal.get_by_role("button",name="Закрыть").click()
        page.get_by_role("button",name="Основной",exact=True).click()
        expect(modal).to_be_hidden()
        expect(page.locator("#draft-notice")).to_be_hidden()
        expect(recorder).to_have_text("Записать тест")
        recorder.click()
        modal=page.get_by_role("dialog",name="Запись теста")
        expect(modal.get_by_role("button",name="Начать запись")).to_be_visible()
        browser.close()


def test_delete_draft_from_header_requires_confirmation(server):
    base, folder=server
    draft=folder/"recording-draft"/"draft.json"
    draft.parent.mkdir(exist_ok=True)
    draft.write_text(json.dumps({"name":"Черновик","url":base+"/demo","steps":[
        {"title":"Вход","action":"goto","value":base+"/demo"}]}),encoding="utf-8")
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page=browser.new_page(viewport={"width":320,"height":800})
        page.goto(base)
        remove=page.locator("#project-top").get_by_role("button",name="Удалить черновик")
        expect(remove).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth")==320
        tabs = page.get_by_role("navigation", name="Вкладки проекта")
        original = tabs.bounding_box()
        for key in ("runs", "settings", "tests"):
            link = tabs.locator(f'[data-tab="{key}"]')
            link.click()
            expect(link).to_have_attribute("aria-current", "page")
            assert tabs.bounding_box() == original
            if key != "tests":
                expect(remove).to_be_hidden()
                expect(page.locator("#draft-notice")).to_be_hidden()
            else:
                expect(remove).to_be_visible()
        remove.click()
        dialog=page.get_by_role("dialog",name="Удалить черновик?")
        dialog.get_by_role("button",name="Отмена").click()
        assert draft.exists()
        expect(remove).to_be_focused()
        remove.click()
        dialog.get_by_role("button",name="Удалить",exact=True).click()
        expect(page.locator("#open-recorder")).to_have_text("Записать тест")
        assert tabs.bounding_box() == original
        expect(remove).to_be_hidden()
        assert not draft.exists()
        page.locator("#open-recorder").click()
        expect(page.get_by_role("button",name="Начать запись")).to_be_visible()


def test_allure_project_templates_open_in_browser(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False, timeout=60) as client, \
         sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        case = client.post("/api/demo-case").json()
        page = browser.new_page(viewport={"width":390,"height":800})
        report = browser.new_page()
        page.goto(base+"/#runs")
        expect(page.locator("#runs")).to_be_visible()
        expect(page.locator("#runs #report-settings")).to_have_count(0)
        page.locator('[data-tab="settings"]').click()
        page.get_by_role("link", name="Отчёты", exact=True).click()
        form = page.locator("#reports #report-settings")
        select = form.get_by_role("combobox", name="Шаблон отчёта", exact=True)
        expect(select).to_have_value("awesome", timeout=2500)
        expect(select).to_be_enabled()
        primary, extra = base + "/demo", base + "/demo?env=stage"
        addresses = {"url": primary, "additional_urls": [extra], "url_names": {primary: "Основной", extra: "Тест"}}
        client.put("/api/project/config", json=addresses).raise_for_status()
        def verify_report(url, template, marker):
            report.goto(url)
            if template=="classic":
                suite=report.get_by_text("UI-автотесты",exact=True)
                expect(suite).to_be_visible()
                if not report.get_by_text(marker,exact=True).is_visible():
                    suite.click()
            expect(report.locator("body")).to_contain_text(marker)

        for template, marker in [("classic",case["name"]),("dashboard","100%"),("allure2","Категории"),
                                 ("awesome","UI-автотесты"),("compact","Все тесты пройдены")]:
            select.select_option(template)
            form.get_by_role("button", name="Сохранить", exact=True).click()
            expect(page.get_by_text("Шаблон отчёта сохранён.")).to_be_visible()
            assert client.get("/api/project/config").json() == dict(addresses, allure_template=template)
            page.reload()
            expect(select).to_have_value(template)
            result = client.post("/api/runs", json={"tests":[case["id"]]}).json()
            assert result["report"] and result["allure_template"]==template, result
            url = f"{base}/api/runs/{result['id']}/report"
            verify_report(url+"/view", template, marker)
            html = client.get(url).content
            assert b"googletagmanager.com/gtag/js" not in html
            path = server[1]/"runs"/result["id"]/"report.html"
            assert path.read_bytes() == html
            verify_report(path.as_uri(), template, marker)


def test_compact_report_explores_failures_online_and_offline(server):
    base, folder = server
    with httpx.Client(base_url=base, trust_env=False, timeout=60) as client, \
         sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        passed = client.post("/api/demo-case").json()
        client.put("/api/project/config", json={"allure_template":"compact"}).raise_for_status()
        client.put("/api/settings/browsers", json={"browser":"msedge" if os.name=="nt" else "chromium",
            "assertion_timeout_s":1, "screenshot_on_failure":True, "video_on_failure":True}).raise_for_status()
        expected = "</script><img src=x onerror=alert(1)>"
        wrong = {"action":"has_text", "title":"Проверить статус", "value":expected,
                 "locator":{"by":"role","value":"status"}}
        post = client.post("/api/cases", json={"name":"Очистка", "role":"postcondition",
            "url":base+"/demo", "steps":[wrong]}).json()
        broken = client.post("/api/cases", json={"name":"Проверка запуска", "tags":["nightly"],
            "url":base+"/demo", "steps":[wrong], "postcondition":post["id"]}).json()
        run = client.post("/api/runs", json={"tests":[passed["id"],broken["id"]]}).json()
        assert run["report"] and all(t["duration_ms"] > 0 for t in run["tests"])
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(base+"/#runs")
        expect(page.get_by_role("link", name="Скачать HTML")).to_be_visible()
        view = page.get_by_role("link", name="Открыть отчёт").get_attribute("href")
        path = folder / "runs" / run["id"] / "report.html"
        for url in (base+view, path.as_uri()):
            page.goto(url)
            expect(page.get_by_text("50%", exact=True)).to_be_visible()
            page.get_by_role("button", name="Проверка запуска").first.click()
            expect(page.get_by_text(expected, exact=True).first).to_be_visible()
            expect(page.get_by_text("Ожидание запуска", exact=True).first).to_be_visible()
            expect(page.get_by_text("Постусловие: Очистка", exact=True)).to_be_visible()
            search = page.get_by_role("searchbox")
            search.fill("нет такого теста")
            expect(page.get_by_text("Тесты не найдены")).to_be_visible()
            search.fill("nightly")
            cases = page.get_by_role("region", name="Тесты")
            expect(cases.get_by_text(passed["name"], exact=True)).not_to_be_visible()
            search.clear()
            page.get_by_role("button", name="Прошли").click()
            expect(cases.get_by_text(passed["name"], exact=True)).to_be_visible()
            expect(cases.get_by_text(broken["name"], exact=True)).not_to_be_visible()
            page.get_by_role("button", name="Аналитика").click()
            expect(page.get_by_text("Длительность тестов")).to_be_visible()
            page.get_by_role("button", name="Вложения").click()
            shots = page.get_by_role("button", name="Открыть скриншот")
            expect(shots).to_have_count(2)
            expect(shots.last).to_have_accessible_name("Открыть скриншот · Постусловие: Очистка · Проверить статус")
            shots.first.click()
            expect(page.get_by_role("dialog").locator("img")).to_have_js_property("complete", True)
            assert page.get_by_role("dialog").locator("img").evaluate("img => img.naturalWidth > 0")
            page.keyboard.press("Escape")
            page.get_by_role("button", name="Открыть видео").click()
            video = page.get_by_role("dialog").locator("video")
            expect(video).to_be_visible()
            expect(video).not_to_have_js_property("videoWidth", 0)
            assert video.evaluate("el => el.videoWidth > 0")
            page.keyboard.press("Escape")
            page.get_by_role("button", name="Светлая тема").click()
            expect(page.get_by_role("button", name="Тёмная тема")).to_be_visible()
            for width in (320, 768, 1024, 1440):
                page.set_viewport_size({"width":width, "height":800})
                for name in ("Обзор", "Тесты", "Аналитика", "Вложения"):
                    page.get_by_role("navigation").get_by_role("button", name=name).click()
                    assert page.evaluate("document.documentElement.scrollWidth") == width, (name,width)
        assert not errors


def test_failure_media_switches_and_single_run_report(server):
    base, folder = server
    demo = base + "/demo"
    with httpx.Client(base_url=base, trust_env=False, timeout=90) as client:
        passed = client.post("/api/demo-case").json()
        def missing_case(name):
            r=client.post("/api/cases",json={"name":name,"url":demo,"steps":[
                {"action":"visible","title":"Проверить отсутствующую кнопку","locator":{
                    "by":"role","value":"button","name":"Такой кнопки нет","exact":True}}]})
            r.raise_for_status()
            return r.json()
        broken = missing_case("Падение с видео")
        second = client.post("/api/cases",json={"name":"Падение со скриншотом","url":demo,"steps":[
            {"action":"has_text","title":"Проверить состояние","value":"Проверка включена",
             "locator":{"by":"role","value":"status"}}]}).json()
        browser = "msedge" if os.name == "nt" else "chromium"
        def run(ids, video, screenshot):
            prefs={"browser":browser,"headless":True,"video_on_failure":video,
                   "screenshot_on_failure":screenshot}
            client.put("/api/settings/browsers",json=prefs).raise_for_status()
            r=client.post("/api/runs",json={"tests":ids})
            r.raise_for_status()
            report=r.json()
            assert report["report"] and not report["error"], report
            assert [x["case_id"] for x in report["tests"]]==ids
            root=folder/"runs"/report["id"]/"allure-results"
            jsons=[json.loads(path.read_text(encoding="utf-8")) for path in root.glob("*-result.json")]
            assert {j["testCaseId"] for j in jsons}==set(ids)
            assert not (root/"history").exists()
            html=client.get(f"/api/runs/{report['id']}/report")
            html.raise_for_status()
            return report, root, jsons, html
        first, root, jsons, first_html=run([broken["id"],passed["id"]], True, False)
        failed, ok=first["tests"]
        assert failed["status"]=="failed" and ok["status"]=="passed"
        assert "video" in failed and "screenshot" not in failed and "video" not in ok
        assert len(list(root.glob("*.webm")))==1 and not list(root.glob("*.png"))
        video=client.get(f"/api/runs/{first['id']}/video/{failed['video']}")
        video.raise_for_status()
        assert video.content.startswith(bytes.fromhex("1a45dfa3"))
        assert base64.b64encode(video.content) in first_html.content
        latest, root, jsons, latest_html=run([second["id"]], False, True)
        failed=latest["tests"][0]
        assert "screenshot" in failed and "video" not in failed
        step=jsons[0]["steps"][-1]
        assert step["attachments"][0]["source"]==failed["screenshot"]
        params={p["name"]:p["value"] for p in step["parameters"]}
        assert params["Ожидалось"]=="Проверка включена"
        assert params["Фактически"]=="Ожидание запуска"
        assert "status" in params["Локатор"]
        assert not list(root.glob("*.webm")) and len(list(root.glob("*.png")))==1
        assert base64.b64encode(video.content) not in latest_html.content
        assert jsons[0]["name"]==second["name"]
        assert client.get(f"/api/runs/{first['id']}/report").content==first_html.content
        client.delete(f"/api/runs/{first['id']}").raise_for_status()
        assert not (folder/"runs"/first["id"]).exists()
        assert client.get(f"/api/runs/{first['id']}/video/{first['tests'][0]['video']}").status_code==404
        assert client.get(f"/api/runs/{latest['id']}/report").content==latest_html.content
        assert client.get(f"/api/runs/{latest['id']}/screenshot/{failed['screenshot']}").status_code==200



def test_tree_moves_folder_and_children_only_inside_its_project(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False, timeout=30) as client:
        def make_folder(name, parent=None):
            return client.post("/api/folders", json={"name": name, "parent_id": parent}).raise_for_status().json()["id"]
        source, target, anchor = [make_folder(name) for name in ("Исходная ветка","Готово","Последняя")]
        child = make_folder("Дочерняя папка", source)
        other = client.post("/api/projects", json={"name":"Чужой проект"}).raise_for_status().json()
        for name, fields in [("Тест ветки", {"group": child}), ("Общая подготовка", {"role":"precondition","scope":"all"})]:
            url=base+"/demo"
            client.post("/api/cases", json={"name":name,"url":url,
                "steps":[{"action":"goto","title":"Открыть","value":url}], **fields}).raise_for_status()
        with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
            page=browser.new_page(viewport={"width":1280,"height":900})
            page.goto(base)
            sidebar=page.locator("#project-list")
            own=sidebar.locator(".project-item").filter(has_not_text="Чужой проект")
            start=sidebar.get_by_role("button",name="Исходная ветка",exact=True)
            goal=sidebar.get_by_role("button",name="Готово",exact=True)
            for absent in ("Все сценарии","Без папки","Условия проекта","Папки и условия"):
                expect(sidebar.get_by_text(absent,exact=True)).to_have_count(0)
            other_button=sidebar.get_by_role("button",name=other["name"],exact=True)
            start.drag_to(other_button)
            assert next(x for x in client.get("/api/folders").json() if x["id"]==source)["parent_id"] is None
            start.drag_to(goal)
            expect(page.locator("#notice")).to_contain_text("Папка перемещена")
            assert next(x for x in client.get("/api/folders").json() if x["id"]==source)["parent_id"]==target
            page.reload()
            sidebar.get_by_role("button",name="Подпапки «Готово»",exact=True).click()
            sidebar.get_by_role("button",name="Подпапки «Исходная ветка»",exact=True).click()
            sidebar.get_by_role("button",name="Дочерняя папка",exact=True).click()
            expect(page.locator("#cases")).to_contain_text("Тест ветки")
            expect(page.locator("#before-cases")).to_contain_text("Общая подготовка")
            start.drag_to(own)
            expect(page.locator("#notice")).to_contain_text("Папка перемещена")
            third=sidebar.get_by_role("button",name="Последняя",exact=True)
            start.drag_to(third,target_position={"x":20,"y":2})
            expect(page.locator("#notice")).to_contain_text("Папка перемещена")
            roots=[x["id"] for x in client.get("/api/folders").json() if x["parent_id"] is None]
            assert roots==[target,source,anchor]
            own.click()
            expect(page.locator("#cases")).to_contain_text("Тест ветки")
            start.hover()
            sidebar.get_by_role("button",name="Удалить папку «Исходная ветка»",exact=True).click()
            page.locator("#dialog-submit").click()
            expect(start).to_have_count(0)
            expect(sidebar.get_by_role("button",name="Дочерняя папка",exact=True)).to_be_visible()



@pytest.mark.parametrize("width", [390, 1280])
def test_recording_condition_picker_has_aligned_buttons_and_no_extra_scroll(server,width):
    base, _ = server
    with httpx.Client(base_url=base,trust_env=False) as client:
        for name in ("Вход", "Очень длинное дополнительное предусловие для проверки переноса текста"):
            url=base+"/demo"
            client.post("/api/cases",json={"name":name,"role":"precondition","url":url,
                "steps":[{"action":"goto","title":"Открыть","value":url}]}).raise_for_status()
        with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
            page=browser.new_page(viewport={"width":width,"height":720})
            page.goto(base)
            primary,arrow=page.locator("#open-recorder"),page.locator("#choose-before")
            expect(arrow).to_be_visible()
            a,b=primary.bounding_box(),arrow.bounding_box()
            assert a["y"]==pytest.approx(b["y"]) and a["height"]==pytest.approx(b["height"])
            assert a["x"]+a["width"]==pytest.approx(b["x"])
            arrow.click()
            dialog=page.locator("#record-before")
            expect(dialog).to_be_visible()
            assert dialog.evaluate("x => x.scrollWidth===x.clientWidth && x.scrollHeight===x.clientHeight")
            checks=dialog.get_by_role("checkbox")
            expect(checks).to_have_count(2)
            checks.nth(0).uncheck()
            expect(dialog.get_by_role("button",name="Начать запись")).to_be_disabled()
            checks.nth(1).check()
            expect(dialog.get_by_role("button",name="Начать запись")).to_be_enabled()
            dialog.get_by_role("button",name="Отмена").click()
            expect(dialog).to_be_hidden()
