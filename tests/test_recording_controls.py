import json
import subprocess
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from qa_app.main import create_app


def test_recovery_commands_need_the_interrupted_step_version(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        with patch("qa_app.recording.BrowserRecorder.browser_command", return_value={}) as command:
            for mode in ("retry_guided", "reopen_guided", "accept_guided_action"):
                assert client.post("/api/recording/tool", json={"mode":mode}).status_code == 422
                command.assert_not_called()
                payload = {"mode":mode, "version":"a"*32}
                assert client.post("/api/recording/tool", json=payload).status_code == 200
                command.assert_called_once_with(**payload)
                command.reset_mock()
            assert client.post("/api/recording/tool", json={"mode":"pause"}).status_code == 200
            command.assert_called_once_with(mode="pause")


def test_interrupted_guided_draft_reports_error_and_saves_valid_steps(tmp_path):
    folder = tmp_path / "recording-draft"
    folder.mkdir()
    url = "https://example.test/stand"
    steps = [{"action":"goto", "title":"Открыть стенд", "value":url},
             {"action":"visible", "title":"Проверить кнопку", "locator":{"by":"role","value":"button","name":"Начать"}}]
    snapshot = {"url":url, "name":"Черновик", "steps":steps, "error":"Окно стенда закрыто.",
                "guided":{"phase":"interrupted", "number":2, "text":"Проверить состояние страницы."}}
    (folder / "draft.json").write_text(json.dumps(snapshot), encoding="utf-8")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        response = client.get("/api/recording/draft")
        assert response.status_code == 200
        draft = response.json()
        assert draft["guided"]["phase"] == "stopped"
        assert draft["guided"]["text"] == snapshot["error"]
        assert [step["action"] for step in draft["case"]["steps"]] == ["goto", "visible"]
        assert client.post("/api/recording/save", json=draft["case"]).status_code == 201
        assert client.get("/api/recording").json()["status"] == "idle"


@pytest.mark.parametrize("stuck", [False, True])
def test_shutdown_signals_active_worker_before_waiting(tmp_path, stuck):
    with patch("qa_app.recording.start_logged_worker") as start_worker:
        process = start_worker.return_value
        process.poll.return_value = None
        stop_file = tmp_path / "recording-draft" / "stop"
        def verify_stop(timeout=None):
            assert stop_file.read_text(encoding="utf-8") == "app_shutdown"
            if stuck and timeout is not None:
                raise subprocess.TimeoutExpired("recorder", timeout)
            return 0
        process.wait.side_effect = verify_stop
        with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
            assert client.post("/api/recording/start", json={"url":"https://example.test"}).status_code == 200
            assert not stop_file.exists()
        if stuck:
            process.kill.assert_called_once()
            assert process._qa_forced_shutdown is True
        else:
            process.kill.assert_not_called()
        process.wait.assert_called()
