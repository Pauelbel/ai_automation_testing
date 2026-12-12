"""Record navigation with separate user approvals, then replay the saved case."""
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from test_guided_browser import guided_model, recording_site


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@pytest.fixture
def navigation_stand():
    clicks, publish_result = [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            # Keep the old DOM visible while the click's asynchronous work is in flight.
            handlers = {
                "/same-tab": "fetch('/transition').then(() => location.assign('/result'))",
                "/spa": "fetch('/transition').then(() => document.querySelector('main').innerHTML = result)",
                "/new-tab": "window.open('/popup', '_blank')",
                "/slow-tab": "window.open('/slow-popup', '_blank')",
            }
            if self.path in handlers:
                body = f"""<main><h1>Исходное окно</h1>
                    <button id="open" onclick="{handlers[self.path]}">Открыть</button></main>
                    <script>const result = '<h1 id="result">Результат выбора</h1>';</script>"""
            elif self.path in {"/late-spa", "/busy-spa"}:
                body = """<main><button id="open" onclick="start()">Открыть</button></main>
                    <script>function start() {
                        if (location.pathname === '/busy-spa') document.querySelector('main').ariaBusy = 'true';
                        fetch('/clicked').then(checkResult);
                    }</script>
                    <script>async function checkResult() {
                        const reply = await fetch('/spa-ready', {cache:'no-store'});
                        if (reply.status === 202) return setTimeout(checkResult, 100);
                        document.querySelector('main').insertAdjacentHTML('beforeend', '<h1 id="result">Результат выбора</h1>');
                        document.querySelector('main').ariaBusy = 'false';
                    }</script>"""
            elif self.path in {"/replay-same", "/replay-popup"}:
                reveal = "location.assign('/busy')" if self.path == "/replay-same" else "child = window.open('/busy')"
                body = f"""<button id="open" onclick="{reveal}">Открыть</button>
                    <button id="check-tabs" onclick="location.assign(child && !child.closed && child.opener === window
                        ? '/child-still-open' : '/child-missing')">Проверить вкладки</button><script>let child;</script>"""
            elif self.path == "/busy":
                # The assertion and the next button already match, even in the loading state.
                body = """<main aria-busy="true"><h1 id="heading">Результат выбора</h1>
                    <button id="use" onclick="location.assign(document.querySelector('main').ariaBusy === 'true'
                        ? '/used-during-load' : '/used-after-load')">Продолжить</button></main>
                    <script>fetch('/transition').then(() => document.querySelector('main').ariaBusy = 'false');</script>"""
            elif self.path in {"/clicked", "/used-during-load", "/used-after-load", "/child-missing", "/child-still-open"}:
                clicks.append(self.path)
                body = "ok"
            elif self.path == "/spa-ready":
                self.send_response(200 if publish_result.is_set() else 202)
                self.end_headers()
                return
            elif self.path == "/transition":
                time.sleep(.65)
                body = "ok"
            elif self.path in {"/loading-directory", "/unavailable", "/recovering"}:
                body = "<h1>Загрузка</h1><a href='/wrong'>IPv4</a>"
                if self.path == "/loading-directory":
                    body += "<script>setTimeout(() => location.replace('/directory'), 850)</script>"
                elif self.path == "/recovering":
                    clicks.append(self.path)
                    body += """<script>async function check() {
                        const reply = await fetch('/spa-ready');
                        if (reply.status === 200) location.replace('/directory');
                        else setTimeout(check, 100);
                    } check()</script>"""
                self.send_response(503)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())
                return
            elif self.path in {"/directory", "/protected-directory"}:
                body = '<a href="/ipv4">IPv4</a> <a href="/ipv6">IPv6</a>'
            elif self.path in {"/ipv4", "/ipv6"}:
                address = "192.0.2.1" if self.path == "/ipv4" else "2001:db8::1"
                body = f'<output>{address}</output> <a href="/directory">К списку</a>'
            elif self.path == "/result":
                body = '<main><h1 id="result">Результат выбора</h1></main>'
            elif self.path in {"/popup", "/slow-popup"}:
                if self.path == "/slow-popup":
                    time.sleep(1.3)  # Keep the opener idle for longer than the DOM settling interval.
                body = """<main aria-busy="true">Загрузка</main><script>
                    fetch('/transition').then(() => {
                        const main = document.querySelector('main');
                        main.innerHTML = '<h1 id="result">Результат выбора</h1>';
                        main.setAttribute('aria-busy', 'false');
                    });
                    </script>"""
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if self.path == "/protected-directory":
                self.send_header("Content-Security-Policy", "require-trusted-types-for 'script'")
            self.end_headers()
            self.wfile.write(("<!doctype html><meta charset=utf-8>" + body).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", clicks, publish_result
        finally:
            server.shutdown()
            thread.join(5)


def wait_for_guide(client, predicate):
    deadline = time.monotonic() + 10
    while True:
        state = client.get("/api/recording").raise_for_status().json()
        if predicate(state):
            return state
        if state["status"] == "finished":
            pytest.fail(client.get("/api/recording/draft").text)
        assert time.monotonic() < deadline, state.get("guided")
        time.sleep(.05)


def save_and_replay(client, case):
    key = client.post("/api/recording/save", json=case).raise_for_status().json()["id"]
    result = client.post("/api/runs", json={"tests":[key], "headed":False}).raise_for_status().json()
    assert result["tests"][0]["status"] == "passed", result


def stop_and_wait(client):
    client.post("/api/recording/stop").raise_for_status()
    wait_for_guide(client, lambda s:s["status"] == "finished")


def finish_completed_guide(client):
    state = wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "done")
    assert state["status"] == "recording"
    stop_and_wait(client)


