
import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import re
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from playwright.sync_api import Error as BrowserError
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles

from . import manual, ollama
from .passwords import PasswordError
from .guided import parse_guided_case
from .recording import parse_recording
from .schema import CasePatch, CodeEdit, ConditionAssignment, RecordedFill, RecordedStepEdit, ScenarioFields
from .store import CaseConflict
from .schema import FolderCreate, FolderMove, FolderPlacement
from .schema import VariableCreate, VariableEdit
from .ai_provider import APIEndpoint, APISettings, ProjectConnections, discover_models, probe_model
from .prompts import PROMPTS, prompt_info, system_prompt
from .schema import AllureTemplate, LocatorLookup, ProjectConfig, PromptEdit, WaitSettings
from .browsers import BROWSERS, inventory
from .compact_report import render_compact_report
from .test_export import build_test_archive
from .stabilization import inspect_step
from .schema import EditorSuggestion, LocatorReplay
from .execution import case_browser, execute, now as now_ms, render_report, verify_locator, write_case_result
from .workspace import DEFAULT_PROJECT, Workspace
from .schema import BrowserSettings, Key, Locator, LocatorBatch, LocatorChoice, ModelSettings, NamedItem, RecorderTool, RecordingRequest, RecordingSave, RunRequest, Scenario, Suggestion, origin


STATIC = Path(__file__).with_name("static")


