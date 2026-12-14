"""Exercise both recorder windows, the subprocess, saved draft and ordinary runner."""
import json
import os
import socket
import subprocess
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from unittest.mock import Mock

import httpx
import pytest
import uvicorn
from fastapi.responses import HTMLResponse, RedirectResponse
from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from qa_app.main import create_app
from qa_app.capture_worker import SCRIPT
from qa_app.guided import GuidedRecorder, Proposal
from qa_app.schema import Step, WaitSettings

pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


def test_named_link_rejects_search_and_can_resume_before_assertion(monkeypatch):
    from qa_app.ai_provider import Connection

    monkeypatch.setattr("qa_app.guided.ProjectConnections.get", lambda *_: Connection("fixture", "http://localhost/v1"))
    # IDs in the original snapshot: header Search, header About Us, sidebar About Us.
    answers = iter([("click", 0), ("click", 2), ("click", 1), ("done", None),
                    ("has_url", None), ("done", None), ("has_text", 0), ("done", None)])
    def complete(*args):
        action, target = next(answers)
        return dict(action=action, target=target, value="About Us" if action == "has_text" else None, reason="")
    monkeypatch.setattr("qa_app.guided.complete", complete)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        page.add_init_script(SCRIPT)
        page.route("**/stand", lambda r:r.fulfill(content_type="text/html", body=
                   '<header><a href="/search">Search</a><a href="/about">About Us</a></header>'
                   '<aside><a href="/about">About Us</a></aside>'))
        page.route("**/about", lambda r:r.fulfill(content_type="text/html", body='<main><h1>About Us</h1></main>'))
        page.goto("http://stand.test/stand")
        case = ('| № | Действие | Ожидаемый результат |\n'
                '| 1 | Нажать на ссылку "О нас" в левом меню | Открылась страница "О нас" |\n'
                '| 2 | Проверить заголовок страницы | Отображается заголовок "About Us" |')
        steps = []
        guide = GuidedRecorder(page,None,case,page.url,steps,lambda s:steps.append(Step.model_validate(s)),
                               WaitSettings(),lambda:False)
        def navigated(frame):
            if frame == page.main_frame:
                guide.revision += 1
        page.on("framenavigated", navigated)
        panel = page.frame_locator('iframe[title="По шагам с ИИ"]')
        def until(phase):
            deadline = time.monotonic()+5
            while time.monotonic()<deadline:
                guide.tick()
                if guide.state["phase"] == phase:
                    return
                page.wait_for_timeout(20)
            pytest.fail(str(guide.summary()))
        until("pending")
        assert "About Us (боковое меню)" in guide.step.title
        frame = page.locator("qa-guide-panel")
        initial = frame.bounding_box()
        handle = panel.locator("strong").bounding_box()
        page.evaluate("window.gripClicks=0; document.addEventListener('click',()=>window.gripClicks++)")
        x, y = handle["x"]+10, handle["y"]+6
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x+125-initial["x"], y+120-initial["y"], steps=12)
        page.mouse.up()
        expect(frame).to_have_css("left", "125px")
        expect(frame).to_have_css("top", "120px")
        guide.tick()
        assert guide.state["phase"] == "pending" and steps == []
        assert page.evaluate("window.gripClicks") == 0
        frame.get_by_role("group").press("ArrowRight")
        expect(frame).to_have_css("left", "141px")
        panel.get_by_text("Да",exact=True).click()
        until("planning_failed")
        expect(frame).to_have_css("left", "141px")
        expect(frame).to_have_css("top", "120px")
        page.set_viewport_size({"width":420,"height":230})
        bounds = frame.bounding_box()
        assert bounds["x"] >= 0 and bounds["x"]+bounds["width"] <= 421
        assert bounds["y"] >= 0 and bounds["y"]+bounds["height"] <= 231
        assert page.url.endswith("/about") and [s.action for s in steps] == ["click"]
        panel.get_by_text("Повторить предложение").click()
        for action in ("has_url", "has_text"):
            until("pending")
            assert guide.step.action == action
            panel.get_by_text("Да",exact=True).click()
        until("done")
        assert [s.action for s in steps] == ["click","has_url","has_text"]


def test_table_waits_for_visible_content_and_records_description(monkeypatch):
    contexts = []

    def proposal(store, context):
        contexts.append(context)
        if context["history"]:
            return Proposal(action="done", target=None, value=None, reason="")
        region = "main" if "описание" in context["case"] else "footer"
        target = next(el for el in context["elements"] if el.get("region") == region)
        return Proposal(action="nonempty_text", target=target["id"], value=None, reason="")

    monkeypatch.setattr("qa_app.guided.propose", proposal)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        page.add_init_script(SCRIPT)
        caption = "Текст магазина " * 20
        page.route("**/stand", lambda route:route.fulfill(content_type="text/html; charset=utf-8",
                    body=f"<body hidden><main><p>{caption}</p></main><footer><p>{caption}</p></footer>"))
        page.goto("http://stand.test/stand")
        case = "| № | Действие | Ожидаемый результат |\n| 1 | Проверить описание | Непустой текст |\n| 2 | Проверить подвал | Непустой текст |"
        steps = []
        guide = GuidedRecorder(page, None, case, page.url, steps, lambda s:steps.append(Step.model_validate(s)),
                               WaitSettings(), lambda:False)
        page.evaluate("setTimeout(() => document.body.hidden=false, 500)")
        deadline = time.monotonic() + 10
        while guide.state["phase"] != "done" and time.monotonic() < deadline:
            guide.tick()
            if guide.state["phase"] == "pending":
                page.frame_locator('iframe[title="По шагам с ИИ"]').get_by_text("Да", exact=True).click()
            page.wait_for_timeout(25)
        assert guide.state["phase"] == "done"
        assert [s.action for s in steps] == ["nonempty_text","nonempty_text"]
        assert steps[0].locator != steps[1].locator
        assert [len(ctx["history"]) for ctx in contexts] == [0,1,0,1]
        assert all(el["truncated"] for el in contexts[0]["elements"])


