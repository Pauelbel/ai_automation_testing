"""Record and replay external links using independent, local HTTP origins."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Thread
import time

from fastapi.testclient import TestClient
from playwright.sync_api import expect
import pytest

from qa_app import guided
from qa_app.capture_worker import capture
from qa_app.main import create_app


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")


@contextmanager
def http_site(respond):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, headers, body = respond(self.path)
            body = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture(params=["ok", "redirect", "unavailable", "timeout", "dual_match", "dual_redirect", "dual_status"])
def social_site(request):
    outcome = request.param
    labels = ["Первая сеть", "Вторая сеть", "Третья сеть"]
    external_hits = []

    def destination(path):
        external_hits.append(path)
        if path == "/outgoing":
            # The site's click handler opens a tracking page in addition to target=_blank.
            # Its headers arrive after the browser has committed the direct destination.
            time.sleep(.8)
            return 302, {"Location":"/unexpected" if outcome == "dual_redirect" else "/profile-2"}, ""
        if path == "/profile-2":
            if outcome == "redirect":
                return 302, {"Location":"/unexpected"}, ""
            if outcome == "unavailable" or (outcome == "dual_status" and external_hits.count(path) % 2 == 0):
                return 503, {}, "Временно недоступно"
            if outcome == "timeout":
                time.sleep(6)
        return 200, {}, '<p>Text from outside the stand: external-dom-marker</p>'

    with http_site(destination) as external:
        paths = [f"/profile-{n}" for n in range(1, 4)]
        targets = [external + path for path in paths]
        attributes = ['target="_blank"', '''onclick="window.open(this.href);return false"''', '']
        if outcome.startswith("dual_"):
            attributes[1] = f'''target="_blank" onclick="window.open('{external}/outgoing')"'''
        html = "".join(
            f'<a id="link-{i}" href="{url}" {attr}>{label}</a><br>'
            for i, (url, attr, label) in enumerate(zip(targets, attributes, labels), 1)
        )
        html += """<script>document.addEventListener('click', e=>{
            if(e.target.id==='link-2')window.secondLinkClicks=(window.secondLinkClicks||0)+1;
        }, true)</script>"""
        with http_site(lambda path:(200, {}, html)) as stand:
            url = stand + "/links"
            yield outcome, url, targets, paths, labels, external_hits


def test_record_confirm_and_replay_link_destinations(tmp_path, monkeypatch, social_site):
    outcome, url, targets, paths, labels, external_hits = social_site
    channel = "msedge" if os.name == "nt" else "chromium"
    monkeypatch.setenv("QA_CAPTURE_TEST_HEADLESS", "1")
    calls, approvals, errors, popups = [], set(), [], []
    popup_listener_attached = False

    def observe_popup(popup):
        popups.append(popup)

    def propose(store, context):
        calls.append(context)
        already_clicked = sum(step["action"] == "click" for step in context["history"])
        if already_clicked == len(labels):
            return guided.Proposal(action="done", target=None, value=None, reason="")
        candidate = next(el for el in context["elements"] if el["label"] == labels[already_clicked])
        return guided.Proposal(action="click", target=candidate["id"], value=None, reason="")

    original_tick = guided.GuidedRecorder.tick
    deadline = time.monotonic() + 40

    def confirm_on_stand(recorder):
        nonlocal popup_listener_attached
        if not popup_listener_attached:
            recorder.page.on("popup", observe_popup)
            popup_listener_attached = True
        assert time.monotonic() < deadline, recorder.state
        original_tick(recorder)
        if recorder.state["phase"] == "done" or (recorder.state["phase"] == "interrupted" and
                                                 "Проверки ссылок с ошибками" in recorder.state["text"]):
            (folder / "stop").touch()
            return
        if recorder.state["phase"] == "link_failed":
            assert recorder.page.url == url
            panel = recorder.page.frame_locator('iframe[title="По шагам с ИИ"]')
            button = panel.get_by_role("button", name="Продолжить" if outcome == "unavailable" else "Открыть черновик", exact=True)
            if button.is_enabled():
                errors.append(panel.get_by_role("status").inner_text())
                button.click()
            return
        if recorder.state["phase"] != "pending" or recorder.state["token"] in approvals:
            return
        assert recorder.page.url == url
        panel = recorder.page.frame_locator('iframe[title="По шагам с ИИ"]')
        index = len(approvals) // 2
        if len(approvals) % 2:
            expect(panel.get_by_role("status")).to_contain_text(targets[index])
            hits_per_click = 2 if index == 1 and outcome in {"dual_match", "dual_status"} else 1
            assert external_hits.count(paths[index]) == hits_per_click
            if index == 1 and outcome.startswith("dual_"):
                assert recorder.page.evaluate("window.secondLinkClicks") == 1
                assert len(popups) == 3  # One from the first link, two from the second.
                assert all(popup.is_closed() for popup in popups)
                assert recorder.page.context.pages == [recorder.page]
            if outcome == "timeout" and index == 1:
                # Chromium can expose the popup only after its late response headers arrive.
                # The user must still be able to confirm the already timed-out observation.
                recorder.page.wait_for_timeout(4500)
        else:
            expect(panel.get_by_role("status")).to_contain_text(labels[index])
            assert paths[index] not in external_hits
        confirm = panel.get_by_role("button", name="Да", exact=True)
        confirm.click()
        # A click during the iframe resize can miss. Count only approvals the panel received.
        if confirm.is_disabled():
            approvals.add(recorder.state["token"])

    monkeypatch.setattr(guided, "propose", propose)
    monkeypatch.setattr(guided.GuidedRecorder, "tick", confirm_on_stand)
    folder = tmp_path / "recording-draft"
    folder.mkdir()
    with TestClient(create_app(tmp_path, channel=channel), base_url="http://localhost") as client:
        client.put("/api/project/config", json={"allure_template":"compact"}).raise_for_status()
        client.put("/api/settings/browsers", json={"browser":channel, "navigation_timeout_s":2,
                                                   "assertion_timeout_s":2}).raise_for_status()
        capture(folder, url, channel, guided_case="Проверить работу ссылок на социальные сети.")
        response = client.get("/api/recording/draft")
        response.raise_for_status()
        draft = response.json()
        state = draft["guided"]
        success = outcome in {"ok", "dual_match"}
        assert state["phase"] == ("done" if success else "stopped"), state
        count = 3 if success or outcome == "unavailable" else 2
        assert len(approvals) == count * 2, state
        steps = draft["case"]["steps"]
        assert [s["action"] for s in steps] == ["goto"] + ["click","link_destination"] * count
        for i in range(count):
            click, check = steps[2*i+1:2*i+3]
            assert click["locator"] == check["locator"]
            assert check["value"] == targets[i]
        assert "external-dom-marker" not in json.dumps(calls)
        assert len(errors) == int(not success)
        if outcome == "unavailable":
            assert "503" in errors[0]
            assert "Проверки ссылок с ошибками" in state["text"]
        elif outcome in {"redirect", "dual_redirect"}:
            assert "/unexpected" in errors[0]
        elif outcome == "dual_status":
            assert "503" in errors[0]
        elif outcome == "timeout":
            assert any(word in errors[0].lower() for word in ("ожидан", "тайм", "врем", "ответ"))
        request_count = len(calls)
        saved = client.post("/api/recording/save", json=draft["case"])
        saved.raise_for_status()
        replay = client.post("/api/runs", json={"tests":[saved.json()["id"]], "headed":False})
        replay.raise_for_status()
        result = replay.json()["tests"][0]
        assert result["status"] == ("passed" if success else "failed"), result
        assert len(result["steps"]) == (len(steps) if success else 5)
        assert len(calls) == request_count
        for i,path in enumerate(paths[:count]):
            visits = 1 if outcome == "unavailable" and i == 2 else 2
            hits_per_click = 2 if i == 1 and outcome in {"dual_match", "dual_status"} else 1
            assert external_hits.count(path) == visits * hits_per_click
