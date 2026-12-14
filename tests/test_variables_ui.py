"""Exercise variable selection, replay and recording on an isolated local page."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
from threading import Thread
import time

import httpx
from playwright.sync_api import expect, sync_playwright
import pytest

from test_browser import server


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


def test_stand_card_edit_cancel_and_remove(server):
    base, _ = server
    path = "/api/project/config"
    primary, second = base + "/demo", base + "/demo?env=stage"
    renamed = base + "/demo?env=" + "x" * 90
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        initial = client.put(path, json={
            "url":primary, "additional_urls":[second], "url_names":{primary:primary, second:"Приёмка"},
            "allure_template":"compact",
        }).raise_for_status().json()
        page = browser.new_page(viewport={"width":320,"height":850})
        page.goto(base + "/#variables")
        cards = page.locator("#stand-list li")
        expect(cards.first.locator("strong")).to_have_text("Основной стенд")
        edit = cards.last.get_by_role("button", name="Изменить стенд «Приёмка»")
        edit.click()
        url = page.locator("#stand-url")
        expect(url).to_have_value(second)
        url.fill(primary)
        page.locator("#save-project-config").click()
        assert url.evaluate("el => el.validity.customError")
        page.locator("#stand-cancel").click()
        expect(edit).to_be_focused()
        assert client.get(path).json() == initial
        edit.click()
        page.locator("#stand-name").fill("Проверка")
        url.fill(renamed)
        page.locator("#save-project-config").click()
        expect(cards.last).to_contain_text(renamed)
        assert cards.last.evaluate("card => card.scrollWidth <= card.clientWidth")
        assert client.get(path).json()["url_names"] == {primary:primary, renamed:"Проверка"}

        remove = cards.first.get_by_role("button", name="Удалить стенд")
        remove.click()
        dialog = page.locator("#action-dialog")
        expect(dialog).to_contain_text("Основным станет стенд «Проверка»")
        dialog.get_by_role("button", name="Отмена").click()
        expect(remove).to_be_focused()
        expect(cards).to_have_count(2)
        remove.click()
        dialog.get_by_role("button", name="Удалить", exact=True).click()
        expect(cards).to_have_count(1)
        expect(cards.first.locator(".stand-primary")).to_have_text("Основной")
        assert client.get(path).json() == {
            "url":renamed, "additional_urls":[], "url_names":{renamed:"Проверка"}, "allure_template":"compact",
        }
        remove.click()
        expect(dialog).to_contain_text("последний адрес")
        dialog.get_by_role("button", name="Удалить", exact=True).click()
        expect(cards).to_have_count(0)
        page.reload()
        expect(url).to_be_visible()
        expect(url).to_have_value("")
        assert client.get(path).json() == {"url":"", "additional_urls":[], "allure_template":"compact"}


def test_variable_binding_survives_code_edit_and_only_updates_selected_step(server):
    base, _ = server
    fill = {"action":"fill", "title":"Ввести номер", "value":"123", "locator":{"by":"css","value":"#phone"}}
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        case = client.post("/api/cases", json={
            "name":"Профиль", "url":base+"/demo", "steps":[fill,fill],
        }).raise_for_status().json()
        page = browser.new_page(viewport={"width":390,"height":850})
        page.goto(base+"/#variables")
        name, value = page.locator("#variable-name"), page.locator("#variable-value")
        name.fill("Телефон")
        value.fill("123")
        page.locator("#variable-save").click()
        entry = page.locator("#variable-list li")
        expect(entry).to_contain_text("Телефон")
        expect(value).to_have_value("")
        key = entry.get_attribute("data-variable-id")
        page.locator('[data-tab="tests"]').click()
        edit = page.get_by_role("button",name="Править Профиль")
        edit.click()
        edit_step = page.locator("#step-list").get_by_role("button", name="Править шаг 1", exact=True)
        step = page.locator("#step-dialog")
        manual = step.get_by_role("button", name="Значение", exact=True)
        variable = step.get_by_role("button", name="Переменная", exact=True)
        picker = step.get_by_role("combobox", name="Переменная проекта", exact=True)
        text = step.get_by_role("textbox", name="Значение", exact=True)
        cancel = step.get_by_role("button", name="Отмена", exact=True)
        edit_step.click()
        expect(manual).to_have_attribute("aria-pressed", "true")
        expect(picker).to_be_hidden()
        expect(text).to_have_value("123")
        text.fill("456")
        variable.click()
        expect(variable).to_have_attribute("aria-pressed", "true")
        picker.select_option(label="Телефон")
        expect(text).to_be_hidden()
        assert step.evaluate("el => el.scrollWidth <= el.clientWidth")
        manual.click()
        expect(text).to_have_value("456")
        expect(picker).to_be_hidden()
        cancel.click()
        expect(step).to_be_hidden()

        edit_step.click()
        expect(text).to_have_value("123")
        variable.click()
        picker.select_option(label="Телефон")
        step.get_by_role("button", name="Применить", exact=True).click()
        expect(step).to_be_hidden()
        original = client.get("/api/cases/"+case["id"]).raise_for_status().json()["steps"][0]
        assert original["value"] == "123" and "variable_id" not in original
        page.locator("#case-manual").click()
        page.locator("#case-auto").click()
        edit_step.click()
        expect(picker).to_have_value(key)
        manual.click()
        text.fill("789")
        page.keyboard.press("Escape")
        expect(step).to_be_hidden()
        edit_step.click()
        expect(picker).to_have_value(key)
        cancel.click()
        assert page.locator("#editor").evaluate("el => el.scrollWidth <= el.clientWidth")
        page.locator("#save-edit").click()
        expect(page.locator("#editor")).to_be_hidden()
        page.locator('[data-tab="settings"]').click()
        page.get_by_role("link", name="Переменные").click()
        expect(entry).to_contain_text("1 сценарий")
        expect(entry.get_by_role("button", name="Удалить переменную «Телефон»")).to_be_disabled()
        entry.get_by_role("button", name="Изменить переменную «Телефон»").click()
        expect(page.locator("#variable-usage")).to_contain_text("1 сценарий")
        name.fill("Новый телефон")
        value.fill("changed-value")
        page.locator("#variable-save").click()
        expect(entry).to_contain_text("Новый телефон")
        page.locator('[data-tab="tests"]').click()
        page.reload()
        edit.click()
        edit_step.click()
        expect(picker.locator("option:checked")).to_have_text("Новый телефон")
        cancel.click()
        page.locator("#close-edit").click()
        page.get_by_role("button",name="Посмотреть код Профиль").click()
        expect(page.locator("#code-output")).to_contain_text("Новый телефон")
        expect(page.locator("#code-output")).not_to_contain_text("changed-value")
        page.locator("#edit-code").click()
        expect(page.locator("#code-source")).to_have_value(re.compile(r"stored_value\(1\)"))
        page.locator("#apply-code").click()
        expect(page.locator("#code-hint")).to_contain_text("Изменения сохранены")
        first, second = client.get("/api/cases/"+case["id"]).raise_for_status().json()["steps"]
        assert first["variable_id"] == key and first["value"] is None
        assert second["value"] == "123" and "variable_id" not in second


def test_variable_icons_and_delete_confirmation(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as client, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        client.post("/api/variables", json={"name":"Телефон", "value":"123"}).raise_for_status()
        long_name = "X" * 64
        client.post("/api/variables", json={"name":long_name, "value":"hidden-value"}).raise_for_status()
        page = browser.new_page(viewport={"width":1440, "height":900})
        page.goto(base+"/#variables")
        cards = page.locator("#variable-list li")
        expect(cards).to_have_count(2)
        expect(page.locator("#variable-list")).not_to_contain_text("hidden-value")
        assert cards.first.bounding_box()["y"] == cards.last.bounding_box()["y"]
        page.set_viewport_size({"width":320, "height":850})
        assert cards.first.bounding_box()["y"] < cards.last.bounding_box()["y"]
        assert cards.evaluate_all("rows => rows.every(row => row.scrollWidth <= row.clientWidth)")
        entry = cards.filter(has_text="Телефон")
        expect(entry).to_contain_text("Не используется")
        change = entry.get_by_role("button", name="Изменить переменную «Телефон»", exact=True)
        remove = entry.get_by_role("button", name="Удалить переменную «Телефон»", exact=True)
        for button in (change, remove):
            expect(button.locator('svg[aria-hidden="true"] path')).to_be_visible()
            expect(button).to_have_text("")
        remove.click()
        dialog = page.get_by_role("dialog", name="Удалить переменную «Телефон»?", exact=True)
        dialog.get_by_role("button", name="Отмена").click()
        expect(remove).to_be_focused()
        remove.click()
        dialog.get_by_role("button", name="Удалить", exact=True).click()
        expect(dialog).to_be_hidden()
        expect(entry).to_have_count(0)
        assert [item["name"] for item in client.get("/api/variables").raise_for_status().json()] == [long_name]


def test_variable_is_resolved_for_recording_and_replay(server):
    base, folder = server

    class Form(BaseHTTPRequestHandler):
        def do_GET(self):
            html = """<input id="phone" oninput="document.querySelector('button').disabled=this.value!=='new'">
                      <button disabled>Включить проверку</button>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1",0), Form) as site, \
            httpx.Client(base_url=base, trust_env=False, timeout=45) as client:
        url = f"http://127.0.0.1:{site.server_port}/"
        variable = client.post("/api/variables",json={"name":"Код","value":"old"}).raise_for_status().json()
        before = client.post("/api/cases", json={"role":"precondition","name":"Ввод","url":url,"steps":[
            {"action":"fill","title":"Код","variable_id":variable["id"],"locator":{"by":"css","value":"#phone"}}]
        }).raise_for_status().json()
        case = client.post("/api/cases",json={"name":"Кнопка","url":url,"preconditions":[before["id"]],"steps":[
            {"action":"click","title":"Проверить","locator":{"by":"css","value":"button"}}]
        }).raise_for_status().json()
        client.put("/api/variables/"+variable["id"],json={"name":"Код","value":"new"}).raise_for_status()
        client.put("/api/project/config", json={"allure_template":"compact"}).raise_for_status()
        thread = Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            result = client.post("/api/runs",json={"tests":[case["id"]],"headed":False}).raise_for_status().json()
            assert result["tests"][0]["status"] == "passed"
            client.post("/api/recording/start",json={"url":url,"preconditions":[before["id"]]}).raise_for_status()
            marker = folder / "recording-draft" / "test-captured"
            for _ in range(150):
                if marker.exists():
                    break
                time.sleep(.1)
            client.post("/api/recording/stop").raise_for_status()
            assert marker.exists()
        finally:
            site.shutdown()
            thread.join()
