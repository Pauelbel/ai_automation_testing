"""Exercise the recorder with trusted keyboard events and replay on a fresh page."""
import os

import pytest
from playwright.sync_api import sync_playwright

from qa_app.capture_worker import SCRIPT
from qa_app.execution import apply_step
from qa_app.schema import Step


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@pytest.fixture(scope="module")
def capture_browser():
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        yield browser


@pytest.fixture
def recorder(capture_browser):
    with capture_browser.new_context() as context:
        page = context.new_page()

        def start(html):
            page.set_content(html)
            # Keep events in the page so an asynchronous binding cannot race
            # the last input action when the test reads the recording.
            page.evaluate("""() => {
                window.events = [];
                window.__qaCapture = async event => window.events.push(event);
            }""")
            page.evaluate(SCRIPT)
            return page

        yield start


def replay(page, html, events):
    fresh = page.context.new_page()
    fresh.set_content(html)
    for event in events:
        value = "Enter" if event["action"] == "press" else event.get("value")
        step = Step(action=event["action"], locator=event["locator"], value=value, title="Replay")
        apply_step(fresh, step, timeout_ms=2000)
    return fresh


@pytest.mark.parametrize("submit", ['<button id="submit">Save</button>', '<input type="submit" id="submit">'])
def test_enter_submits_once_and_keeps_explicit_button_actions(recorder, submit):
    html = f"""<script>window.count = 0</script>
        <form onsubmit="window.count++; return false"><input id="query">{submit}</form>"""
    page = recorder(html)
    page.locator("#query").press("Enter")
    page.locator("#submit").press("Enter")
    page.locator("#submit").click()
    assert page.evaluate("window.count") == 3
    events = page.evaluate("window.events")
    assert [(e["action"], e["locator"]["value"]) for e in events] == [
        ("press", "#query"), ("click", "#submit"), ("click", "#submit")
    ]
    assert replay(page, html, events).evaluate("window.count") == 3


def test_enter_in_standalone_search(recorder):
    html = """<input type="search" id="query" onkeydown="if (event.key === 'Enter') document.title=this.value">"""
    page = recorder(html)
    page.locator("#query").fill("Тула")
    page.locator("#query").press("Enter")
    events = page.evaluate("window.events")
    assert [e["action"] for e in events] == ["fill", "press"]
    assert replay(page, html, events).title() == "Тула"


def test_native_field_values_replay(recorder):
    html = """<input type="" id="text"><input type="date" id="date" value="2024-01-01">
        <input type="range" id="range" value="10">"""
    page = recorder(html)
    page.locator("#text").press("k")
    page.locator("#date").press("ArrowUp")
    page.locator("#range").press("ArrowUp")
    values = page.locator("input").evaluate_all("nodes => nodes.map(n => n.value)")
    events = page.evaluate("window.events")
    assert [(e["action"], e["value"]) for e in events] == [("fill", value) for value in values]
    fresh = replay(page, html, events)
    assert fresh.locator("input").evaluate_all("nodes => nodes.map(n => n.value)") == values


def test_select_removed_by_input_handler(recorder):
    html = """<select id="city" oninput="document.title=this.value; this.remove()">
        <option>Омск</option><option>Тула</option></select>"""
    page = recorder(html)
    page.locator("#city").press("ArrowDown")
    assert page.title() == "Тула"
    events = page.evaluate("window.events")
    assert [(e["action"], e["value"]) for e in events] == [("select_option", "Тула")]
    assert replay(page, html, events).title() == "Тула"


def test_label_replays_without_clicking_invisible_controls(recorder):
    html = """<input hidden type="checkbox" id="a"><label for="a"><span>First</span></label>
        <label>Second<input type="radio" style="visibility:hidden"></label>
        <label>Third<input type="checkbox"></label>
        <label>Fourth<input type="checkbox" style="opacity:0;pointer-events:none"></label>"""
    page = recorder(html)
    for label in ["First", "Second", "Third", "Third", "Fourth"]:
        page.get_by_text(label, exact=True).click()
    events = page.evaluate("window.events")
    assert [e["action"] for e in events] == ["click", "click", "check", "uncheck", "click"]
    fresh = replay(page, html, events)
    assert fresh.locator("input").evaluate_all("nodes => nodes.map(n => n.checked)") == [True, True, False, True]


def test_recorder_detects_sensitive_fields_named_by_reference(recorder):
    page = recorder("""<span id="code">OTP</span><input aria-labelledby="code">
        <span id="pw">Пароль</span><input aria-labelledby="pw">""")
    page.get_by_label("OTP").fill("12345")
    page.get_by_label("Пароль").fill("test-only")
    events = page.evaluate("window.events")
    assert [e["secret"] for e in events] == [True, True]
    assert events[0]["value"] is None


def test_toggle_removed_during_click_replays_once(recorder):
    html = """<input type="checkbox" id="accept" onclick="document.title='accepted'; this.remove()">"""
    page = recorder(html)
    page.locator("#accept").click()
    events = page.evaluate("window.events")
    assert [event["action"] for event in events] == ["click"]
    assert replay(page, html, events).title() == "accepted"
