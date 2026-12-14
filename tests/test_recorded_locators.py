import os

import pytest
from playwright.sync_api import sync_playwright

from qa_app.capture_worker import SCRIPT
from qa_app.execution import locate
from qa_app.locator_options import LiveOptions
from qa_app.schema import Locator


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as instance:
        yield instance


@pytest.fixture
def page(browser):
    page = browser.new_page()
    page.evaluate(SCRIPT)
    yield page
    page.close()


def recorded(page, selector):
    raw = page.locator(selector).evaluate("node => window.__qaGuideTools.locator(node)")
    return Locator.model_validate(raw)


def assert_target(page, locator, selector):
    found = locate(page, locator)
    assert found.count() == 1, locator
    assert found.evaluate("(node, selector) => node === document.querySelector(selector)", selector), locator


@pytest.mark.parametrize("control", [
    '<button data-testid="edit">Изменить</button>',
    '<button id="edit">Изменить</button>',
    '<label>Город<input></label>',
    '<input aria-label="Город">',
])
def test_recorder_scopes_repeated_controls_before_and_after_reordering(page, control):
    page.set_content(f'<article data-qa="first">{control}</article><article data-qa="second">{control}</article>')
    selector = '[data-qa="second"] :is(button,input)'
    locator = recorded(page, selector)
    assert_target(page, locator, selector)
    page.evaluate("document.body.prepend(document.querySelector('article:last-child'))")
    assert_target(page, locator, selector)


def test_repeated_ancestors_do_not_break_the_last_resort_selector(page):
    page.set_content('<section id="row"><i>1</i></section><section id="row"><i>2</i></section>')
    selector = "section:last-child i"
    assert_target(page, recorded(page, selector), selector)


def test_identical_links_in_different_regions_survive_layout_change(page):
    page.set_content('<header><a href="/news">Новости</a></header><aside><a href="/news">Новости</a></aside>')
    selector = "aside a"
    locator = recorded(page, selector)
    page.evaluate("document.querySelector('aside').insertAdjacentHTML('afterbegin','<a href=/shop>Магазин</a>')")
    assert_target(page, locator, 'aside a[href="/news"]')


def test_recorder_prefers_names_and_labels_over_ephemeral_ids(page):
    page.set_content('''<button id="react-select-18">Отправить</button>
        <span id="caption">Адрес</span><input aria-labelledby="caption" id=":r1:">
        <input id="field-1844854" placeholder="Город">''')
    selectors = ["button", "[aria-labelledby]", "[placeholder]"]
    locators = [recorded(page, selector) for selector in selectors]
    page.evaluate("document.querySelectorAll('button,input').forEach((el,i) => el.id='regenerated-'+i)")
    for selector, locator in zip(selectors, locators):
        assert_target(page, locator, selector)


def test_composed_label_points_at_the_correct_input(page):
    page.set_content("""<span id="what">Адрес</span><span id="where">доставки</span>
        <input aria-labelledby="what where"><input aria-labelledby="what">""")
    selector = 'input[aria-labelledby="what where"]'
    assert_target(page, recorded(page, selector), selector)


@pytest.mark.parametrize("attr", ["data-qa", "data-test", "data-cy"])
def test_attributes_work_in_recording_and_live_recovery(page, attr):
    page.set_content(f'<div {attr}=\'save "draft"\'>Сохранить</div>')
    saved = recorded(page, "div")
    page.evaluate("document.body.prepend(document.createElement('div'))")
    assert_target(page, saved, f"[{attr}]")
    options = LiveOptions()
    result = options.collect(page, Locator(by="css", value="#old"), step_title="Нажать «Сохранить»")
    first = Locator.model_validate(options.resolve(page, result["token"], 0))
    assert attr in first.value
    assert_target(page, first, f"[{attr}]")


def test_live_options_disambiguate_repeated_buttons_in_distinct_cards(page):
    page.set_content('''<article id="one"><button>Изменить</button></article>
        <article id="two"><button>Изменить</button></article>''')
    options = LiveOptions()
    batch = options.collect(page, Locator(by="role", value="button", name="Изменить"))
    assert len(batch["options"]) == 2
    for index, selector in enumerate(["#one button", "#two button"]):
        item = options.resolve(page, batch["token"], index)
        assert_target(page, Locator.model_validate(item), selector)
    page.locator("#one").evaluate("node => node.remove()")
    refreshed = options.collect(page, Locator.model_validate(item))
    assert refreshed["options"]
    assert all(o["locator"].get("within") for o in refreshed["options"]
               if o["locator"]["by"] in {"role", "text"})
