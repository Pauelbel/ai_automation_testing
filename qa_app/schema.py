from enum import StrEnum
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator, model_validator

Short = Annotated[str, Field(min_length=1, max_length=180)]
Key = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Browser = Literal["msedge", "chrome", "chromium", "firefox"]
WaitSeconds = Annotated[int, Field(ge=1, le=300, strict=True)]
Tag = Annotated[str, Field(min_length=1, max_length=32)]
StandUrl = Annotated[str, Field(min_length=8, max_length=2048)]


def origin(url):
    try:
        split = urlsplit(url)
        port = split.port
    except ValueError:
        raise ValueError("Введите корректный HTTP(S)-адрес.") from None
    if split.scheme not in ("http", "https") or not split.hostname or split.username is not None:
        raise ValueError("Введите HTTP(S)-адрес без логина и пароля.")
    return split.scheme, split.hostname, port or (443 if split.scheme == "https" else 80)


def validate_destination_url(url):
    if not isinstance(url, str) or any(c in url for c in "\\?#") or any(
        c.isspace() or not c.isprintable() for c in url
    ):
        raise ValueError("Ожидается полный HTTP(S)-адрес без параметров, фрагмента и данных входа.")
    origin(url)
    return url


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Locator(Strict):
    by: Literal["role", "text", "label", "placeholder", "test_id", "title", "alt", "css"]
    value: Annotated[str, Field(min_length=1, max_length=1000)]
    name: Annotated[str, Field(max_length=400)] | None = None
    exact: bool = True
    within: "Locator | None" = None
    has: "Locator | None" = None
    has_text: Annotated[str, Field(min_length=1, max_length=400)] | None = None

    @model_validator(mode="after")
    def check_name(self):
        if self.name is not None and self.by != "role":
            raise ValueError("Имя доступно только для поиска по роли.")
        if self.by in {"css", "test_id"}:
            # Playwright has no exact argument for these two selector types.
            self.exact = True
        def depth(node):
            return 0 if node is None else 1 + max(depth(node.within), depth(node.has))
        if depth(self) > 5:
            raise ValueError("Локатор содержит слишком много вложенных элементов.")
        return self


class PromptEdit(Strict):
    text: Annotated[str, Field(min_length=1, max_length=16000, pattern=r"\S")] | None


class LocatorLookup(Locator):
    step_title: Annotated[str, Field(max_length=180)] = ""


class LocatorBatch(Strict):
    token: Key


class LocatorChoice(LocatorBatch):
    index: int = Field(ge=0, le=4)
    highlight: bool = False


class RecorderTool(Strict):
    mode: Literal["record", "pause", "pick", "visible", "has_text", "has_value",
                  "retry_guided", "reopen_guided", "accept_guided_action"]
    version: Key | None = None

    @model_validator(mode="after")
    def check_recovery_version(self):
        recovery = self.mode in {"retry_guided", "reopen_guided", "accept_guided_action"}
        if recovery and self.version is None:
            raise ValueError("Для продолжения записи требуется текущая версия прерванного шага.")
        if self.version is not None and not recovery and self.mode not in {"pause", "record"}:
            raise ValueError("Этот инструмент не принимает версию записи.")
        return self


class RecordedStepEdit(Strict):
    version: Key
    index: int = Field(ge=0, lt=150)
    delete: bool = False
    title: Short | None = None
    locator: Locator | None = None
    value: Annotated[str, Field(max_length=2048)] | None = None


class Step(Strict):
    action: Literal["goto", "click", "fill", "press", "check", "uncheck", "select_option", "visible", "has_text",
                    "has_value", "is_checked", "is_unchecked", "link_destination", "nonempty_text", "has_url",
                    "switch_to_popup", "return_to_opener"]
    title: Short
    locator: Locator | None = None
    value: Annotated[str, Field(max_length=2048)] | None = None
    secret: Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]{0,80}$")] | None = None
    password_token: Annotated[str, Field(min_length=40, max_length=12000, pattern=r"^[A-Za-z0-9_=-]+$")] | None = None
    variable_id: Key | None = Field(default=None, exclude_if=lambda key: key is None)
    input_origin: Annotated[str, Field(max_length=512)] | None = None
    wait_for_content: bool = Field(default=False, exclude_if=lambda enabled: not enabled)

    @model_validator(mode="after")
    def verify(self):
        if self.variable_id:
            if self.action != "fill" or self.value is not None or self.secret or self.password_token:
                raise ValueError("Переменная проекта выбирается вместо значения и только для заполнения поля.")
            if self.input_origin:
                origin(self.input_origin)
        if self.wait_for_content and self.action not in {"click", "goto"}:
            raise ValueError("Ожидание содержимого доступно при открытии страницы и после клика.")
        if self.action == "goto":
            if self.locator or not self.value or self.secret:
                raise ValueError("Для перехода нужен только адрес.")
            origin(self.value)
        elif self.action == "has_url":
            validate_destination_url(self.value)
            if self.locator:
                raise ValueError("Адрес проверяется у страницы целиком.")
        elif self.action in {"switch_to_popup", "return_to_opener"}:
            if self.locator:
                raise ValueError("Для переключения вкладки локатор не нужен.")
        elif not self.locator:
            raise ValueError("Добавьте локатор для действия.")
        if self.password_token and (self.action != "fill" or self.value is not None or self.secret):
            raise ValueError("Пароль можно использовать только для заполнения поля.")
        if self.secret and (self.action != "fill" or self.value is not None):
            raise ValueError("Секрет выбирается вместо текста и только для заполнения.")
        if self.action == "link_destination":
            validate_destination_url(self.value)
        valued = {"fill", "press", "select_option", "has_text", "has_value", "link_destination", "has_url"}
        if self.action in valued and self.value is None and not (self.secret or self.password_token or self.variable_id):
            raise ValueError("Укажите значение для действия.")
        if self.action != "goto" and self.action not in valued and self.value is not None:
            raise ValueError("У этого действия нет значения.")
        return self


