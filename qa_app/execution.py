from contextlib import nullcontext
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, expect, sync_playwright

from .schema import AllureTemplate, Step, WaitSettings, origin
from .browsers import launch_browser
from .link_visit import LinkVisit, LinkVisitError, display_url
from .passwords import PasswordError, unseal
from .tab_navigation import TabNavigation
from .page_activity import (DocumentResponses, StandHttpError, click_and_wait_for_content,
                            open_guided_page, open_page, wait_for_single)

OPS = {"text":"get_by_text", "label":"get_by_label", "placeholder":"get_by_placeholder",
       "test_id":"get_by_test_id", "title":"get_by_title", "alt":"get_by_alt_text"}


def now():
    return time.time_ns() // 1_000_000


def locate(page, locator):
    base = locate(page, locator.within) if locator.within else page
    by, value = locator.by, locator.value
    if by == "css":
        found = base.locator(value)
    elif by == "role":
        found = base.get_by_role(value, name=locator.name, exact=locator.exact)
    else:
        method = getattr(base, OPS[by])
        found = method(value) if by == "test_id" else method(value, exact=locator.exact)
    if locator.has:
        found = found.filter(has=locate(page, locator.has))
    if locator.has_text:
        found = found.filter(has_text=locator.has_text)
    return found


def wait_for_target(target, timeout_s, cancelled=None, *, replay=False):
    """Live inspection shows duplicates immediately. Replays may still be transitioning."""
    if not timeout_s:
        return
    if replay:
        timeout_s = wait_for_single(target, timeout_s * 1000, cancelled=cancelled, required=False) / 1000
    elif target.count() > 1:
        return
    deadline = time.monotonic() + timeout_s
    while (remaining := deadline - time.monotonic()) > 0:
        if cancelled and cancelled():
            raise ValueError("Запись остановлена.")
        try:
            target.first.wait_for(state="visible", timeout=max(1, min(remaining, .4) * 1000 if cancelled else remaining * 1000))
            return
        except BrowserTimeout:
            if not cancelled:
                return


def select_page(browser, video_dir=None, *, recording=False, waits, display=None):
    media = {"record_video_dir": video_dir} if video_dir is not None else {}
    geometry = (dict(viewport=display.viewport.model_dump(), screen=display.screen.model_dump(),
                     device_scale_factor=display.device_scale_factor) if display else dict(no_viewport=recording))
    context = browser.new_context(accept_downloads=False, service_workers="block", **geometry, **media)

    page = context.new_page()
    if display and display.browser != "firefox":
        # Chromium sizes the outer window again when applying viewport emulation.
        session = context.new_cdp_session(page)
        try:
            target = session.send("Browser.getWindowForTarget")
            bounds = target["bounds"]
            width, height = page.evaluate("() => [outerWidth, outerHeight]")
            if bounds["windowState"] == "normal" and (width, height) != (display.window.width, display.window.height):
                session.send("Browser.setWindowBounds", {
                    "windowId": target["windowId"],
                    "bounds": {"width": max(1, bounds["width"] + display.window.width - width),
                               "height": max(1, bounds["height"] + display.window.height - height)}
                })
        finally:
            session.detach()
    page.set_default_timeout(waits.action_timeout_s * 1000)
    page.set_default_navigation_timeout(waits.navigation_timeout_s * 1000)
    return context, page


class LoginError(RuntimeError):
    pass


def click_and_observe(page, locator, timeout_ms=30_000, *, click_timeout_ms=None):
    visit = LinkVisit(page, timeout_ms)
    try:
        locator.click(no_wait_after=True, timeout=click_timeout_ms)
        return visit.finish()
    finally:
        visit.close()


def expect_nonempty_text(locator, *, timeout_ms=None):
    expect(locator.filter(visible=True)).to_have_text(re.compile(r"\S"), use_inner_text=True, timeout=timeout_ms)


