"""Recording UI transitions against a disposable project and controlled worker responses."""
import json
import os

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from test_browser import server

pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@pytest.fixture
def editor_page():
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(5000)
        yield page
        assert not errors


def test_step_dialog_commits_only_applied_steps_in_draft(server, editor_page):
    base, _ = server
    page = editor_page
    page.set_viewport_size({"width":320,"height":640})
    case = {"name":"Черновик", "url":base+"/demo", "steps":[
        {"action":"goto", "title":"Начало", "value":base+"/demo"}
    ]}
    page.route("**/api/recording", lambda r: r.fulfill(json={"status":"finished", "workflow":"draft"}))
    page.route("**/api/recording/draft", lambda r: r.fulfill(json={"case":case,"skipped":0}))
    page.goto(base)
    page.locator("#open-recorder").click()
    rows, code = page.locator("#step-list .step-row"), page.locator("#live-code-output")
    step = page.locator("#step-dialog")
    expect(rows).to_have_count(1)
    expect(code).to_contain_text("Начало")
    page.locator("#add-step").click()
    step.get_by_label("Описание в отчёте").fill("Отменённый шаг")
    page.keyboard.press("Escape")
    expect(page.locator("#add-step")).to_be_focused()
    expect(rows).to_have_count(1)
    expect(code).not_to_contain_text("Отменённый шаг")
    page.locator("#add-step").click()
    step.get_by_role("combobox", name="Действие", exact=True).select_option("fill")
    step.get_by_label("Описание в отчёте").fill("Заполнить поле")
    locator = step.get_by_role("textbox", name="Локатор", exact=True)
    locator.fill("")
    step.locator("#apply-step").click()
    expect(step).to_be_visible()
    locator.fill("#login")
    step.get_by_role("textbox",name="Значение",exact=True).fill("example")
    assert page.locator("#step-fields").evaluate("el=>el.scrollWidth<=el.clientWidth")
    expect(rows).to_have_count(1)
    expect(code).not_to_contain_text("Заполнить поле")
    step.locator("#apply-step").click()
    expect(rows).to_have_count(2)
    expect(rows.last).to_contain_text("#login")
    expect(code).to_contain_text("Заполнить поле")
    edit = rows.last.get_by_role("button", name="Править шаг 2")
    expect(edit).to_be_focused()
    edit.click()
    locator.fill("#other")
    step.locator("#cancel-step").click()
    expect(rows.last).to_contain_text("#login")
    expect(code).not_to_contain_text("#other")


def test_suggestion_uses_the_last_known_address_in_the_step_tab(server, editor_page):
    base, _ = server
    page = editor_page
    click = {"action":"click", "title":"Перейти", "locator":{"by":"css", "value":"a"}}
    check = {"action":"visible", "title":"Проверить кнопку", "locator":{"by":"css", "value":"button"}}
    case = {"name":"Работа во вкладках", "url":base+"/demo", "steps":[
        {"action":"goto", "title":"Старт", "value":base+"/demo"},
        click, {"action":"has_url", "title":"Каталог", "value":base+"/catalog"},
        click, {"action":"switch_to_popup", "title":"Открыть вкладку"}, check,
        {"action":"goto", "title":"Карточка", "value":base+"/product"}, check,
        {"action":"return_to_opener", "title":"Вернуться"}, check,
        {"action":"has_url", "title":"Другой сайт", "value":"https://other.example/"}, check,
    ]}
    page.request.post(base+"/api/cases", data=case, fail_on_status_code=True)
    page.route("**/api/ollama/suggest", lambda route: route.fulfill(json={
        "candidate":click["locator"], "verification":{"matches":0, "visible":False}}))
    page.goto(base+"/#tests")
    page.get_by_role("button", name=case["name"], exact=True).click()
    dialog = page.locator("#locator-dialog")
    step = page.locator("#step-dialog")
    for index, path in [(7, "/product"), (9, "/catalog"), (5, None), (11, None)]:
        row = page.locator("#step-list .step-row").nth(index)
        row.get_by_role("button", name=f"Править шаг {index + 1}", exact=True).click()
        step.get_by_role("button", name="Подобрать локатор").click()
        submit = dialog.get_by_role("button", name="Предложить локатор")
        if path:
            with page.expect_request(base+"/api/ollama/suggest") as request:
                submit.click()
            assert request.value.post_data_json["url"] == base + path
        else:
            expect(submit).to_be_disabled()
            expect(dialog.locator("#locator-error")).to_be_visible()
        dialog.get_by_role("button", name="Закрыть").click()
        step.locator("#cancel-step").click()