@pytest.mark.parametrize("route", ["directory", "protected-directory", "loading-directory"])
def test_record_link_directory_and_read_addresses(recording_site, navigation_stand, guided_model, route):
    _, port, client, _ = recording_site
    stand, _, _ = navigation_stand
    url = f"{stand}/{route}"
    client.put("/api/project/config", json={"url":url}).raise_for_status()
    actions = [("click", "IPv4"), ("has_text", "192.0.2.1"), ("click", "К списку"),
               ("click", "IPv6"), ("has_text", "2001:db8::1")]
    requested, allow_reply = threading.Event(), threading.Event()

    def answer(context):
        assert all(item["label"] != "Загрузка" for item in context["elements"]), "Модель получила страницу HTTP 503"
        index = len(context["history"])
        if index == len(actions):
            return dict(action="done", target=None, value=None, reason="")
        action, label = actions[index]
        if route == "directory" and not requested.is_set():
            requested.set()
            assert allow_reply.wait(12)
            # The outdated reply points to another link.
            label = "IPv6"
        target = next(item["id"] for item in context["elements"] if item["label"] == label)
        return dict(action=action, target=target, value=label if action == "has_text" else None, reason="")

    guided_model.side_effect = answer
    client.post("/api/recording/start", json={"url":url, "guided_case":"Пройди по всем ссылкам и посмотри IP."}).raise_for_status()
    try:
        with sync_playwright() as pw:
            if route == "directory":
                assert requested.wait(10)
            else:
                wait_for_guide(client, lambda s: (s.get("guided") or {}).get("phase") == "pending")
            page = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
            if route == "directory":
                page.reload()
                allow_reply.set()
            for index, (_, label) in enumerate(actions, 1):
                wait_for_guide(client, lambda s: (s.get("guided") or {}).get("phase") == "pending"
                               and s["guided"]["number"] == index)
                panel = page.frame_locator('iframe[title="По шагам с ИИ"]')
                expect(panel.get_by_role("status")).to_contain_text(label)
                assert page.locator('iframe[data-qa-guide]').evaluate("el => el.contentDocument === null")
                panel.get_by_role("button", name="Да", exact=True).click()
            finish_completed_guide(client)
    finally:
        allow_reply.set()
    draft = client.get("/api/recording/draft").raise_for_status().json()
    assert draft["guided"]["phase"] == "done"
    assert [s["action"] for s in draft["case"]["steps"]] == ["goto", *[a for a, _ in actions]]
    save_and_replay(client, draft["case"])


