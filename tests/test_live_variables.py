"""Exercise variable selection in both recorder modes on disposable local pages."""
import json
import os

import pytest
from playwright.sync_api import expect, sync_playwright

from test_guided_browser import guided_model, recording_site, sign_in_stand


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")

LOGIN, PASSWORD = "qa-fixture-account", "fixture-pass-37"


def create_credentials(client):
    return [
        client.post("/api/variables", json={"name": name, "value": value}).raise_for_status().json()["id"]
        for name, value in [("Логин", LOGIN), ("Пароль", PASSWORD)]
    ]


@pytest.fixture
def recorder(recording_site, tmp_path, monkeypatch):
    base, port, client, _ = recording_site
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    monkeypatch.delenv("QA_CAPTURE_TEST_ACTIONS", raising=False)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        editor = browser.new_page()
        editor.set_default_timeout(8000)
        errors = []
        editor.on("pageerror", lambda exc: errors.append(str(exc)))

        def start(url, *, guided_case=None):
            client.put("/api/project/config", json={"url": url, "allure_template": "compact"}).raise_for_status()
            editor.goto(base + "/#tests")
            if guided_case:
                editor.get_by_role("button", name="По шагам с ИИ").click()
                editor.get_by_label("Текстовый тест-кейс").fill(guided_case)
                editor.get_by_role("button", name="Начать запись", exact=True).click()
            else:
                editor.locator("#open-recorder").click()
            expect(editor.locator("#live-steps tbody tr")).to_have_count(1, timeout=15000)
            return pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]

        yield client, editor, start
        assert not errors


def test_insert_login_into_focused_field_then_bind_recorded_password(recorder, sign_in_stand):
    client, editor, start = recorder
    _, auth, _ = sign_in_stand
    login_id, password_id = create_credentials(client)
    site = start(auth + "/login")
    username = site.locator("[name=user]")
    rows = editor.locator("#live-steps tbody tr")
    username.click()
    expect(username).to_have_value("")
    editor.get_by_role("button", name="Переменная", exact=True).click()
    editor.get_by_role("combobox", name="Переменная проекта", exact=True).select_option(label="Логин")
    editor.get_by_role("button", name="Подставить", exact=True).click()
    expect(username).to_have_value(LOGIN)
    expect(rows).to_have_count(2)
    opened, filled = client.get("/api/recording").raise_for_status().json()["steps"]
    assert opened["action"] == "goto" and filled["action"] == "fill"
    assert filled["variable_id"] == login_id and filled.get("value") is None

    site.locator("[name=pw]").fill("initial-local-password")
    expect(rows).to_have_count(3)
    dialog = editor.locator("#live-step-dialog")
    picker = dialog.get_by_role("combobox", name="Переменная проекта", exact=True)
    edit = rows.last.get_by_role("button", name="Править шаг 3")
    edit.click()
    dialog.get_by_role("button", name="Переменная", exact=True).click()
    picker.select_option(label="Пароль")
    dialog.get_by_role("button", name="Применить", exact=True).click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(picker).to_have_value(password_id)
    picker.select_option(label="Логин")
    dialog.get_by_role("button", name="Отмена", exact=True).click()
    expect(dialog).to_be_hidden()
    state = client.get("/api/recording").raise_for_status().json()
    assert [s.get("variable_id") for s in state["steps"]] == [None, login_id, password_id]
    assert not state["steps"][2]["has_password"]
    assert all(value not in json.dumps(state) + editor.locator("#live-code-output").inner_text()
               for value in (LOGIN, PASSWORD, "initial-local-password"))

    editor.locator("#save-edit").click()
    expect(editor.locator("#editor")).to_be_hidden(timeout=15000)
    case, = client.get("/api/cases").raise_for_status().json()
    assert [s.get("variable_id") for s in case["steps"]] == [None, login_id, password_id]
    for step in case["steps"][1:]:
        assert step["action"] == "fill" and step["input_origin"] == auth
        assert step.get("value") is None and not step.get("password_token") and not step.get("secret")
    assert all(value not in json.dumps(case) for value in (LOGIN, PASSWORD, "initial-local-password"))


def test_edit_literal_value_before_stopping_recording(recorder):
    client, editor, start = recorder
    site = start(str(client.base_url.join("/stand")))
    site.locator("#city").fill("Тула")
    editor.locator("#live-steps").get_by_role("button", name="Править шаг 2").click()
    dialog = editor.locator("#live-step-dialog")
    dialog.get_by_role("button", name="Значение", exact=True).click()
    dialog.get_by_role("textbox", name="Значение", exact=True).fill("Омск")
    dialog.get_by_role("button", name="Применить", exact=True).click()
    expect(dialog).to_be_hidden()
    editor.locator("#stop-record").click()
    expect(editor.locator("#step-list .step-row")).to_have_count(2, timeout=15000)
    editor.locator("#save-edit").click()
    expect(editor.locator("#editor")).to_be_hidden()
    case, = client.get("/api/cases").raise_for_status().json()
    _, changed = case["steps"]
    assert changed["action"] == "fill" and changed["value"] == "Омск" and not changed.get("variable_id")