@pytest.fixture
def stabilization_case(server, editor_page):
    base, _ = server
    page = editor_page
    case = {"name": "Проверка карточки", "url": base + "/demo", "steps": [
        {"action": "goto", "title": "Старт", "value": base + "/demo"},
        {"action": "click", "title": "Открыть раздел", "locator": {"by": "css", "value": "#menu"}},
        {"action": "visible", "title": "Проверить карточку", "locator": {"by": "css", "value": ".card"}},
        {"action": "click", "title": "Закрыть", "locator": {"by": "css", "value": "#close"}},
    ]}
    saved = page.request.post(base + "/api/cases", data=case, fail_on_status_code=True).json()
    page.route("**/api/locators/stabilize", lambda route: route.fulfill(json={
        "originalMatches": 2,
        "options": [
            {"locator": {"by": "css", "value": "#one"}, "reason": "Первая карточка", "matches": 1},
            {"locator": {"by": "css", "value": "#two"}, "reason": "Вторая карточка", "matches": 1},
        ],
    }))
    page.goto(base + "/#tests")
    page.get_by_role("button", name=case["name"], exact=True).click()
    return base + "/api/cases/" + saved["id"]


def test_stabilization_uses_edited_prefix_and_requires_explicit_selection(stabilization_case, editor_page):
    page = editor_page
    page.set_viewport_size({"width": 390, "height": 800})
    step, dialog = page.locator("#step-dialog"), page.locator("#locator-dialog")
    locator = step.get_by_role("textbox", name="Локатор", exact=True)
    page.get_by_role("button", name="Править шаг 2", exact=True).click()
    locator.fill("#updated-menu")
    step.locator("#apply-step").click()
    page.get_by_role("button", name="Править шаг 3", exact=True).click()
    locator.fill(".new-card")
    step.get_by_role("button", name="Подобрать локатор").click()
    dialog.locator("#intent").fill("Карточка товара")
    with page.expect_request("**/api/locators/stabilize") as request:
        dialog.get_by_role("button", name="Стабилизировать").click()
    assert request.value.method == "POST"
    data = request.value.post_data_json
    assert data["step_index"] == 2 and data["description"] == "Карточка товара"
    prefix = data["scenario"]["steps"]
    assert len(prefix) == 3 and prefix[0]["action"] == "goto"
    assert [s["locator"]["value"] for s in prefix[1:]] == ["#updated-menu", ".new-card"]
    choices = dialog.get_by_role("radio")
    expect(choices).to_have_count(2)
    expect(choices.first).not_to_be_checked()
    expect(choices.last).not_to_be_checked()
    expect(dialog.locator("#review-suggestion:visible:enabled")).to_have_count(0)
    choices.last.check()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
    dialog.get_by_role("button", name="Подставить в шаг").click()
    expect(locator).to_have_value("#two")
    step.locator("#apply-step").click()
    expect(page.locator("#step-list .step-row").nth(2)).to_contain_text("#two")
    original = page.request.get(stabilization_case, fail_on_status_code=True).json()
    assert [s["locator"]["value"] for s in original["steps"][1:]] == ["#menu", ".card", "#close"]
    page.locator("#save-edit").click()
    expect(page.locator("#editor")).to_be_hidden()
    saved = page.request.get(stabilization_case, fail_on_status_code=True).json()
    assert [s["locator"]["value"] for s in saved["steps"][1:]] == ["#updated-menu", "#two", "#close"]


def test_stabilization_stops_at_failed_step_and_allows_cancel(stabilization_case, editor_page):
    page = editor_page
    step, dialog = page.locator("#step-dialog"), page.locator("#locator-dialog")
    message = "Предыдущий шаг 2 не выполнен. Проверь локатор."
    page.route("**/api/locators/stabilize", lambda route: route.fulfill(
        status=422, json={"detail": message}), times=1)
    page.get_by_role("button", name="Править шаг 3", exact=True).click()
    step.get_by_role("button", name="Подобрать локатор").click()
    replay = dialog.get_by_role("button", name="Стабилизировать")
    replay.click()
    expect(dialog.get_by_text(message, exact=True)).to_be_visible()
    expect(dialog.get_by_role("radio")).to_have_count(0)
    expect(dialog.locator("#review-suggestion:visible:enabled")).to_have_count(0)
    replay.click()
    dialog.get_by_role("radio").last.check()
    expect(dialog.get_by_text(message, exact=True)).to_be_hidden()
    dialog.get_by_role("button", name="Подставить в шаг").click()
    expect(step.get_by_role("textbox", name="Локатор", exact=True)).to_have_value("#two")
    step.locator("#cancel-step").click()
    expect(page.locator("#step-list .step-row").nth(2)).to_contain_text(".card")
    saved = page.request.get(stabilization_case, fail_on_status_code=True).json()
    assert saved["steps"][2]["locator"]["value"] == ".card"


