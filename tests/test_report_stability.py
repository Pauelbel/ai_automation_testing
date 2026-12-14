import json
import os
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from qa_app.execution import sequence
from qa_app.main import create_app
from qa_app.page_activity import StandHttpError
from qa_app.schema import Scenario, WaitSettings


URL = "http://127.0.0.1:8765/demo"


@pytest.mark.parametrize("status", [404, 503])
def test_opening_error_document_stops_before_header_check(status):
    page = Mock()
    page.goto.return_value.status = status
    case = Scenario(name="Проверка шапки", url=URL, steps=[
        {"action":"visible", "title":"Шапка", "locator":{"by":"css", "value":"header"}}
    ])
    rows = []
    _, message = sequence(page, case, rows, waits=WaitSettings(), initialize=True)
    assert f"HTTP {status}" in message
    assert len(rows) == 1 and rows[0]["status"] == "failed"
    page.locator.assert_not_called()


def test_http_error_is_preserved_in_failed_step():
    case = Scenario(name="Стенд", url=URL, steps=[
        {"action":"goto", "title":"Открыть стенд", "value":URL, "wait_for_content":True}
    ])
    rows = []
    with patch("qa_app.execution.open_guided_page", side_effect=StandHttpError(503)):
        _, message = sequence(Mock(), case, rows, waits=WaitSettings())
    assert "HTTP 503" in message
    assert rows[0]["statusDetails"]["message"] == message


def test_failed_url_check_shows_destination_without_query_or_fragment():
    case = Scenario(name="Стенд", url=URL, steps=[
        {"action":"has_url", "title":"Проверить переход", "value":URL}
    ])
    rows = []
    with patch("qa_app.execution.apply_step", side_effect=AssertionError()):
        sequence(Mock(url=URL+"/other?token=hidden#secret"), case, rows, waits=WaitSettings())
    params = {p["name"]:p["value"] for p in rows[0]["parameters"]}
    assert params == {"Ожидалось":URL, "Фактически":URL+"/other (параметры скрыты)"}


def interrupted_run(tmp_path, template):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        client.put("/api/project/config", json={"allure_template":template}).raise_for_status()
        ids = [client.post("/api/cases", json={
            "name":name, "url":URL, "tags":[tag],
            "steps":[{"title":"Старт", "action":"goto", "value":URL}],
        }).raise_for_status().json()["id"] for name, tag in [
            ("Первый", "fast"), ("Прерванный", "slow"), ("Ожидает", "queued")
        ]]
        page = Mock()
        page.goto.return_value.status = 200
        with patch("qa_app.execution.sync_playwright"), patch("qa_app.execution.launch_browser"), \
             patch("qa_app.execution.select_page", side_effect=[(Mock(), page), BrowserError("private")]), \
             patch("qa_app.main.render_report"):
            run = client.post("/api/runs", json={"tests":ids}).raise_for_status().json()
        assert [test["case_id"] for test in run["tests"]] == ids[:2]
        assert [test["status"] for test in run["tests"]] == ["passed", "failed"]
        assert run["error"] and "private" not in run["error"]
        return run, tmp_path / "runs" / run["id"]


def test_interrupted_case_is_in_allure_results(tmp_path):
    run, folder = interrupted_run(tmp_path, "awesome")
    results = [json.loads(p.read_text(encoding="utf-8")) for p in (folder / "allure-results").glob("*-result.json")]
    assert sorted(test["status"] for test in results) == ["failed", "passed"]
    failed = next(test for test in results if test["status"] == "failed")
    summary = run["tests"][1]
    assert failed["testCaseId"] == summary["case_id"]
    assert failed["stop"] - failed["start"] == summary["duration_ms"] >= 0
    assert failed["statusDetails"]["message"] == summary["error"] == run["error"]
    assert {"name":"tag", "value":"slow"} in failed["labels"]


@pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
def test_compact_report_remains_usable_after_interruption(tmp_path):
    run, folder = interrupted_run(tmp_path, "compact")
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto((folder / "report.html").as_uri())
        assert not errors
        assert "NaN" not in page.locator("main").text_content()
        expect(page.get_by_text("50%", exact=True)).to_be_visible()
        expect(page.locator("#overview")).to_contain_text("Прогон прерван")
        expect(page.locator("#overview")).to_contain_text("Не запущено тестов — 1")
        page.get_by_role("button", name="Упали").click()
        page.get_by_role("searchbox").fill("slow")
        page.locator("#tests").get_by_text("Прерванный", exact=True).click()
        expect(page.locator(".case[open]")).to_contain_text(run["error"])
        assert not errors
