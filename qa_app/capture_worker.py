"""Record supported interactions in one dedicated Playwright browser."""
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from .schema import Locator, RecorderTool, Scenario, Step, origin
from .execution import locate, select_page, sequence, wait_for_target
from .store import Store
from .passwords import PasswordError, seal
from .locator_options import LiveOptions, highlight_target
from .browsers import BROWSERS, launch_browser
from .guided import GuidedRecorder

SCRIPT = Path(__file__).with_name("capture.js").read_text(encoding="utf-8")


def write_snapshot(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def prepared_stand(page, store, entry, timeout_s, cancelled, response_status):
    settings = store.settings("stand_url", "additional_urls")
    configured = [settings.get("stand_url"), *json.loads(settings.get("additional_urls", "[]"))]
    allowed = {origin(url) for url in configured if url} or {origin(entry)}
    deadline = time.monotonic() + timeout_s
    # A saved login can finish on submit while the identity provider is still redirecting.
    while not page.is_closed() and not cancelled():
        if response_status() >= 400:
            raise ValueError(f"После выполнения предусловий страница вернула HTTP {response_status()}.")
        try:
            current = origin(page.url)
        except ValueError:
            current = None
        if current in allowed:
            return page.url
        if time.monotonic() >= deadline:
            raise ValueError(f"После предусловий переход на настроенный стенд не завершился за {timeout_s} с.")
        page.wait_for_timeout(100)
    raise ValueError("Запись остановлена до окончания перехода после предусловий.")


def highlight_locator(page, locator, *, timeout_s=0, cancelled=None):
    page.hide_highlight()
    target = locate(page, locator)
    wait_for_target(target, timeout_s, cancelled)
    matches = target.count()
    visible = matches == 1 and target.is_visible()
    if visible:
        highlight_target(page, target)
    return {"matches": matches, "visible": visible, "highlighted": visible}


def service_browser_command(folder, page, select_tool, options):
    request = folder / "locator-request.json"
    try:
        job = json.loads(request.read_text(encoding="utf-8"))
        request.unlink()
    except (OSError, ValueError):
        return
    if time.time() > job["deadline"]:
        return
    try:
        origin(page.url)
        lookup = {"timeout_s":job.get("locator_timeout_s", 0), "cancelled":(folder / "stop").exists}
        if "replace_steps" in job:
            result = select_tool("pause", replacement=job["replace_steps"])
        elif "options" in job:
            result = options.collect(page, Locator.model_validate(job["options"]),
                                     step_title=job.get("step_title", ""), **lookup)
        elif "inspect" in job:
            result = options.inspect(job["inspect"])
        elif "proposals" in job:
            result = options.verify_proposals(page, job["token"], job["proposals"])
        elif "choice" in job:
            choice = job["choice"]
            if choice["highlight"]:
                item, matches = options.check_choice(page, choice["token"], choice["index"], **lookup)
                if item is None:
                    page.hide_highlight()
                    result = {"matches":matches, "visible":False, "highlighted":False, "stale":True}
                else:
                    result = {"locator":item, **highlight_locator(page, Locator.model_validate(item))}
            else:
                result = {"locator":options.resolve(page, choice["token"], choice["index"], **lookup)}
        elif "mode" in job:
            result = select_tool(RecorderTool(mode=job["mode"]).mode)
        else:
            result = highlight_locator(page, Locator.model_validate(job["locator"]), **lookup)
    except ValueError as exc:
        result = {"error":str(exc)}
    except BrowserError:
        result = {"error":"Не удалось выполнить команду. Дождитесь загрузки страницы и повторите действие."}
    try:
        write_snapshot(folder / "locator-result.json", {"id":job["id"], **result})
    except PermissionError:
        pass


def capture(folder, url, channel, precondition=None, *, preconditions=None, setup=None, group=None, open_after_setup=False,
            guided_case=None):
    # Only the original user-supplied URL is replayable. Redirects belong to the browser.
    start_url = url
    origin(start_url)
    assigned = preconditions if preconditions is not None else ([precondition] if precondition else [])
    setup = setup if setup is not None else assigned
    steps = []
    skipped = 0
    connected = True
    error = None
    dirty = False
    status = folder / "draft.json"
    display = None
    inspector = {"tool":None, "paused":False, "locator":None}
    options = LiveOptions()
    can_merge_fill = False
    guide = None
    setup_inputs = set()
    document_status = 0

    def remember_setup_response(response):
        nonlocal document_status
        try:
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                document_status = response.status
        except BrowserError:
            pass  # The response's frame may already have been detached.

    def snapshot():
        nonlocal dirty
        try:
            write_snapshot(status, {"name":"Новый UI-тест", "url":start_url, "inspector":inspector,
                                    "group":group, "recording_display":display, "precondition":assigned[0] if assigned else None,
                                    "preconditions":assigned, "with_conditions":bool(setup),
                                    "steps":[s.model_dump() for s in steps], "skipped":skipped, "error":error,
                                    "guided":guide.summary() if guide else None})
        except PermissionError:
            dirty = True
        else:
            dirty = False

    def select_tool(mode, *, replacement=None):
        nonlocal can_merge_fill
        if guided_case is not None:
            raise ValueError("В режиме с ИИ шаги редактируются после остановки.")
        if replacement is not None:
            if not inspector["paused"]:
                raise ValueError("Запись уже возобновлена. Откройте редактор заново.")
            updated = Scenario(name="Запись", url=start_url, steps=replacement)
            steps[:] = updated.steps
            can_merge_fill = False
            snapshot()
            return {"updated":True}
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
        nonlocal skipped, dirty, can_merge_fill
        step = Step.model_validate(data)
        dirty = True
        if (coalesce and can_merge_fill and steps[-1].locator == step.locator
                and steps[-1].input_origin == step.input_origin):
            steps[-1] = step
        elif len(steps) < 150:
            steps.append(step)
        else:
            skipped += 1
            can_merge_fill = False
            return
        can_merge_fill = coalesce

    def event(source, data):
        nonlocal skipped, dirty, error
        frame = source["frame"]
        if not isinstance(data, dict) or not isinstance(data.get("action"),str):
            return
        if guided_case is not None or source["page"] != page or frame != page.main_frame:
            return
        try:
            origin(frame.url)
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
            if action == "select_option" and isinstance(data.get("optionLabel"), str) and data["optionLabel"]:
                title = (title + " — " + data["optionLabel"])[:180]
            input_origin = None
            if action == "fill" and (data.get("credential") or data.get("secret")):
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
        nonlocal dirty, can_merge_fill
        if frame != page.main_frame:
            return
        if guide:
            guide.revision += 1
        can_merge_fill = False
        if inspector["tool"] or inspector["locator"]:
            inspector.update(tool=None, locator=None)
            dirty = True

    try:
        with sync_playwright() as pw:
            store = Store(folder.parent / "index.sqlite3")
            prefs = store.browser_settings(channel or "chromium")
            headless = os.environ.get("QA_CAPTURE_TEST_HEADLESS") == "1"
            browser = launch_browser(pw, channel, headless=headless, timeout_s=prefs.launch_timeout_s)
            browser.on("disconnected", disconnected)
            context, page = select_page(browser, recording=True, waits=prefs)
            display = page.evaluate("""() => ({
                viewport: {width: innerWidth, height: innerHeight},
                screen: {width: screen.width, height: screen.height},
                window: {width: outerWidth || innerWidth, height: outerHeight || innerHeight},
                device_scale_factor: devicePixelRatio
            })""")
            display.update(browser=channel or "chromium", headless=headless)
            # Attach on every new document, including a redirect still in flight
            # when the precondition ends. Only expose the binding after setup.
            page.add_init_script(SCRIPT)
            if setup and guided_case is not None:
                page.on("response", remember_setup_response)
            for index, key in enumerate(setup):
                before = store.case(key)
                if not before or before.role != "precondition":
                    error = "Предусловие недоступно в проекте."
                    snapshot()
                    return
                rows = []
                failed = sequence(page, before, rows, initialize=index == 0,
                                  waits=prefs, precondition=True,
                                  project_dir=folder.parent,
                                  cancelled=(folder / "stop").exists,
                                  on_fill=setup_inputs.add if guided_case is not None else None)
                if failed or page.is_closed() or (folder / "stop").exists():
                    if failed:
                        startup = index == 0 and before.steps[0].action != "goto"
                        location = f"шаг {len(rows)-int(startup)} «{rows[-1]['name']}»" if failed[0] else "открытие стенда"
                        error = f"Предусловие «{before.name}», {location}. {failed[1]}"
                    else:
                        error = "Запись остановлена до завершения предусловия."
                    snapshot()
                    return
            if guided_case is None:
                page.expose_binding("__qaCapture", event)
            else:
                guide_url = url
                if setup:
                    try:
                        if not open_after_setup:
                            guide_url = prepared_stand(page, store, url, prefs.precondition_timeout_s,
                                                       (folder / "stop").exists, lambda:document_status)
                        elif document_status >= 400:
                            raise ValueError(f"После выполнения предусловий страница вернула HTTP {document_status}.")
                    except ValueError as exc:
                        error = str(exc)
                        snapshot()
                        return
                    page.remove_listener("response", remember_setup_response)
                guide = GuidedRecorder(page, store, guided_case, guide_url, steps, add, prefs, (folder / "stop").exists,
                                       setup_inputs=setup_inputs)
            page.on("framenavigated", navigate)
            try:
                if not setup or open_after_setup:
                    page.goto(url, wait_until="domcontentloaded")
                    add({"action":"goto", "title":"Открыть страницу", "value":start_url})
            except BrowserTimeout:
                error = f"Страница не загрузилась за {prefs.navigation_timeout_s} с. Проверьте адрес или увеличьте ожидание загрузки страницы."
            except (BrowserError, ValueError):
                if not page.is_closed():
                    error = "Не удалось открыть стенд. Проверь адрес и доступность страницы."
            snapshot()
            (folder / "ready").touch()
            if not guide and headless and os.environ.get("QA_CAPTURE_TEST_ACTIONS") == "1" and not error:
                page.get_by_role("button", name="Включить проверку").click()
                (folder / "test-captured").touch()
            while connected and not page.is_closed() and not (folder / "stop").exists() and not error:
                try:
                    page.wait_for_timeout(120)
                    if guide and not (folder / "stop").exists():
                        old = guide.state.copy()
                        try:
                            guide.tick()
                        except (ValueError, BrowserError) as exc:
                            message = (str(exc) if type(exc) is ValueError else
                                       "Цель недоступна или страница изменилась.")
                            guide.stop(message)
                        dirty |= old != guide.state
                        if guide.state["phase"] in {"done","stopped"}:
                            break
                    if dirty:
                        snapshot()
                    if not guide:
                        service_browser_command(folder, page, select_tool, options)
                except BrowserError:
                    break
            if connected:
                browser.close()
    except BrowserError:
        if not steps and not error:
            error = f"Не удалось открыть {BROWSERS.get(channel, channel)}. Проверьте установку или выберите другой браузер в настройках."
    if guide and guide.state["phase"] not in {"done","stopped"}:
        guide.stop("Запись остановлена до завершения кейса.")
    if steps:
        Scenario(name="Новый UI-тест", url=start_url, steps=steps)
    snapshot()
    if dirty:
        snapshot()


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    channel, before = (sys.argv[3:] + ["", ""])[:2]
    setup_path = folder / "setup.json"
    options = json.loads(setup_path.read_text(encoding="utf-8")) if setup_path.exists() and len(sys.argv) <= 4 else {}
    if options.pop("guided", False):
        options["guided_case"] = sys.stdin.buffer.read().decode("utf-8")
    capture(folder, sys.argv[2], channel, before or None, **options)