@pytest.mark.parametrize("redirect", [False, True])
def test_internal_link_verifies_expected_address_after_separate_confirmation(recording_site, monkeypatch, redirect):
    def proposal(store, context):
        if not context["history"]:
            return Proposal(action="click", target=context["elements"][0]["id"], value=None, reason="")
        if len(context["history"]) == 1:
            assert context["last_link_address_available"]
            return Proposal(action="has_url", target=None, value=None, reason="")
        return Proposal(action="done", target=None, value=None, reason="")

    monkeypatch.setattr("qa_app.guided.propose", proposal)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        page.add_init_script(SCRIPT)
        base = recording_site[0]
        expected = "/old-about" if redirect else "/about"
        page.goto(base + "/navigation?link=" + expected)
        steps = []
        guide = GuidedRecorder(page,None,"Нажать ссылку и проверить адрес",page.url,steps,
                               lambda s:steps.append(Step.model_validate(s)),WaitSettings(assertion_timeout_s=1),lambda:False)
        def navigated(frame):
            if frame == page.main_frame:
                guide.revision += 1
        page.on("framenavigated", navigated)
        panel = page.frame_locator('iframe[title="По шагам с ИИ"]')
        def pending():
            deadline = time.monotonic()+5
            while guide.state["phase"] != "pending" and time.monotonic()<deadline:
                guide.tick()
                page.wait_for_timeout(20)
            assert guide.state["phase"] == "pending"
        pending()
        panel.get_by_text("Да",exact=True).click()
        guide.tick()
        pending()
        assert [s.action for s in steps] == ["click"]
        assert guide.step.value == base + expected
        assert panel.get_by_text("Выбрать другой элемент").count() == 0
        panel.get_by_text("Да",exact=True).click()
        if redirect:
            with pytest.raises(ValueError,match="Адрес открытой страницы отличается"):
                guide.tick()
            assert len(steps) == 1
        else:
            guide.tick()
            assert [s.action for s in steps] == ["click","has_url"]


def test_paused_request_cannot_replace_next_proposal(monkeypatch):
    started, release_old, sent_old = (threading.Event() for _ in range(3))
    def proposal(store, context):
        if not started.is_set():
            started.set()
            release_old.wait(8)
            sent_old.set()
            return Proposal(action="blocked",target=None,value=None,reason="Устаревший ответ")
        return Proposal(action="visible",target=context["elements"][0]["id"],value=None,reason="")
    monkeypatch.setattr("qa_app.guided.propose",proposal)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page=browser.new_page()
        page.add_init_script(SCRIPT)
        page.route("**/stand",lambda route:route.fulfill(content_type="text/html",body="<button>Next</button>"))
        page.goto("http://stand.test/stand")
        guide=GuidedRecorder(page,None,"Проверить кнопку",page.url,[],None,WaitSettings(),lambda:False)
        guide.tick()
        assert started.wait(3)
        guide.pause()
        release_old.set()
        assert sent_old.wait(3)
        guide.state.update(phase="observe")
        guide.tick()
        deadline=time.monotonic()+5
        while guide.state["phase"]=="thinking" and time.monotonic()<deadline:
            guide.tick()
            page.wait_for_timeout(20)
        assert guide.state["phase"]=="pending" and guide.step.action=="visible"


def test_reload_invalidates_handles_before_navigation_notification(monkeypatch):
    monkeypatch.setattr("qa_app.guided.propose", lambda *_: Proposal(action="click", target=0, value=None, reason=""))
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        page.add_init_script(SCRIPT)
        page.route("**/directory", lambda r:r.fulfill(content_type="text/html", body="<button>IPv4</button>"))
        page.goto("http://127.0.0.1/directory")
        steps = []
        guide = GuidedRecorder(page, None, "Проверь IP", page.url, steps, steps.append, WaitSettings(), lambda:False)
        guide.tick()
        # A same-URL reload can destroy handles before the worker sees framenavigated.
        page.reload()
        guide.tick()
        assert guide.state["phase"] == "observe" and not steps
        deadline = time.monotonic() + 5
        while guide.state["phase"] != "pending" and time.monotonic() < deadline:
            guide.tick()
            page.wait_for_timeout(10)
        assert guide.state["phase"] == "pending" and not steps


@pytest.mark.parametrize("reason", ["cancel", "other_origin", "other_tab", "other_origin_after_click"])
def test_post_setup_refresh_stops_at_recording_boundaries(monkeypatch, reason):
    requests, steps = [], []
    def propose(store, context):
        requests.append(context)
        return Proposal(action="click", target=context["elements"][0]["id"], value=None, reason="")

    monkeypatch.setattr("qa_app.guided.propose", propose)
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_context().new_page()
        page.add_init_script(SCRIPT)
        page.route("**/stand", lambda r:r.fulfill(content_type="text/html", body="<button>Next</button>"))
        page.goto("http://stand.test/stand")
        cancelled = threading.Event()
        guide = GuidedRecorder(page, None, "Нажми Next", page.url, steps, lambda s:steps.append(Step.model_validate(s)),
                               WaitSettings(), cancelled.is_set, after_setup=True)
        guide.tick()
        if reason == "other_origin_after_click":
            deadline = time.monotonic() + 5
            while guide.state["phase"] != "pending" and time.monotonic() < deadline:
                guide.tick()
                page.wait_for_timeout(10)
            page.frame_locator('iframe').get_by_role("button", name="Да", exact=True).click()
            guide.tick()
            assert [step.action for step in steps] == ["click"]
            guide.tick()
            page.goto("http://elsewhere.test/stand")
        elif reason == "other_origin":
            page.goto("http://elsewhere.test/stand")
        elif reason == "other_tab":
            page.context.new_page()
        else:
            page.evaluate("document.body.appendChild(document.createElement('dialog')).showModal()")
            cancelled.set()
        with pytest.raises(ValueError):
            guide.tick()
        assert len(requests) == 1


