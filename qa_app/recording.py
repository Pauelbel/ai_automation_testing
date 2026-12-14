import ast
import json
import os
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
from pathlib import Path
from threading import Lock, RLock
from pydantic import ValidationError

from .schema import Locator, Scenario, Step, origin
from .passwords import seal
from .worker_diagnostics import flush_worker_logs, record_forced_shutdown, start_logged_worker

BY = {"get_by_role":"role", "get_by_text":"text", "get_by_label":"label",
      "get_by_placeholder":"placeholder", "get_by_test_id":"test_id",
      "get_by_title":"title", "get_by_alt_text":"alt", "locator":"css"}
ACTIONS = {"goto":"Открыть страницу", "click":"Нажать", "fill":"Заполнить поле",
           "press":"Нажать клавишу", "check":"Отметить", "uncheck":"Снять отметку",
           "select_option":"Выбрать вариант", "visible":"Проверить видимость",
           "has_text":"Проверить текст", "nonempty_text":"Проверить, что текст не пуст", "has_value":"Проверить значение",
           "is_checked":"Проверить, что отмечено", "is_unchecked":"Проверить, что не отмечено",
           "link_destination":"Проверить адрес перехода", "has_url":"Проверить адрес страницы",
           "switch_to_popup":"Перейти в новую вкладку", "return_to_opener":"Вернуться в исходную вкладку"}


def literal(node):
    if not isinstance(node, ast.Constant) or type(node.value) not in (str, bool):
        raise ValueError("Ожидалось простое значение.")
    return node.value


def simple_loc(node, depth=1):
    # Each of the five locator levels can carry both has and has_text filters.
    # Locator validates the actual nesting after we fold the filters into it.
    if depth > 15 or not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        raise ValueError("Локатор не распознан.")
    call = node.func
    root = isinstance(call.value, ast.Name) and call.value.id == "page"
    parent = None if root else simple_loc(call.value, depth + 1)
    if call.attr == "filter":
        if not parent or node.args or len(node.keywords) != 1:
            raise ValueError("Поддерживается один фильтр по тексту или элементу.")
        term = node.keywords[0]
        if term.arg in {"has", "has_text"} and getattr(parent, term.arg) is not None:
            raise ValueError("Повторный фильтр одного типа не поддерживается.")
        if term.arg == "has":
            return Locator.model_validate({**parent.model_dump(), "has":simple_loc(term.value, depth+1)})
        if term.arg == "has_text":
            return Locator.model_validate({**parent.model_dump(), "has_text":literal(term.value)})
        raise ValueError("Фильтр локатора не поддерживается.")
    if call.attr not in BY or len(node.args) != 1:
        raise ValueError("Действие содержит неподдерживаемый тип локатора.")
    kwargs = {item.arg:literal(item.value) for item in node.keywords}
    by = BY[call.attr]
    if (len(kwargs) != len(node.keywords) or set(kwargs) - {"name", "exact"}
            or (by in {"css", "test_id"} and kwargs)
            or ("exact" in kwargs and type(kwargs["exact"]) is not bool)):
        raise ValueError("Есть неподдерживаемые параметры локатора.")
    if by not in {"css", "test_id"}:
        # Playwright's Python APIs use substring matching when exact is omitted.
        kwargs.setdefault("exact", False)
    return Locator(by=by, value=literal(node.args[0]), within=parent, **kwargs)


def editable_body(module):
    """Only accept the preview's wrapper. Never evaluate user-supplied Python."""
    function = None
    for item in module.body:
        if isinstance(item, (ast.Import, ast.ImportFrom)) and ast.unparse(item) in {
            "import os", "from playwright.sync_api import expect", "from qa_app.execution import click_and_observe",
            "from qa_app.execution import expect_nonempty_text", "from qa_app.tab_navigation import TabNavigation",
            "from qa_app.page_activity import click_and_wait_for_content", "from qa_app.page_activity import open_guided_page"
        }:
            continue
        if (isinstance(item, ast.FunctionDef) and function is None and not item.decorator_list
                and not item.returns and not getattr(item, "type_params", None)
                and ast.unparse(item.args) == "page" and item.name == "test_recorded_scenario"):
            function = item
            continue
        raise ValueError(f"Строка {item.lineno}. Меняйте только шаги внутри функции теста.")
    if not function:
        raise ValueError("Строка 1. Нужна функция test_recorded_scenario(page).")
    return function


