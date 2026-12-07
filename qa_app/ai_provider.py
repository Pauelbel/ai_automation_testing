"""Project connections. API keys stay in memory and never enter project files."""
import json
import re
from dataclasses import dataclass, field
from threading import RLock
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator

from .schema import Strict


class APIEndpoint(Strict):
    base_url: str = Field(min_length=8, max_length=500)
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    clear_key: bool = False

    @field_validator("base_url")
    @classmethod
    def normalize_url(cls, value):
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.port == 0 or any(c in value for c in "\\?#") or any(c.isspace() for c in value)):
            raise ValueError("Некорректный адрес API")
        if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1", "host.docker.internal"):
            raise ValueError("Для удалённого API нужен HTTPS")
        root = value.rstrip("/").removesuffix("/chat/completions")
        return root if urlsplit(root).path else root + "/v1"

    @model_validator(mode="after")
    def check_key(self):
        if self.api_key:
            token = self.api_key.get_secret_value()
            if self.clear_key or not token.isascii() or not token.isprintable() or " " in token:
                raise ValueError("Некорректный ключ")
        return self


class APISettings(APIEndpoint):
    model: str = Field(min_length=1, max_length=180, pattern=r"^\S+$")


@dataclass(frozen=True)
class Connection:
    model: str | None
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    needs_key: bool = False

    def public(self):
        return {"provider":"openai" if self.base_url else "ollama", "model":self.model,
                "base_url":self.base_url, "has_key":bool(self.api_key), "needs_key":self.needs_key}


class ProjectConnections:
    def __init__(self):
        self.keys = WeakKeyDictionary()
        self.lock = RLock()

    def get(self, store):
        with self.lock:
            config = store.setting("openai")
            if not config:
                return Connection(store.setting("model"))
            data = json.loads(config)
            url, key = self.keys.get(store, ("", ""))
            if url != data["base_url"]:
                key = ""
            return Connection(data["model"], data["base_url"], key, data["requires_key"] and not key)

    def preview(self, store, settings):
        old = self.get(store)
        same = old.base_url == settings.base_url
        key = old.api_key if same and not settings.clear_key else ""
        if settings.api_key:
            key = settings.api_key.get_secret_value()
        needs_key = same and old.needs_key and not key and not settings.clear_key
        return Connection(old.model if same else None, settings.base_url, key, needs_key)

    def save(self, store, settings):
        with self.lock:
            pending = self.preview(store, settings)
            required = bool(pending.api_key) or pending.needs_key
            store.set_setting("openai", json.dumps({"base_url":settings.base_url,
                              "model":settings.model, "requires_key":required}))
            self.keys[store] = (settings.base_url, pending.api_key)
            return self.get(store).public()

    def use_ollama(self, store, model):
        with self.lock:
            store.set_setting("model", model)
            store.set_setting("openai", "")
            self.keys.pop(store, None)


def discover_models(connection):
    """Read the provider catalogue without changing the project's active connection."""
    if connection.needs_key:
        raise RuntimeError("Введи ключ API заново или выбери «Удалить ключ».")
    headers = {"Authorization":"Bearer " + connection.api_key} if connection.api_key else {}
    try:
        with httpx.Client(headers=headers, timeout=8, follow_redirects=False, trust_env=False) as http:
            response = http.get(connection.base_url + "/models")
            if response.status_code in (401, 403):
                raise RuntimeError("Провайдер отклонил запрос списка моделей. Проверь ключ и права доступа.")
            if response.status_code == 429:
                raise RuntimeError("Достигнут лимит запросов. Обнови список позже.")
            response.raise_for_status()
            items = response.json()["data"]
            if not isinstance(items, list):
                raise ValueError
    except httpx.HTTPError:
        raise RuntimeError("Не удалось получить список моделей. Проверь адрес API и доступность сервера.") from None
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("Провайдер вернул список моделей в неизвестном формате.") from None
    models = list(dict.fromkeys(item["id"] for item in items if isinstance(item, dict)
                  and isinstance(item.get("id"), str) and re.fullmatch(r"\S{1,180}", item["id"])
                  and item["id"].isprintable() and item["id"] != connection.api_key))
    # The standard catalogue does not guarantee a chat capability flag.
    selected = connection.model if connection.model in models else next(
        (name for name in models if not re.search(
            r"embed|rerank|whisper|transcrib|moderation|dall-e|(?:^|[-/_.])(tts|image|audio|realtime|sora)(?:$|[-/_.])",
            name, re.I)), None)
    return {"models": models, "selected": selected}


def complete(connection, messages, schema):
    """Use Chat Completions with structured output or plain JSON for simpler servers."""
    headers = {"Authorization":"Bearer " + connection.api_key} if connection.api_key else {}
    body = {"model":connection.model, "stream":False, "messages":messages,
            "response_format":{"type":"json_schema","json_schema":{"name":"LocatorResult","schema":schema}}}
    try:
        with httpx.Client(headers=headers, timeout=90, follow_redirects=False, trust_env=False) as http:
            url = connection.base_url + "/chat/completions"
            response = http.post(url, json=body)
            if response.status_code in (400, 422) and any(
                word in response.text.lower() for word in ("response_format", "json_schema", "structured output")
            ):
                body.pop("response_format")
                body["messages"] = [{**messages[0], "content":messages[0]["content"] +
                                    "\nВерни только JSON по схеме " + json.dumps(schema)}, *messages[1:]]
                response = http.post(url, json=body)
            if response.status_code in (401,403):
                raise RuntimeError("API отклонил запрос. Проверь ключ и доступ к модели.")
            if response.status_code == 429:
                raise RuntimeError("Достигнут лимит запросов к модели. Повтори позже.")
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return json.loads(content)
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"API модели вернул HTTP {exc.response.status_code}. Проверь адрес и модель.") from None
    except httpx.HTTPError:
        raise RuntimeError("Не удалось подключиться к API модели. Проверь адрес и доступность сервера.") from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise RuntimeError("Модель не вернула ожидаемый JSON. Проверь поддержку Chat Completions.") from None
