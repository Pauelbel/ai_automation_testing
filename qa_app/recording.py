import ast
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Lock

from .schema import Locator, Scenario, Step, origin

BY = {"get_by_role":"role", "get_by_text":"text", "get_by_label":"label",
      "get_by_placeholder":"placeholder", "get_by_test_id":"test_id",
      "get_by_title":"title", "get_by_alt_text":"alt", "locator":"css"}
ACTIONS = {"goto":"Открыть страницу", "click":"Нажать", "fill":"Заполнить поле",
           "press":"Нажать клавишу", "check":"Отметить", "uncheck":"Снять отметку",
           "select_option":"Выбрать вариант", "visible":"Проверить видимость",
           "has_text":"Проверить текст"}


def literal(node):
    if not isinstance(node, ast.Constant) or type(node.value) not in (str, bool):
        raise ValueError("Ожидалось простое значение.")
    return node.value


def simple_loc(node):
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        raise ValueError("Локатор не распознан.")
    call = node.func
    if not isinstance(call.value, ast.Name) or call.value.id != "page" or call.attr not in BY or len(node.args) != 1:
        raise ValueError("Поддерживаются прямые локаторы страницы.")
    kwargs = {item.arg:literal(item.value) for item in node.keywords}
    if set(kwargs) - {"name", "exact"}:
        raise ValueError("Есть неподдерживаемые параметры локатора.")
    return Locator(by=BY[call.attr], value=literal(node.args[0]), **kwargs)


def parse_recording(source, url, name):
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
                    action = {"to_be_visible":"visible", "to_have_text":"has_text"}.get(action)
                    target = target.args[0]
                if action not in set(ACTIONS) - {"goto"}:
                    raise ValueError("Действие пока не поддерживается.")
                locator = simple_loc(target)
                n = 1 if action in {"fill", "press", "select_option", "has_text"} else 0
                if len(node.args) != n:
                    raise ValueError("Действие содержит лишние или отсутствующие параметры.")
                value = literal(node.args[0]) if n else None
            secret = None
            if action == "fill" and locator and any(w in (locator.value + " " + (locator.name or "")).casefold()
                                                    for w in ("password", "passwd", "парол", "pwd", "secret", "token")):
                value, secret = None, "QA_PASSWORD"
            steps.append(Step(action=action, title=ACTIONS[action], locator=locator, value=value, secret=secret))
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