def parse_recording(source, url, name, *, project_dir=None, originals=None):
    if len(source) > 160_000:
        raise ValueError("Запись слишком большая. Разбейте действия на несколько тестов.")
    try:
        module = ast.parse(source)
    except SyntaxError as exc:
        if originals is not None:
            raise ValueError(f"Строка {exc.lineno or 1}. Проверьте синтаксис Python и отступы.") from None
        raise ValueError("Playwright не закончил записывать сценарий.") from None
    except RecursionError:
        raise ValueError("Слишком сложное выражение Python.") from None
    if originals is not None:
        function = editable_body(module)
    else:
        functions = [node for node in module.body if isinstance(node, ast.FunctionDef)]
        if len(functions) != 1:
            raise ValueError("Ожидается один сценарий Playwright.")
        function = functions[0]
    lines = source.split("\n")
    def step_title(line):
        above = lines[line.lineno-2].strip() if line.lineno > 1 else ""
        return above[1:].strip() if above.startswith("#") else ""

    steps = []
    tabs_initialized = False
    statements = iter(function.body)
    for line in statements:
        try:
            if isinstance(line, ast.Assign):
                command = ast.unparse(line)
                if command == "tabs = TabNavigation(page)" and not tabs_initialized:
                    tabs_initialized = True
                    continue
                if command == "page = tabs.back(page)" and tabs_initialized:
                    steps.append(Step(action="return_to_opener", title=step_title(line) or ACTIONS["return_to_opener"]))
                    continue
                # Recognize the exact two-statement link check generated by the preview.
                # Never run the helper or evaluate the supplied source while editing.
                call = line.value
                if (len(line.targets) != 1 or not isinstance(line.targets[0], ast.Name)
                        or line.targets[0].id != "destination" or not isinstance(call, ast.Call)
                        or not isinstance(call.func, ast.Name) or call.func.id != "click_and_observe"
                        or call.keywords or len(call.args) != 2
                        or not isinstance(call.args[0], ast.Name) or call.args[0].id != "page"):
                    raise ValueError("Ожидается destination = click_and_observe(page, локатор).")
                locator = simple_loc(call.args[1])
                assertion = next(statements, None)
                node = assertion.value if isinstance(assertion, ast.Expr) else None
                if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute)
                        or node.func.attr != "check" or not isinstance(node.func.value, ast.Name)
                        or node.func.value.id != "destination" or node.keywords or len(node.args) != 1):
                    raise ValueError("После клика нужна проверка destination.check с ожидаемым адресом.")
                steps.append(Step(action="click", title=step_title(line) or ACTIONS["click"], locator=locator))
                steps.append(Step(action="link_destination", title=step_title(assertion) or ACTIONS["link_destination"],
                                  locator=locator, value=literal(node.args[0])))
                continue
            if not isinstance(line, ast.Expr) or not isinstance(line.value, ast.Call):
                raise ValueError("Поддерживаются только действия и проверки на одной вкладке.")
            node = line.value
            if (isinstance(node.func, ast.Name) and node.func.id == "open_guided_page"
                    and len(node.args) == 2 and ast.unparse(node.args[0]) == "page" and not node.keywords):
                steps.append(Step(action="goto", title=step_title(line) or ACTIONS["goto"],
                                  value=literal(node.args[1]), wait_for_content=True))
                continue
            if (ast.unparse(node.func) in {"tabs.click", "click_and_wait_for_content"}
                    and len(node.args) == 2 and ast.unparse(node.args[0]) == "page" and not node.keywords):
                steps.append(Step(action="click", title=step_title(line) or ACTIONS["click"], locator=simple_loc(node.args[1]),
                                  wait_for_content=isinstance(node.func, ast.Name)))
                if isinstance(node.func, ast.Attribute):
                    switch = next(statements, None)
                    if not tabs_initialized or switch is None or ast.unparse(switch) != "page = tabs.enter(page)":
                        raise ValueError("После tabs.click нужен переход в открытую вкладку через tabs.enter(page).")
                    steps.append(Step(action="switch_to_popup", title=step_title(switch) or ACTIONS["switch_to_popup"]))
                continue
            if isinstance(node.func, ast.Name) and node.func.id == "expect_nonempty_text":
                if len(node.args) != 1 or node.keywords:
                    raise ValueError("Для проверки непустого текста укажите один локатор.")
                steps.append(Step(action="nonempty_text", title=step_title(line) or ACTIONS["nonempty_text"],
                                  locator=simple_loc(node.args[0])))
                continue
            if not isinstance(node.func, ast.Attribute):
                raise ValueError("Действие содержит неподдерживаемые параметры.")
            target, action = node.func.value, node.func.attr
            locator = None
            title = step_title(line)
            if action == "to_have_url" and isinstance(target, ast.Call) and ast.unparse(target) == "expect(page)":
                if len(node.args) != 1 or node.keywords:
                    raise ValueError("Для проверки адреса укажите один ожидаемый URL.")
                steps.append(Step(action="has_url", title=title or ACTIONS["has_url"], value=literal(node.args[0])))
                continue
            if isinstance(target, ast.Name) and target.id == "page" and action == "goto":
                if len(node.args) != 1 or (node.keywords and not (
                    len(node.keywords)==1 and node.keywords[0].arg=="wait_until"
                    and literal(node.keywords[0].value)=="domcontentloaded"
                )):
                    raise ValueError("Нужен адрес страницы.")
                value = literal(node.args[0])
                if not isinstance(value,str) or origin(value)!=origin(url):
                    raise ValueError("Проверьте адрес начального перехода.")
            else:
                if node.keywords:
                    raise ValueError("Параметры действия не поддерживаются.")
                if isinstance(target, ast.Call) and isinstance(target.func, ast.Name) and target.func.id == "expect":
                    if len(target.args) != 1 or target.keywords:
                        raise ValueError("Не удалось разобрать проверку.")
                    action = {"to_be_visible":"visible", "to_have_text":"has_text", "to_have_value":"has_value",
                              "to_be_checked":"is_checked", "not_to_be_checked":"is_unchecked"}.get(action)
                    target = target.args[0]
                elif action in {"visible","has_text","has_value","is_checked","is_unchecked"}:
                    raise ValueError("Для проверки используйте expect.")
                if action not in set(ACTIONS) - {"goto", "link_destination", "nonempty_text", "has_url", "switch_to_popup", "return_to_opener"}:
                    raise ValueError("Действие пока не поддерживается.")
                locator = simple_loc(target)
                n = 1 if action in {"fill", "press", "select_option", "has_text", "has_value"} else 0
                if len(node.args) != n:
                    raise ValueError("Действие содержит лишние или отсутствующие параметры.")
                if action == "fill" and originals is not None and isinstance(node.args[0], ast.Call):
                    ref = node.args[0]
                    if not (isinstance(ref.func, ast.Name) and ref.func.id=="stored_value"
                            and not ref.keywords and len(ref.args)==1 and isinstance(ref.args[0], ast.Constant)
                            and type(ref.args[0].value) is int and 1<=ref.args[0].value<=len(originals)):
                        raise ValueError("Проверьте ссылку на сохранённое значение.")
                    old = originals[ref.args[0].value-1]
                    if old.action!="fill" or old.locator!=locator:
                        raise ValueError("Сохранённое значение относится к другому полю.")
                    steps.append(Step.model_validate({**old.model_dump(), "title":title or old.title}))
                    continue
                value = literal(node.args[0]) if n else None
                if n and not isinstance(value, str):
                    raise ValueError("Значение должно быть строкой.")
                if action=="fill" and originals and any(
                    s.locator==locator and (s.secret or s.password_token or s.input_origin) for s in originals
                ):
                    raise ValueError("Для данных входа оставьте stored_value с номером исходного шага.")
            token = None
            if action == "fill" and locator and any(w in (locator.value + " " + (locator.name or "")).casefold()
                                                    for w in ("password", "passwd", "парол", "pwd", "secret", "token")):
                folder = project_dir or os.environ.get("QA_DATA_DIR", ".qa-data")
                token = seal(value, folder, url, url)
                value = None
            steps.append(Step(action=action, title=title or ACTIONS[action], locator=locator, value=value, password_token=token))
        except ValueError as exc:
            message = "Проверьте значение, название и локатор шага." if isinstance(exc,ValidationError) else str(exc)
            raise ValueError(f"Строка {line.lineno}. {message}") from None
    if len(steps)>150:
        raise ValueError("В тесте может быть не более 150 шагов.")
    origin(url)
    return Scenario(name=name, url=url, steps=steps)