def apply_step(page, step, *, project_dir=None, stand=None, timeout_ms=None, bound_element=None, on_fill=None):
    if step.action == "has_url":
        expect(page).to_have_url(step.value, timeout=timeout_ms)
        return
    if step.action == "goto":
        open_page(page, step.value, timeout_ms)
        return
    if step.action == "link_destination":
        raise LinkVisitError("Проверка адреса требует результата предыдущего клика.")
    # A guided write is bound to the physical node that the user approved.
    locator = bound_element if bound_element is not None else locate(page, step.locator)
    if step.action == "visible":
        expect(locator).to_be_visible(timeout=timeout_ms)
    elif step.action == "has_text":
        expect(locator).to_have_text(step.value, timeout=timeout_ms)
    elif step.action == "nonempty_text":
        expect_nonempty_text(locator, timeout_ms=timeout_ms)
    elif step.action == "has_value":
        expect(locator).to_have_value(step.value, timeout=timeout_ms)
    elif step.action in {"is_checked", "is_unchecked"}:
        expect(locator).to_be_checked(checked=step.action=="is_checked", timeout=timeout_ms)
    elif step.action == "fill":
        # Looking up the original document and filling its field share one time budget.
        deadline = time.monotonic() + timeout_ms / 1000 if timeout_ms else None

        def remaining():
            return max(1, (deadline - time.monotonic()) * 1000) if deadline else None

        if step.password_token:
            if project_dir is None or not stand:
                raise LoginError("Откройте сценарий в проекте, где записан вход.")
            field = bound_element or locator.element_handle(timeout=timeout_ms)
            if not field:
                raise LoginError("Не найдено поле пароля.")
            # Bind decryption to the actual element's document, even after redirects.
            form = field.evaluate("node => node.ownerDocument.location.origin")
            value = unseal(step.password_token, project_dir, stand, form)
            field.fill(value, timeout=remaining())
            if on_fill and value:
                on_fill(value)
            return
        value = os.getenv(step.secret) if step.secret else step.value
        if value is None:
            raise RuntimeError(f"Переменная {step.secret} не задана.")
        if step.input_origin or (step.secret and stand):
            # Never retarget a recorded login field to another document during a redirect.
            field = bound_element or locator.element_handle(timeout=timeout_ms)
            if not field or origin(field.evaluate("node => node.ownerDocument.location.origin")) != origin(step.input_origin or stand):
                raise LoginError("Адрес страницы входа изменился. Запишите вход заново.")
            field.fill(value, timeout=remaining())
        else:
            locator.fill(value, timeout=timeout_ms)
        if on_fill and value:
            on_fill(value)
    elif step.action == "click":
        locator.click(timeout=timeout_ms)
    elif step.action == "press":
        locator.press(step.value, timeout=timeout_ms)
    elif step.action == "check":
        locator.check(timeout=timeout_ms)
    elif step.action == "uncheck":
        locator.uncheck(timeout=timeout_ms)
    elif step.action == "select_option":
        locator.select_option(step.value, timeout=timeout_ms)


def step_error(exc, step, timeout_s=None):
    if isinstance(exc, (LoginError, PasswordError, LinkVisitError, StandHttpError)):
        return str(exc)
    if isinstance(exc, AssertionError):
        limit = f" Лимит ожидания — {timeout_s} с." if timeout_s else ""
        if step and step.action == "has_url":
            return "Адрес открытой страницы отличается от ожидаемого." + limit
        if step and step.action == "nonempty_text":
            return "Не найден единственный видимый элемент с непустым текстом." + limit
        return "Проверка не прошла. Условие не выполнено или локатор не определяет один элемент." + limit
    if step and step.secret and not os.getenv(step.secret):
        if step.secret == "QA_PASSWORD":
            return "Старая запись не содержит пароль. Запишите авторизацию заново и выберите её в предусловиях."
        return f"Переменная {step.secret} не задана."
    if isinstance(exc, BrowserError):
        message = str(exc)
        if "strict mode violation" in message:
            return "Локатор нашёл несколько элементов. Уточните его."
        if "Timeout" in message or "timeout" in message:
            if timeout_s:
                return (f"Время ожидания шага истекло ({timeout_s} с). Проверьте страницу и локатор. "
                        "Изменить лимит можно в разделе «Настройки → Браузеры → Ожидания».")
            return "Истекло время ожидания. Проверьте локатор и состояние страницы."
        if "net::ERR_BLOCKED" in message or "net::ERR_FAILED" in message:
            return "Не удалось открыть страницу. Проверьте адрес и перенаправления на другой домен."
        return "Playwright не выполнил действие. Проверьте локатор, страницу и доступность браузера."
    return "Не удалось выполнить сценарий."


