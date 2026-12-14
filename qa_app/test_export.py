"""Generate standalone pytest sources from a single snapshot of project scenarios."""
from collections import Counter
from html import escape
from inspect import getsource
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from . import link_visit, page_activity, tab_navigation
from .execution import OPS, click_and_observe, expect_nonempty_text
from .schema import BrowserSettings, Scenario, origin


TEMPLATES = Path(__file__).with_name("export_templates")
PREFIX = {"test": "test", "precondition": "before", "postcondition": "after"}
PASSWORD_FIELD = re.compile(r"password|passwd|парол|pwd|secret|token", re.I)
ASSERTIONS = {"visible": "to_be_visible", "has_text": "to_have_text", "has_value": "to_have_value",
              "is_checked": "to_be_checked", "is_unchecked": "not_to_be_checked", "has_url": "to_have_url"}


def _template(name):
    return (TEMPLATES / (name + ".in")).read_text(encoding="utf-8")


def _locator(loc):
    root = _locator(loc.within) if loc.within else "page"
    method = {"role": "get_by_role", "css": "locator"}.get(loc.by) or OPS[loc.by]
    args = [repr(loc.value)]
    if loc.name is not None:
        args.append(f"name={loc.name!r}")
    if loc.by not in ("css", "test_id"):
        args.append(f"exact={loc.exact!r}")
    expr = f"{root}.{method}({', '.join(args)})"
    if loc.has:
        expr += f".filter(has={_locator(loc.has)})"
    if loc.has_text:
        expr += f".filter(has_text={loc.has_text!r})"
    return expr


def _command(step, following, variable, stand, before):
    action = step.action
    nav = "run.precondition_ms" if before else "run.navigation_ms"
    check = "run.precondition_ms" if before else "run.assertion_ms"
    if action == "goto":
        if step.wait_for_content:
            return f"open_guided_page(page, {step.value!r}, {nav})"
        return f"open_page(page, {step.value!r}, {nav})"
    if action == "switch_to_popup":
        return f"page = tabs.enter(page, {nav})"
    if action == "return_to_opener":
        return f"page = tabs.back(page, {nav})"
    if action == "link_destination":
        return f"destination.check({step.value!r})"
    if action == "has_url":
        return f"expect(page).to_have_url({step.value!r}, timeout={check})"
    if action == "click" and following == "switch_to_popup":
        return f"tabs.click(page, target, {nav}, remaining_ms)"
    if action == "click" and following == "link_destination":
        return f"destination = click_and_observe(page, target, {nav}, click_timeout_ms=remaining_ms)"
    if step.wait_for_content:
        return f"click_and_wait_for_content(page, target, {nav}, click_timeout_ms=remaining_ms)"
    if action == "nonempty_text":
        return "expect_nonempty_text(target, timeout_ms=remaining_ms)"
    if action in ASSERTIONS:
        value = f"{step.value!r}, " if step.value is not None else ""
        return f"expect(target).{ASSERTIONS[action]}({value}timeout=remaining_ms)"
    if variable:
        expected = origin(step.input_origin or stand)
        return f"fill_from_env(target, {variable!r}, {expected!r}, remaining_ms)"
    if action not in {"fill", "check", "uncheck", "click", "press", "select_option"}:
        raise ValueError("Неизвестное действие сценария.")
    args = [] if step.value is None else [repr(step.value)]
    args.append("timeout=remaining_ms")
    return f"target.{action}({', '.join(args)})"


def _activity_source(waits, tabs):
    parts = ["from time import monotonic\nfrom urllib.parse import urldefrag",
             "from playwright.sync_api import Error as BrowserError, expect"]
    if "goto" in waits:
        parts.append("from .schema import origin")
    parts += [getsource(page_activity.StandHttpError), getsource(page_activity.DocumentResponses),
              getsource(page_activity.open_page), getsource(page_activity.wait_for_single)]
    if "goto" in waits:
        parts.append(getsource(page_activity.open_guided_page))
    if tabs or "click" in waits:
        parts += [f"QUIET_SECONDS = {page_activity.QUIET_SECONDS!r}\nBUSY = {page_activity.BUSY!r}",
                  getsource(page_activity.PageActivity)]
    if "click" in waits:
        parts.append(getsource(page_activity.click_and_wait_for_content))
    return "\n\n".join(parts)


