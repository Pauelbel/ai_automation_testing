"""The same local pages must behave consistently in the app and the exported suite."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import os
import re
import subprocess
import sys
from threading import Thread
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from qa_app.main import create_app


pytestmark = pytest.mark.skipif(os.getenv("QA_BROWSER_SMOKE") != "1", reason="Needs installed browser")
BROWSER = os.getenv("QA_BROWSER") or ("msedge" if os.name == "nt" else "chromium")


@pytest.fixture(scope="module")
def site():
    # The first product already has the expected text. Picking .first instead of
    # waiting for a unique match would incorrectly pass the permanent duplicate case.
    catalogue = "".join(f'<div class="name">Product {i}</div>' for i in range(6))
    pages = {
        "/maintenance": (503, '<header id="ready">Portal</header><p>Service unavailable</p>'),
        "/link": (200, '<a href="/maintenance">Open</a>'),
        "/partial": (200, """
            <header>Portal</header>
            <img src="/absent.png" onerror="document.body.dataset.image='failed'">
            <script>
              fetch('/api/unavailable').then(response => {
                if (response.status === 503) document.body.dataset.request = 'failed';
              });
            </script>"""),
        "/api/unavailable": (503, "Unavailable"),
        "/transition": (200, catalogue + """
            <button onclick="setTimeout(() => document.body.innerHTML =
                '<h1 class=name>Product 0</h1>', 400)">Open</button>"""),
        "/duplicates": (200, catalogue + "<button>Open</button>"),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, html = pages.get(self.path, (404, "Not found"))
            body = html.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR", str(tmp_path / "profile"))
    with TestClient(create_app(tmp_path / "data"), base_url="http://localhost") as http:
        http.put("/api/project/config", json={"allure_template": "compact"}).raise_for_status()
        http.put("/api/settings/browsers", json={
            "browser": BROWSER, "assertion_timeout_s": 2, "locator_timeout_s": 2,
            "headless": True, "screenshot_on_failure": False,
        }).raise_for_status()
        yield http


def scenario(site, path, implicit=False):
    url = site + path
    steps = [] if implicit else [{"action": "goto", "title": "Open page", "value": url}]
    if path == "/link":
        steps.append({"action": "click", "title": "Open maintenance", "locator": {"by": "css", "value": "a"}})
    if path in ("/transition", "/duplicates"):
        steps.extend([
            {"action": "click", "title": "Open product", "locator": {"by": "css", "value": "button"}},
            {"action": "has_text", "title": "Product name", "value": "Product 0",
             "locator": {"by": "css", "value": ".name"}},
        ])
    else:
        target = "body[data-image=failed][data-request=failed]" if path == "/partial" else "#ready"
        steps.append({"action": "visible", "title": "Ready", "locator": {"by": "css", "value": target}})
    return {"name": path, "url": url, "steps": steps}


def run_archive(client, folder):
    response = client.get("/api/export/tests.zip").raise_for_status()
    with ZipFile(BytesIO(response.content)) as archive:
        archive.extractall(folder)
    env = {**os.environ, "QA_BROWSER": BROWSER, "QA_HEADLESS": "1", "PYTHONUTF8": "1",
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    for key in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "QA_DATA_DIR", "QA_KEY_DIR"):
        env.pop(key, None)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "test_project.py"], cwd=folder,
                          env=env, timeout=90, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")


@pytest.mark.parametrize(("path", "implicit", "passed"), [
    ("/maintenance", False, False),
    ("/maintenance", True, False),
    ("/link", False, False),
    ("/partial", False, True),
    ("/transition", False, True),
    ("/duplicates", False, False),
])
def test_app_and_export_agree_on_document_and_uniqueness(client, site, tmp_path, path, implicit, passed):
    case = scenario(site, path, implicit)
    key = client.post("/api/cases", json=case).raise_for_status().json()["id"]
    run = client.post("/api/runs", json={"tests": [key]}).raise_for_status().json()
    assert not run["error"], run["error"]
    result, = run["tests"]
    assert result["status"] == ("passed" if passed else "failed"), result
    if path in ("/maintenance", "/link"):
        assert re.search(r"\b503\b", result["error"])
        assert result["steps"][-1]["name"] == ("Open maintenance" if path == "/link" else
                                                 "Открыть страницу стенда" if implicit else "Open page")
    if path == "/duplicates":
        check = result["steps"][-1]
        assert check["name"] == "Product name" and check["status"] == "failed"
        assert check["stop"] - check["start"] >= 1500  # 2 s assertion budget, not an immediate strict-mode error.

    exported = run_archive(client, tmp_path / "export")
    assert exported.returncode == (0 if passed else 1), exported.stdout
    assert ("1 passed" if passed else "1 failed") in exported.stdout, exported.stdout
    if path in ("/maintenance", "/link"):
        assert re.search(r"\b503\b", exported.stdout), exported.stdout


def test_stabilization_inspects_the_product_after_the_transition(client, site):
    case = scenario(site, "/transition")
    response = client.post("/api/locators/stabilize", json={"scenario": case, "step_index": 2})
    result = response.raise_for_status().json()
    assert result["originalMatches"] == 1, result