def create_app(data_dir=None, channel=None):
    data = Path(data_dir or os.environ.get("QA_DATA_DIR", ".qa-data")).resolve()
    workspace = Workspace(data)
    connections = ProjectConnections()
    run_lock = Lock()
    progress_lock = Lock()
    active_runs = {}
    channel = (channel if channel is not None else os.environ.get("QA_BROWSER", "msedge" if os.name == "nt" else ""))
    channel = channel or "chromium"
    if channel not in BROWSERS:
        raise ValueError("QA_BROWSER: msedge, chrome, chromium или firefox.")

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            # Signal all owned browsers before waiting for a worker to flush its draft.
            recorders = list(workspace.recorders.values())
            for recorder in recorders:
                recorder.stop(app_shutdown=True)
            for recorder in recorders:
                recorder.wait_for_shutdown()

    app = FastAPI(title="AI Automation Testing", lifespan=lifespan)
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

    def project_key(request: Request):
        key = request.headers.get("x-qa-project") or request.query_params.get("project") or DEFAULT_PROJECT
        try:
            with workspace.use(key):
                yield key
        except KeyError:
            raise HTTPException(404, "Проект не найден.") from None

    # workspace.use opens both resources and prevents their removal until the request ends.
    def get_store(key=Depends(project_key)):
        return workspace.stores[key]

    def get_recorder(key=Depends(project_key)):
        return workspace.recorders[key]

    @app.get("/api/projects")
    def projects():
        return workspace.list()

    @app.post("/api/projects", status_code=201)
    def create_project(payload: NamedItem):
        return workspace.create(payload.name)

    @app.delete("/api/projects/{key}")
    def delete_project(key: Key):
        if not run_lock.acquire(blocking=False):
            raise HTTPException(409, "Дождитесь окончания прогона.")
        try:
            workspace.delete(key)
        except KeyError:
            raise HTTPException(404, "Проект не найден.") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(503, "Не удалось удалить файлы проекта. Закройте открытые файлы и повторите удаление.") from None
        finally:
            run_lock.release()
        return {"deleted": True}

    @app.get("/api/variables")
    def variables(store=Depends(get_store)):
        return store.variables()

    def write_variable(store, payload, key=None):
        value = payload.value.get_secret_value() if payload.value is not None else None
        try:
            return store.save_variable(payload.name, value, key)
        except KeyError:
            raise HTTPException(404, "Переменная не найдена.") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except PasswordError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.post("/api/variables", status_code=201)
    def create_variable(payload: VariableCreate, store=Depends(get_store)):
        return write_variable(store, payload)

    @app.put("/api/variables/{key}")
    def edit_variable(key: Key, payload: VariableEdit, store=Depends(get_store)):
        return write_variable(store, payload, key)

    @app.delete("/api/variables/{key}")
    def delete_variable(key: Key, store=Depends(get_store)):
        try:
            store.delete_variable(key)
        except KeyError:
            raise HTTPException(404, "Переменная не найдена.") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"deleted": True}

    @app.get("/api/folders")
    @app.get("/api/groups")
    def groups(store=Depends(get_store)):
        return store.groups()

    @app.post("/api/folders", status_code=201)
    @app.post("/api/groups", status_code=201)
    def create_group(payload: FolderCreate, store=Depends(get_store)):
        try:
            return store.save_group(payload.name, payload.parent_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.patch("/api/folders/{key}")
    def place_folder(key: Key, payload: FolderPlacement, store=Depends(get_store)):
        try:
            store.place_group(key, payload.parent_id, payload.before_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"moved": True}

    @app.delete("/api/folders/{key}")
    @app.delete("/api/groups/{key}")
    def delete_group(key: Key, store=Depends(get_store)):
        try:
            store.delete_group(key)
        except KeyError:
            raise HTTPException(404, "Группа не найдена.") from None
        return {"deleted": True}

    @app.get("/api/settings/prompts")
    def list_prompts(store=Depends(get_store)):
        return [prompt_info(store, key) for key in PROMPTS]

    @app.put("/api/settings/prompts/{key}")
    def save_prompt(key:str, payload:PromptEdit, store=Depends(get_store)):
        if key not in PROMPTS:
            raise HTTPException(404, "Системный промпт не найден.")
        value = payload.text or ""
        store.set_setting("prompt." + key, "" if value == PROMPTS[key]["default"] else value)
        return prompt_info(store, key)

    # Browser discovery is machine-wide and may outlive the tab that requested it.
    # Finish it before acquiring the project, so leaving settings doesn't keep it busy.
    def browser_options():
        return inventory()

    @app.get("/api/settings/browsers")
    def get_browser_settings(options=Depends(browser_options), store=Depends(get_store)):
        return {**store.browser_settings(channel).model_dump(), "options":options,
                "wait_defaults":WaitSettings().model_dump()}

    @app.put("/api/settings/browsers")
    def set_browser_settings(payload:BrowserSettings, store=Depends(get_store)):
        available = {item["id"] for item in inventory() if item["installed"]}
        if payload.browser not in available:
            raise HTTPException(422, "Выберите установленный браузер для записи и прогона.")
        store.set_setting("browsers", payload.model_dump_json())
        return payload

    @app.post("/api/code/steps")
    def preview_steps(payload:CodeEdit, recorder=Depends(get_recorder), store=Depends(get_store)):
        try:
            if payload.live:
                return recorder.edit_code(payload.source, version=payload.version)
            parsed = parse_recording(payload.source, payload.url, "Редактор", project_dir=store.path.parent,
                                     originals=payload.originals)
            return {"steps":parsed.steps}
        except (ValueError, PasswordError) as exc:
            raise HTTPException(422, str(exc)) from None
        except (RuntimeError, OSError):
            raise HTTPException(503, "Не удалось применить изменения в браузере записи.") from None

    @app.get("/api/cases")
    def list_cases(store=Depends(get_store)):
        return store.all("cases")

    @app.get("/api/export/tests.zip", response_class=Response)
    def export_tests(store=Depends(get_store)):
        try:
            cases = store.export_cases()
            names = {item["id"]: item["name"] for item in store.variables()}
            archive = build_test_archive(cases, store.browser_settings(channel), names)
        except ValidationError:
            raise HTTPException(422, "Проверьте сохранённые сценарии и настройки браузера.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return Response(archive, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="playwright-tests.zip"',
            "Cache-Control": "no-store",
        })

    @app.get("/api/case-page")
    def case_page(folder: str = Query(default="unfiled", pattern=r"^(unfiled|all|[a-f0-9]{32})$"),
                  page: int = Query(default=1, ge=1), size: int = Query(default=50, ge=1, le=100),
                  store=Depends(get_store)):
        try:
            return store.case_page(folder, page, size)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/conditions")
    def list_conditions(store=Depends(get_store)):
        return store.conditions()

    @app.get("/api/cases/{key}")
    def get_case(key: Key, store=Depends(get_store)):
        case = store.case(key)
        if case is None:
            raise HTTPException(404, "Сценарий не найден.")
        return {"id": key, **case.model_dump()}

    @app.post("/api/cases/move")
    def move_cases(payload: FolderMove, store=Depends(get_store)):
        try:
            return {"moved": store.move_tests(payload.tests, payload.folder)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/cases", status_code=201)
    def create_case(payload:Scenario, store=Depends(get_store)):
        try:
            return {"id":store.save_case(payload), **payload.model_dump()}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/conditions/{key}/assign")
    def assign_condition(key: Key, payload: ConditionAssignment, store=Depends(get_store)):
        try:
            store.assign_condition(key, payload.tests, payload.assigned)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"updated": len(set(payload.tests))}

    def update_case(key, payload, store):
        try:
            return {"id":key, **store.edit_case(key, payload).model_dump()}
        except KeyError:
            raise HTTPException(404, "Тест не найден.") from None
        except CaseConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.put("/api/cases/{key}")
    def edit_case(key:Key, payload:ScenarioFields, store=Depends(get_store)):
        return update_case(key, payload, store)

    @app.patch("/api/cases/{key}")
    def patch_case(key:Key, payload:CasePatch, store=Depends(get_store)):
        return update_case(key, payload, store)

    @app.delete("/api/cases/{key}")
    def delete_case(key:Key, store=Depends(get_store)):
        try:
            store.delete_case(key)
            return {"deleted":True}
        except KeyError:
            raise HTTPException(404, "Тест не найден.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/demo-case", status_code=201)
    def demo_case(request:Request, store=Depends(get_store)):
        url = os.environ.get("QA_DEMO_ORIGIN", str(request.base_url)).rstrip("/") + "/demo"
        payload = Scenario.model_validate({"name":"Демо: включить режим проверки", "url":url, "steps":[
            {"action":"goto", "title":"Открыть демонстрационную страницу", "value":url},
            {"action":"click","title":"Нажать «Включить проверку»","locator":{"by":"role","value":"button","name":"Включить проверку"}},
            {"action":"has_text","title":"Проверить, что интерфейс подтвердил запуск",
             "locator":{"by":"role","value":"status"}, "value":"Проверка включена"},
        ]})
        return create_case(payload, store)

    def report_template(value):
        try:
            return AllureTemplate(value)
        except ValueError:
            return AllureTemplate.AWESOME

    @app.get("/api/project/config")
    def project_config(store=Depends(get_store)):
        settings = store.settings("stand_url", "additional_urls", "url_names", "allure_template")
        primary = settings.get("stand_url", "")
        additional = json.loads(settings.get("additional_urls", "[]"))
        names = json.loads(settings.get("url_names", "{}"))
        config = {"url":primary, "additional_urls":[url for url in additional if url != primary],
                  "allure_template":report_template(settings.get("allure_template"))}
        visible_names = {url:names[url] for url in [primary, *additional] if url in names}
        if visible_names:
            config["url_names"] = visible_names
        return config

    @app.put("/api/project/config")
    def set_project_config(payload:ProjectConfig, store=Depends(get_store)):
        values = {}
        try:
            for url in payload.additional_urls or []:
                origin(url)
            for url in payload.url_names or {}:
                origin(url)
            if payload.url:
                origin(payload.url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if payload.url is not None:
            values["stand_url"] = payload.url
        if payload.additional_urls is not None:
            values["additional_urls"] = json.dumps(list(dict.fromkeys(
                url for url in payload.additional_urls if url != payload.url)))
        if payload.url_names is not None:
            values["url_names"] = json.dumps({url:name.strip() for url, name in payload.url_names.items()
                                              if name.strip()}, ensure_ascii=False)
        if payload.allure_template is not None:
            values["allure_template"] = payload.allure_template
        if not values:
            raise HTTPException(422, "Укажите URL стенда или шаблон отчёта.")
        store.set_settings(values)
        return project_config(store)

    @app.get("/api/recording")
    def recording_status(recorder=Depends(get_recorder)):
        status = recorder.status()
        return {"status":status, "workflow":"draft", **recorder.live_state()}

    @app.post("/api/recording/check-locator")
    def check_recorded_locator(payload:Locator, recorder=Depends(get_recorder), store=Depends(get_store)):
        return browser_command(recorder,locator=payload.model_dump(),
                               locator_timeout_s=store.browser_settings(channel).locator_timeout_s)

    @app.post("/api/recording/locator-options")
    def locator_options(payload:LocatorLookup, recorder=Depends(get_recorder), store=Depends(get_store)):
        batch = browser_command(recorder, options=payload.model_dump(exclude={"step_title"}), step_title=payload.step_title,
                                locator_timeout_s=store.browser_settings(channel).locator_timeout_s)
        return {**batch, "model":connections.get(store).model}

    @app.post("/api/recording/locator-ai")
    def locator_ai(payload:LocatorBatch, recorder=Depends(get_recorder), store=Depends(get_store)):
        connection = selected_connection(store)
        context = browser_command(recorder, inspect=payload.token)
        try:
            prompt = system_prompt(store, "live")
            choices = ollama.locators_from_dom(connection.model, context, prompt=prompt, connection=connection)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None
        checked = browser_command(recorder, token=payload.token, proposals=choices)
        if len(checked["options"]) < 2 and (choices or "search" not in context):
            context = browser_command(recorder, inspect=payload.token)
            context["failedAttempts"] = checked["rejected"]
            context["alreadyVerified"] = checked.get("model_options", [item["locator"] for item in checked["options"]])
            try:
                more = ollama.locators_from_dom(connection.model, context, prompt=prompt, connection=connection)
            except RuntimeError as exc:
                if not checked["options"]:
                    raise HTTPException(503, str(exc)) from None
            else:
                checked = browser_command(recorder, token=payload.token, proposals=checked["options"] + more)
        return {"token":checked["token"], "options":checked["options"]}

    @app.post("/api/recording/locator-choice")
    def locator_choice(payload:LocatorChoice, recorder=Depends(get_recorder), store=Depends(get_store)):
        return browser_command(recorder, choice=payload.model_dump(),
                               locator_timeout_s=store.browser_settings(channel).locator_timeout_s)

    @app.post("/api/recording/tool")
    def select_tool(payload:RecorderTool, recorder=Depends(get_recorder)):
        return browser_command(recorder, **payload.model_dump(exclude_none=True))

    @app.post("/api/recording/edit-step")
    def edit_recorded_step(payload:RecordedStepEdit, recorder=Depends(get_recorder)):
        return browser_command(recorder, edit_step=payload.model_dump(exclude_none=True))

    @app.post("/api/recording/fill")
    def fill_recorded_field(payload: RecordedFill, recorder=Depends(get_recorder)):
        return browser_command(recorder, fill_variable=payload)

    def browser_command(recorder, **command):
        try:
            return recorder.browser_command(**command)
        except PasswordError as exc:
            raise HTTPException(422, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except (RuntimeError, OSError):
            raise HTTPException(503, "Браузер записи не ответил. Проверьте, что он открыт.") from None

    @app.post("/api/recording/start")
    def begin_recording(payload:RecordingRequest, recorder=Depends(get_recorder), store=Depends(get_store)):
        try:
            if payload.group and not store.folder_exists(payload.group):
                raise ValueError("Папка не найдена в этом проекте.")
            assigned = list(dict.fromkeys(payload.preconditions or ([payload.precondition] if payload.precondition else [])))
            setup, entry_url = store.recording_setup(assigned) if assigned or payload.with_conditions else ([], None)
            url = payload.url if payload.open_after_setup else entry_url or payload.url
            guided = {}
            if payload.guided_case is not None:
                parse_guided_case(payload.guided_case)
                guided["guided_case"] = payload.guided_case
                selected_connection(store)
            recorder.start(url, store.browser_settings(channel).browser, preconditions=assigned,
                           setup=setup, group=payload.group, open_after_setup=payload.open_after_setup, **guided)
            return {"status":"recording"}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.post("/api/recording/stop")
    def stop_recording(recorder=Depends(get_recorder)):
        recorder.stop()
        return {"status":recorder.status(), "workflow":"draft"}

    @app.get("/api/recording/draft")
    def get_draft(recorder=Depends(get_recorder)):
        try:
            return recorder.draft_preview()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/recording/save", status_code=201)
    def save_recording(payload:Scenario, store=Depends(get_store), recorder=Depends(get_recorder)):
        try:
            key = recorder.save(payload, store)
            return {"id":key, **payload.model_dump()}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/recording/finish", status_code=201)
    def finish_recording(payload:RecordingSave, store=Depends(get_store), recorder=Depends(get_recorder)):
        try:
            case, _ = recorder.draft(require_complete=True)
            case.name = payload.name
            key = recorder.save(case, store)
            return {"id":key, **case.model_dump()}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.delete("/api/recording")
    def cancel_recording(recorder=Depends(get_recorder)):
        try:
            recorder.cancel()
            return {"status":"idle"}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/runs")
    def runs(store=Depends(get_store)):
        items = store.all("runs")
        for run in items:
            # Older runs shared one error field for execution and HTML generation.
            if "report_error" not in run and run.get("tests") and not run.get("report"):
                run["report_error"], run["error"] = run.get("error"), None
        return items

    @app.delete("/api/runs/{key}")
    def delete_run(key:Key, store=Depends(get_store)):
        try:
            store.delete_run(key)
        except KeyError:
            raise HTTPException(404, "Прогон не найден.") from None
        except OSError:
            raise HTTPException(503, "Не удалось удалить файлы прогона. Закройте открытые файлы и повторите удаление.") from None
        return {"deleted":True}

    @app.get("/api/runs/progress")
    def run_progress(project=Depends(project_key)):
        with progress_lock:
            return active_runs.get(project, {}).copy()

    @app.post("/api/runs", status_code=201)
    def start_run(payload:RunRequest, project=Depends(project_key), store=Depends(get_store)):
        if not run_lock.acquire(blocking=False):
            raise HTTPException(409, "Дождитесь окончания текущего прогона.")
        try:
            try:
                selection = store.run_selection(payload)
            except PasswordError as exc:
                raise HTTPException(503, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if payload.tests and sum(len(s.steps) for _, case, before, after in selection for s in (case, *before, *after)) > 160:
                raise HTTPException(422, "Не больше 160 шагов в одном запуске. Разбейте прогон на части.")
            template = report_template(store.setting("allure_template"))
            key = uuid4().hex
            run_dir = workspace.folder(project) / "runs" / key
            prefs = store.browser_settings(channel)
            headed = not prefs.headless if payload.headed is None else payload.headed
            result = {"date":datetime.now(timezone.utc).isoformat(), "tests":[],
                      "browser":BROWSERS[prefs.browser], "headless":not headed,
                      "allure_template":template, "report":False, "error":None, "report_error":None}
            statuses = {case_id:"queued" for case_id, *_ in selection}
            with progress_lock:
                active_runs[project] = statuses
            completed = []
            case_start_ms = None
            interrupted = None

            def case_started(case_id):
                nonlocal case_start_ms
                case_start_ms = now_ms()
                with progress_lock:
                    statuses[case_id] = "running"

            def case_finished(summary):
                completed.append(summary)
                with progress_lock:
                    statuses[summary["case_id"]] = summary["status"]

            started = monotonic()
            try:
                result["tests"] = execute(run_dir, selection, prefs.browser, payload.headed,
                    project_dir=store.path.parent,
                    waits=prefs, on_case_start=case_started, on_case_finish=case_finished,
                    screenshot_on_failure=prefs.screenshot_on_failure, video_on_failure=prefs.video_on_failure)
            except (BrowserError, OSError):
                result["error"] = "Прогон прерван. Проверьте установку браузера сценария и доступ к каталогу результатов."
                for case_id, case, *_ in selection:
                    if statuses[case_id] == "running":
                        engine, headless = case_browser(case, prefs.browser, payload.headed, prefs)
                        interrupted = {"case_id":case_id, "name":case.name, "status":"failed",
                                       "error":result["error"], "steps":[], "preconditions":[], "postconditions":[],
                                       "duration_ms":max(0, now_ms() - case_start_ms), "tags":case.tags,
                                       "browser":engine, "headless":headless}
                        case_finished(interrupted)
                result["tests"] = completed
                result["not_started"] = len(selection) - len(completed)
            if result["tests"]:
                if all("browser" in test for test in result["tests"]):
                    result["browser"] = ", ".join(dict.fromkeys(BROWSERS[t["browser"]] for t in result["tests"]))
                    modes = {t["headless"] for t in result["tests"]}
                    result["headless"] = modes.pop() if len(modes) == 1 else None
                try:
                    if interrupted:
                        write_case_result(run_dir / "allure-results", interrupted, case_start_ms)
                    if template == AllureTemplate.COMPACT:
                        duration_ms = round((monotonic() - started) * 1000)
                        name = next(p["name"] for p in workspace.list() if p["id"] == project)
                        groups = {g["id"]:g["name"] for g in store.groups()}
                        by_case = {k:groups.get(case.group) for k, case, *_ in selection}
                        render_compact_report(run_dir, result, name, by_case, duration_ms)
                    else:
                        render_report(run_dir, template)
                    result["report"] = True
                except (RuntimeError, OSError) as exc:
                    result["report_error"] = str(exc) if isinstance(exc, RuntimeError) else "Не удалось записать HTML-отчёт."
            store.save_run(key, result)
            return {"id":key, **result}
        finally:
            with progress_lock:
                active_runs.pop(project, None)
            run_lock.release()

    def report_path(key:Key, project=Depends(project_key)):
        path = workspace.folder(project) / "runs" / key / "report.html"
        if not path.is_file():
            raise HTTPException(404, "HTML-отчёт не найден.")
        return path

    @app.get("/api/runs/{key}/report")
    def download(key:Key, path=Depends(report_path)):
        return FileResponse(path, filename=f"allure-{key[:8]}.html", media_type="text/html")

    @app.get("/api/runs/{key}/report/view", response_class=HTMLResponse)
    def view_report(path=Depends(report_path)):
        # Allure reads browser preferences at startup. Keep them local to this
        # document so the report never needs access to the application's origin.
        storage = """<script>
        for (const name of ['localStorage','sessionStorage']) {
          const data = new Map();
          Object.defineProperty(window, name, {value:{
            getItem: key => data.get(key) ?? null,
            setItem: (key, value) => data.set(key, String(value)),
            removeItem: key => data.delete(key), clear: () => data.clear()
          }});
        }
        </script>"""
        html = path.read_text(encoding="utf-8").replace("<head>", "<head>" + storage, 1)
        return HTMLResponse(html, headers={
            "Content-Disposition":"inline", "Cache-Control":"no-store",
            "Content-Security-Policy":(
                "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' blob: data:; "
                "style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; font-src data:; "
                "connect-src data: blob:; worker-src blob:; form-action 'none'; base-uri 'self'; frame-ancestors 'none'"
            ),
        })

    @app.get("/api/runs/{key}/screenshot/{name}")
    def screenshot(key:Key, name:str, project=Depends(project_key)):
        path = workspace.folder(project) / "runs" / key / "allure-results" / name
        if not re.fullmatch(r"[a-f0-9]{32}-attachment\.png", name) or not path.is_file():
            raise HTTPException(404, "Скриншот не найден.")
        return FileResponse(path, media_type="image/png")

    @app.get("/api/runs/{key}/video/{name}")
    def video(key:Key, name:str, project=Depends(project_key)):
        if not re.fullmatch(r"[a-f0-9]{32}-attachment\.webm", name):
            raise HTTPException(404, "Видео не найдено.")
        path = workspace.folder(project) / "runs" / key / "allure-results" / name
        if not path.is_file():
            raise HTTPException(404, "Видео не найдено.")
        return FileResponse(path, media_type="video/webm")

    def selected_connection(store):
        connection = connections.get(store)
        if not connection.model:
            raise HTTPException(409, "Выбери модель в настройках ИИ.")
        if connection.needs_key:
            raise HTTPException(409, "Введи ключ API заново в настройках ИИ.")
        return connection

    @app.get("/api/manual")
    def list_manual(store=Depends(get_store)):
        return store.manuals()

    @app.get("/api/manual/by-source/{source}")
    def manual_for_source(source: Key, store=Depends(get_store)):
        return store.manual_for_source(source)

    @app.post("/api/manual/generate/{source}")
    def generate_manual(source:Key, store=Depends(get_store)):
        try:
            parts = store.manual_source(source)
        except KeyError:
            raise HTTPException(404, "Автотест не найден.") from None
        try:
            return manual.generate(selected_connection(store), system_prompt(store, "manual"), source, parts)
        except ValueError:
            raise HTTPException(502, "Модель нарушила формат или пропустила проверку. Повтори генерацию.") from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    def write_manual(store, payload, key=None):
        try:
            return {"id":store.save_manual(payload, key)}
        except KeyError:
            raise HTTPException(404, "Тест не найден в проекте.") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/manual", status_code=201)
    def create_manual(payload:manual.ManualCase, store=Depends(get_store)):
        return write_manual(store, payload)

    @app.put("/api/manual/{key}")
    def update_manual(key:Key, payload:manual.ManualCase, store=Depends(get_store)):
        return write_manual(store, payload, key)

    @app.delete("/api/manual/{key}")
    def delete_manual(key:Key, store=Depends(get_store)):
        if not store.delete_manual(key):
            raise HTTPException(404, "Ручной тест не найден.")
        return {"deleted":True}

    @app.get("/api/settings/ai")
    def get_ai_settings(store=Depends(get_store)):
        return connections.settings(store)

    @app.put("/api/settings/ai/saved/{key}")
    def select_saved_model(key:int, store=Depends(get_store)):
        try:
            connections.select(store, key)
        except KeyError:
            raise HTTPException(404, "Модель не найдена в этом проекте.") from None
        return connections.settings(store)

    @app.post("/api/settings/ai/models")
    def list_provider_models(payload:APIEndpoint, store=Depends(get_store)):
        try:
            return discover_models(connections.preview(store, payload))
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.post("/api/settings/ai/probe")
    def check_provider_model(payload:APISettings, store=Depends(get_store)):
        try:
            probe_model(connections.preview(store, payload), payload.model)
            return {"ok":True}
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.put("/api/settings/ai")
    def set_ai_settings(payload:APISettings, store=Depends(get_store)):
        try:
            connections.save(store, payload)
            return connections.settings(store)
        except PasswordError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.get("/api/ollama/models")
    def model_list(store=Depends(get_store)):
        try:
            return {"models":ollama.models(), "selected":store.setting("model"), "error":None}
        except RuntimeError as exc:
            return {"models":[], "selected":store.setting("model"), "error":str(exc)}

    @app.put("/api/ollama/model")
    def set_model(data:ModelSettings, store=Depends(get_store)):
        try:
            if data.model not in ollama.models():
                raise HTTPException(422, "Модель не установлена в Ollama.")
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None
        connections.use_ollama(store, data.model)
        return {"selected":data.model}

    async def watch_replay(request: Request):
        # FastAPI has consumed the request body. Listen for an aborted fetch even
        # while Playwright or a model is blocking in the worker thread.
        stopped = Event()

        async def watch():
            while not stopped.is_set():
                if (await request.receive())["type"] == "http.disconnect":
                    stopped.set()

        task = asyncio.create_task(watch())
        try:
            yield stopped.is_set
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def replay_locator(store, replay, cancelled, candidate=None):
        if not run_lock.acquire(blocking=False):
            raise HTTPException(409, "Дождитесь окончания прогона или подбора локатора.")
        try:
            return inspect_step(store, channel, replay, candidate, cancelled=cancelled)
        except PasswordError as exc:
            raise HTTPException(503, str(exc)) from None
        except BrowserError:
            raise HTTPException(422, "Не удалось проверить элемент. Проверьте браузер, страницу и синтаксис локатора.") from None
        except ValidationError:
            raise HTTPException(422, "Не удалось составить локатор. Проверьте область поиска.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        finally:
            run_lock.release()

    @app.post("/api/locators/stabilize")
    def stabilize(payload: LocatorReplay, store=Depends(get_store), cancelled=Depends(watch_replay, scope="function")):
        return replay_locator(store, payload, cancelled)

    @app.post("/api/ollama/suggest")
    def suggest(payload: EditorSuggestion, store=Depends(get_store), cancelled=Depends(watch_replay, scope="function")):
        connection = selected_connection(store)
        try:
            origin(payload.url)
            # Keep the editor scenario, preceding inputs and credentials local.
            prompt_data = Suggestion(**payload.model_dump(exclude={"replay"}))
            proposal = ollama.propose(connection.model, prompt_data, prompt=system_prompt(store, "repair"), connection=connection)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None
        # A repair replaces just the selector. Verify it with the same scope and filters as playback.
        candidate = proposal.model_copy(update={
            "within":payload.locator.within, "has":payload.locator.has, "has_text":payload.locator.has_text
        })
        try:
            check = (replay_locator(store, payload.replay, cancelled, candidate) if payload.replay
                     else verify_locator(payload.url, candidate, store.browser_settings(channel)))
        except BrowserError:
            check = {"matches":None, "visible":False}
        return {"candidate":candidate.model_dump(), "verification":check}

    return app


app = create_app()
