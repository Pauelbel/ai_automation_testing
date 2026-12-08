import json
import os

import httpx
from pydantic import ValidationError

from .schema import Locator
from .ai_provider import complete
from .locator_options import anchored_xpath, stable_id
from .prompts import PROMPTS

OLLAMA = os.getenv("QA_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")


def models():
    try:
        with httpx.Client(base_url=OLLAMA, timeout=3, trust_env=False) as http:
            response = http.get("/v1/models")
            response.raise_for_status()
            return [item["id"] for item in response.json()["data"] if isinstance(item.get("id"), str)]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise RuntimeError("Ollama не ответила на запрос списка моделей. Запустите её на этом ПК.") from None


def locators_from_dom(model, context, *, prompt=None, connection=None):
    compatible = connection and connection.base_url
    if not compatible and (model.endswith((":cloud", "-cloud")) or model not in models()):
        raise RuntimeError("Выбранная локальная модель недоступна.")
    kinds = ["role","text","label","placeholder","test_id","title","alt","css","id","xpath"]
    fields = {"by":{"type":"string","enum":kinds}, "value":{"type":"string","maxLength":300},
              "name":{"type":"string","maxLength":180}, "scope":{"type":"string","maxLength":160},
              "reason":{"type":"string","maxLength":180}}
    item = {"type":"object","properties":fields,"required":list(fields),"additionalProperties":False}
    minimum = 0 if "search" in context else 3
    schema = {"type":"object","properties":{"locators":{"type":"array","items":item,"minItems":minimum,"maxItems":4}},
              "required":["locators"],"additionalProperties":False}
    request = {"model":model, "stream":False, "think":False, "format":schema,
               "options":{"temperature":0,"num_predict":900},
               "messages":[
                   {"role":"system","content":prompt or PROMPTS["live"]["default"]},
                   {"role":"user","content":json.dumps(context,ensure_ascii=False)}]}
    try:
        if compatible:
            items=complete(connection, request["messages"], schema)["locators"]
        else:
            with httpx.Client(base_url=OLLAMA,timeout=60,trust_env=False) as http:
                response=http.post("/api/chat",json=request)
                response.raise_for_status()
                items=json.loads(response.json()["message"]["content"])["locators"]
        if not isinstance(items,list):
            raise ValueError
    except (httpx.HTTPError,ValueError,KeyError,TypeError):
        raise RuntimeError("Не удалось получить варианты от модели. Попробуй ещё раз.") from None
    proposals=[]
    for data in items[:4]:
        if not isinstance(data,dict) or not all(isinstance(data.get(k),str) for k in fields):
            continue
        scope=data["scope"].strip()
        by, value = data["by"], data["value"].strip()
        if any(">>" in css or "=" in css.split("[",1)[0] or css.startswith(("/",".."))
               for css in (scope, value if by=="css" else "")):
            continue
        if by == "id":
            identifier = value.removeprefix("#")
            if not stable_id(identifier):
                continue
            by, value = "css", "#" + identifier
        elif by == "xpath":
            path = value.removeprefix("xpath=")
            if scope or not anchored_xpath(path):
                continue
            by, value = "css", "xpath=" + path
        try:
            locator=Locator(by=by,value=value,name=(data["name"] or None) if by=="role" else None,
                            within=Locator(by="css",value=scope) if scope else None)
        except ValidationError:
            continue
        proposals.append({"locator":locator.model_dump(exclude_none=True),"reason":data["reason"][:180]})
    return proposals


def propose(model, data, *, prompt=None, connection=None):
    compatible = connection and connection.base_url
    if not compatible and model not in models():
        raise RuntimeError("Выбранная модель не установлена в Ollama.")
    context = {"locator": data.locator.model_dump(), "intent": data.description, "excerpt": data.excerpt}
    schema = {"type":"object","properties":{
        "by":{"type":"string","enum":["role","text","label","placeholder","test_id","title","alt","css"]},
        "value":{"type":"string"},"name":{"type":["string","null"]},"exact":{"type":"boolean"}
        }, "required":["by","value","name","exact"],"additionalProperties":False}
    request = {
        "model": model, "stream": False, "temperature": 0.1, "max_tokens": 400,
        "response_format": {"type":"json_schema","json_schema":{"name":"Locator","schema":schema}},
        "messages": [
            {"role":"system","content":prompt or PROMPTS["repair"]["default"]},
            {"role":"user","content":json.dumps(context, ensure_ascii=False)},
        ],
    }
    if compatible:
        try:
            return Locator.model_validate(complete(connection, request["messages"], schema))
        except ValidationError:
            raise RuntimeError("Модель вернула некорректный локатор. Тест не изменён.") from None
    try:
        with httpx.Client(base_url=OLLAMA, timeout=90, trust_env=False) as http:
            response = http.post("/v1/chat/completions", json=request)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return Locator.model_validate_json(content)
    except httpx.TimeoutException:
        raise RuntimeError("Ollama не успела ответить. Попробуйте меньшую модель.") from None
    except (httpx.HTTPError, ValidationError, ValueError, KeyError, TypeError, IndexError):
        raise RuntimeError("Ollama не вернула локатор в нужном формате. Тест не изменён.") from None
