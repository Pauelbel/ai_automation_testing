"""Compare the project settings panels with the browser settings layout."""
import os
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from test_browser import server


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


def check_field_alignment(panel):
    fields = panel.locator("select:visible, input:visible:not([type=checkbox], [type=number])")
    for field in fields.all():
        left, label_left = field.evaluate("""el => [
            el.getBoundingClientRect().left, el.labels[0]?.getBoundingClientRect().left
        ]""")
        assert label_left == pytest.approx(left, abs=1), field.get_attribute("id")


@pytest.mark.parametrize("width", [390, 1440])
def test_settings_panels_match_browser_layout(server, width):
    base, _ = server
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.route("**/api/ollama/models", lambda route: route.fulfill(json={"models": [], "selected": None}))
        page.goto(base)
        page.get_by_role("link", name="Настройки", exact=True).click()
        tabs = page.get_by_role("navigation", name="Вкладки настроек")
        settings = page.locator("#project-settings")
        for title, selector, content in [
            ("Браузеры", "#browser-settings", "#locator-timeout"),
            ("Модели ИИ", "#ollama .panel", "#ai-provider:enabled"),
            ("Системные промпты", "#prompts .panel", ".prompt-editor"),
            ("Переменные", "#variables .panel", "#variable-name"),
            ("Отчёты", "#report-settings", "#allure-template:enabled"),
            ("Экспорт", "#export", "#export-tests"),
        ]:
            tab = tabs.get_by_role("link", name=title, exact=True)
            tab.click()
            expect(tab).to_have_attribute("aria-current", "page")
            panel = settings.locator(selector)
            expect(panel).to_have_count(1)
            expect(panel.locator(content).first).to_be_visible()
            description = panel.locator(":is(h2, .settings-heading) + .settings-description:visible").first
            expect(description).to_contain_text(re.compile(r"\S+\s+\S+"))
            check_field_alignment(panel)
            box = panel.bounding_box()
            container = settings.bounding_box()
            assert box["x"] == pytest.approx(container["x"], abs=1), title
            assert box["width"] == pytest.approx(container["width"], abs=1), title
            offset = box["y"] - container["y"]
            style = panel.evaluate("""element => {
                const css = getComputedStyle(element);
                return [css.padding, css.border, css.borderRadius, css.backgroundColor];
            }""")
            if selector == "#browser-settings":
                browser_offset, browser_style = offset, style
            else:
                assert offset == pytest.approx(browser_offset, abs=1), title
                assert style == browser_style, title
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth"), title
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), title
            actions = panel.locator(".settings-actions:visible")
            expect(actions.first).to_be_visible()
            for row in actions.all():
                button = row.locator("button:visible").last
                expect(button).to_be_visible()
                assert button.evaluate("""button => Math.abs(button.getBoundingClientRect().right -
                    button.closest('.settings-actions').getBoundingClientRect().right) <= 1"""), title
            if selector == "#ollama .panel":
                panel.locator("#ai-provider").select_option("openai")
                expect(panel.locator("#ai-url")).to_be_visible()
                check_field_alignment(panel)
            if selector == "#variables .panel":
                panel.locator("#stand-name").fill("Разработка")
                panel.locator("#stand-url").fill(base + "/demo")
                panel.locator("#save-project-config").click()
                card = panel.locator("#stand-list li")
                expect(card).to_contain_text(base + "/demo")
                for action in ("Изменить", "Удалить"):
                    button = card.get_by_role("button", name=f"{action} стенд «Разработка»", exact=True)
                    expect(button.locator("svg")).to_be_visible()
                    expect(button).to_have_text("")
                panel.locator("#add-stand-url").click()
                panel.get_by_label("Дополнительный URL").fill(base + "/demo?env=stage")
                check_field_alignment(panel)
                panel.locator("#stand-cancel").click()
                expect(panel.locator("#stand-url")).to_be_hidden()
                expect(card).to_have_count(1)
                expect(card).not_to_contain_text("env=stage")
                hint = panel.locator("#variable-usage")
                expect(hint).to_be_visible()
                value = panel.locator("#variable-value").bounding_box()
                assert hint.bounding_box()["x"] == pytest.approx(value["x"], abs=1)
