"""A table action must not undo a change made in another editor."""
import os

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from qa_app.main import create_app
from test_browser import server


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://localhost") as http:
        yield http


def create(client, name, role="test", **values):
    return client.post("/api/cases", json={
        "name": name, "role": role, "url": "http://localhost/demo", "steps": steps("#old"), **values,
    }).raise_for_status().json()


def steps(selector):
    return [{"action": "visible", "title": "Проверить", "locator": {"by": "css", "value": selector}}]


def edit(client, original, **changes):
    return client.patch("/api/cases/" + original["id"], json={
        "previous": {field: original[field] for field in changes}, "changes": changes,
    })


def test_assignment_and_clearing_preserve_concurrent_edits(client):
    before = create(client, "До", "precondition")
    after = create(client, "После", "postcondition")
    old = create(client, "Проверка")
    folder = client.post("/api/folders", json={"name": "Группа"}).raise_for_status().json()
    client.post("/api/cases/move", json={"tests": [old["id"]], "folder": folder["id"]}).raise_for_status()
    edit(client, old, steps=steps("#fixed")).raise_for_status()
    assigned = edit(client, old, preconditions=[before["id"]]).raise_for_status().json()
    assert assigned["precondition"] == before["id"]
    edit(client, old, postconditions=[after["id"]]).raise_for_status()
    saved = edit(client, assigned, preconditions=[]).raise_for_status().json()
    assert saved["preconditions"] == [] and saved["precondition"] is None
    assert saved["postconditions"] == [after["id"]] and saved["postcondition"] == after["id"]
    assert saved["steps"][0]["locator"]["value"] == "#fixed"
    assert saved["group"] == folder["id"]


def test_conflict_does_not_save_any_other_field_or_overwrite_assignment(client):
    old = create(client, "До правки")
    latest = edit(client, old, steps=steps("#fixed")).raise_for_status().json()
    assert edit(client, old, name="Не сохранять", steps=steps("#other")).status_code == 409
    assert client.get("/api/cases/" + old["id"]).json() == latest
    first = create(client, "Первое", "precondition")
    second = create(client, "Второе", "precondition")
    client.post("/api/conditions/" + first["id"] + "/assign", json={"tests": [old["id"]]}).raise_for_status()
    assert edit(client, old, preconditions=[second["id"]]).status_code == 409
    assert edit(client, old, postconditions=[second["id"]]).status_code == 422
    renamed = edit(client, old, name="Другое название").raise_for_status().json()
    assert renamed["preconditions"] == [first["id"]] and not renamed["postconditions"]
    assert renamed["steps"] == latest["steps"]


def test_role_and_scope_changes_preserve_steps_and_validate_links(client):
    old = create(client, "Тест")
    fixed = edit(client, old, steps=steps("#fixed")).raise_for_status().json()
    before = edit(client, old, role="precondition", group=None, scope="selected",
                  preconditions=[], postconditions=[]).raise_for_status().json()
    newer = edit(client, before, name="Вход").raise_for_status().json()
    shared = edit(client, before, scope="all").raise_for_status().json()
    assert shared["steps"] == fixed["steps"] and shared["name"] == newer["name"]
    create(client, "Сценарий", preconditions=[before["id"]])
    assert edit(client, shared, role="test", scope="selected").status_code == 422
    path = "/api/cases/" + shared["id"]
    assert client.patch(path, json={"changes": {"name": "x"}, "previous": {}}).status_code == 422
    assert client.get(path).json() == shared


@pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
def test_two_tabs_change_independent_fields_and_warn_on_conflict(server):
    base, _ = server
    with httpx.Client(base_url=base, trust_env=False) as http, sync_playwright() as pw, \
            pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        before = create(http, "Вход", "precondition")
        case = create(http, "Проверка")
        path = "/api/cases/" + case["id"]
        a, b = browser.new_page(), browser.new_page()
        for page in (a, b):
            page.goto(base + "/#tests")
            expect(page.get_by_role("button", name=case["name"], exact=True)).to_be_visible()
        a.get_by_role("button", name=case["name"], exact=True).click()
        a.locator("#step-list .step-edit").click()
        a.locator("#step-locator-input").fill("#fixed")
        a.locator("#apply-step").click()
        a.locator("#save-edit").click()
        expect(a.locator("#editor")).to_be_hidden()
        with b.expect_request(lambda req: req.method == "PATCH" and req.url == base + path) as request:
            b.get_by_role("combobox", name="Предусловие для Проверка").select_option(before["id"])
        expect(b.get_by_text("Предусловие сохранено.")).to_be_visible()
        assert request.value.post_data_json == {
            "previous": {"preconditions": []}, "changes": {"preconditions": [before["id"]]},
        }
        saved = http.get(path).json()
        assert saved["steps"][0]["locator"]["value"] == "#fixed"
        a.get_by_role("button", name=case["name"], exact=True).click()
        a.locator("#case-name").fill("Новое имя")
        edit(http, saved, steps=steps("#changed")).raise_for_status()
        a.locator("#save-edit").click()
        expect(a.locator("#editor")).to_be_hidden()
        current = http.get(path).json()
        assert current["name"] == "Новое имя" and current["precondition"] == before["id"]
        assert current["steps"][0]["locator"]["value"] == "#changed"
        b.get_by_role("button", name="Посмотреть код Проверка").click()
        b.locator("#edit-code").click()
        source = b.locator("#code-source")
        original = source.input_value()
        source.fill(original.replace("#fixed", "#stale"))
        b.locator("#apply-code").click()
        expect(b.locator("#code-error")).to_contain_text("Изменения не сохранены")
        assert "#stale" in source.input_value()
        assert http.get(path).json() == current
        source.fill(original)
        b.locator("#apply-code").click()
        expect(b.locator("#code-output")).to_contain_text("#changed")
        assert http.get(path).json() == current
