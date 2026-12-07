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

from .schema import Locator, Scenario, Step, origin
from .passwords import seal

BY = {"get_by_role":"role", "get_by_text":"text", "get_by_label":"label",
      "get_by_placeholder":"placeholder", "get_by_test_id":"test_id",
      "get_by_title":"title", "get_by_alt_text":"alt", "locator":"css"}
ACTIONS = {"goto":"Открыть страницу", "click":"Нажать", "fill":"Заполнить поле",
           "press":"Нажать клавишу", "check":"Отметить", "uncheck":"Снять отметку",
           "select_option":"Выбрать вариант", "visible":"Проверить видимость",
           "has_text":"Проверить текст", "has_value":"Проверить значение",
           "is_checked":"Проверить, что отмечено", "is_unchecked":"Проверить, что не отмечено"}


def literal(node):
    if not isinstance(node, ast.Constant) or type(node.value) not in (str, bool):
        raise ValueError("Ожидалось простое значение.")
    return node.value


def simple_loc(node, depth=1):
    if depth > 5 or not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        raise ValueError("Локатор не распознан.")
    call = node.func
    root = isinstance(call.value, ast.Name) and call.value.id == "page"
    parent = None if root else simple_loc(call.value, depth + 1)
    if call.attr == "filter":
        if not parent or node.args or len(node.keywords) != 1:
            raise ValueError("Поддерживается один фильтр по тексту или элементу.")
        term = node.keywords[0]
        if term.arg == "has":
            return Locator.model_validate({**parent.model_dump(), "has":simple_loc(term.value, depth+1)})
        if term.arg == "has_text":
            return Locator.model_validate({**parent.model_dump(), "has_text":literal(term.value)})
        raise ValueError("Фильтр локатора не поддерживается.")
    if call.attr not in BY or len(node.args) != 1:
        raise ValueError("Действие содержит неподдерживаемый тип локатора.")
    kwargs = {item.arg:literal(item.value) for item in node.keywords}
    if set(kwargs) - {"name", "exact"}:
        raise ValueError("Есть неподдерживаемые параметры локатора.")
    return Locator(by=BY[call.attr], value=literal(node.args[0]), within=parent, **kwargs)