class _Suite:
    def __init__(self, cases, variable_names):
        self.cases = cases
        self.variable_names = variable_names or {}
        self.names = {}
        self.shared = {"precondition": [], "postcondition": []}
        self.reserved = {step.secret for case in cases.values() for step in case.steps if step.secret}
        self.counts = Counter()
        self.credentials = {}
        self.variables = {}
        self.actions = set()
        self.waits = set()
        for key, case in cases.items():
            self.counts[case.role] += 1
            self.names[key] = f"{PREFIX[case.role]}_{self.counts[case.role]:03d}"
            if case.scope == "all":
                self.shared[case.role].append(key)

    def conditions(self, role, assigned):
        shared = self.shared[role]
        selected = []
        for key in assigned:
            if key not in self.cases or self.cases[key].role != role:
                raise ValueError("Выбранное условие не найдено или имеет другой тип.")
            if self.cases[key].scope != "all":
                selected.append(key)
        keys = shared + selected if role == "precondition" else selected + shared
        return [self.names[key] for key in keys]

    def allocate(self, prefix, identity):
        key = prefix, identity
        if key not in self.variables:
            self.counts[prefix] += 1
            while f"{prefix}_{self.counts[prefix]}" in self.reserved:
                self.counts[prefix] += 1
            self.variables[key] = f"{prefix}_{self.counts[prefix]}"
        return self.variables[key]

    def variable(self, step, case, name, number):
        if step.action != "fill":
            return None
        label = None
        if step.variable_id is not None:
            variable = self.allocate("QA_VAR", step.variable_id)
            label = self.variable_names.get(step.variable_id, "Переменная проекта")
        elif step.secret and step.secret not in {"QA_BROWSER", "QA_HEADLESS"}:
            variable = step.secret
        else:
            password = step.password_token or PASSWORD_FIELD.search(f"{step.locator.value} {step.locator.name or ''}")
            if not (step.secret or password or step.input_origin):
                return None
            prefix = "QA_PASSWORD" if password or step.secret else "QA_LOGIN"
            # Group identical credentials only within their original site. Never decrypt saved passwords.
            identity = (origin(step.input_origin or case.url), step.secret, step.password_token, step.value)
            variable = self.allocate(prefix, identity)
        self.credentials.setdefault(variable, (name, number, label))
        return variable

    def function(self, key):
        case = self.cases[key]
        name = self.names[key]
        before = case.role == "precondition"
        init = ", *, initialize=False" if before else ""
        lines = [f"def {name}(run{init}):", f"    {case.name!r}"]
        setup = self.conditions("precondition", case.preconditions) if case.role == "test" else []
        cleanup = self.conditions("postcondition", case.postconditions) if case.role == "test" else []
        if cleanup:
            lines.append(f"    run.after({', '.join(cleanup)})")
        for index, condition in enumerate(setup):
            lines.append(f"    {condition}(run, initialize=True)" if not index else f"    {condition}(run)")
        lines.append("    page = run.page")
        opens = case.steps[0].action == "goto"
        if not opens:
            nav = "run.precondition_ms" if before else "run.navigation_ms"
            goto = f"open_page(page, {case.url!r}, {nav})"
            if setup or case.role != "test":
                guard = "initialize" if before else "page.url == 'about:blank'"
                lines.extend([f"    if {guard}:", f"        {goto}"])
            else:
                lines.append("    " + goto)
        if any(step.action == "switch_to_popup" for step in case.steps):
            lines.append("    stand = " + (repr(case.url) if opens else "page.url"))
        tabs = False
        for index, step in enumerate(case.steps):
            following = case.steps[index + 1].action if index + 1 < len(case.steps) else None
            self.actions.add(step.action)
            if step.wait_for_content and following != "link_destination":
                self.waits.add(step.action)
            variable = self.variable(step, case, name, index + 1)
            title = f"Заполнить поле из {variable}" if variable else "".join(
                char if char.isprintable() else " " for char in step.title)
            lines.append(f"    # {index + 1}. {title}")
            if tabs and step.action != "switch_to_popup":
                lines.append("    tabs.check(page)")
            if not tabs and following == "switch_to_popup":
                lines.append("    tabs = TabNavigation(page, stand, known=run.pages, on_active_page=run.activate)")
                tabs = True
            if step.locator and step.action != "link_destination":
                budget = "run.assertion_ms" if step.action in ASSERTIONS or step.action == "nonempty_text" else "run.action_ms"
                target = "target.filter(visible=True)" if step.action == "nonempty_text" else "target"
                lines.append(f"    target = {_locator(step.locator)}")
                lines.append(f"    remaining_ms = wait_for_single({target}, {'run.precondition_ms' if before else budget})")
            lines.append("    " + _command(step, following, variable, case.url, before))
            if step.action not in ("goto", "link_destination"):
                lines.append("    run.documents.check(page)")
        return "\n".join(lines)

    def sources(self):
        functions = [self.function(k) for role in ("precondition", "postcondition", "test")
                     for k, case in self.cases.items() if case.role == role]
        imports, files = [], {}
        if self.actions.intersection(ASSERTIONS):
            imports.append("from playwright.sync_api import expect")
        # Keep the same isolated Playwright primitives as replay, without the runner or its dependencies.
        tabs = "switch_to_popup" in self.actions
        links = "link_destination" in self.actions
        if self.credentials or "goto" in self.waits or tabs:
            files["support/schema.py"] = "from urllib.parse import urlsplit\n\n\n" + getsource(origin)
        if self.credentials:
            files["support/credentials.py"] = _template("credentials.py")
            imports.append("from support.credentials import fill_from_env")
        files["support/page_activity.py"] = _activity_source(self.waits, tabs)
        imports.append("from support.page_activity import open_page, wait_for_single")
        if "goto" in self.waits:
            imports.append("from support.page_activity import open_guided_page")
        if "click" in self.waits:
            imports.append("from support.page_activity import click_and_wait_for_content")
        if links:
            files["support/link_visit.py"] = getsource(link_visit) + "\n\n" + getsource(click_and_observe)
            imports.append("from support.link_visit import click_and_observe")
        elif tabs:
            files["support/link_visit.py"] = ("from weakref import WeakSet\n\n_expired_popups = WeakSet()\n\n\n"
                                              + getsource(link_visit.has_other_pages))
        if tabs:
            files["support/tab_navigation.py"] = getsource(tab_navigation)
            imports.append("from support.tab_navigation import TabNavigation")
        if "nonempty_text" in self.actions:
            files["support/checks.py"] = "import re\n\nfrom playwright.sync_api import expect\n\n\n" + getsource(expect_nonempty_text)
            imports.append("from support.checks import expect_nonempty_text")
        if files:
            files["support/__init__.py"] = ""
        files["test_project.py"] = "\n\n\n".join((["\n".join(imports)] if imports else []) + functions) + "\n"
        return files