@pytest.fixture
def guided_model():
    def answer(context):
        sequence = [("fill","Город","Тула"), ("click","Назад",None),
                    ("has_text","Готово","Готово"), ("done",None,None)]
        if context["case"].startswith("Заполнить город"):
            actions = [s["action"] for s in context["history"]]
            index = 0 if "fill" not in actions else 1 if "click" not in actions else 2 if "has_text" not in actions else 3
            sequence[1] = ("click","Открыть",None)
        else:
            index = len(context["history"])
        action, label, value = sequence[index]
        target = next((el["id"] for el in context["elements"] if el["label"] == label), None)
        return dict(action=action, target=target, value=value, reason="")
    return Mock(side_effect=answer)


def test_confirming_uncertain_click_records_once_without_resending(monkeypatch):
    from qa_app import guided

    original_apply = guided.apply_step

    def lose_acknowledgement(*args, **kwargs):
        original_apply(*args, **kwargs)
        raise BrowserError("Acknowledgement lost after dispatch")

    monkeypatch.setattr(guided, "apply_step", lose_acknowledgement)
    monkeypatch.setattr(guided, "propose", lambda *_: Proposal(action="click", target=0, value=None, reason=""))
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        page = browser.new_page()
        page.add_init_script(SCRIPT)
        page.route("**/create", lambda r:r.fulfill(content_type="text/html", body=
                   '<button onclick="window.submissions++">Create</button><script>window.submissions=0</script>'))
        page.goto("http://stand.test/create")
        steps = []
        guide = GuidedRecorder(page, None, "Создать заявку", page.url, steps,
                               lambda data:steps.append(Step.model_validate(data)), WaitSettings(), lambda:False)
        deadline = time.monotonic() + 5
        while guide.state["phase"] != "pending":
            assert time.monotonic() < deadline
            guide.tick()
            page.wait_for_timeout(20)
        page.frame_locator('iframe[title="По шагам с ИИ"]').get_by_role("button", name="Да", exact=True).click()
        with pytest.raises(ValueError) as failure:
            guide.tick()
        guide.interrupt(str(failure.value))
        assert not steps and page.evaluate("window.submissions") == 1
        report = guide.summary()
        assert report["uncertain_action"]
        guide.resume_interrupted("accept_guided_action", report["recovery_token"])
        with pytest.raises(ValueError):
            guide.resume_interrupted("accept_guided_action", report["recovery_token"])
        assert page.evaluate("window.submissions") == 1 and [s.action for s in steps] == ["click"]


@pytest.fixture
def recording_site(tmp_path, monkeypatch, guided_model):
    channel = "msedge" if os.name == "nt" else "chromium"
    monkeypatch.setenv("QA_CAPTURE_TEST_HEADLESS", "1")
    app = create_app(tmp_path, channel=channel)
    @app.get("/navigation", response_class=HTMLResponse)
    def navigation(link: str):
        href = "/old-about" if link == "/old-about" else "/about"
        return f'<a href="{href}">About</a>'

    @app.get("/old-about")
    def old_about():
        return RedirectResponse("/about")

    @app.get("/about", response_class=HTMLResponse)
    def about():
        return "<h1>About</h1>"
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        debug_port = sock.getsockname()[1]
    # Only the test recorder exposes a loopback DevTools connection for its second window.
    popen = subprocess.Popen

    def start(args, *rest, **kwargs):
        if isinstance(args, list) and args[1:3] == ["-m", "qa_app.capture_worker"]:
            wrapper = (
                "import runpy; from qa_app import browsers; "
                f"browsers.launch_browser=lambda pw,channel,**kw: pw.chromium.launch("
                f"channel={('msedge' if os.name == 'nt' else None)!r},headless=True,"
                f"args=['--remote-debugging-port={debug_port}']); "
                "runpy.run_module('qa_app.capture_worker',run_name='__main__')"
            )
            args = [args[0], "-c", wrapper, *args[3:]]
        return popen(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", start)
    requests = []

    @app.get("/stand", response_class=HTMLResponse)
    def stand():
        return """<!doctype html><meta charset=utf-8><input id=city placeholder=Город>
            <input type=password value="never-export-this">
            <button id=wrong onclick="this.dataset.clicked=1">Назад</button>
            <button id=open onclick="document.querySelector('dialog').showModal()">Открыть</button>
            <dialog><p id=status>Готово</p></dialog>"""

    @app.post("/model/chat/completions")
    def model(payload:dict):
        context = json.loads(payload["messages"][1]["content"])
        requests.append(context)
        if "basicLocators" in context:
            options = [dict(by=by,value=value,name="",scope="",reason="Проверенный вариант")
                       for by,value in [("id","city"),("placeholder","Город"),("css","input#city")]]
            return {"choices":[{"message":{"content":json.dumps({"locators":options})}}]}
        response = guided_model(context)
        return {"choices":[{"message":{"content":json.dumps(response)}}]}

    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets":[listener]}, daemon=True)
        thread.start()
        with httpx.Client(base_url=base, timeout=60, trust_env=False) as client:
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.05)
                client.put("/api/settings/ai", json={"model":"fixture", "base_url":base+"/model"}).raise_for_status()
                client.put("/api/project/config", json={"url":base+"/stand", "allure_template":"compact"}).raise_for_status()
                yield base, debug_port, client, requests
            finally:
                client.post("/api/recording/stop")
                server.should_exit = True
                thread.join(10)