def parse_recording(source, url, name, *, project_dir=None):
    if len(source) > 160_000:
        raise ValueError("Запись слишком большая. Разбейте действия на несколько тестов.")
    try:
        module = ast.parse(source)
    except SyntaxError:
        raise ValueError("Playwright не закончил записывать сценарий.") from None
    functions = [node for node in module.body if isinstance(node, ast.FunctionDef)]
    if len(functions) != 1:
        raise ValueError("Ожидается один сценарий Playwright.")
    steps = []
    for line in functions[0].body:
        try:
            if not isinstance(line, ast.Expr) or not isinstance(line.value, ast.Call):
                raise ValueError("Поддерживаются только действия и проверки на одной вкладке.")
            node = line.value
            if not isinstance(node.func, ast.Attribute) or node.keywords:
                raise ValueError("Действие содержит неподдерживаемые параметры.")
            target, action = node.func.value, node.func.attr
            locator = None
            if isinstance(target, ast.Name) and target.id == "page" and action == "goto":
                if len(node.args) != 1:
                    raise ValueError("Нужен адрес страницы.")
                value = literal(node.args[0])
            else:
                if isinstance(target, ast.Call) and isinstance(target.func, ast.Name) and target.func.id == "expect":
                    if len(target.args) != 1 or target.keywords:
                        raise ValueError("Не удалось разобрать проверку.")
                    action = {"to_be_visible":"visible", "to_have_text":"has_text", "to_have_value":"has_value",
                              "to_be_checked":"is_checked", "not_to_be_checked":"is_unchecked"}.get(action)
                    target = target.args[0]
                if action not in set(ACTIONS) - {"goto"}:
                    raise ValueError("Действие пока не поддерживается.")
                locator = simple_loc(target)
                n = 1 if action in {"fill", "press", "select_option", "has_text", "has_value"} else 0
                if len(node.args) != n:
                    raise ValueError("Действие содержит лишние или отсутствующие параметры.")
                value = literal(node.args[0]) if n else None
            token = None
            if action == "fill" and locator and any(w in (locator.value + " " + (locator.name or "")).casefold()
                                                    for w in ("password", "passwd", "парол", "pwd", "secret", "token")):
                folder = project_dir or os.environ.get("QA_DATA_DIR", ".qa-data")
                token = seal(value, folder, url, url)
                value = None
            steps.append(Step(action=action, title=ACTIONS[action], locator=locator, value=value, password_token=token))
        except ValueError as exc:
            raise ValueError(f"Строка {line.lineno}: {exc}") from None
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

    def start(self, url, channel, *, login_origin=None, precondition=None):
        origin(url)
        with self._lock:
            if self.status() != "idle":
                raise ValueError("Сначала откройте или отмените предыдущую запись.")
            self.path.mkdir(parents=True, exist_ok=True)
            (self.path / "stop").unlink(missing_ok=True)
            (self.path / "ready").unlink(missing_ok=True)
            for name in ("locator-request.json", "locator-request.tmp", "locator-result.json", "locator-result.tmp"):
                (self.path / name).unlink(missing_ok=True)
            try:
                self.process = subprocess.Popen(
                    [sys.executable, "-m", "qa_app.capture_worker", str(self.path), url,
                     channel or "", login_origin or "", precondition or ""],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError:
                raise RuntimeError("Не удалось запустить браузер для записи.") from None

    def status(self):
        if self.process is not None and self.process.poll() is None:
            return "recording"
        if self.process is not None or (self.path / "draft.json").is_file():
            return "finished"
        return "idle"

    def stop(self):
        with self._lock:
            if self.status() == "recording":
                (self.path / "stop").touch()

    def browser_command(self, **command):
        if not self._check_lock.acquire(blocking=False):
            raise ValueError("Дождитесь ответа браузера записи.")
        try:
            if self.status() != "recording":
                raise ValueError("Запись не идёт. Откройте браузер записи.")
            request_id = uuid4().hex
            request = self.path / "locator-request.json"
            response = self.path / "locator-result.json"
            tmp = request.with_suffix(".tmp")
            tmp.write_text(json.dumps({"id":request_id, **command,
                                       "deadline":time.time() + 4}), encoding="utf-8")
            tmp.replace(request)
            deadline = time.monotonic() + 4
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
                     'input_origin': item.input_origin} for item in items]
            return {"steps":steps, "inspector":raw.get("inspector"),
                    "url":raw.get("url"), "precondition":raw.get("precondition")}

    def draft(self):
        with self._lock:
            if self.status() != "finished":
                raise ValueError("Сначала остановите запись.")
            try:
                import json
                raw = json.loads((self.path / "draft.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise ValueError("Браузер завершился без записи. Отмените черновик и попробуйте ещё раз.") from None
            if raw.get("error"):
                raise ValueError(raw["error"])
            if not raw.get("steps"):
                raise ValueError("Не записано ни одного шага. Отмените черновик и попробуйте ещё раз.")
            skipped = raw.pop("skipped", 0)
            raw.pop("error", None)
            raw.pop("inspector", None)
            return Scenario.model_validate(raw), skipped

    def save(self, case, store):
        with self._lock:
            self.draft()
            key = store.save_case(case)
            self.cancel()
            return key

    def cancel(self):
        with self._lock:
            if self.status() == "recording":
                raise ValueError("Сначала остановите запись.")
            for name in ("draft.json", "draft.tmp", "ready", "stop", "locator-request.json", "locator-request.tmp", "locator-result.json", "locator-result.tmp"):
                (self.path / name).unlink(missing_ok=True)
            self.process = None