def _readme(credentials):
    description = "Переменные окружения для тестовых данных не требуются."
    powershell, bash = [], []
    if credentials:
        description = ("Команды ниже запрашивают защищённые значения без отображения на экране. "
                       "В новом терминале задайте их заново. Для каждой переменной указано первое место использования.\n")
    for var, (func, number, label) in credentials.items():
        caption = ""
        if label:
            text = escape(" ".join(label.split()), quote=False)
            text = re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", text)
            caption = f"«{text}», "
        description += f"\n- `{var}` — {caption}`{func}`, шаг {number}."
        powershell.append(f"$env:{var} = [System.Net.NetworkCredential]::new('', (Read-Host '{var}' -AsSecureString)).Password\n")
        bash.append(f"IFS= read -rs -p '{var} ' {var} && export {var} && echo\n")
    return (_template("README.md").replace("{{credentials}}", description)
            .replace("{{powershell}}", "".join(powershell)).replace("{{bash}}", "".join(bash)))


def build_test_archive(cases: dict[str, Scenario], settings: BrowserSettings,
                       variable_names: dict[str, str] | None = None) -> bytes:
    suite = _Suite(cases, variable_names)
    if not suite.counts["test"]:
        raise ValueError("В проекте нет автотестов для экспорта.")
    files = suite.sources()
    config = settings.model_dump(exclude={"screenshot_on_failure", "video_on_failure"})
    config["recording_display"] = {suite.names[key]: case.recording_display.model_dump()
                                   for key, case in cases.items() if case.role == "test" and case.recording_display}
    files["settings.json"] = json.dumps(config, indent=2) + "\n"
    files["conftest.py"] = _template("conftest.py")
    requirements = (TEMPLATES.parents[1] / "requirements.txt").read_text(encoding="utf-8")
    files["requirements.txt"] = "".join(line + "\n" for line in requirements.splitlines()
                                       if re.fullmatch(r"(pytest|playwright)==[\d.]+", line))
    files["README.md"] = _readme(suite.credentials)
    result = BytesIO()
    with ZipFile(result, "w", compression=ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return result.getvalue()