def test_guided_live_editor_and_tools(recording_site):
    base, port, client, requests = recording_site
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        editor = browser.new_page()
        editor.goto(base)
        editor.get_by_role("button",name="По шагам с ИИ").click()
        editor.get_by_label("Текстовый тест-кейс").fill("Заполнить город, открыть окно и проверить текст Готово.")
        editor.get_by_role("button",name="Начать запись",exact=True).click()
        expect(editor.locator("#record-state")).to_contain_text("Подтвердите",timeout=15000)
        site = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
        panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
        yes = panel.get_by_role("button",name="Да",exact=True)
        yes.click()
        expect(panel.get_by_role("status")).to_contain_text("Открыть")
        site.locator("#city").evaluate("input => input.title=input.value")
        editor.get_by_role("button",name="Пауза",exact=True).click()
        editor.get_by_role("button",name="Править шаг 2").click()
        expect(site.locator('iframe[title="По шагам с ИИ"]')).to_have_count(0)
        expect(site.locator("dialog")).to_be_hidden()
        dialog = editor.locator("#live-step-dialog")
        old_version=client.get("/api/recording").json()["inspector"]["version"]
        dialog.get_by_label("Название шага").fill("Ввести город")
        dialog.get_by_role("tab",name="ИИ",exact=True).click()
        expect(dialog.get_by_role("radiogroup",name="Локаторы от ИИ").get_by_role("radio").first).to_be_visible(timeout=15000)
        contexts=[ctx for ctx in requests if "basicLocators" in ctx]
        assert contexts and contexts[0]["target"]["title"]=="[данные]"
        assert "Тула" not in json.dumps(contexts,ensure_ascii=False)
        dialog.get_by_role("tab",name="Ручной").click()
        dialog.get_by_label("Ручной локатор").fill("input#city")
        dialog.get_by_role("button",name="Проверить локатор").click()
        expect(dialog.locator("#live-step-result")).to_contain_text("подсвечен")
        editor.locator("#apply-live-step").click()
        expect(dialog).to_be_hidden()
        expect(editor.get_by_role("button",name="Продолжить",exact=True)).to_be_visible()
        assert client.get("/api/recording").json()["guided"]["phase"] == "paused"
        editor.get_by_role("button",name="Править шаг 2").click()
        dialog.get_by_role("button",name="Отмена").click()
        expect(dialog).to_be_hidden()
        assert client.get("/api/recording").json()["guided"]["phase"] == "paused"
        stale=client.post("/api/recording/edit-step",json={"index":1,"version":old_version,"delete":True})
        assert stale.status_code==409
        for mode, selector in [("pick","#open"),("visible","#open"),("has_text","#wrong"),("has_value","#city")]:
            editor.locator(f'button[data-tool="{mode}"]').click()
            site.locator("qa-picker-overlay").wait_for(state="attached")
            box = site.locator(selector).bounding_box()
            site.mouse.click(box["x"]+5,box["y"]+5)
            site.locator("qa-picker-overlay").wait_for(state="detached")
            if mode=="pick":
                expect(editor.locator("#picked-locator")).to_contain_text("#open")
        expect(site.locator("dialog")).to_be_hidden()
        expect(editor.locator("#live-steps tbody tr")).to_have_count(5)
        editor.get_by_role("button",name="Удалить шаг 4").click()
        editor.locator("#dialog-submit").click()
        expect(editor.locator("#live-steps tbody tr")).to_have_count(4)
        editor.locator("#edit-live-code").click()
        source=editor.locator("#code-source")
        expect(source).to_be_visible()
        assert "stored_value(2)" in source.input_value() and "never-export-this" not in source.input_value()
        source.fill(source.input_value().replace("# Ввести город","# Город заказа"))
        editor.locator("#apply-code").click()
        expect(editor.locator("#live-steps")).to_contain_text("Город заказа")
        editor.get_by_role("button",name="Продолжить",exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("Открыть")
        expect(site.locator("dialog")).to_be_hidden()
        yes.click()
        expect(panel.get_by_role("status")).to_contain_text("Готово")
        yes.click()
        expect(editor.locator("#record-state")).to_contain_text("Запись завершена")
        editor.locator("#stop-record").click()
        expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
        draft=client.get("/api/recording/draft").json()["case"]
        assert [s["action"] for s in draft["steps"]] == ["goto","fill","visible","has_value","click","has_text"]
        assert draft["steps"][1]["locator"]["value"]=="input#city" and draft["steps"][1]["value"]=="Тула"
        assert any(any(s["title"]=="Город заказа" for s in ctx.get("history",[])) for ctx in requests)
        editor.get_by_role("button",name="Сохранить тест",exact=True).click()
        expect(editor.locator("#editor")).to_be_hidden()
        key=client.get("/api/cases").json()[0]["id"]
        assert client.post("/api/runs",json={"tests":[key],"headed":False}).json()["tests"][0]["status"]=="passed"


@pytest.mark.parametrize("outcome", ["resume", "retry", "stop"])
def test_resume_after_editing_earlier_ai_locator(recording_site, guided_model, outcome):
    base, port, client, _ = recording_site
    original_model = guided_model.side_effect

    def with_visibility_check(context):
        if [step["action"] for step in context["history"]] == ["fill"]:
            target = next(item["id"] for item in context["elements"] if item["label"] == "Открыть")
            return dict(action="visible", target=target, value=None, reason="")
        return original_model(context)

    guided_model.side_effect = with_visibility_check
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        editor = browser.new_page()
        editor.goto(base)
        editor.get_by_role("button", name="По шагам с ИИ").click()
        editor.get_by_label("Текстовый тест-кейс").fill("Заполнить город, проверить видимость кнопки, открыть окно и проверить текст Готово.")
        editor.get_by_role("button", name="Начать запись", exact=True).click()
        expect(editor.locator("#record-state")).to_contain_text("Подтвердите", timeout=15000)
        site = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
        panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
        yes = panel.get_by_role("button", name="Да", exact=True)
        yes.click()
        expect(panel.get_by_role("status")).to_contain_text("видим")
        yes.click()
        expect(editor.locator("#live-steps tbody tr")).to_have_count(3)
        before = client.get("/api/recording").json()["steps"]
        edit = editor.get_by_role("button", name="Править шаг 2")
        dialog = editor.locator("#live-step-dialog")
        edit.click()
        dialog.get_by_role("button", name="Отмена").click()
        expect(yes).to_be_visible()
        edit.click()
        expect(dialog).to_be_visible()
        dialog.press("Escape")
        expect(dialog).to_be_hidden()
        expect(yes).to_be_visible()
        assert client.get("/api/recording").json()["steps"] == before

        edit.click()
        if outcome == "stop":
            # Hold the AI response until the user has stopped the recorder elsewhere.
            delayed = []
            editor.route("**/api/recording/locator-ai", lambda route: delayed.append(route))
            with editor.expect_request("**/api/recording/locator-ai"):
                dialog.get_by_role("tab", name="ИИ", exact=True).click()
            client.post("/api/recording/stop").raise_for_status()
            expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
            delayed[0].fulfill(json={"options":[]})
            assert client.get("/api/recording").json()["status"] == "finished"
            assert len(client.get("/api/recording/draft").json()["case"]["steps"]) == len(before)
            return
        dialog.get_by_role("tab", name="ИИ", exact=True).click()
        candidate = dialog.get_by_role("radiogroup", name="Локаторы от ИИ").get_by_role("radio", name="CSS", exact=False)
        candidate.check()
        if outcome == "resume":
            site.goto(base+"/about")
            dialog.get_by_role("button", name="Применить").click()
            expect(dialog.locator("#live-step-result")).to_contain_text("Обнови")
            assert client.get("/api/recording").json()["steps"] == before
            site.go_back()
            dialog.get_by_role("button", name="Обновить").click()
            candidate.check()
        else:
            def reject_resume(route):
                assert route.request.post_data_json["mode"] == "record"
                route.fulfill(status=409, json={"detail":"Вкладка загружается."})
            editor.route("**/api/recording/tool", reject_resume, times=1)
        dialog.get_by_role("button", name="Применить").click()
        expect(dialog).to_be_hidden()
        if outcome == "retry":
            expect(editor.locator("#editor-notice")).to_contain_text("Изменения сохранены")
            editor.get_by_role("button", name="Продолжить", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("Открыть")
        after = client.get("/api/recording").json()["steps"]
        assert after[0] == before[0] and after[2:] == before[2:]
        assert after[1]["locator"] != before[1]["locator"]
        yes.click()
        expect(panel.get_by_role("status")).to_contain_text("Готово")
        yes.click()
        expect(editor.locator("#record-state")).to_contain_text("Запись завершена")
        editor.locator("#stop-record").click()
        expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
        steps = client.get("/api/recording/draft").json()["case"]["steps"]
        assert [s["action"] for s in steps] == ["goto", "fill", "visible", "click", "has_text"]
        assert steps[1]["locator"]["value"] == "input#city"
        editor.get_by_role("button", name="Сохранить тест", exact=True).click()
        expect(editor.locator("#editor")).to_be_hidden()
        key = client.get("/api/cases").json()[0]["id"]
        assert client.post("/api/runs",json={"tests":[key],"headed":False}).json()["tests"][0]["status"]=="passed"


@pytest.mark.parametrize("change", [None, "replace", "duplicate", "navigate", "modal", "during_click"])
def test_guided_confirmation_draft_and_replay(recording_site, change):
    base, debug_port, client, requests = recording_site
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None)
        editor = browser.new_page()
        editor.goto(base)
        editor.get_by_role("button", name="По шагам с ИИ").click()
        editor.get_by_label("Текстовый тест-кейс").fill("Введи Тула, открой окно и проверь текст Готово.")
        editor.get_by_role("button", name="Начать запись", exact=True).click()
        for _ in range(150):
            state = client.get("/api/recording").json()
            if (state.get("guided") or {}).get("phase") == "pending":
                break
            assert state["status"] != "finished", client.get("/api/recording/draft").text
            time.sleep(.1)
        assert state["guided"]["phase"] == "pending"
        stand_browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}")
        site = stand_browser.contexts[0].pages[0]
        panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
        yes = panel.get_by_role("button", name="Да", exact=True)
        expect(site.locator("#city")).to_have_value("")
        # Programmatic clicks from the page are never user approval.
        yes.evaluate("b => b.click()")
        site.wait_for_timeout(250)
        state = client.get("/api/recording").json()
        assert state["guided"]["phase"] == "pending"
        expect(site.locator("#city")).to_have_value("")
        assert len(state["steps"]) == 1
        if change and change != "during_click":
            if change == "replace":
                site.evaluate("city.replaceWith(city.cloneNode(true))")
            elif change == "duplicate":
                site.evaluate("city.after(city.cloneNode(true))")
            elif change == "navigate":
                site.reload()
            else:
                site.locator("dialog").evaluate("el => el.showModal()")
            if change in {"replace", "duplicate"}:
                yes.click()
            expect(editor.locator("#retry-guided")).to_be_visible()
            assert client.get("/api/recording").json()["status"] == "recording"
            assert not site.is_closed()
            editor.locator("#stop-record").click()
            expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
            draft = client.get("/api/recording/draft").json()
            assert draft["guided"]["number"] == 1
            assert [s["action"] for s in draft["case"]["steps"]] == ["goto"]
            return
        yes.dblclick()
        expect(site.locator("#city")).to_have_value("Тула")
        expect(panel.get_by_role("status")).to_contain_text("Назад")
        if change is None:
            expect(editor.locator("#save-edit")).to_be_hidden()
            editor.locator("#edit-case").evaluate("form => form.requestSubmit()")
            assert client.get("/api/recording").json()["status"] == "recording"
            assert client.get("/api/cases").json() == []
        panel.get_by_role("button", name="Выбрать другой элемент").click()
        # The picker's transparent shield also covers embedded frames.
        site.locator("qa-picker-overlay").wait_for(state="attached")
        box = site.locator("#open").bounding_box()
        site.mouse.click(box["x"]+5, box["y"]+5)
        expect(panel.get_by_role("status")).to_contain_text("Открыть")
        expect(site.locator("dialog")).to_be_hidden()
        assert site.locator("#wrong").get_attribute("data-clicked") is None
        if change == "during_click":
            site.locator("#open").evaluate("b => b.onpointerdown=() => b.textContent='Другая цель'")
            yes.click()
            expect(editor.locator("#retry-guided")).to_be_visible()
            assert client.get("/api/recording").json()["status"] == "recording"
            expect(site.locator("dialog")).to_be_hidden()
            editor.locator("#stop-record").click()
            expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
            draft = client.get("/api/recording/draft").json()
            assert draft["guided"]["number"] == 2
            assert [s["action"] for s in draft["case"]["steps"]] == ["goto", "fill"]
            return
        yes.click()
        expect(site.locator("dialog")).to_be_visible()
        expect(panel.get_by_role("status")).to_contain_text("Проверить текст")
        yes.click()
        expect(editor.locator("#record-state")).to_contain_text("Кейс пройден")
        editor.locator("#stop-record").click()
        expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
        draft = client.get("/api/recording/draft").json()["case"]
        assert [s["action"] for s in draft["steps"]] == ["goto","fill","click","has_text"]
        assert draft["steps"][2]["locator"]["value"] == "#open"
        assert draft["steps"][3]["value"] == "Готово"
        assert "never-export-this" not in json.dumps(requests)
        editor.locator("#case-name").fill("Проверенный черновик")
        editor.get_by_role("button", name="Сохранить тест", exact=True).click()
        expect(editor.locator("#editor")).to_be_hidden()
        saved = client.get("/api/cases").json()[0]
        assert saved["name"] == "Проверенный черновик"
        result = client.post("/api/runs", json={"tests":[saved["id"]],"headed":False}).json()
        assert result["tests"][0]["status"] == "passed", result
        assert len(requests) == 4


