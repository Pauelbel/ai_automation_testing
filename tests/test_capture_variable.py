"""Bindings in an ordinary live recording must keep the original recipient and hide input data."""
import json
import os
import time

import pytest
from playwright.sync_api import expect, sync_playwright

from qa_app.capture_worker import SCRIPT, edit_fill_step, fill_selected_field
from qa_app.passwords import seal, unseal
from qa_app.schema import Step
from qa_app.store import Store
from test_guided_browser import guided_model, recording_site


URL = "http://recorder.test"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "keys"))
    return Store(tmp_path / "project" / "index.sqlite3")


def test_rebind_only_requested_fill_and_keep_password_replacement_protected(store):
    project = store.path.parent
    variable = store.save_variable("Пароль", "private-1")["id"]
    form = "http://login.test"
    first = Step(action="fill", title="Пароль", locator={"by":"css","value":"#pw"},
                 password_token=seal("original", project, URL, form), input_origin=form)
    steps = [first, first.model_copy()]
    command = {"index":1, "locator":first.locator.model_dump(), "variable_id":variable}
    assert edit_fill_step(steps, command, store, URL) == 1
    assert steps[1].variable_id == variable and steps[1].input_origin == form
    assert steps[1].password_token is None and steps[1].value is None and steps[0] == first
    with pytest.raises(ValueError, match="изменился"):
        edit_fill_step(steps, command, store, URL)
    with pytest.raises(ValueError, match="изменился"):
        edit_fill_step(steps, {**command, "index":0, "locator":{"by":"css","value":"#other"}}, store, URL)
    with pytest.raises(ValueError, match="проекте"):
        edit_fill_step(steps, {**command, "index":0, "variable_id":"a" * 32}, store, URL)
    assert steps[0] == first and steps[1].variable_id == variable
    replacement = {"index":1, "locator":command["locator"], "previous_variable_id":variable,
                   "value_token":seal("replacement", project, URL, URL)}
    edit_fill_step(steps, replacement, store, URL)
    assert not steps[1].variable_id and steps[1].value is None
    assert unseal(steps[1].password_token, project, URL, form) == "replacement"


@pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
def test_active_variable_requires_selected_unique_input_at_recording_origin(store):
    login = store.save_variable("Логин", "login-value")["id"]
    password = store.save_variable("Пароль", "second-value")["id"]
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
            <label for="user">Username</label><input id="user" autofocus>
            <input id="password" type="password"><input id="otp"><input id="readonly" readonly>
        """))
        page.add_init_script(SCRIPT)
        page.goto(URL)
        page.evaluate("() => {window.events=[];window.__qaCapture=async data=>window.events.push(data);}")
        steps = []

        def bind(variable=login):
            return fill_selected_field(page, steps, variable, store, URL, merge=True)

        page.locator("#user").focus()
        with pytest.raises(ValueError, match="выбери поле"):
            bind()
        page.locator("label").click()
        assert bind() == 0
        assert page.locator("#user").input_value() == "login-value"
        assert steps[0].locator.value == "#user" and steps[0].variable_id == login
        assert steps[0].input_origin == URL and steps[0].value is None
        assert "login-value" not in steps[0].model_dump_json()
        assert bind(password) == 0 and len(steps) == 1 and steps[0].variable_id == password
        assert page.locator("#user").input_value() == "second-value"
        page.keyboard.press("Tab")
        assert bind(password) == 1
        assert page.locator("#password").input_value() == "second-value"
        assert not page.evaluate("window.events")
        page.locator("#user").focus()
        with pytest.raises(ValueError, match="выбери поле"):
            bind()
        for field in ("#otp", "#readonly"):
            page.locator(field).click()
            with pytest.raises(ValueError, match="выбери поле"):
                bind()
        page.locator("#user").click()
        with pytest.raises(ValueError, match="проекте"):
            bind("a" * 32)
        page.goto("http://different.test")
        page.locator("#user").click()
        with pytest.raises(ValueError, match="исходный адрес"):
            bind()
        assert not page.locator("#user").input_value() and len(steps) == 2


@pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
def test_ordinary_variable_echo_stays_out_of_locator_prompts(recording_site, tmp_path, monkeypatch):
    base, port, client, requests = recording_site
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "keys"))
    secret = "local-field-value"
    variable = client.post("/api/variables", json={"name":"Город", "value":secret}).raise_for_status().json()["id"]
    client.post("/api/recording/start", json={"url":base+"/stand"}).raise_for_status()
    deadline = time.monotonic() + 15
    while not client.get("/api/recording").json().get("steps"):
        assert time.monotonic() < deadline
        time.sleep(.1)
    with sync_playwright() as pw:
        page = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
        city = page.locator("#city")
        city.click()
        client.post("/api/recording/tool", json={"mode":"pause"}).raise_for_status()
        payload = {"variable_id":variable}
        assert client.post("/api/recording/fill", json=payload).status_code == 409
        expect(city).to_have_value("")
        client.post("/api/recording/tool", json={"mode":"record"}).raise_for_status()
        client.post("/api/recording/fill", json=payload).raise_for_status()
        expect(city).to_have_value(secret)
        city.evaluate("input => input.title=input.value")
        batch = client.post("/api/recording/locator-options", json={"by":"css", "value":"#city"}).raise_for_status().json()
        assert secret not in json.dumps(batch)
        client.post("/api/recording/locator-ai", json={"token":batch["token"]}).raise_for_status()
        assert requests and requests[0]["target"]["title"] == "[данные]"
        assert secret not in json.dumps(requests)
        state = client.get("/api/recording").json()
        assert len(state["steps"]) == 2 and state["steps"][-1]["variable_id"] == variable
        assert secret not in json.dumps(state)


@pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
def test_guided_rebinding_requires_paused_current_step_and_does_not_repeat_input(recording_site, tmp_path, monkeypatch):
    base, port, client, _ = recording_site
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "keys"))
    variable = client.post("/api/variables", json={"name":"Город", "value":"Омск"}).raise_for_status().json()["id"]
    client.post("/api/recording/start", json={"url":base+"/stand", "guided_case":"Заполнить город и открыть окно."}).raise_for_status()
    deadline = time.monotonic() + 15
    while client.get("/api/recording").json().get("guided", {}).get("phase") != "pending":
        assert time.monotonic() < deadline
        time.sleep(.1)
    with sync_playwright() as pw:
        page = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
        panel = page.frame_locator('iframe[title="По шагам с ИИ"]')
        panel.get_by_role("button", name="Да", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("Открыть")
        endpoint = "/api/recording/fill"
        assert client.post(endpoint, json={"variable_id":variable}).status_code == 409
        paused = client.post("/api/recording/tool", json={"mode":"pause"}).raise_for_status().json()["inspector"]
        locator = client.get("/api/recording").json()["steps"][1]["locator"]
        target = {"index":1, "version":paused["version"], "locator":locator}
        assert client.post(endpoint, json={**target, "value":"другой город"}).status_code == 409
        change = {**target, "variable_id":variable, "new_locator":{"by":"css", "value":"input#city"},
                  "title":"Ввести город"}
        updated = client.post(endpoint, json=change).raise_for_status().json()
        assert updated["version"] != paused["version"]
        assert client.post(endpoint, json=change).status_code == 409
        state = client.get("/api/recording").json()
        assert state["inspector"]["paused"] and state["inspector"]["version"] == updated["version"]
        _, fill = state["steps"]
        assert fill["variable_id"] == variable and fill["title"] == "Ввести город"
        assert fill["locator"]["value"] == "input#city"
        expect(page.locator("#city")).to_have_value("Тула")
