"""Record supported interactions in one dedicated Playwright browser."""
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Error as BrowserError, sync_playwright

from .schema import Locator, RecorderTool, Scenario, Step, origin
from .execution import allowed_origins, locate, select_page, sequence
from .store import Store
from .passwords import PasswordError, seal
from .locator_options import LiveOptions
from .browsers import BROWSERS, launch_browser

SCRIPT = Path(__file__).with_name("capture.js").read_text(encoding="utf-8")


def public_url(url):
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def write_snapshot(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


HIGHLIGHT_STYLE = (
    "box-sizing: border-box; border: 3px solid #ffd400; background: transparent;"
    "box-shadow: 0 0 0 1px #544600; pointer-events: none;"
)


def highlight_locator(page, locator):
    page.hide_highlight()
    target = locate(page, locator)
    matches = target.count()
    visible = matches == 1 and target.is_visible()
    if visible:
        page.bring_to_front()
        target.scroll_into_view_if_needed(timeout=1200)
        target.highlight(style=HIGHLIGHT_STYLE)
    return {"matches": matches, "visible": visible, "highlighted": visible}


def service_browser_command(folder, page, expected, select_tool, options):
    request = folder / "locator-request.json"
    try:
        job = json.loads(request.read_text(encoding="utf-8"))
        request.unlink()
    except (OSError, ValueError):
        return
    if time.time() > job["deadline"]:
        return
    try:
        if origin(page.url) not in expected:
            raise ValueError("Вернитесь на страницу исходного стенда в браузере записи.")
        if "options" in job:
            result = options.collect(page, Locator.model_validate(job["options"]))
        elif "inspect" in job:
            result = options.inspect(job["inspect"])
        elif "proposals" in job:
            result = options.verify_proposals(page, job["token"], job["proposals"])
        elif "choice" in job:
            choice = job["choice"]
            if choice["highlight"]:
                item, matches = options.check_choice(page, choice["token"], choice["index"])
                if item is None:
                    page.hide_highlight()
                    result = {"matches":matches, "visible":False, "highlighted":False, "stale":True}
                else:
                    result = {"locator":item, **highlight_locator(page, Locator.model_validate(item))}
            else:
                result = {"locator":options.resolve(page, choice["token"], choice["index"])}
        elif "mode" in job:
            result = select_tool(RecorderTool(mode=job["mode"]).mode)
        else:
            result = highlight_locator(page, Locator.model_validate(job["locator"]))
    except ValueError as exc:
        result = {"error":str(exc)}
    except BrowserError:
        result = {"error":"Не удалось выполнить команду. Проверьте, что открыт исходный стенд."}
    try:
        write_snapshot(folder / "locator-result.json", {"id":job["id"], **result})
    except PermissionError:
        pass


def capture(folder, url, channel, login_origin=None, precondition=None):
    # Only the user-supplied entry URL may contain fixed SSO routing parameters.
    start_url = url if login_origin else public_url(url)
    expected = allowed_origins(start_url, login_origin)
    stand = origin(start_url)
    steps = []
    skipped = 0
    connected = True
    error = None
    dirty = False
    status = folder / "draft.json"
    inspector = {"tool":None, "paused":False, "locator":None}
    options = LiveOptions()

    def snapshot():
        nonlocal dirty
        try:
            write_snapshot(status, {"name":"Новый UI-тест", "url":start_url, "inspector":inspector,
                                    "precondition":precondition,
                                    "steps":[s.model_dump() for s in steps], "skipped":skipped, "error":error})
        except PermissionError:
            dirty = True
        else:
            dirty = False

    def select_tool(mode):
        tool = None if mode in {"pause","record"} else mode
        page.hide_highlight()
        page.evaluate("mode => window.__qaSetTool(mode)", tool)
        inspector.update(tool=tool, locator=None)
        if not tool:
            inspector["paused"] = mode == "pause"
        snapshot()
        if tool:
            page.bring_to_front()
        return {"inspector":inspector}

    def add(data, coalesce=False):
        nonlocal skipped, dirty
        step = Step.model_validate(data)
        dirty = True
        if step.action == "goto" and origin(step.value) != stand:
            return
        if (coalesce and steps and steps[-1].action == "fill" and steps[-1].locator == step.locator
                and steps[-1].input_origin == step.input_origin):
            steps[-1] = step
        elif len(steps) < 150:
            steps.append(step)
        else:
            skipped += 1

    def event(source, data):
        nonlocal skipped, dirty, error
        frame = source["frame"]
        if not isinstance(data, dict) or not isinstance(data.get("action"),str):
            return
        if source["page"] != page or frame != page.main_frame:
            return
        try:
            if origin(frame.url) not in expected:
                return
            action = data["action"]
            tool = inspector["tool"]
            if tool:
                if action not in {tool,"cancel"} and not (tool=="has_value" and action in {"is_checked","is_unchecked"}):
                    return
                inspector["tool"] = None
                dirty = True
                if action == "cancel":
                    return
                if action == "pick":
                    inspector["locator"] = Locator.model_validate(data.get("locator")).model_dump()
                    return
            elif inspector["paused"] or action not in {"click","fill","check","uncheck","select_option","press"}:
                return
            locator = data.get("locator")
            if not isinstance(locator, dict):
                return
            title = {"click":"Нажать", "fill":"Заполнить", "check":"Отметить", "uncheck":"Снять отметку",
                     "select_option":"Выбрать вариант", "press":"Нажать Enter", "visible":"Проверить видимость",
                     "has_text":"Проверить текст", "has_value":"Проверить значение",
                     "is_checked":"Проверить, что отмечено", "is_unchecked":"Проверить, что не отмечено"}[action]
            name = data.get("targetName") or locator.get("name") or (locator.get("value") if locator.get("by") == "label" else None)
            if action == "click":
                role = data.get("targetRole")
                if role == "link":
                    title = "Нажать ссылку"
                elif role == "button":
                    title = "Нажать кнопку"
                elif role == "contentinfo":
                    title = "Нажать на подвал страницы"
                    name = None
            if isinstance(name, str) and name.strip():
                title = title + " «" + " ".join(name.split())[:100] + "»"
            input_origin = None
            if action == "fill" and origin(frame.url) != stand:
                parsed = urlsplit(frame.url)
                input_origin = f"{parsed.scheme}://{parsed.netloc}"
            value = "Enter" if action == "press" else data.get("value")
            token = None
            if action == "fill" and data.get("secret") is True:
                if not isinstance(value, str) or len(value) > 2048:
                    skipped += 1
                    dirty = True
                    return
                token = seal(value, folder.parent, start_url, frame.url)
                value = None
            add({"action":action,"title":title,"locator":locator, "input_origin":input_origin,
                 "value":value, "password_token":token},
                coalesce=action=="fill")
        except PasswordError as exc:
            error = str(exc)
            dirty = True
        except ValueError:
            skipped += 1

    def disconnected():
        nonlocal connected
        connected = False

    def navigate(frame):
        nonlocal skipped, dirty
        if frame != page.main_frame or frame.url == "about:blank":
            return
        page.hide_highlight()
        if inspector["tool"] or inspector["locator"]:
            inspector.update(tool=None, locator=None)
            dirty = True
        if inspector["paused"]:
            return
        try:
            current = origin(frame.url)
            if current not in expected:
                skipped += 1
                return
            # The site generates login and callback URLs again on every visit.
            if current != stand or not steps or (login_origin and steps[-1].action == "goto"):
                return
            target = public_url(frame.url)
            if (steps[-1].action not in {"click","press","select_option"}
                    and (steps[-1].action != "goto" or steps[-1].value != target)):
                add({"action":"goto","title":"Открыть страницу","value":target})
        except ValueError:
            skipped += 1

    try:
        with sync_playwright() as pw:
            headless = os.environ.get("QA_CAPTURE_TEST_HEADLESS") == "1"
            browser = launch_browser(pw, channel, headless=headless)
            browser.on("disconnected", disconnected)
            if precondition:
                before = Store(folder.parent / "index.sqlite3").case(precondition)
                if not before or before.role != "precondition" or origin(before.url) != stand:
                    error = "Предусловие недоступно для этого стенда."
                    snapshot()
                    return
                context, page = select_page(browser, url, login_origin=login_origin, recording=True)
                rows = []
                failed = sequence(page, before, rows, initialize=True, as_precondition=True,
                                  project_dir=folder.parent,
                                  cancelled=(folder / "stop").exists)
                if failed or page.is_closed() or (folder / "stop").exists():
                    error = (f"Предусловие «{before.name}», шаг {len(rows)} «{rows[-1]['name']}». {failed[1]}"
                             if failed else "Запись остановлена до завершения предусловия.")
                    snapshot()
                    return
            else:
                context = browser.new_context(accept_downloads=False, no_viewport=True)
                page = context.new_page()
            page.expose_binding("__qaCapture", event)
            page.add_init_script(SCRIPT)
            page.on("framenavigated", navigate)
            try:
                if precondition:
                    page.evaluate(SCRIPT)
                else:
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                if origin(page.url) not in expected:
                    redirected = urlsplit(page.url)
                    error = (f"Переход на {redirected.scheme}://{redirected.hostname}"
                             f"{':'+str(redirected.port) if redirected.port else ''}. "
                             "Если это ваш сервис входа, укажите его адрес на вкладке «Основной».")
                elif not precondition:
                    add({"action":"goto", "title":"Открыть страницу", "value":start_url})
            except (BrowserError, ValueError):
                if not page.is_closed():
                    error = "Не удалось открыть стенд. Проверь адрес и доступность страницы."
            snapshot()
            (folder / "ready").touch()
            if headless and os.environ.get("QA_CAPTURE_TEST_ACTIONS") == "1" and not error:
                page.get_by_role("button", name="Включить проверку").click()
                (folder / "test-captured").touch()
            while connected and not page.is_closed() and not (folder / "stop").exists() and not error:
                try:
                    page.wait_for_timeout(120)
                    if dirty:
                        snapshot()
                    service_browser_command(folder, page, expected, select_tool, options)
                except BrowserError:
                    break
            if connected:
                browser.close()
    except BrowserError:
        if not steps and not error:
            error = f"Не удалось открыть {BROWSERS.get(channel, channel)}. Проверьте установку или выберите другой браузер в настройках."
    if steps:
        Scenario(name="Новый UI-тест", url=start_url, steps=steps)
    snapshot()
    if dirty:
        snapshot()


if __name__ == "__main__":
    channel, login, before = (sys.argv[3:] + ["", "", ""])[:3]
    capture(Path(sys.argv[1]), sys.argv[2], channel, login or None, before or None)