@pytest.fixture
def sign_in_stand():
    submissions = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path in ("/login", "/login/relay"):
                action = "/session/relay" if self.path.endswith("/relay") else "/session"
                html = f'<form action="{action}" method="post"><input name="user"><input type="password" name="pw"><button>Войти</button></form>'
            elif self.path == "/relay":
                html = f'<script>setTimeout(()=>location.replace("{stand}/account"), 500)</script>'
            elif self.path in {"/account", "/account/start"} and "signed=yes" in self.headers.get("Cookie", ""):
                # The same credentials could be echoed in ordinary visible DOM after login.
                html = """<p>Пользователь qa-fixture-account · fixture-pass-37</p>
                    <button id="prepare" onclick="document.body.dataset.prepared=Number(document.body.dataset.prepared||0)+1">Подготовить</button>
                    <input placeholder="Город"><button id="open" onclick="document.querySelector('dialog').showModal()">Назад</button>
                    <dialog><p>Готово</p></dialog>"""
                if self.path == "/account/start":
                    html += "<h1>Начало работы</h1>"
            else:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(('<!doctype html><meta charset="utf-8">'+html).encode())

        def do_POST(self):
            data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            submissions.append(self.path)
            if data.get("pw") == ["wrong-html"]:
                # Some sites show a rejected login on an otherwise healthy document.
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<p>Invalid credentials</p>")
                return
            if data != {"user":["qa-fixture-account"], "pw":["fixture-pass-37"]}:
                self.send_error(403)
                return
            self.send_response(303)
            self.send_header("Set-Cookie","signed=yes; HttpOnly; Path=/")
            self.send_header("Location","/relay" if self.path.endswith("/relay") else stand+"/account")
            self.end_headers()
    with (ThreadingHTTPServer(("127.0.0.1", 0), Handler) as site,
          ThreadingHTTPServer(("127.0.0.1", 0), Handler) as identity):
        stand = f"http://127.0.0.1:{site.server_port}"
        auth = f"http://127.0.0.1:{identity.server_port}"
        threads = [threading.Thread(target=http.serve_forever, daemon=True) for http in (site, identity)]
        for thread in threads:
            thread.start()
        try:
            yield stand, auth, submissions
        finally:
            for http, thread in zip((site, identity), threads):
                http.shutdown()
                thread.join(5)