def locator_description(locator):
    root = locator_description(locator.within) if locator.within else "page"
    value = json.dumps(locator.value, ensure_ascii=False)
    if locator.by == "css":
        expression = f"{root}.locator({value})"
    elif locator.by == "test_id":
        expression = f"{root}.get_by_test_id({value})"
    else:
        method = "get_by_role" if locator.by == "role" else OPS[locator.by]
        name = f", name={json.dumps(locator.name, ensure_ascii=False)}" if locator.by=="role" and locator.name else ""
        expression = f"{root}.{method}({value}{name}, exact={locator.exact})"
    if locator.has:
        expression += f".filter(has={locator_description(locator.has)})"
    if locator.has_text:
        expression += f".filter(has_text={json.dumps(locator.has_text, ensure_ascii=False)})"
    return expression


def failure_parameters(page, step):
    if step.action == "has_url":
        return [{"name":"Ожидалось", "value":step.value},
                {"name":"Фактически", "value":display_url(page.url)}]
    if not step.locator or step.secret or step.password_token:
        return []
    params = [{"name":"Локатор", "value":locator_description(step.locator)}]
    if step.action in {"has_text", "link_destination"}:
        params.append({"name":"Ожидалось", "value":step.value})
    if step.action == "link_destination":
        return params
    try:
        target = locate(page, step.locator)
        count = target.count()
        if count != 1:
            params.append({"name":"Совпадений", "value":str(count)})
        elif step.action == "has_text":
            # Never inspect input values or the contents of editable controls.
            text = target.evaluate("""node => {
                if (node.isContentEditable || node.matches('input,textarea,select,[type=password]') ||
                    node.querySelector('input,textarea,select,[contenteditable]')) return null;
                return (node.innerText ?? node.textContent ?? '').trim().slice(0, 1001);
            }""", timeout=600)
            if text is not None:
                value = text[:1000] + "…" if len(text)>1000 else text or "Пустой текст"
                params.append({"name":"Фактически", "value":value})
        elif step.action=="visible":
            params.append({"name":"Фактически", "value":"Элемент виден" if target.is_visible() else "Элемент скрыт"})
    except BrowserError:
        pass  # Page may already be closed. Preserve the original failure.
    return params