def test_guided_sign_in_refreshes_variables_during_recording(recorder, sign_in_stand, guided_model):
    client, _, start = recorder
    stand, _, _ = sign_in_stand
    guided_model.side_effect = lambda _: dict(action="blocked", target=None, value=None, reason="Введите данные.")
    site = start(stand + "/login", guided_case="Пройти авторизацию по логину и паролю")
    panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
    picker = panel.get_by_label("Переменная проекта")
    expect(picker).to_be_visible()
    expect(picker).to_be_disabled()
    login_id, _ = create_credentials(client)
    panel.get_by_role("button", name="Обновить список").click()
    picker.select_option(label="Логин")
    client.put(f"/api/variables/{login_id}", json={"name": "Учетная запись"}).raise_for_status()
    submit = panel.get_by_role("button", name="Подставить")
    submit.click()
    expect(panel.get_by_role("status")).to_contain_text("Список изменился")
    expect(site.locator("[name=user]")).to_have_value("")
    expect(submit).to_be_disabled()
    picker.select_option(label="Учетная запись")
    submit.click()
    expect(site.locator("[name=user]")).to_have_value(LOGIN)


@pytest.mark.parametrize("first_offer", ["fill", "blocked"])
def test_guided_sign_in_uses_local_project_variables(recorder, recording_site, sign_in_stand, guided_model, first_offer):
    client, editor, start = recorder
    stand, _, submissions = sign_in_stand
    requests = recording_site[3]
    login_id, password_id = create_credentials(client)

    def answer(context):
        if first_offer == "blocked" and not context["history"]:
            return dict(action="blocked", target=None, value=None, reason="Укажите логин и пароль для входа.")
        actions = [("fill", "user"), ("fill", "pw"), ("click", "Войти"), ("visible", "Подготовить"), ("done", None)]
        action, label = actions[len(context["history"])]
        target = next((el["id"] for el in context["elements"] if el["label"] == label), None)
        return dict(action=action, target=target, value=None, reason="")

    guided_model.side_effect = answer
    site = start(stand + "/login", guided_case="Пройти авторизацию по логину и паролю. Проверь кнопку Подготовить.")
    panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
    picker = panel.get_by_role("combobox", name="Переменная проекта", exact=True)
    insert = panel.get_by_role("button", name="Подставить", exact=True)
    for field, name, value in [("user", "Логин", LOGIN), ("pw", "Пароль", PASSWORD)]:
        target = site.locator(f"[name={field}]")
        expect(picker).to_have_value("")
        expect(insert).to_be_disabled()
        expect(target).to_have_value("")
        picker.select_option(label=name)
        expect(insert).to_be_enabled()
        expect(target).to_have_value("")
        insert.click()
        expect(target).to_have_value(value)
    for label in ("Войти", "Подготовить"):
        expect(panel.get_by_role("status")).to_contain_text(label)
        expect(picker).to_be_hidden()
        panel.get_by_role("button", name="Да", exact=True).click()
    expect(editor.locator("#record-state")).to_contain_text("Кейс пройден")
    # The account page deliberately echoes both values in its visible text.
    echo = site.locator("body > p")
    expect(echo).to_contain_text(LOGIN)
    expect(echo).to_contain_text(PASSWORD)
    assert any(len(request["history"]) >= 3 for request in requests)
    assert all(secret not in json.dumps(requests) for secret in (LOGIN, PASSWORD, login_id, password_id))

    editor.locator("#stop-record").click()
    expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible(timeout=15000)
    draft = client.get("/api/recording/draft").raise_for_status().json()["case"]
    editor.locator("#save-edit").click()
    expect(editor.locator("#editor")).to_be_hidden()
    saved, = client.get("/api/cases").raise_for_status().json()
    for case in (draft, saved):
        assert [s["action"] for s in case["steps"]] == ["goto", "fill", "fill", "click", "visible"]
        assert [s.get("variable_id") for s in case["steps"]] == [None, login_id, password_id, None, None]
        assert LOGIN not in json.dumps(case) and PASSWORD not in json.dumps(case)
        for step in case["steps"][1:3]:
            assert step["input_origin"] == stand
            assert step.get("value") is None and not step.get("password_token") and not step.get("secret")
    result = client.post("/api/runs", json={"tests": [saved["id"]], "headed": False}).raise_for_status().json()
    assert result["tests"][0]["status"] == "passed", result
    assert submissions == ["/session", "/session"]
