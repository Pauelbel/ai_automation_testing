"""Project connections with encrypted, endpoint-specific API keys."""
import json
import re
import ssl
from contextlib import contextmanager
from dataclasses import dataclass, field
from ipaddress import ip_address
from threading import RLock
from urllib.parse import urlsplit

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator

from .passwords import PasswordError, seal_api_key, unseal_api_key
from .schema import Strict


class APIEndpoint(Strict):
    base_url: str = Field(min_length=8, max_length=1024)
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    clear_key: bool = False
    verify_tls: bool = Field(default=False, strict=True)

    def tls_for(self, previous_url, previous_choice):
        if self.base_url == previous_url and "verify_tls" not in self.model_fields_set:
            return previous_choice
        return self.verify_tls

    @field_validator("base_url")
    @classmethod
    def normalize_url(cls, value):
        value = value.strip()
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.port == 0 or any(c in value for c in "\\?#") or any(c.isspace() for c in value)):
            raise ValueError("Некорректный адрес API")
        try:
            address = ip_address(parts.hostname)
        except ValueError:
            address = None
        if address and address.is_link_local:
            raise ValueError("Служебный адрес недоступен для подключения модели")
        root = value.rstrip("/").removesuffix("/chat/completions")
        return root if urlsplit(root).path else root + "/v1"

    @model_validator(mode="after")
    def check_key(self):
        if self.api_key:
            token = self.api_key.get_secret_value()
            if self.clear_key or not token.isascii() or not token.isprintable() or " " in token:
                raise ValueError("Некорректный ключ")
        return self


def valid_model_id(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 200
            and value.isprintable() and len(value.encode("utf-16-le")) <= 400)


class APISettings(APIEndpoint):
    model: str = Field(min_length=1, max_length=200)

    @field_validator("model")
    @classmethod
    def check_model(cls, value):
        if not valid_model_id(value):
            raise ValueError("Некорректное имя модели.")
        return value


@dataclass(frozen=True)
class Connection:
    model: str | None
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    needs_key: bool = False
    verify_tls: bool = False

    def public(self):
        return {"provider":"openai" if self.base_url else "ollama", "model":self.model,
                "base_url":self.base_url, "has_key":bool(self.api_key), "needs_key":self.needs_key,
                "verify_tls":self.verify_tls}


class ProjectConnections:
    def __init__(self):
        self.lock = RLock()

    def get(self, store):
        with self.lock:
            settings = store.settings("openai", "model")
            if not settings.get("openai"):
                return Connection(settings.get("model"))
            return self._connection(store, json.loads(settings["openai"]))

    @staticmethod
    def _connection(store, data):
        key = ""
        if data.get("key_token"):
            try:
                key = unseal_api_key(data["key_token"], store.path.parent, data["base_url"])
            except PasswordError:
                return Connection(data["model"], data["base_url"], needs_key=True,
                                  verify_tls=data.get("verify_tls", False))
        return Connection(data["model"], data["base_url"], key, data["requires_key"] and not key,
                          data.get("verify_tls", False))

    def settings(self, store):
        with self.lock, store.connect() as db:
            models = [{"id":key, "base_url":url, "model":model} for key,url,model in db.execute(
                "SELECT id,base_url,model FROM ai_models ORDER BY base_url,model")]
            return {**self.get(store).public(), "saved_models":models}

    def preview(self, store, settings):
        config = store.setting("ai_endpoint:" + settings.base_url)
        old = self._connection(store, json.loads(config)) if config else Connection(None)
        same = old.base_url == settings.base_url
        key = old.api_key if same and not settings.clear_key else ""
        if settings.api_key:
            key = settings.api_key.get_secret_value()
        needs_key = same and old.needs_key and not key and not settings.clear_key
        return Connection(old.model if same else None, settings.base_url, key, needs_key,
                          settings.tls_for(old.base_url, old.verify_tls))

    def save(self, store, settings):
        with self.lock, store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            endpoint_key = "ai_endpoint:" + settings.base_url
            row = db.execute("SELECT value FROM settings WHERE key=?", (endpoint_key,)).fetchone()
            previous = json.loads(row[0]) if row else {}
            verify_tls = settings.tls_for(previous.get("base_url"), previous.get("verify_tls", False))
            config = {"base_url":settings.base_url, "model":settings.model,
                      "requires_key":False, "verify_tls":verify_tls}
            if settings.api_key:
                config["key_token"] = seal_api_key(settings.api_key.get_secret_value(), store.path.parent,
                                                   settings.base_url)
                config["requires_key"] = True
            elif not settings.clear_key and previous.get("base_url") == settings.base_url:
                config["key_token"] = previous.get("key_token")
                config["requires_key"] = previous.get("requires_key", False)
            self._activate(db, settings.base_url, settings.model, config)

    def use_ollama(self, store, model):
        with self.lock, store.connect() as db:
            self._activate(db, "", model, None)

    @staticmethod
    def _activate(db, base_url, model, config):
        db.execute("INSERT OR IGNORE INTO ai_models(base_url,model) VALUES(?,?)", (base_url, model))
        active = json.dumps({**config, "model":model}) if config is not None else ""
        provider_setting = ("ai_endpoint:" + base_url, active) if config is not None else ("model", model)
        db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", [provider_setting, ("openai", active)])

    def select(self, store, key):
        with self.lock, store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT base_url,model FROM ai_models WHERE id=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            url, model = row
            config = None
            if url:
                raw, = db.execute("SELECT value FROM settings WHERE key=?", ("ai_endpoint:" + url,)).fetchone()
                config = json.loads(raw)
            self._activate(db, url, model, config)