class CodeEdit(Strict):
    version: Key | None = None
    source: Annotated[str, Field(max_length=160_000)]
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    originals: list[Step] = Field(default_factory=list, max_length=150)
    live: bool = False


VariableValue = Annotated[SecretStr, Field(min_length=1, max_length=2048)]


class RecordedFill(Strict):
    """Insert a project variable into the focused field, or edit an existing fill."""
    variable_id: Key | None = None
    value: VariableValue | None = Field(default=None, exclude=True)
    index: int | None = Field(default=None, ge=0, lt=150)
    locator: Locator | None = None
    previous_variable_id: Key | None = None
    version: Key | None = None
    title: Short | None = None
    new_locator: Locator | None = None

    @model_validator(mode="after")
    def check_target(self):
        if (self.variable_id is None) == (self.value is None):
            raise ValueError("Выберите переменную или введите новое значение.")
        if self.index is None:
            if self.variable_id is None or any(v is not None for v in (
                    self.locator, self.previous_variable_id, self.version, self.title, self.new_locator)):
                raise ValueError("Для активного поля выберите переменную.")
        elif self.locator is None:
            raise ValueError("Укажите исходный локатор шага.")
        return self


class VariableCreate(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    value: VariableValue = Field(exclude=True)


class VariableEdit(VariableCreate):
    value: VariableValue | None = Field(default=None, exclude=True)

    @field_validator("value")
    @classmethod
    def check_value(cls, value):
        if value is None:
            raise ValueError("Чтобы сохранить прежнее значение, не передавайте поле value.")
        return value


class NamedItem(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)]

    @model_validator(mode="after")
    def check_name(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Введите название.")
        return self


class FolderCreate(NamedItem):
    parent_id: Key | None = None


class FolderPlacement(Strict):
    parent_id: Key | None
    before_id: Key | None = None


class FolderMove(Strict):
    tests: list[Key] = Field(min_length=1)
    folder: Key | None


class DisplaySize(Strict):
    width: int = Field(ge=1, le=32768)
    height: int = Field(ge=1, le=32768)


class RecordingDisplay(Strict):
    browser: Browser
    headless: bool
    viewport: DisplaySize
    screen: DisplaySize
    window: DisplaySize
    device_scale_factor: float = Field(gt=0, le=16)


class ScenarioFields(Strict):
    name: Short
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    role: Literal["test", "precondition", "postcondition"] = "test"
    precondition: Key | None = None
    postcondition: Key | None = None
    preconditions: list[Key] = Field(default_factory=list)
    postconditions: list[Key] = Field(default_factory=list)
    scope: Literal["selected", "all"] = "selected"
    group: Key | None = None
    recording_display: RecordingDisplay | None = None
    tags: list[Tag] = Field(default_factory=list, max_length=8)
    steps: list[Step] = Field(min_length=1, max_length=150)

    def resolve_edit(self, previous):
        data = self.model_dump(exclude_unset=True)
        data.setdefault("recording_display", previous.recording_display)
        if self.role == "test" and previous.role != "test" and self.scope == previous.scope:
            data.pop("scope", None)
        for role in ("precondition", "postcondition"):
            plural = role + "s"
            old_ids = getattr(previous, plural)
            old_first = getattr(previous, role)
            if plural in data:
                # Older clients echo the array and edit only its singular alias.
                if role in data and data[plural] == old_ids and data[role] != old_first:
                    del data[plural]
                else:
                    data.pop(role, None)
            elif role in data and data[role] == old_first:
                data[plural] = old_ids
        return Scenario.model_validate(data)


class Scenario(ScenarioFields):
    @model_validator(mode="after")
    def validate_origin(self):
        for role in ("precondition", "postcondition"):
            ids = getattr(self, role + "s")
            legacy = getattr(self, role)
            ids = list(dict.fromkeys(ids or ([legacy] if legacy else [])))
            if ids != getattr(self, role + "s"):
                setattr(self, role + "s", ids)
            if (ids[0] if ids else None) != legacy:
                setattr(self, role, ids[0] if ids else None)
        if self.role == "test" and self.scope == "all":
            raise ValueError("Область действия указывается только у условий.")
        if self.role != "test":
            self.group = None
        self.tags = list(dict.fromkeys(t.strip() for t in self.tags if t.strip()))
        expected = origin(self.url)
        if any(s.action == "goto" and origin(s.value) != expected for s in self.steps):
            raise ValueError("Сценарий должен оставаться на адресе своего стенда.")
        depth = 0
        for i, step in enumerate(self.steps):
            if step.action == "switch_to_popup":
                if i == 0 or self.steps[i-1].action != "click":
                    raise ValueError("Переход в новую вкладку должен следовать за открывающим её кликом.")
                depth += 1
                # The tab switch itself waits for the child's content.
                if self.steps[i-1].wait_for_content:
                    self.steps[i-1] = self.steps[i-1].model_copy(update={"wait_for_content":False})
            if step.action == "return_to_opener":
                if not depth:
                    raise ValueError("Нет исходной вкладки для возврата.")
                depth -= 1
            if step.action == "link_destination" and (
                i == 0 or self.steps[i-1].action != "click" or step.locator != self.steps[i-1].locator
            ):
                raise ValueError("Проверка адреса перехода должна следовать сразу за кликом по той же ссылке.")
        if self.role != "test" and (self.precondition or self.postcondition):
            raise ValueError("В предусловиях и постусловиях не должно быть вложенных условий.")
        return self


class CaseFields(Strict):
    """Only fields editable from the table and the two scenario editors."""
    name: Short | None = None
    url: StandUrl | None = None
    steps: list[Step] | None = Field(default=None, min_length=1, max_length=150)
    preconditions: list[Key] | None = None
    postconditions: list[Key] | None = None
    scope: Literal["selected", "all"] | None = None
    role: Literal["test", "precondition", "postcondition"] | None = None
    group: Key | None = None


class CasePatch(Strict):
    previous: CaseFields
    changes: CaseFields

    @model_validator(mode="after")
    def same_fields(self):
        fields = self.changes.model_fields_set
        if not fields or fields != self.previous.model_fields_set:
            raise ValueError("Для изменяемых полей нужны исходные значения.")
        return self


class RunRequest(Strict):
    tests: list[Key] | None = Field(default=None, min_length=1, max_length=20)
    folder: Key | None = None
    headed: bool | None = None

    @model_validator(mode="after")
    def check_selection(self):
        if ("folder" in self.model_fields_set and "tests" in self.model_fields_set
                or "folder" not in self.model_fields_set and self.tests is None):
            raise ValueError("Выберите тесты или папку для запуска.")
        return self


class WaitSettings(Strict):
    launch_timeout_s: WaitSeconds = 30
    navigation_timeout_s: WaitSeconds = 30
    action_timeout_s: WaitSeconds = 15
    assertion_timeout_s: WaitSeconds = 15
    locator_timeout_s: WaitSeconds = 5
    precondition_timeout_s: WaitSeconds = 30


class BrowserSettings(WaitSettings):
    browser: Browser
    headless: bool = True
    screenshot_on_failure: bool = True
    video_on_failure: bool = False

    @model_validator(mode="before")
    @classmethod
    def migrate_browser_choice(cls, value):
        if isinstance(value, dict) and "browser" not in value and "run" in value:
            value = dict(value)
            value["browser"] = value.pop("run")
            value.pop("record", None)
        return value


class RecordingRequest(Strict):
    url: StandUrl
    guided_case: Annotated[str, Field(min_length=1, max_length=8000)] | None = None
    open_after_setup: bool = False
    precondition: Key | None = None
    preconditions: list[Key] = Field(default_factory=list)
    with_conditions: bool = False
    group: Key | None = None


class ConditionAssignment(Strict):
    tests: list[Key] = Field(min_length=1)
    assigned: bool = True


class AllureTemplate(StrEnum):
    AWESOME = "awesome"
    COMPACT = "compact"
    ALLURE2 = "allure2"
    CLASSIC = "classic"
    DASHBOARD = "dashboard"


class ProjectConfig(Strict):
    # The empty string matches an unconfigured project. An omitted URL keeps the current one.
    url: StandUrl | Literal[""] | None = None
    additional_urls: list[StandUrl] | None = None
    url_names: dict[StandUrl, Short] | None = None
    allure_template: AllureTemplate | None = None


class RecordingSave(Strict):
    name: Short = "Новый UI-тест"


class ModelSettings(Strict):
    model: Short


class LocatorReplay(Strict):
    scenario: Scenario
    step_index: Annotated[int, Field(ge=0, strict=True)]
    description: Annotated[str, Field(max_length=700)] = ""

    @model_validator(mode="after")
    def check_target(self):
        if self.step_index >= len(self.scenario.steps):
            raise ValueError("Шаг не найден.")
        step = self.scenario.steps[self.step_index]
        if not step.locator or step.action == "link_destination":
            raise ValueError("Выберите действие с собственным локатором.")
        return self


class Suggestion(Strict):
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    locator: Locator
    description: Annotated[str, Field(min_length=1, max_length=700)]
    excerpt: Annotated[str, Field(max_length=3000)] = ""


class EditorSuggestion(Suggestion):
    replay: LocatorReplay | None = None
