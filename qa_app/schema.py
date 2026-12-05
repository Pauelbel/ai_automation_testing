from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

Short = Annotated[str, Field(min_length=1, max_length=180)]
Key = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


def origin(url):
    try:
        split = urlsplit(url)
        port = split.port
    except ValueError:
        raise ValueError("Введите корректный HTTP(S)-адрес.") from None
    if split.scheme not in ("http", "https") or not split.hostname or split.username is not None:
        raise ValueError("Введите HTTP(S)-адрес без логина и пароля.")
    return split.scheme, split.hostname, port or (443 if split.scheme == "https" else 80)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Locator(Strict):
    by: Literal["role", "text", "label", "placeholder", "test_id", "title", "alt", "css"]
    value: Annotated[str, Field(min_length=1, max_length=1000)]
    name: Annotated[str, Field(max_length=400)] | None = None
    exact: bool = True

    @model_validator(mode="after")
    def check_name(self):
        if self.name is not None and self.by != "role":
            raise ValueError("Имя доступно только для поиска по роли.")
        return self


class Step(Strict):
    action: Literal["goto", "click", "fill", "press", "check", "uncheck", "select_option", "visible", "has_text"]
    title: Short
    locator: Locator | None = None
    value: Annotated[str, Field(max_length=2048)] | None = None
    secret: Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]{0,80}$")] | None = None

    @model_validator(mode="after")
    def verify(self):
        if self.action == "goto":
            if self.locator or not self.value or self.secret:
                raise ValueError("Для перехода нужен только адрес.")
            origin(self.value)
        elif not self.locator:
            raise ValueError("Добавьте локатор для действия.")
        if self.secret and (self.action != "fill" or self.value is not None):
            raise ValueError("Секрет выбирается вместо текста и только для заполнения.")
        if self.action in {"fill", "press", "select_option", "has_text"} and self.value is None and not self.secret:
            raise ValueError("Укажите значение для действия.")
        if self.action not in {"goto", "fill", "press", "select_option", "has_text"} and self.value is not None:
            raise ValueError("У этого действия нет значения.")
        return self


class Scenario(Strict):
    name: Short
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    role: Literal["test", "precondition"] = "test"
    precondition: Key | None = None
    steps: list[Step] = Field(min_length=1, max_length=150)

    @model_validator(mode="after")
    def validate_origin(self):
        expected = origin(self.url)
        if any(s.action == "goto" and origin(s.value) != expected for s in self.steps):
            raise ValueError("Сценарий должен оставаться на адресе своего стенда.")
        if self.role == "precondition" and self.precondition:
            raise ValueError("Предусловие нельзя вложить в другое предусловие.")
        return self


class RunRequest(Strict):
    tests: list[Key] = Field(min_length=1, max_length=20)
    headed: bool = False


class RecordingRequest(Strict):
    url: Annotated[str, Field(min_length=8, max_length=2048)]


class RecordingSave(Strict):
    name: Short = "Новый UI-тест"


class ModelSettings(Strict):
    model: Short


class Suggestion(Strict):
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    locator: Locator
    description: Annotated[str, Field(min_length=1, max_length=700)]
    excerpt: Annotated[str, Field(max_length=3000)] = ""
