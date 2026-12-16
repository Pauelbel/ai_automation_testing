"""Record supported interactions in one dedicated Playwright browser."""
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from .schema import Locator, RecorderTool, Scenario, Step, origin
from .execution import LoginError, apply_step, locate, select_page, sequence, wait_for_target
from .store import Store
from .passwords import PasswordError, seal, unseal
from .locator_options import LiveOptions, highlight_target, match_state
from .browsers import BROWSERS, launch_browser
from .guided import GuidedRecorder, StaleObservation
from .page_activity import DocumentResponses, StandHttpError, open_guided_page, open_page
from .worker_diagnostics import install_worker_diagnostics, worker_event
from .manual import redact_inputs

SCRIPT = Path(__file__).with_name("capture.js").read_text(encoding="utf-8")


def write_snapshot(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    # Windows readers can briefly lock the destination. Retry publication,
    # never the browser command that produced this response.
    for delay in (0.01, 0.02, 0.04, 0.08):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(delay)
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


def service_browser_command(folder, page, select_tool, options, guide=None, *, fill_variable=None, protected_inputs=()):
    request = folder / "locator-request.json"
    try:
        job = json.loads(request.read_text(encoding="utf-8"))
        request.unlink()
    except (OSError, ValueError):
        return
    if time.time() > job["deadline"]:
        return
    try:
        recovering = job.get("mode") in {"retry_guided", "accept_guided_action", "reopen_guided"}
        if not recovering and "fill_variable" not in job:
            origin(page.url)
        if guide and not recovering:
            if guide.state["phase"] in {"interrupted", "done"}:
                raise ValueError("Используйте действия в окне записи.")
            guide.check_stand()
            if "mode" not in job and guide.state["phase"] != "paused":
                raise ValueError("Приостановите запись перед редактированием.")
        lookup = {"timeout_s":job.get("locator_timeout_s", 0), "cancelled":(folder / "stop").exists}
        if "fill_variable" in job:
            if fill_variable is None:
                raise ValueError("Подстановка переменных недоступна.")
            result = fill_variable(job["fill_variable"])
        elif "replace_steps" in job:
            result = select_tool("pause", replacement=job["replace_steps"], version=job.get("version"))
        elif "edit_step" in job:
            result = select_tool("pause", edit=job["edit_step"], version=job["edit_step"]["version"])
        elif "options" in job:
            result = options.collect(page, Locator.model_validate(job["options"]),
                                     step_title=job.get("step_title", ""),
                                     protected_inputs=guide.setup_inputs if guide else protected_inputs, **lookup)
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
            command = RecorderTool(mode=job["mode"], version=job.get("version"))
            result = select_tool(command.mode, version=command.version)
        else:
            result = highlight_locator(page, Locator.model_validate(job["locator"]), **lookup)
        if (guide or protected_inputs) and ("inspect" in job or "proposals" in job):
            # Locator AI also sees DOM captions, rejected selectors and candidate branches.
            inputs = {*guide.setup_inputs, *guide.recorded_inputs} if guide else protected_inputs
            inputs = sorted(inputs, key=len, reverse=True)
            def scrub(value):
                if isinstance(value, str):
                    return redact_inputs(value, inputs)
                if isinstance(value, dict):
                    return {k:scrub(v) for k,v in value.items()}
                if isinstance(value, list):
                    return [scrub(v) for v in value]
                return value
            if "inspect" in job:
                result = scrub(result)
            else:
                result["rejected"] = scrub(result["rejected"])
                result["model_options"] = scrub([item["locator"] for item in result["options"]])
    except (ValueError, PasswordError, LoginError) as exc:
        result = {"error":str(exc)}
    except BrowserError:
        result = {"error":"Не удалось выполнить команду. Дождитесь загрузки страницы и повторите действие."}
    try:
        write_snapshot(folder / "locator-result.json", {"id":job["id"], **result})
    except PermissionError:
        pass


def edit_recorded_step(steps, edit):
    index = edit["index"]
    if not 0 <= index < len(steps):
        raise ValueError("Шаг недоступен.")
    updated = list(steps)
    if edit.get("delete"):
        updated.pop(index)
        if steps[index].action == "click" and index < len(updated) and updated[index].action == "link_destination":
            updated.pop(index)
        return updated
    current = steps[index]
    patch = {k:edit[k] for k in ("title","value","locator") if k in edit}
    if "value" in patch and current.action not in {"has_text","has_value","has_url","link_destination"}:
        raise ValueError("У этого шага нельзя изменить ожидаемое значение.")
    updated[index] = Step.model_validate({**current.model_dump(), **patch})
    if "locator" in patch:
        # The external destination check and its click share one locator during replay.
        pair = None
        if current.action == "link_destination":
            pair = index-1
        elif current.action == "click" and index+1 < len(steps) and steps[index+1].action == "link_destination":
            pair = index+1
        if pair is not None:
            updated[pair] = steps[pair].model_copy(update={"locator":updated[index].locator})
    return updated


def edit_fill_step(steps, command, store, start_url):
    """Edit one existing fill without repeating it on the current page."""
    index = command["index"]
    if not 0 <= index < len(steps):
        raise ValueError("Шаг недоступен.")
    current = steps[index]
    if (current.action != "fill" or current.locator != Locator.model_validate(command["locator"])
            or current.variable_id != command.get("previous_variable_id")):
        raise ValueError("Шаг изменился. Открой его заново.")
    variable = command.get("variable_id")
    form = current.input_origin
    value = token = None
    if variable:
        if not any(item["id"] == variable for item in store.variables()):
            raise ValueError("Переменная не найдена в этом проекте.")
        if not form:
            parsed = urlsplit(start_url)
            form = f"{parsed.scheme}://{parsed.netloc}"
    else:
        project = store.path.parent
        value = unseal(command["value_token"], project, start_url, start_url)
        # A previous binding may have replaced a password token. Keep replacements protected.
        if current.password_token or current.variable_id or current.secret:
            token = seal(value, project, start_url, form or start_url)
            value = None
    steps[index] = Step(action="fill", title=command.get("title", current.title),
                        locator=command.get("new_locator", current.locator), value=value,
                        password_token=token, variable_id=variable, input_origin=form)
    return index


def fill_selected_field(page, steps, variable, store, start_url, *, merge, on_fill=None):
    """Bind the physical input selected by the user, even if the form rerenders on input."""
    if origin(page.url) != origin(start_url):
        raise ValueError("Для подстановки переменной вернись на исходный адрес стенда.")
    handle = page.evaluate_handle("document.activeElement")
    try:
        field = handle.as_element()
        info = field.evaluate("node => window.__qaGuideTools?.describeFill(node)") if field else None
        if not info or not field.is_visible() or not field.is_editable():
            raise ValueError("На стенде выбери поле для ввода кликом или клавишей Tab.")
        locator = Locator.model_validate(info["locator"])
        if match_state(page, locator, [field])["index"] != 0:
            raise ValueError("Не удалось однозначно определить поле. Выбери его заново.")
        form = field.evaluate("node => node.ownerDocument.location.origin")
        if origin(form) != origin(start_url):
            raise ValueError("Адрес поля изменился. Выбери его заново.")
        index = len(steps)
        if (merge and steps and steps[-1].action == "fill" and steps[-1].locator == locator
                and origin(steps[-1].input_origin or start_url) == origin(form)):
            index -= 1
        if index >= 150:
            raise ValueError("В тесте может быть не более 150 шагов.")
        name = info.get("targetName")
        step = Step(action="fill", title=f"Заполнить «{name}»" if name else "Заполнить поле",
                    locator=locator, input_origin=form, variable_id=variable)
        resolved = store.resolve_variables(Scenario(name="Запись", url=start_url, steps=[step]))
        if not field.evaluate("node => window.__qaGuideTools.beginFill(node)"):
            raise ValueError("Поле изменилось. Выбери его заново.")
        try:
            apply_step(page, resolved.steps[0], project_dir=store.path.parent, stand=start_url,
                       bound_element=field, timeout_ms=1500, on_fill=on_fill)
        finally:
            with suppress(BrowserError):
                field.evaluate("() => window.__qaGuideTools.endFill()")
        steps[index:index+1] = [step]
        return index
    finally:
        with suppress(BrowserError):
            handle.dispose()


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
    selection = None
    setup_inputs = set()
    document_status = 0
    requested_recovery = None
    close_reason = "user_stop"
    browser = None
    close_reported = False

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

    def fill_variable(command):
        nonlocal can_merge_fill
        if inspector["tool"]:
            raise ValueError("Заверши выбор элемента на стенде.")
        if guide:
            if "index" not in command or not command.get("variable_id") or "value_token" in command:
                raise ValueError("В записи с ИИ можно выбрать переменную только для шага ввода.")
            if not inspector["paused"] or not command.get("version") or command["version"] != inspector.get("version"):
                raise ValueError("Шаги изменились. Открой редактор заново.")
            updated = list(steps)
            index = edit_fill_step(updated, command, store, start_url)
            guide.revise(updated, edit=command)
            inspector["version"] = uuid4().hex
        elif "version" in command:
            raise ValueError("Запись изменилась. Открой редактор заново.")
        elif "index" in command:
            index = edit_fill_step(steps, command, store, start_url)
        else:
            if inspector["paused"]:
                raise ValueError("Возобнови запись, чтобы заполнить поле.")
            index = fill_selected_field(page, steps, command["variable_id"], store, start_url,
                                        merge=can_merge_fill, on_fill=setup_inputs.add)
            can_merge_fill = True
        snapshot()
        result = {"updated": True, "index": index}
        if guide:
            result["version"] = inspector["version"]
        return result

    def read_selection(*, close=False):
        nonlocal selection, dirty
        if selection is None:
            return
        data = None
        if inspector["tool"]:
            try:
                data = selection.evaluate("(result,close) => {if(close) window.__qaSetTool(null); return result.data}", close)
            except BrowserError:
                inspector.update(tool=None, locator=None)
                guide.state["text"] = "Страница изменилась. Выберите инструмент заново или продолжите запись."
                dirty = True
        if data:
            event({"page":page,"frame":page.main_frame}, data)
        if close or data or not inspector["tool"]:
            selection.dispose()
            selection = None

    def select_tool(mode, *, replacement=None, edit=None, version=None):
        nonlocal can_merge_fill, selection, requested_recovery, dirty
        if mode in {"retry_guided", "accept_guided_action", "reopen_guided"}:
            if not guide:
                raise ValueError("Запись с ИИ не запущена.")
            guide.resume_interrupted(mode, version)
            requested_recovery = mode
            inspector.update(paused=False, tool=None, locator=None, version=uuid4().hex)
            snapshot()
            return {"inspector":inspector}
        if replacement is not None or edit is not None:
            if not inspector["paused"]:
                raise ValueError("Запись уже возобновлена. Откройте редактор заново.")
            if guide and (version != inspector.get("version") or inspector["tool"]):
                raise ValueError("Шаги или инструмент изменились. Откройте редактор заново.")
            if edit is not None:
                if not guide:
                    raise ValueError("Шаг недоступен.")
                replacement = edit_recorded_step(steps,edit)
            updated = Scenario(name="Запись", url=start_url, steps=replacement).steps if replacement else []
            if guide:
                guide.revise(updated, edit=edit)
                inspector["version"] = uuid4().hex
            else:
                steps[:] = updated
            can_merge_fill = False
            snapshot()
            return {"updated":True, "version":inspector.get("version")}
        tool = None if mode in {"pause","record"} else mode
        if version is not None and (not guide or inspector.get("version") != version):
            raise ValueError("Состояние записи изменилось. Обновите окно записи.")
        was_paused = inspector["paused"]
        if guide:
            if mode != "record":
                inspector.update(paused=True, version=uuid4().hex)
                dirty = True
                guide.pause()
            read_selection(close=True)
        page.hide_highlight()
        if guide and tool:
            selection = page.evaluate_handle("""mode => {
                const result={};
                window.__qaSetTool(mode,null,data => {result.data=data});
                return result;
            }""", tool)
        else:
            page.evaluate("mode => window.__qaSetTool(mode)", tool)
        if guide and mode == "record" and guide.state["phase"] == "paused":
            guide.state.update(phase="observe", token=None, text="Рассматриваю страницу после паузы.")
            inspector["version"] = uuid4().hex
            options.token = options.generated_token = None
        inspector.update(tool=tool, locator=None)
        if not tool:
            inspector["paused"] = mode == "pause"
        snapshot()
        if tool:
            page.bring_to_front()
        return {"inspector":inspector, "was_paused":was_paused}

    def add(data, coalesce=False):
        nonlocal skipped, dirty, can_merge_fill
        step = Step.model_validate(data)
        if guide:
            guide.awaiting_setup_action = False
            inspector["version"] = uuid4().hex
            if step.action in {"fill","has_value"} and step.value:
                guide.recorded_inputs.add(step.value)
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
        if source["page"] != page or frame != page.main_frame:
            return
        try:
            origin(frame.url)
            action = data["action"]
            tool = inspector["tool"]
            if guide and (not tool or origin(frame.url) != origin(guide.url)):
                return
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
                if guide and guide.link_result is not None and not guide.resume_link_failure:
                    guide.state["text"] = "Сначала подтвердите адрес открытой ссылки, затем добавьте проверку."
                    return
                if guide and any(redact_inputs(str(data[k]), guide.setup_inputs) != str(data[k])
                                 for k in ("value","targetName","locator") if data.get(k)):
                    guide.state["text"] = "Выберите элемент без данных входа из предусловия."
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
            if not guide and setup_inputs:
                title = redact_inputs(title, sorted(setup_inputs, key=len, reverse=True))[:180]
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
            dirty = True

    def disconnected():
        nonlocal connected
        connected = False

    def interrupt(reason, initiator, exc):
        nonlocal selection
        guide.interrupt(reason)
        if selection:
            with suppress(BrowserError):
                selection.dispose()
        selection = None
        inspector.update(paused=False, tool=None, locator=None, version=uuid4().hex)
        options.token = options.generated_token = None
        worker_event("recoverable_error", initiator, exc)
        snapshot()

    def navigate(frame):
        nonlocal dirty, can_merge_fill
        if frame != page.main_frame:
            return
        if guide:
            guide.revision += 1
            if inspector["paused"]:
                guide.last_link_address = None
                options.token = options.generated_token = None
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
            responses = DocumentResponses(context, page)
            visited_pages = {page}
            def activate(new_page):
                nonlocal page
                page = new_page
                visited_pages.add(page)
            display = page.evaluate("""() => ({
                viewport: {width: innerWidth, height: innerHeight},
                screen: {width: screen.width, height: screen.height},
                window: {width: outerWidth || innerWidth, height: outerHeight || innerHeight},
                device_scale_factor: devicePixelRatio
            })""")
            display.update(browser=channel or "chromium", headless=headless)
            # Attach on every new document, including a redirect still in flight
            # when the precondition ends. Only expose the binding after setup.
            if guided_case is None:
                page.add_init_script(SCRIPT)
            else:
                context.add_init_script(SCRIPT)
                context.on("page", lambda new_page: new_page.on("framenavigated", navigate))
            if setup and guided_case is not None:
                page.on("response", remember_setup_response)
            setup_failure = None
            for index, key in enumerate(setup):
                before = store.case(key)
                if not before or before.role != "precondition":
                    setup_failure = "Предусловие недоступно в проекте."
                    break
                try:
                    before = store.resolve_variables(before)
                except (ValueError, PasswordError) as exc:
                    setup_failure = f"Предусловие «{before.name}». {exc}"
                    break
                rows = []
                failed = sequence(page, before, rows, initialize=index == 0,
                                  waits=prefs, precondition=True, documents=responses,
                                  project_dir=folder.parent,
                                  cancelled=(folder / "stop").exists,
                                  known_pages=visited_pages, on_active_page=activate,
                                  on_fill=setup_inputs.add if guided_case is not None else None)
                if failed or page.is_closed() or (folder / "stop").exists():
                    if failed:
                        startup = index == 0 and before.steps[0].action != "goto"
                        location = f"шаг {len(rows)-int(startup)} «{rows[-1]['name']}»" if failed[0] else "открытие стенда"
                        setup_failure = f"Предусловие «{before.name}», {location}. {failed[1]}"
                    else:
                        setup_failure = "Запись остановлена до завершения предусловия."
                    break
            if guided_case is None:
                if setup_failure:
                    error = setup_failure
                    snapshot()
                    return
                page.expose_binding("__qaCapture", event)
            else:
                guide_url = url
                if setup and not setup_failure:
                    try:
                        if not open_after_setup:
                            guide_url = prepared_stand(page, store, url, prefs.precondition_timeout_s,
                                                       (folder / "stop").exists, lambda:document_status)
                        elif document_status >= 400:
                            raise ValueError(f"После выполнения предусловий страница вернула HTTP {document_status}.")
                    except ValueError as exc:
                        setup_failure = str(exc)
                if setup:
                    page.remove_listener("response", remember_setup_response)
                guide = GuidedRecorder(page, store, guided_case, guide_url, steps, add, prefs, (folder / "stop").exists,
                                       setup_inputs=setup_inputs, after_setup=bool(setup) and not open_after_setup,
                                       check_document=responses.check, start_url=start_url)
                guide.tabs.known.update(visited_pages)
                inspector["version"] = uuid4().hex
                if setup_failure:
                    guide.can_retry = False
                    interrupt(setup_failure, "precondition", None)
            page.on("framenavigated", navigate)
            def open_entry():
                if guide:
                    def waiting_for_stand():
                        guide.state["text"] = "Стенд вернул HTTP 503. Жду открытия рабочей страницы."
                        snapshot()
                    open_guided_page(page, url, prefs.navigation_timeout_s*1000,
                                     cancelled=guide.cancelled, on_wait=waiting_for_stand)
                else:
                    open_page(page, url, prefs.navigation_timeout_s * 1000)

            def record_entry():
                add({"action":"goto", "title":"Открыть страницу", "value":start_url, "wait_for_content":bool(guide)})
                if guide:
                    guide.can_reopen = False

            try:
                if not setup_failure and (not setup or open_after_setup):
                    if guide:
                        guide.can_reopen = True
                    open_entry()
                    record_entry()
            except (ValueError, BrowserError) as exc:
                message = (str(exc) if isinstance(exc, ValueError) else
                           f"Страница не загрузилась за {prefs.navigation_timeout_s} с." if isinstance(exc, BrowserTimeout)
                           else "Не удалось открыть стенд. Проверьте адрес и доступность страницы.")
                if guide:
                    interrupt(message, "navigation", exc)
                else:
                    error = message
            snapshot()
            (folder / "ready").touch()
            if not guide and headless and os.environ.get("QA_CAPTURE_TEST_ACTIONS") == "1" and not error:
                page.get_by_role("button", name="Включить проверку").click()
                (folder / "test-captured").touch()
            while connected and not page.is_closed() and not (folder / "stop").exists() and not error:
                try:
                    try:
                        page.wait_for_timeout(120)
                    except BrowserError as exc:
                        if not guide or not connected or page.is_closed():
                            break
                        if guide.state["phase"] not in {"interrupted", "done"}:
                            interrupt("Вкладка перестала отвечать. Проверьте её в браузере.", "guide_step", exc)
                        # A crashed renderer can reject every page call immediately. Pump the
                        # browser connection independently so Stop and recovery remain usable.
                        with suppress(BrowserTimeout):
                            context.wait_for_event("close", timeout=120)
                    if guide:
                        read_selection()
                        service_browser_command(folder, page, select_tool, options, guide, fill_variable=fill_variable)
                    if (guide and guide.state["phase"] not in {"interrupted", "done"} and not inspector["paused"]
                            and not (folder / "stop").exists()):
                        old = guide.state.copy()
                        try:
                            if requested_recovery:
                                mode, requested_recovery = requested_recovery, None
                                if mode == "reopen_guided":
                                    open_entry()
                                guide.check_stand()
                                responses.check(page, require_loaded=True)
                                if guide.can_reopen:
                                    record_entry()
                            guide.tick()
                            page = guide.page
                            phase = guide.state["phase"]
                            if old["phase"] != phase and phase in {"planning_failed", "waiting_failed"}:
                                worker_event("recoverable_error", "model" if phase == "planning_failed" else "navigation")
                        except Exception as exc:
                            message = (str(exc) if type(exc) in (ValueError, StaleObservation, StandHttpError) else
                                       "Не удалось выполнить шаг. Проверьте страницу стенда.")
                            interrupt(message, "guide_step", exc)
                        dirty |= old != guide.state
                        if guide.state["phase"] == "stopped":
                            close_reason = "user_finish"
                            break
                    if dirty:
                        snapshot()
                    if not guide:
                        service_browser_command(folder, page, select_tool, options,
                                                fill_variable=fill_variable, protected_inputs=setup_inputs)
                except BrowserError as exc:
                    if not guide or not connected or page.is_closed():
                        break
                    if guide.state["phase"] not in {"interrupted", "done"}:
                        interrupt("Страница изменилась. Проверьте вкладку стенда.", "guide_step", exc)
                    with suppress(BrowserTimeout):
                        context.wait_for_event("close", timeout=120)
            if (folder / "stop").exists():
                with suppress(OSError):
                    if (folder / "stop").read_bytes() == b"app_shutdown":
                        close_reason = "app_shutdown"
            elif not connected or page.is_closed():
                close_reason = "browser_disconnect" if not connected else "page_closed"
                if guide and guide.state["phase"] not in {"done","stopped"}:
                    guide.stop("Связь с браузером прервана." if not connected else "Вкладка стенда закрыта.")
            worker_event("browser_closed", close_reason)
            close_reported = True
            if connected:
                browser.close()
    except BrowserError as exc:
        worker_event("fatal_error", "browser_launch" if display is None else "worker", exc)
        if browser and not close_reported:
            worker_event("browser_closed", "unexpected")
        if not steps and not error:
            error = f"Не удалось открыть {BROWSERS.get(channel, channel)}. Проверьте установку или выберите другой браузер в настройках."
    except Exception:
        if browser and not close_reported:
            worker_event("browser_closed", "unexpected")
        raise  # The worker's exception hook records safe traceback coordinates.
    if guide and guide.state["phase"] not in {"done","stopped"}:
        reason = "Запись остановлена до завершения кейса."
        if guide.state["phase"] == "interrupted":
            reason += " " + guide.state["text"]
        guide.stop(reason)
    if steps:
        Scenario(name="Новый UI-тест", url=start_url, steps=steps)
    snapshot()
    if dirty:
        snapshot()


if __name__ == "__main__":
    install_worker_diagnostics()
    worker_event("started", "worker")
    folder = Path(sys.argv[1])
    channel, before = (sys.argv[3:] + ["", ""])[:2]
    setup_path = folder / "setup.json"
    options = json.loads(setup_path.read_text(encoding="utf-8")) if setup_path.exists() and len(sys.argv) <= 4 else {}
    if options.pop("guided", False):
        options["guided_case"] = sys.stdin.buffer.read().decode("utf-8")
    capture(folder, sys.argv[2], channel, before or None, **options)
    worker_event("finished", "worker")