def test_accepted_start_recovers_after_first_status_request_fails(server, editor_page):
    page = editor_page
    base, _ = server
    url = base + "/demo"
    starts = []

    def start(route):
        starts.append(route.request.post_data_json)
        route.fulfill(json={"status": "recording"})

    page.route("**/api/recording/start", start)
    page.goto(base)
    page.locator("#open-recorder").click()
    page.locator("#case-url").fill(url)
    page.route("**/api/recording", lambda route: route.fulfill(json={
        "status": "recording", "workflow": "draft", "inspector": {"paused": False},
        "steps": [{"action": "goto", "title": "Открыть стенд", "value": url}]
    }))
    page.route("**/api/recording", lambda route: route.fulfill(
        status=503, json={"detail": "Временная ошибка статуса"}), times=1)
    page.locator("#start-record").click()
    expect(page.locator("#live-steps")).to_contain_text("Открыть стенд")
    expect(page.locator("#editor-notice")).to_be_hidden()
    expect(page.locator("#stop-record")).to_be_enabled()
    assert len(starts) == 1


@pytest.mark.parametrize("skipped,warning", [(0, None), (2, None), (0, "Не удалось защитить пароль.")])
def test_quick_save_requires_review_of_incomplete_recordings(server, editor_page, skipped, warning):
    page = editor_page
    base, folder = server
    url = base + "/demo"
    steps = [{"action": "goto", "title": "Открыть стенд", "value": url},
             {"action": "select_option", "title": "Очистить выбор", "value": "",
              "locator": {"by": "css", "value": "#city"}}]
    state = {"status": "recording", "workflow": "draft", "steps": steps}

    def stop(route):
        directory = folder / "recording-draft"
        directory.mkdir(exist_ok=True)
        draft = {"name": "Черновик", "url": url, "steps": steps, "skipped": skipped, "error": warning}
        (directory / "draft.json").write_text(json.dumps(draft), encoding="utf-8")
        state["status"] = "finished"
        route.fulfill(json=state)

    page.route("**/api/recording", lambda route: route.fulfill(json=state))
    page.route("**/api/recording/stop", stop)
    page.goto(base)
    page.get_by_role("button", name="Вернуться к записи").click()
    page.locator("#case-name").fill("Проверка стенда")
    page.locator("#save-edit").click()
    with httpx.Client(base_url=base, trust_env=False) as client:
        if skipped or warning:
            expect(page.locator("#editor-notice")).to_contain_text(warning or "Пропущено действий: 2")
            expect(page.locator("#save-edit")).to_be_enabled()
            assert client.get("/api/cases").json() == []
            page.locator("#close-edit").click()
            page.locator("#open-recorder").click()
            expect(page.locator("#editor-notice")).to_contain_text(warning or "Пропущено действий: 2")
            page.locator("#save-edit").click()
        expect(page.locator("#notice")).to_contain_text("Тест сохранён.")
        assert [item["name"] for item in client.get("/api/cases").json()] == ["Проверка стенда"]


def test_missing_snapshot_keeps_guided_controls(server, editor_page):
    base, _ = server
    page = editor_page
    state = {"status": "recording", "workflow": "draft", "inspector": {"paused":False, "version":"a"*32},
             "guided":{"phase":"pending", "number":2, "text":"Проверить стенд"},
             "steps":[{"action":"goto", "title":"Старт", "value":base+"/demo"}]}
    page.route("**/api/recording", lambda route: route.fulfill(json=state))
    page.goto(base)
    page.get_by_role("button", name="Вернуться к записи").click()
    expect(page.locator("#record-state")).to_contain_text("Проверить стенд")
    state = {"status":"recording", "workflow":"draft", "steps":None}
    with page.expect_response(base+"/api/recording"):
        pass
    with page.expect_response(base+"/api/recording"):
        pass
    expect(page.locator("#save-edit")).to_be_hidden()
    expect(page.locator("#record-state")).to_contain_text("Проверить стенд")


@pytest.mark.parametrize("failure, already_paused", [("missing", False), ("http", False), ("missing", True)])
def test_live_python_requires_fresh_steps_and_restores_pause(server, editor_page, failure, already_paused):
    base, _ = server
    page = editor_page
    inspector = {"paused": False}
    steps = [{"action": "goto", "title": "Начало", "value": base + "/demo"}]
    state = {"status": "recording", "workflow": "draft", "steps": steps, "inspector": inspector}
    commands = []

    def status(route):
        if commands == ["pause"]:
            if failure == "http":
                route.fulfill(status=503, json={"detail": "Ошибка чтения записи"})
            else:
                route.fulfill(json={"status": "recording", "workflow": "draft", "steps": None})
        else:
            route.fulfill(json=state)

    def tool(route):
        mode = route.request.post_data_json["mode"]
        commands.append(mode)
        inspector["paused"] = mode == "pause"
        # A manual pause in the worker can be newer than the last poll.
        route.fulfill(json={"inspector": inspector, "was_paused": already_paused})

    page.route("**/api/recording", status)
    page.route("**/api/recording/tool", tool)
    page.goto(base)
    page.get_by_role("button", name="Вернуться к записи").click()
    page.locator("#edit-live-code").click()
    expect(page.locator("#editor-notice")).to_be_visible()
    expect(page.locator("#code-source")).to_be_hidden()
    expect(page.locator("#edit-live-code")).to_be_enabled()
    expect(page.locator('[data-tool="pause"]')).to_have_attribute("aria-pressed", "true" if already_paused else "false")
    assert commands == (["pause"] if already_paused else ["pause", "record"])