@pytest.mark.parametrize("recover", [True, False])
def test_guide_preserves_window_on_persistent_503(recording_site, navigation_stand, guided_model, recover):
    base, port, client, requests = recording_site
    stand, visits, publish = navigation_stand
    url = stand + "/recovering"
    guided_model.side_effect = lambda ctx:dict(action="visible", target=ctx["elements"][0]["id"], value=None, reason="")
    client.put("/api/project/config", json={"url":url}).raise_for_status()
    settings = client.get("/api/settings/browsers").raise_for_status().json()
    client.put("/api/settings/browsers", json={"browser":settings["browser"], "navigation_timeout_s":2}).raise_for_status()
    client.post("/api/recording/start", json={"url":url, "guided_case":"Проверь IP."}).raise_for_status()
    state = wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "interrupted")
    assert state["status"] == "recording" and "503" in state["guided"]["text"]
    assert not requests and state["steps"] == []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        page = browser.contexts[0].pages[0]
        assert page.url == url
        if recover:
            with pw.chromium.launch(channel="msedge" if os.name == "nt" else None) as editor_browser:
                editor = editor_browser.new_page()
                editor.goto(base)
                editor.get_by_role("button", name="Вернуться к записи").click()
                expect(editor.locator("#record-state")).to_contain_text("503")
                editor.locator("#retry-guided").click()
                old_token = state["guided"]["recovery_token"]
                wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "interrupted"
                               and s["guided"]["recovery_token"] != old_token)
                assert not requests and visits == ["/recovering"]
                publish.set()
                page.wait_for_url(stand + "/directory")
                editor.locator("#retry-guided").click()
                wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "pending")
                expect(page.frame_locator('iframe[title="По шагам с ИИ"]').get_by_role("button", name="Да", exact=True)).to_be_visible()
                assert browser.contexts[0].pages == [page] and visits == ["/recovering"]
                assert requests and all(el["label"] != "Загрузка" for ctx in requests for el in ctx["elements"])
        with page.expect_event("close", timeout=5000):
            stop_and_wait(client)


@pytest.mark.parametrize("close_browser", [False, True])
def test_user_closes_recording_window_preserves_steps(recording_site, close_browser):
    base, port, client, _ = recording_site
    client.post("/api/recording/start", json={"url":base+"/stand", "guided_case":"Заполнить город"}).raise_for_status()
    wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "pending")
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        page = browser.contexts[0].pages[0]
        page.frame_locator('iframe[title="По шагам с ИИ"]').get_by_role("button", name="Да", exact=True).click()
        wait_for_guide(client, lambda s:len(s.get("steps") or []) == 2)
        if close_browser:
            try:
                browser.new_browser_cdp_session().send("Browser.close")
            except BrowserError:
                assert not browser.is_connected()
        else:
            page.close()
        wait_for_guide(client, lambda s:s["status"] == "finished")
    draft = client.get("/api/recording/draft").raise_for_status().json()
    assert draft["guided"]["phase"] == "stopped"
    assert any(part in draft["guided"]["text"].lower() for part in ("закры", "отключ", "связь с браузером прервана"))
    assert [s["action"] for s in draft["case"]["steps"]] == ["goto", "fill"]


@pytest.mark.parametrize("route", ["same-tab", "spa", "new-tab", "slow-tab"])
def test_record_and_replay_navigation(recording_site, navigation_stand, guided_model, route):
    _, port, client, requests = recording_site
    stand, _, _ = navigation_stand
    url = f"{stand}/{route}"
    client.put("/api/project/config", json={"url":url}).raise_for_status()
    actions = [("click", "Открыть")]
    case = "Нажми «Открыть». Проверь текст «Результат выбора»."
    has_popup = route in {"new-tab", "slow-tab"}
    if has_popup:
        case = ("Нажми «Открыть», перейди в новую вкладку. Проверь текст «Результат выбора». "
                "Вернись в исходную вкладку. Проверь текст «Исходное окно».")
        actions.append(("switch_to_popup", None))
    actions.append(("has_text", "Результат выбора"))
    if has_popup:
        actions.extend([("return_to_opener", None), ("has_text", "Исходное окно")])

    def answer(context):
        index = len(context["history"])
        if index == len(actions):
            return dict(action="done", target=None, value=None, reason="")
        action, label = actions[index]
        if action == "switch_to_popup":
            # An early request on the opener would see no reason to switch.
            return dict(action="done", target=None, value=None, reason="")
        if action == "return_to_opener" and not context.get("can_return_to_opener"):
            return dict(action="blocked", target=None, value=None, reason="Нет связанной исходной вкладки.")
        target = next((el["id"] for el in context["elements"] if el["label"] == label), None)
        if label and target is None:
            return dict(action="blocked", target=None, value=None, reason="На снимке ещё нет цели.")
        return dict(action=action, target=target, value=label if action == "has_text" else None, reason="")

    guided_model.side_effect = answer
    client.post("/api/recording/start", json={"url":url, "guided_case":case}).raise_for_status()
    with sync_playwright() as pw:
        for index, (action, label) in enumerate(actions):
            state = wait_for_guide(client, lambda s: (s.get("guided") or {}).get("phase") == "pending"
                                   and s["guided"]["number"] == index + 1)
            assert [s["action"] for s in state["steps"]] == ["goto", *[a for a, _ in actions[:index]]]
            if index == 0:
                context = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0]
                opener = context.pages[0]
            page = opener
            if action == "switch_to_popup":
                assert child.opener() == opener
                assert len(requests) == 1, "Модель получила старую страницу до предложения перехода во вкладку"
            if has_popup and (label == "Результат выбора" or action == "return_to_opener"):
                page = child
            if has_popup and label == "Исходное окно":
                assert set(context.pages) == {opener, child} and child.opener() == opener
            if action == "has_text":
                assert page.get_by_text(label, exact=True).is_visible()
                if route == "spa":
                    assert page.url == url
                elif route == "same-tab":
                    assert page.url == stand + "/result"
            panel = page.frame_locator('iframe[title="По шагам с ИИ"]')
            yes = panel.get_by_role("button", name="Да", exact=True)
            if has_popup and action == "click":
                with opener.expect_popup() as popup:
                    yes.click(timeout=4000)
                child = popup.value
            else:
                yes.click(timeout=4000)
        finish_completed_guide(client)
    draft = client.get("/api/recording/draft").raise_for_status().json()
    assert draft["guided"]["phase"] == "done"
    saved = draft["case"]
    assert [s["action"] for s in saved["steps"]] == ["goto", *[a for a, _ in actions]]
    for step in saved["steps"]:
        if step["action"] in {"switch_to_popup", "return_to_opener"}:
            assert step.get("locator") is None and step.get("value") is None
    saved["name"] = f"Переход {route}"
    save_and_replay(client, saved)


