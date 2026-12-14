import json
from pathlib import Path
import subprocess
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
import pytest

from qa_app.main import create_app
from qa_app.capture_worker import service_browser_command


def test_temporary_file_lock_does_not_lose_executed_recorder_command(tmp_path, monkeypatch):
    request = {"id":"pause", "deadline":1e12, "mode":"pause"}
    (tmp_path / "locator-request.json").write_text(json.dumps(request), encoding="utf-8")
    response = tmp_path / "locator-result.json"
    response.write_text("{}", encoding="utf-8")
    replace = Path.replace
    locks = [True]

    def temporary_lock(path, target):
        if target == response and locks:
            locks.pop()
            raise PermissionError("Result is being read")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", temporary_lock)
    tool = Mock(return_value={"was_paused":False})
    service_browser_command(tmp_path, Mock(url="https://example.test"), tool, None)
    tool.assert_called_once_with("pause", version=None)
    assert json.loads(response.read_text(encoding="utf-8")) == {"id":"pause", "was_paused":False}


def test_partial_draft_after_recording_error_can_be_reviewed_and_saved(tmp_path):
    directory = tmp_path / "recording-draft"
    directory.mkdir()
    url = "https://example.test"
    draft = {"name":"Черновик", "url":url, "error":"Не удалось защитить пароль.",
             "steps":[{"action":"goto", "title":"Открыть стенд", "value":url}]}
    file = directory / "draft.json"
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        file.write_text(json.dumps({**draft, "steps":[]}), encoding="utf-8")
        assert client.get("/api/recording/draft").status_code == 422
        file.write_text(json.dumps(draft), encoding="utf-8")
        assert client.post("/api/recording/finish", json={"name":"Тест"}).status_code == 422
        result = client.get("/api/recording/draft").raise_for_status().json()
        assert result["warning"] == draft["error"]
        assert len(result["case"]["steps"]) == 1
        assert client.post("/api/recording/save", json=result["case"]).status_code == 201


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
