import json
import subprocess
import sys

import pytest

from qa_app import worker_diagnostics as diagnostics


def recorded_events(folder):
    events = []
    for path in folder.glob("*.jsonl"):
        events.extend(json.loads(line) for line in path.read_bytes().splitlines())
    return events


def test_worker_output_persists_only_safe_events_and_traceback(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG", "pw:api")
    monkeypatch.setenv("PWDEBUG", "1")
    draft = tmp_path / "draft"
    draft.mkdir()
    script = """
import json, os, sys
from qa_app.worker_diagnostics import worker_event, install_worker_diagnostics
from qa_app.schema import origin
install_worker_diagnostics()
assert "DEBUG" not in os.environ and "PWDEBUG" not in os.environ
secret = "password=PRIVATE-VALUE\\nAuthorization: Bearer PRIVATE-KEY"
print(secret, flush=True)
print("https://test.invalid/?token=PRIVATE-VALUE", file=sys.stderr, flush=True)
token = os.environ["QA_RECORDING_DIAGNOSTIC_SESSION"]
print("x" * 8192 + token + ' {"event":"finished","initiator":"user_finish"}', flush=True)
print(token, json.dumps({"event":"recoverable_error","initiator":"guide_step","detail":secret}), flush=True)
print(token, json.dumps({"event": ["finished"], "initiator": secret}), file=sys.stderr, flush=True)
print(token, json.dumps({"event":"recoverable_error","initiator":"navigation","http_status":secret}), file=sys.stderr, flush=True)
worker_event("started", "worker")
worker_event("recoverable_error", "navigation", http_status=503)
try:
    origin("about:blank")
except ValueError as exc:
    exc.http_status = 403
    worker_event("recoverable_error", "navigation", exc)
    raise RuntimeError(secret).with_traceback(exc.__traceback__)
"""
    proc = diagnostics.start_logged_worker([sys.executable, "-c", script], draft, stdin=subprocess.DEVNULL)
    assert proc.wait(timeout=10) != 0
    diagnostics.flush_worker_logs(proc)
    logs = tmp_path / "recording-logs"
    files = list(logs.iterdir())
    assert {p.name.split(".")[1] for p in files} == {"stdout", "stderr"}
    raw = b"".join(p.read_bytes() for p in files)
    assert all(value not in raw for value in (b"PRIVATE", b"test.invalid", b"Authorization", b"user_finish"))
    events = recorded_events(logs)
    assert any(e.get("http_status") == 403 and e["traceback"][-1][0] == "schema" for e in events)
    assert {e["http_status"] for e in events if "http_status" in e} == {403, 503}
    fatal = next(e for e in events if e["event"] == "fatal_error")
    assert fatal["initiator"] == "unexpected" and fatal["traceback"][-1][0] == "schema"
    assert any(e.get("status") == "error" for e in events)


def test_worker_logs_bound_size_and_number_of_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "_MAX_BYTES", 400)
    folder = tmp_path / "recording-logs"
    folder.mkdir()
    # Older sessions each have an active and a rotated file.
    for n in range(5):
        for suffix in ("stderr.jsonl", "stderr.jsonl.1"):
            (folder / f"{n:020d}-0123456789ab.{suffix}").write_text("")
    draft = tmp_path / "draft"
    draft.mkdir()
    script = """
from qa_app.worker_diagnostics import worker_event
for _ in range(25):
    worker_event("recoverable_error", "guide_step")
worker_event("browser_closed", "app_shutdown")
"""
    proc = diagnostics.start_logged_worker([sys.executable, "-c", script], draft, stdin=subprocess.DEVNULL)
    assert proc.wait(timeout=10) == 0
    diagnostics.flush_worker_logs(proc)
    files = list(folder.iterdir())
    assert len({p.name.split(".")[0] for p in files}) == 3
    assert all(p.stat().st_size <= 400 for p in files)
    assert any(event.get("initiator") == "app_shutdown" for event in recorded_events(folder))


def test_forced_server_shutdown_preserves_initiator(tmp_path):
    proc = diagnostics.start_logged_worker([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                           tmp_path / "draft", stdin=subprocess.PIPE)
    diagnostics.record_forced_shutdown(proc)
    proc.kill()
    proc.wait(timeout=10)
    proc.stdin.close()
    diagnostics.flush_worker_logs(proc)
    events = recorded_events(tmp_path / "recording-logs")
    assert any(e["event"] == "forced_termination" and e["initiator"] == "app_shutdown" for e in events)


def test_launch_failure_logs_traceback_without_the_command_line(tmp_path):
    with pytest.raises(OSError):
        diagnostics.start_logged_worker([str(tmp_path / "PRIVATE-MISSING-WORKER.exe")],
                                        tmp_path / "draft", stdin=subprocess.DEVNULL)
    event, = recorded_events(tmp_path / "recording-logs")
    assert event["event"] == "fatal_error"
    assert event["traceback"][-1][0] == "worker_diagnostics"
    assert "PRIVATE" not in json.dumps(event)