def sequence(page, case, records, initialize=False, *, cancelled=None, project_dir=None, waits, precondition=False,
             on_fill=None, on_active_page=None, known_pages=(), documents=None):
    documents = documents or DocumentResponses(page.context, page)
    navigation_s = waits.precondition_timeout_s if precondition else waits.navigation_timeout_s
    opens_page = bool(case.steps and case.steps[0].action == "goto")
    if initialize and not opens_page:
        navigation = Step(action="goto", title="Открыть страницу стенда", value=case.url)
        try:
            row = {"name":navigation.title,"stage":"finished","start":now()}
            records.append(row)
            apply_step(page, navigation, timeout_ms=navigation_s * 1000)
            row["status"] = "passed"
        except (BrowserError, StandHttpError) as exc:
            message = step_error(exc, navigation, navigation_s)
            row.update(status="failed",statusDetails={"message":message})
            return None, message
        finally:
            row["stop"] = now()
    destination = None
    tabs = None
    replay_stand = case.url if opens_page else page.url
    for index, step in enumerate(case.steps):
        if cancelled and cancelled():
            return None
        if precondition:
            timeout_s = waits.precondition_timeout_s
        elif step.action == "goto":
            timeout_s = waits.navigation_timeout_s
        elif step.action in {"visible","has_text","nonempty_text","has_value","is_checked","is_unchecked","has_url"}:
            timeout_s = waits.assertion_timeout_s
        else:
            timeout_s = waits.action_timeout_s
        row = {"name": step.title, "start": now(), "stage": "finished"}
        records.append(row)
        try:
            if tabs and step.action != "switch_to_popup":
                tabs.check(page)
            timeout_ms = timeout_s * 1000
            if step.locator and step.action != "link_destination":
                target = locate(page, step.locator)
                if step.action == "nonempty_text":
                    target = target.filter(visible=True)
                timeout_ms = wait_for_single(target, timeout_ms, cancelled=cancelled)
            if step.action == "click" and index + 1 < len(case.steps) and case.steps[index+1].action == "switch_to_popup":
                tabs = tabs or TabNavigation(page, replay_stand, known=known_pages, on_active_page=on_active_page)
                tabs.click(page, target, navigation_s*1000, timeout_ms, cancelled)
            elif step.action == "switch_to_popup":
                page = tabs.enter(page, navigation_s*1000, cancelled)
            elif step.action == "return_to_opener":
                page = tabs.back(page, navigation_s*1000, cancelled=cancelled)
            elif step.action == "link_destination":
                destination.check(step.value)
            elif (step.action == "click" and index + 1 < len(case.steps)
                  and case.steps[index+1].action == "link_destination"):
                destination = click_and_observe(page, target, timeout_ms=navigation_s*1000, click_timeout_ms=timeout_ms)
            elif step.action == "goto" and step.wait_for_content:
                open_guided_page(page, step.value, timeout_s*1000, cancelled=cancelled)
            elif step.wait_for_content:
                click_and_wait_for_content(page, target, navigation_s*1000,
                                           click_timeout_ms=timeout_ms, cancelled=cancelled)
            else:
                apply_step(page, step, project_dir=project_dir, stand=case.url, timeout_ms=timeout_ms,
                           on_fill=on_fill)
            documents.check(page)
        except (BrowserError, AssertionError, RuntimeError, ValueError) as exc:
            message = str(exc) if type(exc) is ValueError else step_error(exc, step, timeout_s)
            row.update(status="failed", statusDetails={"message":message})
            row["parameters"] = failure_parameters(page, step)
            return step, row["statusDetails"]["message"]
        finally:
            row["stop"] = now()
        row["status"] = "passed"
    return None


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def write_case_result(results, summary, start, attachments=()):
    """Keep Allure and the in-app summary consistent, including launch failures."""
    uid = uuid4().hex
    key = summary["case_id"]
    result = {"uuid":uid, "historyId":key, "testCaseId":key, "name":summary["name"],
              "fullName":f"ai_automation_testing.{key}", "status":summary["status"],
              "stage":"finished", "start":start, "stop":start + summary["duration_ms"],
              "steps":summary["steps"], "attachments":attachments,
              "labels":[{"name":"suite", "value":"UI-автотесты"}] +
                       [{"name":"tag", "value":tag} for tag in summary["tags"]]}
    if summary.get("error"):
        result["statusDetails"] = {"message":summary["error"]}
    if summary["preconditions"] or summary["postconditions"]:
        container = uuid4().hex
        write_json(results / (container + "-container.json"),
                   {"uuid":container, "children":[uid], "befores":summary["preconditions"],
                    "afters":summary["postconditions"]})
    # Publish a status only after its fixture data has been written successfully.
    write_json(results / (uid + "-result.json"), result)


def run_fixture(page, condition, records, *, before, initialize, project_dir, waits, on_active_page=None, known_pages=(),
                documents=None):
    label = "Предусловие" if before else "Постусловие"
    fixture = {"name": f"{label}: {condition.name}", "stage": "finished", "start": now(), "steps": []}
    records.append(fixture)
    try:
        failure = sequence(page, condition, fixture["steps"], initialize=initialize,
                           project_dir=project_dir, waits=waits, precondition=before,
                           on_active_page=on_active_page, known_pages=known_pages, documents=documents)
    except (BrowserError, AssertionError, RuntimeError) as exc:
        failure = (None, step_error(exc, None))
    fixture.update(stop=now(), status="failed" if failure else "passed")
    if failure:
        fixture["statusDetails"] = {"message": failure[1]}
    return failure


def case_browser(case, channel, headed, waits):
    display = case.recording_display
    engine = display.browser if display else channel
    headless = display.headless if display else getattr(waits, "headless", True)
    return engine, headless if headed is None else not headed