def test_live_python_uses_paused_snapshot_and_resumes_saved_version(server, editor_page):
    base, _ = server
    page = editor_page
    inspector = {"paused": False, "version": "a" * 32}
    steps = [{"action": "goto", "title": "Начало", "value": base + "/demo"}]
    guide = {"phase": "pending", "number": 2, "text": "Проверить стенд"}
    state = {"status": "recording", "workflow": "draft", "steps": steps, "guided": guide, "inspector": inspector}
    commands = []

    def tool(route):
        command = route.request.post_data_json
        commands.append(command)
        if command["mode"] == "pause":
            steps.append({"action": "has_url", "title": "Последний шаг", "value": base + "/demo"})
            inspector.update(paused=True, version="b" * 32)
            guide["phase"] = "paused"
        else:
            inspector.update(paused=False, version="d" * 32)
            guide["phase"] = "pending"
        route.fulfill(json={"inspector": inspector, "was_paused": command["mode"] == "record"})

    def save(route):
        assert route.request.post_data_json["version"] == "b" * 32
        inspector["version"] = "c" * 32
        route.fulfill(json={"updated": True, "version": inspector["version"]})

    page.route("**/api/recording", lambda route: route.fulfill(json=state))
    page.route("**/api/recording/tool", tool)
    page.route("**/api/code/steps", save)
    page.goto(base)
    page.get_by_role("button", name="Вернуться к записи").click()
    page.locator("#edit-live-code").click()
    expect(page.locator("#code-source")).to_be_visible()
    assert "Последний шаг" in page.locator("#code-source").input_value()
    page.locator("#apply-code").click()
    expect(page.locator("#code-source")).to_be_hidden()
    expect(page.locator('[data-tool="pause"]')).to_have_attribute("aria-pressed", "false")
    assert commands == [{"mode": "pause", "version": "a" * 32}, {"mode": "record", "version": "c" * 32}]


@pytest.mark.parametrize("confirm, paused", [(False, False), (True, False), (True, True)])
def test_guided_deletion_preserves_original_pause_state(server, editor_page, confirm, paused):
    base, _ = server
    page = editor_page
    inspector = {"paused": paused, "version": "a" * 32}
    steps = [{"action": "goto", "title": "Открыть стенд", "value": base + "/demo"}]
    guide = {"phase": "paused" if paused else "pending", "number": 2, "text": "Проверить стенд"}
    state = {"status": "recording", "workflow": "draft", "steps": steps, "guided": guide, "inspector": inspector}
    commands = []

    def tool(route):
        body = route.request.post_data_json
        assert body["version"] == inspector["version"]
        commands.append(body["mode"])
        was_paused = inspector["paused"]
        inspector.update(paused=body["mode"] == "pause", version="b" * 32)
        guide["phase"] = "paused" if inspector["paused"] else "pending"
        route.fulfill(json={"inspector": inspector, "was_paused": was_paused})

    def remove(route):
        assert route.request.post_data_json == {"index": 0, "version": inspector["version"], "delete": True}
        steps.clear()
        inspector["version"] = "c" * 32
        route.fulfill(json={"updated": True, "version": inspector["version"]})

    page.route("**/api/recording", lambda route: route.fulfill(json=state))
    page.route("**/api/recording/tool", tool)
    page.route("**/api/recording/edit-step", remove)
    page.goto(base)
    page.get_by_role("button", name="Вернуться к записи").click()
    page.get_by_role("button", name="Удалить шаг 1").click()
    if confirm:
        page.locator("#dialog-submit").click()
    else:
        expect(page.locator("#action-dialog")).to_be_visible()
        page.keyboard.press("Escape")
    expect(page.locator("#action-dialog")).to_be_hidden()
    expect(page.locator("#live-steps tbody tr")).to_have_count(0 if confirm else 1)
    expect(page.locator('[data-tool="pause"]')).to_have_attribute("aria-pressed", "true" if paused else "false")
    assert commands == (["pause"] if paused else ["pause", "record"])