@pytest.mark.parametrize("route", ["late-spa", "busy-spa"])
def test_late_spa_result_continues_without_repeating_click(recording_site, navigation_stand, guided_model, route):
    _, port, client, requests = recording_site
    stand, clicks, publish_result = navigation_stand
    old_request, release_old = threading.Event(), threading.Event()
    url = f"{stand}/{route}"
    if route == "busy-spa":
        settings = client.get("/api/settings/browsers").raise_for_status().json()
        client.put("/api/settings/browsers", json={"browser":settings["browser"], "locator_timeout_s":1}).raise_for_status()

    def answer(context):
        labels = {el["label"]:el["id"] for el in context["elements"]}
        actions = [step["action"] for step in context["history"]]
        if actions == ["click", "has_text"]:
            return dict(action="done", target=None, value=None, reason="")
        if "Результат выбора" in labels:
            return dict(action="has_text", target=labels["Результат выбора"], value="Результат выбора", reason="")
        if actions == ["click"]:
            old_request.set()
            assert release_old.wait(20)
        # This target is still connected and unchanged after the SPA adds the result.
        return dict(action="click", target=labels["Открыть"], value=None, reason="")

    guided_model.side_effect = answer
    client.put("/api/project/config", json={"url":url}).raise_for_status()
    client.post("/api/recording/start", json={"url":url, "guided_case":"Открой результат и проверь его текст."}).raise_for_status()
    try:
        wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "pending")
        with sync_playwright() as pw:
            page = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0].pages[0]
            panel = page.frame_locator('iframe[title="По шагам с ИИ"]')
            yes = panel.get_by_role("button", name="Да", exact=True)
            yes.click()
            if route == "busy-spa":
                retry = panel.get_by_role("button", name="Повторить ожидание")
                expect(retry).to_be_visible(timeout=5000)
                assert len(requests) == 1 and clicks == ["/clicked"]
            else:
                assert old_request.wait(10)
            publish_result.set()
            expect(page.locator("#result")).to_have_text("Результат выбора")
            assert page.url == url
            release_old.set()
            if route == "busy-spa":
                expect(page.locator("main")).to_have_attribute("aria-busy", "false")
                retry.click()
            expect(panel.get_by_role("status")).to_contain_text("Результат выбора", timeout=10000)
            assert clicks == ["/clicked"]
            yes.click()
            finish_completed_guide(client)
    finally:
        release_old.set()
    draft = client.get("/api/recording/draft").raise_for_status().json()
    assert draft["guided"]["phase"] == "done"
    saved = draft["case"]
    assert [s["action"] for s in saved["steps"]] == ["goto", "click", "has_text"]
    save_and_replay(client, saved)
    assert clicks == ["/clicked", "/clicked"]


