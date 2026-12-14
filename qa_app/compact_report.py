"""Build a single offline document from the same safe summaries shown in Results."""
import base64
import json
from pathlib import Path
import re


TEMPLATE = Path(__file__).with_name("report")


def _sources(rows):
    for row in rows:
        for attachment in row.get("attachments", []):
            yield attachment["source"]
        yield from _sources(row.get("steps", []))


def _media(root, tests):
    files = {}
    for test in tests:
        sources = {test.get("screenshot"), test.get("video")}
        for phase in ("preconditions", "steps", "postconditions"):
            sources.update(_sources(test.get(phase, [])))
        for source in sources:
            if not source or not re.fullmatch(r"[a-f0-9]{32}-attachment\.(png|webm)", source):
                continue
            path = root / source
            if path.resolve() != path.absolute() or not path.is_file():
                continue
            mime = "image/png" if path.suffix == ".png" else "video/webm"
            files[source] = f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    return files


def render_compact_report(run_dir, run, project, groups, duration_ms):
    tests = [{**test, "group":groups.get(test["case_id"])} for test in run["tests"]]
    data = {
        "id":run_dir.name[:8], "project":project, "date":run["date"], "browser":run["browser"],
        "error":run.get("error"), "not_started":run.get("not_started", 0),
        "duration_ms":duration_ms, "tests":tests, "media":_media(run_dir / "allure-results", tests),
    }
    # A recorded title or actual page text can contain a literal closing script tag.
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    html = (TEMPLATE / "index.html").read_text(encoding="utf-8")
    html = html.replace("/* report.css */", (TEMPLATE / "report.css").read_text(encoding="utf-8"))
    html = html.replace("/* report.js */", (TEMPLATE / "report.js").read_text(encoding="utf-8"))
    (run_dir / "report.html").write_text(html.replace("<!-- run-data -->", payload), encoding="utf-8")
