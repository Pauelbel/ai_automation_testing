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

from .schema import AllureTemplate, Step, origin
from .browsers import launch_browser
from .passwords import PasswordError, unseal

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


def allowed_origins(url, login_origin=None):
    allowed = {origin(url)}
    if login_origin:
        allowed.add(origin(login_origin))
    return allowed


def select_page(browser, url, video_dir=None, *, login_origin=None, recording=False):
    allowed = allowed_origins(url, login_origin)
    media = {"record_video_dir": video_dir} if video_dir is not None else {}
    context = browser.new_context(accept_downloads=False, service_workers="block", no_viewport=recording, **media)

    def restrict(route):
        req = route.request
        if req.is_navigation_request():
            try:
                allowed_url = origin(req.url) in allowed
            except ValueError:
                allowed_url = False
            if not allowed_url:
                route.abort()
                return
        route.continue_()

    context.route("**/*", restrict)
    page = context.new_page()
    # Playwright routing sees only the first request in an HTTP redirect chain.
    # Close a foreign document before a waiting locator can act on it.
    def check_document(frame):
        if frame != page.main_frame:
            return
        try:
            if origin(frame.url) in allowed:
                return
        except ValueError:
            pass
        if not page.is_closed():
            try:
                page.close()
            except BrowserError:
                pass

    page.on("framenavigated", check_document)
    page.set_default_timeout(5_000)
    return context, page


def launch(playwright, channel, headed=False):
    return launch_browser(playwright, channel, headless=not headed)


def assert_host(case, before, phase="Предусловие"):
    if before and origin(before.url) != origin(case.url):
        raise ValueError(f"{phase} «{before.name}» должно работать на том же стенде.")


class LoginError(RuntimeError):
    pass


def apply_step(page, step, *, project_dir=None, stand=None):
    if step.action == "goto":
        page.goto(step.value, wait_until="domcontentloaded")
        return
    locator = locate(page, step.locator)
    if step.action == "visible":
        expect(locator).to_be_visible(timeout=5000)
    elif step.action == "has_text":
        expect(locator).to_have_text(step.value, timeout=5000)
    elif step.action == "has_value":
        expect(locator).to_have_value(step.value, timeout=5000)
    elif step.action in {"is_checked", "is_unchecked"}:
        expect(locator).to_be_checked(checked=step.action=="is_checked", timeout=5000)
    elif step.action == "fill":
        if step.password_token:
            if project_dir is None or not stand:
                raise LoginError("Откройте сценарий в проекте, где записан вход.")
            field = locator.element_handle()
            if not field:
                raise LoginError("Не найдено поле пароля.")
            # Bind decryption to the actual element's document, even after redirects.
            form = field.evaluate("node => node.ownerDocument.location.origin")
            field.fill(unseal(step.password_token, project_dir, stand, form))
            return
        value = os.getenv(step.secret) if step.secret else step.value
        if value is None:
            raise RuntimeError(f"Переменная {step.secret} не задана.")
        if step.input_origin:
            # Never retarget a recorded login field to another document during a redirect.
            field = locator.element_handle()
            if not field or field.evaluate("node => node.ownerDocument.location.origin") != step.input_origin:
                raise LoginError("Адрес страницы входа изменился. Проверьте доверенный адрес и перезапишите вход.")
            field.fill(value)
        else:
            locator.fill(value)
    elif step.action == "click":
        locator.click()
    elif step.action == "press":
        locator.press(step.value)
    elif step.action == "check":
        locator.check()
    elif step.action == "uncheck":
        locator.uncheck()
    elif step.action == "select_option":
        locator.select_option(step.value)