def test_selected_popup_redirect_outside_stand_stops_recording(recording_site, navigation_stand, guided_model):
    other_origin, port, client, requests = recording_site
    stand, _, _ = navigation_stand
    url = stand + "/new-tab"

    def answer(context):
        labels = {item["label"]:item["id"] for item in context["elements"]}
        if not context["history"]:
            return dict(action="click", target=labels["Открыть"], value=None, reason="")
        if "Результат выбора" in labels:
            return dict(action="has_text", target=labels["Результат выбора"], value="Результат выбора", reason="")
        return dict(action="blocked", target=None, value=None, reason="Нет результата")

    guided_model.side_effect = answer
    client.put("/api/project/config", json={"url":url}).raise_for_status()
    client.post("/api/recording/start", json={"url":url, "guided_case":"Открой новую вкладку и проверь результат."}).raise_for_status()
    wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "pending")
    with sync_playwright() as pw:
        context = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}").contexts[0]
        opener = context.pages[0]
        yes = opener.frame_locator('iframe[title="По шагам с ИИ"]').get_by_role("button", name="Да", exact=True)
        with opener.expect_popup() as popup:
            yes.click()
        child = popup.value
        wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "pending" and s["guided"]["number"] == 2)
        yes.click()
        expect(child.frame_locator('iframe[title="По шагам с ИИ"]').get_by_role("status")).to_contain_text("Результат выбора")
        child.evaluate("url => setTimeout(() => location.replace(url), 0)", other_origin + "/about")
        state = wait_for_guide(client, lambda s:(s.get("guided") or {}).get("phase") == "interrupted")
        assert state["status"] == "recording"
        stop_and_wait(client)
    draft = client.get("/api/recording/draft").raise_for_status().json()
    assert draft["guided"]["phase"] == "stopped"
    assert [s["action"] for s in draft["case"]["steps"]] == ["goto", "click", "switch_to_popup"]
    assert all(el["label"] != "About" for request in requests for el in request["elements"])


@pytest.mark.parametrize("route", ["replay-same", "replay-popup"])
def test_replay_waits_for_content_even_when_next_target_already_matches(recording_site, navigation_stand, route):
    _, _, client, _ = recording_site
    stand, clicks, _ = navigation_stand
    url = f"{stand}/{route}"
    steps = [
        {"action":"goto", "title":"Открыть стенд", "value":url},
        {"action":"click", "title":"Открыть результат", "locator":{"by":"css", "value":"#open"}, "wait_for_content":True},
    ]
    if route == "replay-popup":
        steps.append({"action":"switch_to_popup", "title":"Перейти в дочернюю вкладку"})
    steps.extend([
        {"action":"has_text", "title":"Проверить заголовок", "locator":{"by":"css", "value":"#heading"}, "value":"Результат выбора"},
        {"action":"click", "title":"Продолжить", "locator":{"by":"css", "value":"#use"}},
    ])
    if route == "replay-popup":
        steps.extend([
            {"action":"return_to_opener", "title":"Вернуться в исходную вкладку"},
            {"action":"click", "title":"Проверить связь вкладок", "locator":{"by":"css", "value":"#check-tabs"}},
        ])
    key = client.post("/api/cases", json={"name":"Дождаться загрузки", "url":url, "steps":steps}).raise_for_status().json()["id"]
    result = client.post("/api/runs", json={"tests":[key], "headed":False}).raise_for_status().json()
    assert result["tests"][0]["status"] == "passed", result
    expected = ["/used-after-load"]
    if route == "replay-popup":
        expected.append("/child-still-open")
    assert clicks == expected


def test_tab_steps_round_trip_through_python_editor(recording_site):
    base, _, client, _ = recording_site
    click = {"action":"click", "title":"Открыть", "locator":{"by":"css", "value":"#open"}}
    steps = [{"action":"goto", "title":"Открыть стенд", "value":base+"/stand", "wait_for_content":True},
             click, {"action":"switch_to_popup", "title":"Перейти"},
             {"action":"has_text","title":"Проверить","locator":{"by":"css","value":"h1"},"value":"Отчёт"},
             {"action":"click","title":"Обновить отчёт","locator":{"by":"css","value":"#reload"},"wait_for_content":True},
             {"action":"return_to_opener", "title":"Вернуться"}]
    saved = client.post("/api/cases", json={"name":"Две вкладки", "url":base+"/stand", "steps":steps}).raise_for_status().json()
    with sync_playwright() as pw, pw.chromium.launch(channel="msedge" if os.name=="nt" else None) as browser:
        page = browser.new_page()
        page.goto(base+"/#tests")
        page.get_by_role("button", name="Посмотреть код Две вкладки").click()
        preview = page.locator("#code-output").inner_text()
        compile(preview, "tab-preview", "exec")
        assert "tabs.click(page," in preview and "page = tabs.enter(page)" in preview and "page = tabs.back(page)" in preview
        assert 'click_and_wait_for_content(page, page.locator("#reload"))' in preview
        assert 'open_guided_page(page,' in preview
        page.locator("#edit-code").click()
        page.locator("#apply-code").click()
        expect(page.locator("#code-hint")).to_contain_text("Изменения сохранены")
    assert client.get("/api/cases/"+saved["id"]).json()["steps"] == saved["steps"]