def execute(run_dir, selection, channel, headed, *, screenshot_on_failure=True, video_on_failure=False,
            project_dir=None, waits=None, on_case_start=None, on_case_finish=None):
    waits = waits or WaitSettings()
    results = run_dir / "allure-results"
    results.mkdir(parents=True)
    records = []
    scratch = tempfile.TemporaryDirectory(prefix='qa-video-') if video_on_failure else nullcontext(None)
    with scratch as video_dir, sync_playwright() as pw:
        browser = None
        launch_settings = None
        try:
            for item in selection:
                key, case, before, *tail = item
                if on_case_start:
                    on_case_start(key)
                display = case.recording_display
                engine, headless = case_browser(case, channel, headed, waits)
                window = display.window if display else None
                if launch_settings != (engine, headless, window):
                    if browser:
                        browser.close()
                    browser = launch_browser(pw, engine, headless=headless, timeout_s=waits.launch_timeout_s, window=window)
                    launch_settings = (engine, headless, window)
                after = tail[0] if tail else None
                # Direct callers can still pass a single scenario per phase.
                before = before if isinstance(before, (tuple, list)) else ([before] if before else [])
                after = after if isinstance(after, (tuple, list)) else ([after] if after else [])
                before_rows, after_rows, steps, attachments = [], [], [], []
                start = now()
                context, page = select_page(browser, video_dir, waits=waits, display=display)
                documents = DocumentResponses(context, page)
                visited_pages = {page}
                def activate(new_page):
                    nonlocal page
                    page = new_page
                    visited_pages.add(page)
                video = page.video if video_dir else None
                failure = None
                screenshots = []
                failed_phase = "test"
                try:
                    for index, condition in enumerate(before):
                        failed_phase = "precondition"
                        failure = run_fixture(page, condition, before_rows, before=True, initialize=index == 0,
                                              project_dir=project_dir, waits=waits, on_active_page=activate, known_pages=visited_pages,
                                              documents=documents)
                        if failure:
                            break
                    if not failure:
                        failed_phase = "test"
                        failure = sequence(page, case, steps, initialize=not before or page.url == "about:blank",
                                           project_dir=project_dir, waits=waits, on_active_page=activate, known_pages=visited_pages,
                                           documents=documents)
                except (BrowserError, AssertionError, RuntimeError) as exc:
                    failure = (None, step_error(exc, None))
                finally:
                    def failure_screenshot(rows):
                        if not screenshot_on_failure:
                            return
                        filename = uuid4().hex + "-attachment.png"
                        try:
                            page.screenshot(path=str(results / filename), timeout=2000)
                            target = rows[-1].setdefault("attachments", []) if rows and rows[-1].get("status")=="failed" else attachments
                            target.append({"name":"Скриншот падения","type":"image/png","source":filename})
                            screenshots.append(filename)
                        except BrowserError:
                            pass
                    try:
                        if failure:
                            video = page.video if video_dir else None
                            failure_screenshot(before_rows[-1]["steps"] if failed_phase=="precondition" else steps)
                        for condition in after:
                            failed_after = run_fixture(page, condition, after_rows, before=False,
                                                       initialize=page.url == "about:blank", project_dir=project_dir, waits=waits,
                                                       on_active_page=activate, known_pages=visited_pages, documents=documents)
                            if failed_after:
                                failure_screenshot(after_rows[-1]["steps"])
                                if not failure:
                                    video = page.video if video_dir else None
                                    failure = failed_after
                    finally:
                        context.close()
                media_error = None
                if video:
                    try:
                        if failure:
                            filename = uuid4().hex + "-attachment.webm"
                            video.save_as(str(results / filename))
                            attachments.append({"name":"Видео падения","type":"video/webm","source":filename})
                        video.delete()
                    except (BrowserError, OSError):
                        media_error = "Не удалось сохранить или очистить временное видео."
                summary = {"case_id": key, "name": case.name, "status":"failed" if failure else "passed",
                           "duration_ms": max(0, now() - start),
                           "steps": steps, "preconditions": before_rows, "postconditions":after_rows, "tags":case.tags}
                summary.update(browser=engine, headless=headless)
                if failure:
                    summary["error"] = failure[1]
                if screenshots:
                    summary["screenshot"] = screenshots[0]
                for attachment in attachments:
                    field = {"image/png":"screenshot","video/webm":"video"}[attachment["type"]]
                    summary[field] = attachment["source"]
                if media_error:
                    summary["media_error"] = media_error
                write_case_result(results, summary, start, attachments)
                records.append(summary)
                if on_case_finish:
                    on_case_finish(summary)
        finally:
            if browser:
                browser.close()
    return records