class Recorder:
    def __init__(self):
        self._lock = Lock()
        self.process = None
        self.temp = None
        self.url = None

    def start(self, url, channel):
        origin(url)
        with self._lock:
            if self.process is not None:
                raise ValueError("Сначала сохраните или отмените текущую запись.")
            self.temp = tempfile.TemporaryDirectory(prefix="qa-recording-")
            output = str(Path(self.temp.name) / "recording.py")
            args = [sys.executable, "-m", "playwright", "codegen", "--target", "python-pytest", "--output", output]
            if channel:
                args.extend(["--channel", channel])
            try:
                self.process = subprocess.Popen([*args, "--", url], stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.temp.cleanup()
                self.temp = None
                raise RuntimeError("Не удалось открыть Playwright. Проверьте установку браузера.") from None
            self.url = url

    def status(self):
        with self._lock:
            if self.process is None:
                return "idle"
            return "recording" if self.process.poll() is None else "finished"

    def finish(self, name):
        with self._lock:
            if self.process is None or self.process.poll() is None:
                raise ValueError("Закройте окно Playwright, чтобы завершить запись.")
            output = Path(self.temp.name) / "recording.py"
            if not output.is_file() or output.stat().st_size > 160_000:
                raise ValueError("Файл записи не создан или слишком большой.")
            result = parse_recording(output.read_text(encoding="utf-8-sig"), self.url, name)
            self.clear()
            return result

    def cancel(self):
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                raise ValueError("Сначала закройте окно Playwright.")
            self.clear()

    def clear(self):
        if self.temp:
            self.temp.cleanup()
        self.temp = self.process = self.url = None


class BrowserRecorder:
    """One visible browser; recorded actions stay in a per-project draft."""
    def __init__(self, path):
        self.path = path
        self.process = None
        self._lock = RLock()
        self._check_lock = Lock()
        self.guided = False

    def start(self, url, channel, *, precondition=None, preconditions=(), setup=None, group=None, open_after_setup=False,
              guided_case=None):
        origin(url)
        assigned = list(preconditions) or ([precondition] if precondition else [])
        with self._lock:
            if self.status() != "idle":
                raise ValueError("Сначала откройте или отмените предыдущую запись.")
            self.path.mkdir(parents=True, exist_ok=True)
            (self.path / "stop").unlink(missing_ok=True)
            (self.path / "ready").unlink(missing_ok=True)
            for name in ("locator-request.json", "locator-request.tmp", "locator-result.json", "locator-result.tmp"):
                (self.path / name).unlink(missing_ok=True)
            try:
                (self.path / "setup.json").write_text(json.dumps({
                    "group": group, "preconditions": assigned, "setup": assigned if setup is None else setup,
                    "open_after_setup": open_after_setup,
                    "guided": guided_case is not None,
                }), encoding="utf-8")
                self.process = start_logged_worker(
                    [sys.executable, "-m", "qa_app.capture_worker", str(self.path), url,
                     channel or ""], self.path,
                    stdin=subprocess.PIPE if guided_case is not None else subprocess.DEVNULL,
                )
                self.guided = guided_case is not None
                if guided_case is not None:
                    with self.process.stdin as pipe:
                        pipe.write(guided_case.encode("utf-8"))
            except OSError:
                raise RuntimeError("Не удалось запустить браузер для записи.") from None

    def status(self):
        if self.process is not None and self.process.poll() is None:
            return "recording"
        if self.process is not None or (self.path / "draft.json").is_file():
            return "finished"
        return "idle"

    def stop(self, *, app_shutdown=False):
        with self._lock:
            signal = self.path / "stop"
            if self.status() == "recording" and not signal.exists():
                pending = self.path / "stop.tmp"
                pending.write_text("app_shutdown" if app_shutdown else "user_stop", encoding="utf-8")
                pending.replace(signal)

    def wait_for_shutdown(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # A browser launch or navigation can outlive the application's shutdown.
                record_forced_shutdown(self.process)
                self.process.kill()
                self.process.wait()
        flush_worker_logs(self.process)

    def browser_command(self, **command):
        # A locator lookup can still be finishing when the user closes the
        # editor and resumes or picks another tool. Run the control command next.
        process = self.process
        if not self._check_lock.acquire(blocking="mode" in command):
            raise ValueError("Дождитесь ответа браузера записи.")
        try:
            if self.process is not process or self.status() != "recording":
                raise ValueError("Запись не идёт. Откройте браузер записи.")
            request_id = uuid4().hex
            request = self.path / "locator-request.json"
            response = self.path / "locator-result.json"
            tmp = request.with_suffix(".tmp")
            # Allow the configured lookup to finish, plus time to dispatch and highlight.
            budget = 4 + command.get("locator_timeout_s", 0)
            tmp.write_text(json.dumps({"id":request_id, **command,
                                       "deadline":time.time() + budget}), encoding="utf-8")
            tmp.replace(request)
            deadline = time.monotonic() + budget
            while time.monotonic() < deadline:
                if self.status() != "recording":
                    raise ValueError("Браузер записи закрыт.")
                try:
                    result = json.loads(response.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    result = {}
                if result.get("id") == request_id:
                    if result.get("error"):
                        raise ValueError(result["error"])
                    del result["id"]
                    return result
                time.sleep(0.06)
            raise RuntimeError("Браузер записи не ответил.")
        finally:
            self._check_lock.release()

    def live_state(self):
        with self._lock:
            if self.status() != 'recording' or not (self.path / 'ready').exists():
                return {"steps":None}
            try:
                raw = json.loads((self.path / 'draft.json').read_text(encoding='utf-8'))
                items = [Step.model_validate(item) for item in raw.get('steps', [])]
            except (OSError, ValueError):
                return {"steps":None}
            steps = [{'title': item.title, 'action': item.action,
                     'locator': item.locator.model_dump() if item.locator else None,
                     'value': item.value if item.action != 'fill' else None,
                     'secret': item.secret, 'has_password': bool(item.password_token),
                     'input_origin': item.input_origin, 'wait_for_content':item.wait_for_content} for item in items]
            return {"steps":steps, "inspector":raw.get("inspector"), "guided":raw.get("guided"),
                    "url":raw.get("url"), "precondition":raw.get("precondition"),
                    "group":raw.get("group"), "preconditions":raw.get("preconditions") or (
                        [raw["precondition"]] if raw.get("precondition") else []),
                    "with_conditions":raw.get("with_conditions", bool(raw.get("precondition")))}

    def edit_code(self, source, *, version=None):
        with self._lock:
            if self.status() != "recording":
                raise ValueError("Запись закончилась. Откройте черновик.")
            try:
                raw = json.loads((self.path / "draft.json").read_text(encoding="utf-8"))
                originals = [Step.model_validate(item) for item in raw["steps"]]
            except (OSError, ValueError, KeyError):
                raise ValueError("Не удалось прочитать текущие шаги записи.") from None
            if not raw["inspector"]["paused"]:
                raise ValueError("Для редактирования приостановите запись.")
            if self.guided and raw["inspector"].get("version") != version:
                raise ValueError("Шаги изменились. Откройте редактор заново.")
            case = parse_recording(source, raw["url"], raw["name"], project_dir=self.path.parent, originals=originals)
            return self.browser_command(replace_steps=[step.model_dump() for step in case.steps], version=version)

    def _read_draft(self):
        with self._lock:
            if self.status() != "finished":
                raise ValueError("Сначала остановите запись.")
            try:
                raw = json.loads((self.path / "draft.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise ValueError("Браузер завершился без записи. Отмените черновик и попробуйте ещё раз.") from None
            error = raw.pop("error", None)
            guided = raw.pop("guided", None)
            if not raw.get("steps"):
                if error:
                    raise ValueError(error)
                if guided and guided.get("phase") == "stopped":
                    raise ValueError(f"Кейс остановлен · Шаг {guided['number']} · {guided['text']}")
                raise ValueError("Не записано ни одного шага. Отмените черновик и попробуйте ещё раз.")
            if not error and self.process is not None and self.process.returncode:
                error = "Процесс записи завершился с ошибкой. Последние действия могли не сохраниться."
            if guided and (error or guided["phase"] not in {"done", "stopped"}):
                reason = error or "Связь с браузером прервалась во время шага."
                if not error and guided["phase"] == "interrupted":
                    reason += " " + guided["text"]
                guided.update(phase="stopped", text=reason)
            skipped = raw.pop("skipped", 0)
            raw.pop("inspector", None)
            raw.pop("with_conditions", None)
            return Scenario.model_validate(raw), skipped, guided, error

    def draft(self, *, require_complete=False):
        case, skipped, guided, error = self._read_draft()
        if require_complete and (skipped or error or (guided and guided["phase"] != "done")):
            raise ValueError("Запись неполная. Откройте черновик и проверьте шаги перед сохранением.")
        return case, skipped

    def draft_preview(self):
        case, skipped, guided, error = self._read_draft()
        result = {"case":case.model_dump(), "skipped":skipped}
        if guided:
            result["guided"] = guided
        elif error:
            result["warning"] = error
        return result

    def save(self, case, store):
        with self._lock:
            draft, _ = self.draft()
            case.recording_display = draft.recording_display
            if case.role == "test":
                case.group = draft.group
                if not {"precondition", "preconditions"}.intersection(case.model_fields_set):
                    case.preconditions = draft.preconditions
                    case.precondition = draft.precondition
            key = store.save_case(case, from_draft=True)
            self.cancel()
            return key

    def cancel(self):
        with self._lock:
            if self.status() == "recording":
                raise ValueError("Сначала остановите запись.")
            for name in ("draft.json", "draft.tmp", "setup.json", "ready", "stop", "stop.tmp", "locator-request.json", "locator-request.tmp", "locator-result.json", "locator-result.tmp"):
                (self.path / name).unlink(missing_ok=True)
            self.process = None
