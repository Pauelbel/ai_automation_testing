
from datetime import datetime, timezone
from pathlib import Path
import os
import re
from threading import Lock
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from playwright.sync_api import Error as BrowserError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles

from . import ollama
from .execution import assert_host, execute, render_report, verify_locator
from .recording import Recorder
from .schema import Key, ModelSettings, RecordingRequest, RecordingSave, RunRequest, Scenario, Suggestion, origin
from .store import Store

STATIC = Path(__file__).with_name("static")


def create_app(data_dir=None, channel=None):
    data = Path(data_dir or os.environ.get("QA_DATA_DIR", ".qa-data")).resolve()
    store = Store(data / "index.sqlite3")
    recorder = Recorder()
    run_lock = Lock()
    channel = (channel if channel is not None else os.environ.get("QA_BROWSER", "msedge" if os.name == "nt" else ""))
    if channel not in {"", "chrome", "msedge"}:
        raise ValueError("QA_BROWSER должен быть chrome, msedge или пустым для Chromium.")

    app = FastAPI(title="AI Automation Testing")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            allowed = str(request.base_url).rstrip("/")
            source = request.headers.get("origin")
            if (source is not None and source != allowed) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail":"Запрос с другой страницы не разрешён."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(RequestValidationError)
    def invalid_data(request, exc):
        fields = [".".join(str(piece) for piece in mistake["loc"] if piece != "body")
                  for mistake in exc.errors()]
        return JSONResponse({"detail":"Проверьте поля: " + ", ".join(filter(None, fields))}, status_code=422)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/demo")
    def demo():
        return FileResponse(STATIC / "demo.html")

    @app.get("/api/cases")
    def list_cases():
        return store.all("cases")

    @app.post("/api/cases", status_code=201)
    def create_case(payload:Scenario):
        try:
            return {"id":store.save_case(payload), **payload.model_dump()}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.put("/api/cases/{key}")
    def edit_case(key:Key, payload:Scenario):
        try:
            return {"id":store.save_case(payload, key), **payload.model_dump()}
        except KeyError:
            raise HTTPException(404, "Тест не найден.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.delete("/api/cases/{key}")
    def delete_case(key:Key):
        try:
            store.delete_case(key)
            return {"deleted":True}
        except KeyError:
            raise HTTPException(404, "Тест не найден.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/demo-case", status_code=201)
    def demo_case(request:Request):
        url = str(request.base_url).rstrip("/") + "/demo"
        payload = Scenario.model_validate({"name":"Демо: включить режим проверки", "url":url, "steps":[
            {"action":"goto", "title":"Открыть демонстрационную страницу", "value":url},
            {"action":"click","title":"Нажать «Включить проверку»","locator":{"by":"role","value":"button","name":"Включить проверку"}},
            {"action":"has_text","title":"Проверить, что интерфейс подтвердил запуск",
             "locator":{"by":"role","value":"status"}, "value":"Проверка включена"},
        ]})
        return create_case(payload)

    @app.get("/api/recording")
    def recording_status():
        return {"status":recorder.status()}

    @app.post("/api/recording/start")
    def begin_recording(payload:RecordingRequest):
        try:
            recorder.start(payload.url, channel)
            return {"status":"recording"}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.post("/api/recording/finish", status_code=201)
    def finish_recording(payload:RecordingSave):
        try:
            case = recorder.finish(payload.name)
            return {"id":store.save_case(case), **case.model_dump()}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.delete("/api/recording")
    def cancel_recording():
        try:
            recorder.cancel()
            return {"status":"idle"}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/runs")
    def runs():
        return store.all("runs")

    @app.post("/api/runs", status_code=201)
    def start_run(payload:RunRequest):
        selection = []
        for key in dict.fromkeys(payload.tests):
            case = store.case(key)
            if case is None or case.role != "test":
                raise HTTPException(422, "Выберите тесты, а не предусловия.")
            before = store.case(case.precondition) if case.precondition else None
            try:
                assert_host(case, before)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            selection.append((key, case, before))
        if sum(len(case.steps) + (len(before.steps) if before else 0) for _, case, before in selection) > 160:
            raise HTTPException(422, "Не больше 160 шагов в одном запуске. Разбейте прогон на части.")
        if not run_lock.acquire(blocking=False):
            raise HTTPException(409, "Дождитесь окончания текущего прогона.")
        key = uuid4().hex
        run_dir = data / "runs" / key
        result = {"date":datetime.now(timezone.utc).isoformat(), "tests":[],
                  "report":False, "error":None}
        try:
            try:
                result["tests"] = execute(run_dir, selection, channel, payload.headed)
            except (BrowserError, OSError):
                result["error"] = "Прогон прерван. Проверьте браузер и доступ к каталогу результатов."
            if result["tests"]:
                try:
                    render_report(run_dir)
                    result["report"] = True
                except (RuntimeError, OSError) as exc:
                    result["error"] = str(exc) if isinstance(exc, RuntimeError) else "Не удалось записать HTML-отчёт."
            store.save_run(key, result)
            return {"id":key, **result}
        finally:
            run_lock.release()

    @app.get("/api/runs/{key}/report")
    def download(key:Key):
        path = data / "runs" / key / "report.html"
        if not path.is_file():
            raise HTTPException(404, "HTML-отчёт не найден.")
        return FileResponse(path, filename=f"allure-{key[:8]}.html", media_type="text/html")

    @app.get("/api/runs/{key}/screenshot/{name}")
    def screenshot(key:Key, name:str):
        path = data / "runs" / key / "allure-results" / name
        if not re.fullmatch(r"[a-f0-9]{32}-attachment\.png", name) or not path.is_file():
            raise HTTPException(404, "Скриншот не найден.")
        return FileResponse(path, media_type="image/png")

    @app.get("/api/ollama/models")
    def model_list():
        try:
            return {"models":ollama.models(), "selected":store.setting("model"), "error":None}
        except RuntimeError as exc:
            return {"models":[], "selected":store.setting("model"), "error":str(exc)}

    @app.put("/api/ollama/model")
    def set_model(data:ModelSettings):
        try:
            if data.model not in ollama.models():
                raise HTTPException(422, "Модель не установлена в Ollama.")
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None
        store.set_setting("model", data.model)
        return {"selected":data.model}

    @app.post("/api/ollama/suggest")
    def suggest(payload:Suggestion):
        current = store.setting("model")
        if not current:
            raise HTTPException(409, "Сначала выберите установленную модель Ollama.")
        try:
            origin(payload.url)
            candidate = ollama.propose(current, payload)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None
        try:
            check = verify_locator(payload.url, candidate, channel)
        except BrowserError:
            check = {"matches":None, "visible":False}
        return {"candidate":candidate.model_dump(), "verification":check}

    return app


app = create_app()