def test_password_in_guided_case_is_filled_locally_and_replayed(recording_site, sign_in_stand, guided_model,
                                                                monkeypatch, tmp_path):
    base, port, client, requests = recording_site
    stand, _, submissions = sign_in_stand
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    def answer(context):
        steps = [("fill", "user", "qa-fixture-account"), ("fill", "pw", "[[PASSWORD_1]]"),
                 ("click", "Войти", None), ("visible", "Подготовить", None), ("done", None, None)]
        action, label, value = steps[len(context["history"])]
        target = next((el["id"] for el in context["elements"] if el["label"] == label), None)
        return dict(action=action, target=target, value=value, reason="")
    guided_model.side_effect = answer
    client.put("/api/project/config", json={"url":stand+"/login", "allure_template":"compact"}).raise_for_status()
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        editor = browser.new_page()
        editor.goto(base)
        editor.get_by_role("button", name="По шагам с ИИ").click()
        editor.get_by_label("Текстовый тест-кейс").fill(
            "**Тестовые данные:**\n- Логин: `qa-fixture-account`\n- Пароль: `fixture-pass-37`\n\n"
            "## Шаги\n1. Авторизуйся с указанными учетными данными.\n2. Проверь кнопку Подготовить.")
        editor.get_by_role("button", name="Начать запись", exact=True).click()
        expect(editor.locator("#record-state")).to_contain_text("Подтвердите", timeout=15000)
        site = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
        panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
        for label in ("user", "••••••", "Войти", "Подготовить"):
            expect(panel.get_by_role("status")).to_contain_text(label)
            if label == "••••••":
                expect(site.locator("[name=pw]")).to_have_value("")
            panel.get_by_role("button", name="Да", exact=True).click()
        expect(editor.locator("#record-state")).to_contain_text("Кейс пройден")
        editor.locator("#stop-record").click()
        expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
        draft = client.get("/api/recording/draft").json()["case"]
        assert draft["steps"][2]["password_token"] and draft["steps"][2]["value"] is None
        assert "[[PASSWORD_1]]" in requests[0]["case"]
        assert "fixture-pass-37" not in json.dumps([requests, draft])
        editor.get_by_role("button", name="Сохранить тест", exact=True).click()
        expect(editor.locator("#editor")).to_be_hidden()
        saved = client.get("/api/cases").json()[0]
        result = client.post("/api/runs", json={"tests":[saved["id"]], "headed":False}).json()
        assert result["tests"][0]["status"] == "passed", result
        assert submissions == ["/session", "/session"]


