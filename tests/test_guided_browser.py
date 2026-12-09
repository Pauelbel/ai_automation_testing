"""Exercise both recorder windows, the subprocess, saved draft and ordinary runner."""
import json
import os
import socket
import subprocess
import threading
import time
from contextlib import closing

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
