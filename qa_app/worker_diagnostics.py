"""Persist structured recording-worker events without retaining browser or provider output."""
from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback
from uuid import uuid4

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout


_EVENTS = {"started", "recoverable_error", "fatal_error", "browser_closed", "finished"}
_INITIATORS = {"worker", "user_stop", "user_finish", "app_shutdown", "browser_disconnect", "page_closed",
               "scenario_complete", "navigation", "precondition", "model", "guide_step",
               "browser_launch", "unexpected"}
_ERROR_TYPES = ("timeout", "browser", "validation", "io", "unexpected")
_PACKAGE = Path(__file__).resolve().parent
_MODULES = {p.stem for p in _PACKAGE.glob("*.py")}
_SESSION_ENV = "QA_RECORDING_DIAGNOSTIC_SESSION"
_LOG_FILE = re.compile(r"(\d{20}-[0-9a-f]{12})\.(?:stdout|stderr)\.jsonl(?:\.1)?$")
_MAX_RECORD = 4096
_MAX_BYTES = 64 * 1024
_KEEP_SESSIONS = 3
_EMIT_LOCK = threading.Lock()


def _error_type(error):
    if isinstance(error, (BrowserTimeout, TimeoutError)):
        return "timeout"
    if isinstance(error, BrowserError):
        return "browser"
    if isinstance(error, ValueError):
        return "validation"
    if isinstance(error, OSError):
        return "io"
    return "unexpected"


def _error_details(error):
    # Only coordinates in our own sources. Exception text, source, paths and
    # locals can all contain URLs, credentials or user-entered values.
    frames = deque(maxlen=12)
    for frame, line in traceback.walk_tb(error.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.parent == _PACKAGE and path.stem in _MODULES:
            frames.append([path.stem, line])
    return {"error_type": _error_type(error), "traceback": list(frames)}


def worker_event(event, initiator, error=None, *, http_status=None):
    session = os.getenv(_SESSION_ENV)
    if not session or event not in _EVENTS or initiator not in _INITIATORS:
        return
    data = {"event": event, "initiator": initiator}
    if error is not None:
        data.update(_error_details(error))
        if http_status is None:
            http_status = getattr(error, "http_status", None)
    if type(http_status) is int and 100 <= http_status <= 599:
        data["http_status"] = http_status
    stream = sys.stderr if error is not None or event in {"recoverable_error", "fatal_error"} else sys.stdout
    try:
        with _EMIT_LOCK:
            stream.write(session + " " + json.dumps(data, separators=(",", ":")) + "\n")
            stream.flush()
    except (OSError, ValueError):
        pass  # The server may have closed its pipe during shutdown.


def install_worker_diagnostics():
    if os.getenv(_SESSION_ENV):
        sys.excepthook = lambda kind, error, tb: worker_event("fatal_error", "unexpected", error)
        threading.excepthook = lambda args: worker_event("recoverable_error", "unexpected", args.exc_value)


def _decode(line, prefix):
    if not line.startswith(prefix):
        return None
    try:
        item = json.loads(line[len(prefix):])
        if not isinstance(item, dict) or item.get("event") not in _EVENTS or item.get("initiator") not in _INITIATORS:
            return None
        result = {"event": item["event"], "initiator": item["initiator"]}
        status = item.get("http_status")
        if type(status) is int and 100 <= status <= 599:
            result["http_status"] = status
        if item.get("error_type") in _ERROR_TYPES:
            frames = item.get("traceback")
            if not isinstance(frames, list) or len(frames) > 12:
                return None
            safe = []
            for frame in frames:
                if (not isinstance(frame, list) or len(frame) != 2 or frame[0] not in _MODULES
                        or type(frame[1]) is not int or not 1 <= frame[1] <= 99999):
                    return None
                safe.append([frame[0], frame[1]])
            result.update(error_type=item["error_type"], traceback=safe)
        return result
    except (ValueError, TypeError, RecursionError):
        return None


def _append(path, event):
    event["time"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    data = (json.dumps(event, separators=(",", ":")) + "\n").encode("ascii")
    try:
        if path.is_file() and path.stat().st_size + len(data) > _MAX_BYTES:
            path.replace(str(path) + ".1")
        with path.open("ab") as log:
            log.write(data)
    except OSError:
        pass  # A full or busy disk must not block draining the OS pipe.


def _drain(stream, path, session):
    prefix = session.encode("ascii") + b" "
    omitted = False
    with stream:
        while chunk := stream.readline(_MAX_RECORD):
            valid_size = len(chunk) < _MAX_RECORD
            # A giant unstructured line must never be split into candidate records.
            while chunk and not chunk.endswith(b"\n") and len(chunk) == _MAX_RECORD:
                chunk = stream.readline(_MAX_RECORD)
            event = _decode(chunk, prefix) if valid_size else None
            if event:
                _append(path, event)
            elif not omitted:
                _append(path, {"event": "unstructured_output_omitted"})
                omitted = True


def flush_worker_logs(process):
    """Give readers a bounded chance to persist the final events after process exit."""
    deadline = time.monotonic() + 2
    for reader in getattr(process, "_qa_log_readers", ()):
        reader.join(max(0, deadline - time.monotonic()))


def record_forced_shutdown(process):
    """Mark a server-initiated termination before the worker loses its output pipes."""
    process._qa_forced_shutdown = True


def start_logged_worker(args, draft_dir, *, stdin):
    folder = draft_dir.parent / "recording-logs"
    folder.mkdir(exist_ok=True)
    session_files = [(match[1], path) for path in folder.iterdir() if (match := _LOG_FILE.fullmatch(path.name))]
    retained = set(sorted({name for name, _ in session_files}, reverse=True)[:_KEEP_SESSIONS - 1])
    for name, path in session_files:
        if name not in retained:
            try:
                path.unlink()
            except OSError:
                pass
    basename = f"{time.time_ns():020d}-{uuid4().hex[:12]}"
    session = uuid4().hex
    env = os.environ.copy()
    env.pop("DEBUG", None)
    env.pop("PWDEBUG", None)
    env[_SESSION_ENV] = session
    stdout_path = folder / f"{basename}.stdout.jsonl"
    stderr_path = folder / f"{basename}.stderr.jsonl"
    try:
        process = subprocess.Popen(args, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        _append(stderr_path, {"event": "fatal_error", "initiator": "worker", **_error_details(exc)})
        raise
    stdout_reader = threading.Thread(target=_drain, daemon=True, args=(process.stdout, stdout_path, session))

    def read_errors():
        _drain(process.stderr, stderr_path, session)
        status = process.wait()
        stdout_reader.join(1)
        if getattr(process, "_qa_forced_shutdown", False):
            _append(stderr_path, {"event": "forced_termination", "initiator": "app_shutdown"})
        else:
            _append(stderr_path, {"event": "process_exit", "initiator": "unexpected" if status else "worker",
                                  "status": "error" if status else "ok"})

    stderr_reader = threading.Thread(target=read_errors, daemon=True)
    process._qa_log_readers = (stdout_reader, stderr_reader)
    stdout_reader.start()
    stderr_reader.start()
    return process