@pytest.mark.parametrize("change", ["redirect_during_request", "scope_after_offer", "target_at_confirmation"])
def test_first_offer_after_sign_in_is_renewed(recording_site, sign_in_stand, guided_model, monkeypatch, change):
    _, port, client, requests = recording_site
    stand, auth, submissions = sign_in_stand
    client.put("/api/project/config", json={"url":stand + "/account"}).raise_for_status()
    monkeypatch.setenv("QA_GUIDED_FIXTURE_PASSWORD", "fixture-pass-37")
    login = client.post("/api/cases", json={
        "name":"Вход", "role":"precondition", "url":auth + "/login",
        "steps":[
            {"action":"fill", "title":"Имя", "locator":{"by":"css","value":"[name=user]"}, "value":"qa-fixture-account"},
            {"action":"fill", "title":"Пароль", "locator":{"by":"css","value":"[name=pw]"},
             "secret":"QA_GUIDED_FIXTURE_PASSWORD", "input_origin":auth},
            {"action":"click", "title":"Войти", "locator":{"by":"text","value":"Войти"}},
        ],
    }).raise_for_status().json()["id"]
    first_request, second_request, release_old = (threading.Event() for _ in range(3))

    def answer(context):
        if context["history"]:
            return dict(action="done", target=None, value=None, reason="")
        first = not first_request.is_set()
        (first_request if first else second_request).set()
        if first and change == "redirect_during_request":
            assert release_old.wait(20)
        label = "Город назначения" if not first and change == "target_at_confirmation" else "Город"
        target = next(item["id"] for item in context["elements"] if item["label"] == label)
        return dict(action="fill", target=target, value="Тула" if first else "Омск", reason="")

    guided_model.side_effect = answer
    client.post("/api/recording/start", json={"url":stand + "/account", "preconditions":[login],
                "guided_case":"Заполнить поле города.", "open_after_setup":False}).raise_for_status()
    try:
        assert first_request.wait(15), client.get("/api/recording/draft").text
        with sync_playwright() as pw:
            context = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0]
            site = context.pages[0]
            panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
            yes = panel.get_by_role("button", name="Да", exact=True)
            if change == "redirect_during_request":
                site.evaluate("location.replace('/account/start')")
            else:
                expect(panel.get_by_role("status")).to_contain_text("Тула")
                if change == "scope_after_offer":
                    site.locator("dialog").evaluate("""dialog => {
                        dialog.append(document.querySelector('[placeholder]').cloneNode(true));
                        dialog.showModal();
                    }""")
                else:
                    old_button = yes.element_handle()
                    old_frame = old_button.owner_frame()
                    site.get_by_placeholder("Город").evaluate("""el => {
                        const next = el.cloneNode(true);
                        next.placeholder = 'Город назначения';
                        el.replaceWith(next);
                    }""")
                    try:
                        old_button.click(timeout=2000)
                    except BrowserError:
                        # The worker may already have retired the entire old panel.
                        assert old_frame.is_detached()
            deadline = time.monotonic() + 10
            while not second_request.wait(.1):
                if client.get("/api/recording").json()["status"] == "finished":
                    draft = client.get("/api/recording/draft")
                    pytest.fail(f"{draft.status_code}: {draft.text}")
                assert time.monotonic() < deadline, "Не поступил новый запрос модели"
            release_old.set()
            expect(panel.get_by_role("status")).to_contain_text("Омск")
            fresh_label = {"redirect_during_request":"Начало работы", "scope_after_offer":"Готово",
                           "target_at_confirmation":"Город назначения"}[change]
            assert fresh_label not in [el["label"] for el in requests[0]["elements"]]
            assert fresh_label in [el["label"] for el in requests[1]["elements"]]
            assert context.pages == [site] and submissions == ["/session"]
            assert client.get("/api/recording").json()["steps"] == []
            fields = site.locator("input[placeholder]")
            assert fields.evaluate_all("els => els.length > 0 && els.every(el => !el.value)")
            yes.click()
            while (client.get("/api/recording").json().get("guided") or {}).get("phase") != "done":
                assert time.monotonic() < deadline
                time.sleep(.05)
            client.post("/api/recording/stop").raise_for_status()
            while client.get("/api/recording").json()["status"] != "finished":
                assert time.monotonic() < deadline
                time.sleep(.05)
            draft = client.get("/api/recording/draft").raise_for_status().json()
            assert draft["guided"]["phase"] == "done"
            assert [(s["action"], s["value"]) for s in draft["case"]["steps"]] == [("fill", "Омск")]
            assert [len(req["history"]) for req in requests] == [0, 0, 1]
    finally:
        release_old.set()