@contextmanager
def provider_client(connection, timeout=30):
    if connection.needs_key:
        raise RuntimeError("Введи ключ API заново или выбери «Удалить ключ».")
    headers = {"Authorization":"Bearer " + connection.api_key} if connection.api_key else {}
    try:
        url = httpx.URL(connection.base_url)
        if url.scheme == "http" and url.host == "localhost":
            url = url.copy_with(host="127.0.0.1")
        # Retain public roots and include corporate CAs trusted by Windows.
        tls = False
        if connection.verify_tls:
            tls = httpx.create_ssl_context(trust_env=False)
            tls.load_default_certs()
        with httpx.Client(base_url=url, headers=headers, timeout=timeout, verify=tls,
                          follow_redirects=False, trust_env=False) as http:
            yield http
    except httpx.TimeoutException:
        raise RuntimeError(f"Сервер модели не ответил за {timeout} с. Повтори запрос позже.") from None
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401,403):
            raise RuntimeError("Сервер отклонил запрос. Проверь ключ API и права доступа.") from None
        if status == 429:
            raise RuntimeError("Достигнут лимит запросов к модели. Повтори позже.") from None
        if status in (404,405) and exc.request.method=="GET":
            raise RuntimeError("По этому адресу список моделей недоступен. Проверь базовый URL.") from None
        raise RuntimeError(f"Сервер модели вернул HTTP {status}. Проверь адрес API и модель.") from None
    except httpx.ConnectError as exc:
        if isinstance(exc.__cause__, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
            raise RuntimeError("Не удалось проверить сертификат сервера. Проверь доверенные сертификаты на этом ПК.") from None
        raise RuntimeError("Не удалось подключиться к серверу модели. Проверь адрес, порт и подключение к сети.") from None
    except (httpx.HTTPError, httpx.InvalidURL, ssl.SSLError):
        raise RuntimeError("Не удалось выполнить запрос. Проверь адрес API и доступность сервера.") from None


def discover_models(connection):
    """Read the provider catalogue without changing the project's active connection."""
    try:
        with provider_client(connection) as http:
            items = http.get("models").raise_for_status().json()["data"]
            if not isinstance(items, list):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("Провайдер вернул список моделей в неизвестном формате.") from None
    models = []
    for item in items:
        name = item.get("id") if isinstance(item, dict) else None
        if not valid_model_id(name) or name in models or name == connection.api_key:
            continue
        models.append(name)
        if len(models) == 128:
            break
    # The standard catalogue does not guarantee a chat capability flag.
    selected = connection.model if connection.model in models else next(
        (name for name in models if not re.search(
            r"embed|rerank|whisper|transcrib|moderation|dall-e|(?:^|[-/_.])(tts|image|audio|realtime|sora)(?:$|[-/_.])",
            name, re.I)), None)
    return {"models": models, "selected": selected}


def probe_model(connection, model):
    """Test Chat Completions without sending any project or page content."""
    with provider_client(connection) as http:
        for limit in (256, 1024):
            body = {"model":model, "stream":False, "max_tokens":limit,
                    "messages":[{"role":"user","content":"Ответь одним словом: готово."}]}
            try:
                response = http.post("chat/completions", json=body).raise_for_status()
                choice = response.json()["choices"][0]
                content = choice["message"].get("content")
                if isinstance(content, str) and content.strip():
                    return
                if choice.get("finish_reason") != "length":
                    break
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                break
    raise RuntimeError("Модель не вернула текстовый ответ. Проверь имя модели и поддержку Chat Completions.")


def complete(connection, messages, schema):
    """Use Chat Completions with structured output or plain JSON for simpler servers."""
    body = {"model":connection.model, "stream":False, "messages":messages,
            "response_format":{"type":"json_schema","json_schema":{"name":schema.get("title","LocatorResult"),"schema":schema}}}
    try:
        with provider_client(connection, timeout=90) as http:
            url = "chat/completions"
            response = http.post(url, json=body)
            if response.status_code in (400, 422) and any(
                word in response.text.lower() for word in ("response_format", "json_schema", "structured output")
            ):
                body.pop("response_format")
                body["messages"] = [{**messages[0], "content":messages[0]["content"] +
                                    "\nВерни только JSON по схеме " + json.dumps(schema)}, *messages[1:]]
                response = http.post(url, json=body)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return json.loads(content)
    except (ValueError, KeyError, IndexError, TypeError):
        raise RuntimeError("Модель не вернула ожидаемый JSON. Проверь поддержку Chat Completions.") from None
