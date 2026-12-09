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

import httpx
import pytest
import uvicorn
from fastapi.responses import HTMLResponse
from playwright.sync_api import expect, sync_playwright

from qa_app.main import create_app

pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@pytest.fixture
def recording_site(tmp_path, monkeypatch):
    channel = "msedge" if os.name == "nt" else "chromium"
    monkeypatch.setenv("QA_CAPTURE_TEST_HEADLESS", "1")
    app = create_app(tmp_path, channel=channel)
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
        sequence = [("fill","Город","Тула"), ("click","Назад",None),
                    ("has_text","Готово","Готово"), ("done",None,None)]
        action, label, value = sequence[len(context["history"])]
        target = next((el["id"] for el in context["elements"] if el["label"] == label), None)
        response = dict(action=action, target=target, value=value, reason="")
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
            expect(editor.locator("#record-state")).to_contain_text("Кейс остановлен")
            draft = client.get("/api/recording/draft").json()
            assert draft["guided"]["number"] == 1
            assert [s["action"] for s in draft["case"]["steps"]] == ["goto"]
            return
        yes.dblclick()
        expect(site.locator("#city")).to_have_value("Тула")
        expect(panel.get_by_role("status")).to_contain_text("Назад")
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
            expect(editor.locator("#record-state")).to_contain_text("Кейс остановлен")
            draft = client.get("/api/recording/draft").json()
            assert draft["guided"]["number"] == 2
            assert [s["action"] for s in draft["case"]["steps"]] == ["goto", "fill"]
            return
        yes.click()
        expect(site.locator("dialog")).to_be_visible()
        expect(panel.get_by_role("status")).to_contain_text("Проверить текст")
        yes.click()
        expect(editor.locator("#record-state")).to_contain_text("Кейс пройден")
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


@pytest.mark.parametrize("start", ["continue", "stand", "failed", "none", "inherited", "relay", "http_error"])
def test_guided_sign_in_conditions(recording_site, sign_in_stand, monkeypatch, tmp_path, start):
    from qa_app.passwords import seal

    base, debug_port, client, requests = recording_site
    stand, auth, submissions = sign_in_stand
    client.put("/api/project/config", json={"url":stand+"/account/start", "additional_urls":[base+"/stand"]}).raise_for_status()
    monkeypatch.setenv("QA_GUIDED_FIXTURE_PASSWORD", "wrong" if start in {"failed","http_error"} else "fixture-pass-37")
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
            failure = "HTTP 403" if start == "http_error" else "Предусловие «Вход в стенд», шаг 4 «Проверить вход»"
            expect(editor.locator("#editor-notice")).to_contain_text(failure, timeout=15000)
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