@pytest.mark.parametrize("start", ["continue", "stand", "failed", "none", "inherited", "relay", "http_error"])
def test_guided_sign_in_conditions(recording_site, sign_in_stand, monkeypatch, tmp_path, start):
    from qa_app.passwords import seal

    base, debug_port, client, requests = recording_site
    stand, auth, submissions = sign_in_stand
    client.put("/api/project/config", json={"url":stand+"/account/start", "additional_urls":[base+"/stand"]}).raise_for_status()
    fixture_password = {"failed": "wrong-html", "http_error": "wrong"}.get(start, "fixture-pass-37")
    monkeypatch.setenv("QA_GUIDED_FIXTURE_PASSWORD", fixture_password)
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path/"profile"))
    settings = client.get("/api/settings/browsers").json()
    client.put("/api/settings/browsers", json={"browser":settings["browser"], "precondition_timeout_s":2}).raise_for_status()
    login = {"name":"Вход в стенд", "role":"precondition", "url":auth+"/login", "steps":[
        {"action":"fill", "title":"Учётная запись", "locator":{"by":"css","value":"[name=user]"}, "value":"qa-fixture-account"},
        {"action":"fill", "title":"Ввести пароль", "locator":{"by":"css","value":"[name=pw]"},
         "secret":"QA_GUIDED_FIXTURE_PASSWORD", "input_origin":auth},
        {"action":"click", "title":"Отправить форму", "locator":{"by":"text","value":"Войти"}},
        {"action":"visible", "title":"Проверить вход", "locator":{"by":"css","value":"#prepare"}}]}
    verify = {"name":"Подготовить кабинет", "role":"precondition", "url":stand+"/account", "steps":[
        {"action":"click", "title":"Подготовить", "locator":{"by":"css","value":"#prepare"}}]}
    if start == "inherited":
        login["scope"] = "all"
    if start in {"relay","http_error"}:
        login["steps"].pop()
    if start == "relay":
        login["url"] += "/relay"
    if start == "stand":
        password = login["steps"][1]
        del password["secret"]
        password["password_token"] = seal("fixture-pass-37", tmp_path, auth+"/login", auth)
    keys = [client.post("/api/cases", json=c).raise_for_status().json()["id"] for c in (login, verify)]
    folder = client.post("/api/folders", json={"name":"Кабинет"}).raise_for_status().json()["id"]
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as browser:
        editor = browser.new_page()
        editor.goto(base)
        editor.get_by_role("button", name="Кабинет", exact=True).click()
        editor.get_by_role("button", name="По шагам с ИИ").click()
        dialog = editor.get_by_role("dialog", name="По шагам с ИИ")
        text = dialog.get_by_label("Текстовый тест-кейс")
        test_case = "Введи Тула, открой окно и проверь текст Готово."
        text.fill(test_case)
        choice = dialog.get_by_label("Стартовая страница")
        expect(choice).to_have_value("" if start == "inherited" else stand+"/account/start")
        for condition in (login, verify):
            if condition.get("scope") == "all":
                expect(dialog.locator("#before-inherited")).to_contain_text(condition["name"])
                continue
            checkbox = dialog.get_by_label(condition["name"])
            expect(checkbox).not_to_be_checked()
            if start != "none" and not (condition is verify and start in {"relay","http_error"}):
                checkbox.check()
        if start == "none":
            choice.select_option(base+"/stand")
        elif start == "stand":
            choice.select_option(stand+"/account/start")
        else:
            expect(choice).to_have_value("")
        expect(text).to_have_value(test_case)
        dialog.get_by_role("button", name="Начать запись").click()
        if start in {"failed","http_error"}:
            failure = ("Предусловие «Вход в стенд», шаг 3 «Отправить форму». Стенд вернул HTTP 403."
                       if start == "http_error" else "Предусловие «Вход в стенд», шаг 4 «Проверить вход»")
            expect(editor.locator("#record-state")).to_contain_text(failure, timeout=15000)
            assert client.get("/api/recording").json()["status"] == "recording"
            editor.locator("#stop-record").click()
            expect(editor.locator("#editor-notice")).to_contain_text(failure)
            assert not requests and submissions == ["/session"]
            return
        expect(editor.locator("#record-state")).to_contain_text("Подтвердите шаг", timeout=15000)
        if start == "none":
            assert not submissions and requests[0]["history"] == []
            assert client.get("/api/recording").json()["preconditions"] == []
            editor.get_by_role("button", name="Остановить", exact=True).click()
            expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
            return
        site = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}").contexts[0].pages[0]
        assert site.url == stand + ("/account/start" if start == "stand" else "/account")
        if start in {"continue","inherited"}:
            expect(site.locator("body")).to_have_attribute("data-prepared","1")
        submitted = "/session/relay" if start == "relay" else "/session"
        assert submissions == [submitted]
        assert requests[0]["history"] == []
        panel = site.frame_locator('iframe[title="По шагам с ИИ"]')
        for title in ("Город", "Назад", "Проверить текст"):
            expect(panel.get_by_role("status")).to_contain_text(title)
            panel.get_by_role("button", name="Да", exact=True).click()
        expect(editor.locator("#record-state")).to_contain_text("Кейс пройден")
        editor.locator("#stop-record").click()
        expect(editor.get_by_role("dialog", name="Черновик теста")).to_be_visible()
        draft = client.get("/api/recording/draft").json()["case"]
        actions = (["goto"] if start == "stand" else []) + ["fill", "click", "has_text"]
        assigned = keys[1:] if start == "inherited" else keys[:1] if start == "relay" else keys
        assert draft["preconditions"] == assigned and draft["group"] == folder
        assert [s["action"] for s in draft["steps"]] == actions
        context = json.dumps(requests, ensure_ascii=False)
        assert all(secret not in context for secret in ("qa-fixture-account", "fixture-pass-37", "QA_GUIDED_FIXTURE_PASSWORD"))
        editor.get_by_role("button", name="Сохранить тест", exact=True).click()
        expect(editor.locator("#editor")).to_be_hidden()
        saved = next(c for c in client.get("/api/cases").json() if c["role"] == "test")
        assert saved["preconditions"] == assigned and saved["group"] == folder
        result = client.post("/api/runs", json={"tests":[saved["id"]],"headed":False}).json()
        assert result["tests"][0]["status"] == "passed", result
        assert submissions == [submitted, submitted] and len(requests) == 4