def step_error(exc, step):
    if isinstance(exc, (LoginError, PasswordError)):
        return str(exc)
    if isinstance(exc, AssertionError):
        return "Проверка не прошла: условие не выполнено или локатор не определяет один элемент."
    if step and step.secret and not os.getenv(step.secret):
        if step.secret == "QA_PASSWORD":
            return "Старая запись не содержит пароль. Запишите авторизацию заново и выберите её в предусловиях."
        return f"Переменная {step.secret} не задана."
    if isinstance(exc, BrowserError):
        message = str(exc)
        if "strict mode violation" in message:
            return "Локатор нашёл несколько элементов. Уточните его."
        if "Timeout" in message or "timeout" in message:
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
    if not step.locator or step.secret or step.password_token:
        return []
    params = [{"name":"Локатор", "value":locator_description(step.locator)}]
    if step.action == "has_text":
        params.append({"name":"Ожидалось", "value":step.value})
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


def sequence(page, case, records, initialize=False, *, as_precondition=False, cancelled=None, project_dir=None):
    if initialize and case.steps[0].action != "goto":
        navigation = Step(action="goto", title="Открыть страницу стенда", value=case.url)
        try:
            row = {"name":navigation.title,"stage":"finished","start":now()}
            records.append(row)
            apply_step(page, navigation)
            row["status"] = "passed"
        except BrowserError as exc:
            message = step_error(exc, navigation)
            row.update(status="failed",statusDetails={"message":message})
            return None, message
        finally:
            row["stop"] = now()
    for index, step in enumerate(case.steps):
        if cancelled and cancelled():
            return None
        row = {"name": step.title, "start": now(), "stage": "finished"}
        records.append(row)
        try:
            apply_step(page, step, project_dir=project_dir, stand=case.url)
            if as_precondition and index == len(case.steps)-1:
                stand = origin(case.url)
                try:
                    if page.is_closed():
                        raise LoginError("Браузер закрыт. Проверьте доверенный адрес входа.")
                    if origin(page.url) != stand:
                        page.wait_for_url(lambda target: origin(target) == stand,
                                          wait_until="domcontentloaded", timeout=15000)
                except (BrowserError, ValueError):
                    raise LoginError("После входа браузер не вернулся на стенд. Проверьте данные и шаги входа.") from None
        except (BrowserError, AssertionError, RuntimeError) as exc:
            row.update(status="failed", statusDetails={"message":step_error(exc, step)})
            row["parameters"] = failure_parameters(page, step)
            return step, row["statusDetails"]["message"]
        finally:
            row["stop"] = now()
        row["status"] = "passed"
    return None


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def execute(run_dir, selection, channel, headed, *, screenshot_on_failure=True, video_on_failure=False,
            stand_url=None, login_origin=None, project_dir=None):
    results = run_dir / "allure-results"
    results.mkdir(parents=True)
    records = []
    scratch = tempfile.TemporaryDirectory(prefix='qa-video-') if video_on_failure else nullcontext(None)
    with scratch as video_dir, sync_playwright() as pw:
        browser = launch(pw, channel, headed)
        try:
            for item in selection:
                key, case, before, *tail = item
                after = tail[0] if tail else None
                before_rows, after_rows, steps, attachments = [], [], [], []
                uid = uuid4().hex
                result = {"uuid": uid, "historyId": key, "testCaseId": key,
                          "name": case.name, "fullName": f"ai_automation_testing.{key}",
                          "stage": "finished", "start": now(), "steps": steps, "attachments": attachments,
                          "labels": [{"name": "suite", "value": "UI-автотесты"}] +
                                    [{"name":"tag", "value":tag} for tag in case.tags]}
                login = login_origin if stand_url and origin(stand_url)==origin(case.url) else None
                context, page = select_page(browser, case.url, video_dir, login_origin=login)
                video = page.video if video_dir else None
                failure = None
                screenshots = []
                failed_phase = "test"
                try:
                    if before:
                        failed_phase = "precondition"
                        fixture = {"name": f"Предусловие: {before.name}", "stage": "finished",
                                   "start": now(), "steps": []}
                        before_rows.append(fixture)
                        failure = sequence(page, before, fixture["steps"], initialize=True, as_precondition=True,
                                           project_dir=project_dir)
                        fixture.update(stop=now(), status="failed" if failure else "passed")
                    if not failure:
                        failed_phase = "test"
                        failure = sequence(page, case, steps, initialize=not before or page.url == "about:blank",
                                           project_dir=project_dir)
                except (BrowserError, AssertionError, RuntimeError) as exc:
                    failure = (None, step_error(exc, None))
                finally:
                    def failure_screenshot(rows):
                        if not screenshot_on_failure:
                            return
                        filename = uuid4().hex + "-attachment.png"
                        try:
                            page.screenshot(path=str(results / filename), timeout=2000)
                            target = rows[-1].setdefault("attachments", []) if rows and rows[-1]["status"]=="failed" else attachments
                            target.append({"name":"Скриншот падения","type":"image/png","source":filename})
                            screenshots.append(filename)
                        except BrowserError:
                            pass
                    try:
                        if failure:
                            failure_screenshot(before_rows[-1]["steps"] if failed_phase=="precondition" else steps)
                        if after:
                            fixture = {"name":f"Постусловие: {after.name}", "stage":"finished",
                                       "start":now(), "steps":[]}
                            after_rows.append(fixture)
                            failed_after = sequence(page, after, fixture["steps"], initialize=page.url == "about:blank",
                                                    project_dir=project_dir)
                            fixture.update(stop=now(), status="failed" if failed_after else "passed")
                            if failed_after:
                                failure_screenshot(fixture["steps"])
                                if not failure:
                                    failed_phase = "postcondition"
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
                result.update(stop=now(), status="failed" if failure else "passed")
                summary = {"case_id": key, "name": case.name, "status": result["status"],
                           "steps": steps, "preconditions": before_rows, "postconditions":after_rows, "tags":case.tags}
                if failure:
                    step, description = failure
                    result["statusDetails"] = {"message": description}
                    summary["error"] = description
                    if step and step.locator:
                        source = before if failed_phase == "precondition" else after if failed_phase == "postcondition" else case
                        step_index = next(i for i, current in enumerate(source.steps) if current is step)
                        summary["repair"] = {"phase":failed_phase, "title":step.title, "step_index":step_index,
                                             "case_id":case.precondition if failed_phase == "precondition" else case.postcondition if failed_phase == "postcondition" else key,
                                             "url":source.url, "locator":step.locator.model_dump()}
                if screenshots:
                    summary["screenshot"] = screenshots[0]
                for attachment in attachments:
                    field = {"image/png":"screenshot","video/webm":"video"}[attachment["type"]]
                    summary[field] = attachment["source"]
                if media_error:
                    summary["media_error"] = media_error
                records.append(summary)
                write_json(results / (uid + "-result.json"), result)
                if before_rows or after_rows:
                    before_id = uuid4().hex
                    write_json(results / (before_id + "-container.json"),
                               {"uuid":before_id, "children":[uid], "befores":before_rows, "afters":after_rows})
        finally:
            browser.close()
    return records


def verify_locator(url, locator, channel, *, login_origin=None):
    with sync_playwright() as pw:
        browser = launch(pw, channel)
        try:
            context, page = select_page(browser, url, login_origin=login_origin)
            try:
                page.goto(url, wait_until="domcontentloaded")
                candidate = locate(page, locator)
                try:
                    candidate.first.wait_for(state="visible", timeout=3000)
                except BrowserTimeout:
                    pass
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
    candidates.append(tools / "allure" / "node_modules" / "allure" / "cli.js")
    if roaming := os.getenv("APPDATA"):
        candidates.append(Path(roaming) / "npm" / "node_modules" / "allure" / "cli.js")
    found = next((path for path in candidates if path.is_file()), None)
    if not node or not found:
        raise RuntimeError("Для HTML нужен Allure 3 и Node.js. Укажите QA_ALLURE_JS и при необходимости QA_NODE.")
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