def verify_locator(url, locator, prefs):
    with sync_playwright() as pw:
        browser = launch_browser(pw, prefs.browser, headless=True, timeout_s=prefs.launch_timeout_s)
        try:
            context, page = select_page(browser, waits=prefs)
            try:
                response = page.goto(url, wait_until="domcontentloaded")
                if response is None or response.status >= 400:
                    return {"matches":None, "visible":False}
                candidate = locate(page, locator)
                wait_for_target(candidate, prefs.locator_timeout_s, replay=True)
                total = candidate.count()
                return {"matches":total, "visible":total == 1 and candidate.is_visible()}
            finally:
                context.close()
        finally:
            browser.close()


def find_allure():
    tools = Path(os.environ.get("LOCALAPPDATA", "")) / "MySimpleAI-DevTools"
    portable = tools / "node" / "node.exe"
    node = os.getenv("QA_NODE") or (str(portable) if portable.is_file() else shutil.which("node"))
    candidates = []
    if configured := os.getenv("QA_ALLURE_JS"):
        candidates.append(Path(configured))
    candidates.append(Path.home() / "qa-tools" / "node_modules" / "allure" / "cli.js")
    candidates.append(tools / "allure" / "node_modules" / "allure" / "cli.js")
    if roaming := os.getenv("APPDATA"):
        candidates.append(Path(roaming) / "npm" / "node_modules" / "allure" / "cli.js")
    found = next((path for path in candidates if path.is_file()), None)
    if not node and not found:
        raise RuntimeError("Не найдены Node.js и Allure 3. Установите их по инструкции в README и перезапустите приложение.")
    if not node:
        raise RuntimeError("Не найден Node.js. Установите его или укажите путь в QA_NODE и перезапустите приложение.")
    if not found:
        raise RuntimeError("Не найден Allure 3. Установите его в папку qa-tools по инструкции в README или укажите путь в QA_ALLURE_JS.")
    return node, found.resolve()


def render_report(run_dir, template: AllureTemplate = AllureTemplate.AWESOME):
    node, cli = find_allure()
    with tempfile.TemporaryDirectory(prefix="qa-allure-") as tmp:
        target = Path(tmp) / "report"
        language = [] if template == AllureTemplate.AWESOME else ["--report-language", "ru"]
        args = [node, str(cli), template.value, "--single-file", *language, "--report-name", "UI-автотесты",
                "--output", str(target), str((run_dir / "allure-results").resolve())]
        try:
            proc = subprocess.run(args, cwd=tmp, capture_output=True, timeout=90,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("Не удалось запустить Allure или истекло время сборки отчёта.") from None
        index = target / "index.html"
        if proc.returncode or not index.is_file():
            raise RuntimeError("Allure не смог собрать единый HTML. Результаты прогона сохранены.")
        html = index.read_text(encoding="utf-8")
        html = re.sub(
            r'<script async src="https://www\.googletagmanager\.com/gtag/js\?id=[A-Z0-9-]+"></script>'
            r'\s*<script>\s*window\.dataLayer\s*=.*?</script>', "", html, flags=re.DOTALL,
        )
        if "https://www.googletagmanager.com/gtag/js" in html:
            raise RuntimeError("В отчёте остался внешний скрипт. HTML не выдан.")
        html = html.replace('<link rel="icon" href="favicon.ico">', '', 1)
        if template == AllureTemplate.CLASSIC:
            # Classic leaves its content area blank without an initial hash route.
            entry = '<script>if (!location.hash) location.hash = "suites"</script>'
            html = html.replace("<head>", "<head>" + entry, 1)
        (run_dir / "report.html").write_text(html, encoding="utf-8")
