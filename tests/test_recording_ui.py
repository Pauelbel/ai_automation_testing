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
