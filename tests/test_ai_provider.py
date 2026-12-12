import json
import ssl
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from qa_app.main import create_app


SETTINGS = "/api/settings/ai"
CONFIG = {"base_url":"https://models.example/v1/", "model":"test/chat"}
ACTION = {"url":"http://localhost/demo", "locator":{"by":"css","value":"#go"}, "description":"Запуск"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_KEY_DIR",str(tmp_path/"profile"))
    with TestClient(create_app(tmp_path), base_url="http://localhost") as session:
        yield session


def test_key_is_write_only_bound_to_project_and_endpoint(client, tmp_path, monkeypatch):
    secret = "local-placeholder-key"
    other = {"X-QA-Project":client.post("/api/projects",json={"name":"Другой"}).json()["id"]}
    saved = client.put(SETTINGS, json={**CONFIG, "api_key":secret})
    assert saved.status_code == 200 and saved.json()["has_key"] and secret not in saved.text
    assert client.get(SETTINGS, headers=other).json()["provider"] == "ollama"
    assert secret not in client.get(SETTINGS).text
    assert client.put(SETTINGS,json={**CONFIG,"model":"next"}).json()["has_key"]
    assert all(secret.encode() not in path.read_bytes() for path in tmp_path.rglob("*.sqlite3"))
    with TestClient(create_app(tmp_path), base_url="http://localhost") as fresh:
        assert fresh.get(SETTINGS).json()["has_key"]
        assert not fresh.get(SETTINGS).json()["needs_key"]
        with monkeypatch.context() as other_profile:
            other_profile.setenv("QA_KEY_DIR",str(tmp_path/"missing"))
            assert fresh.get(SETTINGS).json()["needs_key"]
            assert fresh.post("/api/ollama/suggest",json=ACTION).status_code==409
            assert fresh.put(SETTINGS,json=CONFIG).json()["needs_key"]
        assert fresh.get(SETTINGS).json()["has_key"]
    assert not client.put(SETTINGS,json={**CONFIG,"base_url":"https://other.example/v1"}).json()["has_key"]
    client.put(SETTINGS,json={**CONFIG,"api_key":secret}).raise_for_status()
    assert not client.put(SETTINGS,json={**CONFIG,"clear_key":True}).json()["has_key"]
    with TestClient(create_app(tmp_path), base_url="http://localhost") as fresh:
        assert not fresh.get(SETTINGS).json()["has_key"]
    with patch("qa_app.ollama.models",return_value=["local"]):
        client.put("/api/ollama/model",json={"model":"local"}).raise_for_status()
    assert client.get(SETTINGS).json()["provider"]=="ollama"


def test_saved_models_switch_between_providers_and_survive_restart(client, tmp_path):
    local_model = "test/chat"
    other_url = "https://other.example/v1"
    secret = "first-provider-key"
    for model in (local_model, "another", "another"):
        settings = {**CONFIG, "model":model, "verify_tls":True}
        if model == local_model:
            settings["api_key"] = secret
        client.put(SETTINGS, json=settings).raise_for_status()
    client.put(SETTINGS, json={**CONFIG, "base_url":other_url}).raise_for_status()
    with patch("qa_app.ollama.models", return_value=[local_model]):
        client.put("/api/ollama/model", json={"model":local_model}).raise_for_status()
    with TestClient(create_app(tmp_path), base_url="http://localhost") as fresh:
        settings = fresh.get(SETTINGS).json()
        assert settings["provider"] == "ollama"
        models = settings["saved_models"]
        assert len(models) == 4 and secret not in json.dumps(settings)
        assert all(set(item) == {"id","base_url","model"} for item in models)
        other = {"X-QA-Project":fresh.post("/api/projects", json={"name":"Другой"}).json()["id"]}
        assert fresh.get(SETTINGS, headers=other).json()["saved_models"] == []
        for item in models:
            url = SETTINGS+"/saved/"+str(item["id"])
            assert fresh.put(url, headers=other).status_code == 404
            active = fresh.put(url).json()
            assert (active["base_url"], active["model"]) == (item["base_url"], item["model"])
            assert active["has_key"] == active["verify_tls"] == (item["base_url"] == CONFIG["base_url"].rstrip("/"))
        fresh.put(SETTINGS, json={**CONFIG, "clear_key":True}).raise_for_status()
        sibling = next(item for item in models if item["model"] == "another")
        assert not fresh.put(SETTINGS+"/saved/"+str(sibling["id"])).json()["has_key"]


def test_existing_project_connections_appear_in_saved_models(tmp_path):
    from qa_app.store import Store
    from qa_app.passwords import seal_api_key
    from qa_app.ai_provider import ProjectConnections

    path = tmp_path / "index.sqlite3"
    store = Store(path)
    with patch.dict("os.environ", {"QA_KEY_DIR":str(tmp_path / "keys")}):
        url = CONFIG["base_url"].rstrip("/")
        legacy = {"model":"legacy", "base_url":url, "requires_key":True,
                  "key_token":seal_api_key("legacy-key", tmp_path, url), "verify_tls":True}
        store.set_settings({"model":"old-local", "openai":json.dumps(legacy)})
        with store.connect() as db:
            db.execute("PRAGMA user_version=2")
        connections = ProjectConnections()
        store = Store(path)
        models = connections.settings(store)["saved_models"]
        assert [(item["base_url"], item["model"]) for item in models] == [("", "old-local"), (url, "legacy")]
        connections.select(store, models[0]["id"])
        connections.select(store, models[1]["id"])
        active = connections.get(store)
        assert active.api_key == "legacy-key" and active.verify_tls


def test_certificate_choice_and_key_survive_restart_only_for_saved_connection(client, tmp_path):
    assert client.get(SETTINGS).json()["verify_tls"] is False
    settings=CONFIG
    saved=client.put(SETTINGS,json={**settings,"api_key":"test-key"}).json()
    assert saved["verify_tls"] is False
    calls=[]
    real=httpx.Client
    def provider(**kw):
        verify=kw["verify"]
        assert verify is False or (verify.check_hostname and verify.verify_mode==ssl.CERT_REQUIRED)
        calls.append((verify is not False,kw["headers"].get("Authorization")))
        def serve(request):
            if request.method=="GET":
                return httpx.Response(200,json={"data":[{"id":"test/chat"}]})
            return httpx.Response(200,json={"choices":[{"message":{"content":'{"by":"text","value":"Go"}'}}]})
        return real(transport=httpx.MockTransport(serve),**kw)
    with TestClient(create_app(tmp_path),base_url="http://localhost") as fresh, \
         patch("qa_app.ai_provider.httpx.Client",side_effect=provider), \
         patch("qa_app.main.verify_locator",return_value={"matches":1,"visible":True}):
        assert fresh.get(SETTINGS).json()==saved
        fresh.post(SETTINGS+"/models",json={"base_url":CONFIG["base_url"]}).raise_for_status()
        fresh.post(SETTINGS+"/probe",json=settings).raise_for_status()
        fresh.post("/api/ollama/suggest",json=ACTION).raise_for_status()
        fresh.post(SETTINGS+"/probe",json={**CONFIG,"verify_tls":True}).raise_for_status()
        fresh.post(SETTINGS+"/probe",json={**CONFIG,"base_url":"https://models.example/other"}).raise_for_status()
        fresh.put(SETTINGS,json={**CONFIG,"verify_tls":True}).raise_for_status()
        assert fresh.put(SETTINGS,json=CONFIG).json()["verify_tls"]
        fresh.post(SETTINGS+"/probe",json=CONFIG).raise_for_status()
        fresh.post("/api/ollama/suggest",json=ACTION).raise_for_status()
    assert calls==[(False,"Bearer test-key")]*3+[(True,"Bearer test-key"),(False,None)]+[(True,"Bearer test-key")]*2


@pytest.mark.parametrize("url",["file:///tmp/no","https://usr:pw@example.org/v1","https://example.org?key=value",
                               "ftp://public.example/v1","https://example.org/#url","http://169.254.169.254"])
def test_invalid_endpoint(client,url):
    assert client.put(SETTINGS,json={**CONFIG,"base_url":url,"api_key":"example"}).status_code==422


def test_discovery_is_read_only_and_keeps_keys_on_their_endpoint(client):
    path = SETTINGS + "/models"
    client.put(SETTINGS,json={**CONFIG,"api_key":"saved-key"}).raise_for_status()
    other = {"X-QA-Project":client.post("/api/projects",json={"name":"Другой"}).json()["id"]}
    original = client.get(SETTINGS).json()
    calls = []
    def serve(request):
        assert request.method == "GET" and request.url.path == "/v1/models"
        calls.append((request.url.host, request.headers.get("Authorization")))
        return httpx.Response(200,json={"data":[{"id":"embedding-small"},{"id":"first/chat"},
            {"id":"first/chat"},None,{"id":"Chat local 7B"},{"id":"bad\nid"},{"id":CONFIG["model"]}]})
    real=httpx.Client
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=httpx.MockTransport(serve),**kw)):
        params = {"base_url":CONFIG["base_url"]}
        result=client.post(path,json=params).json()
        assert result == {"models":["embedding-small","first/chat","Chat local 7B","test/chat"],"selected":"test/chat"}
        assert client.post(path,json=params,headers=other).json()["selected"]=="first/chat"
        client.post(path,json={**params,"clear_key":True}).raise_for_status()
        client.post(path,json={"base_url":"https://another.example"}).raise_for_status()
        client.post(path,json={**params,"api_key":"temporary-key"}).raise_for_status()
        client.post(path,json={"base_url":"http://models.example"}).raise_for_status()
        client.post(path,json={"base_url":"http://192.168.1.23:8000/v1/chat/completions"}).raise_for_status()
    assert calls == [("models.example","Bearer saved-key"),("models.example",None),("models.example",None),
                     ("another.example",None),("models.example","Bearer temporary-key"),
                     ("models.example",None),("192.168.1.23",None)]
    assert client.get(SETTINGS).json()==original


def test_local_discovery_and_probe_use_same_base_and_never_save_implicitly(client):
    params={"base_url":"http://localhost:1234/gateway/v1/chat/completions/","api_key":"demo-key"}
    name="Local Chat " + "x"*185
    calls=[]
    def serve(request):
        assert request.headers["Authorization"]=="Bearer demo-key"
        assert request.extensions["timeout"]["read"]==30
        assert str(request.url).startswith("http://127.0.0.1:1234/gateway/v1/")
        calls.append(request.url.path)
        if request.method=="GET":
            return httpx.Response(200,json={"data":[{"id":name},{"id":name},{"id":"\u202eunsafe"},{"id":"   "}]})
        data=json.loads(request.content)
        assert data["model"]==name and not data["stream"] and "response_format" not in data
        assert len(data["messages"])==1 and "demo-key" not in str(data)
        if data["max_tokens"]==256:
            return httpx.Response(200,json={"choices":[{"finish_reason":"length","message":{"content":""}}]})
        assert data["max_tokens"]==1024
        return httpx.Response(200,json={"choices":[{"message":{"content":"готово"}}]})
    real=httpx.Client
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=httpx.MockTransport(serve),**kw)):
        assert client.post(SETTINGS+"/models",json=params).json()=={"models":[name],"selected":name}
        assert client.post(SETTINGS+"/probe",json={**params,"model":name}).json()=={"ok":True}
        assert client.get(SETTINGS).json()["provider"]=="ollama"
        assert client.put(SETTINGS,json={**params,"model":name}).json()["model"]==name
        assert client.post(SETTINGS+"/probe",json={"base_url":params["base_url"],"model":name}).json()=={"ok":True}
    assert calls==["/gateway/v1/models"]+["/gateway/v1/chat/completions"]*4
    for bad in (" ", "bad\nname", "\u202efoo", "x"*201):
        assert client.put(SETTINGS,json={**params,"model":bad}).status_code==422


@pytest.mark.parametrize("status",[200,307,401,404,429,503])
def test_probe_errors_do_not_expose_key_or_server_body(client,status):
    def serve(request):
        assert request.url.host=="models.example"
        return httpx.Response(status,headers={"Location":"https://other.example/v1"},text="private-response")
    real=httpx.Client
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=httpx.MockTransport(serve),**kw)):
        response=client.post(SETTINGS+"/probe",json={**CONFIG,"api_key":"test-secret"})
    assert response.status_code==503
    assert "test-secret" not in response.text and "private-response" not in response.text


@pytest.mark.parametrize("status",[200,302,401,404,429,503])
def test_discovery_does_not_forward_credentials_or_echo_errors(client,status):
    calls=[]
    def serve(request):
        calls.append(request.url.host)
        return httpx.Response(status,headers={"Location":"https://other.example/v1"},text="example-private-token")
    real=httpx.Client
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=httpx.MockTransport(serve),**kw)):
        response=client.post(SETTINGS+"/models",json={"base_url":CONFIG["base_url"],"api_key":"example-private-token"})
    assert calls==["models.example"]
    assert response.status_code==503 and "example-private-token" not in response.text


def test_chat_completions_for_repair_and_recording(client):
    client.put(SETTINGS,json={**CONFIG,"api_key":"test-key"}).raise_for_status()
    def serve(request):
        assert str(request.url)=="https://models.example/v1/chat/completions"
        assert request.headers["Authorization"]=="Bearer test-key"
        body=json.loads(request.content)
        assert body["model"]==CONFIG["model"] and "test-key" not in str(body)
        live="locators" in body["response_format"]["json_schema"]["schema"]["properties"]
        item={"by":"id","value":"go","name":"","scope":"","reason":"ID"}
        answer={"locators":[item]} if live else {"by":"test_id","value":"go","name":None,"exact":True}
        return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps(answer)}}]})
    transport=httpx.MockTransport(serve)
    real=httpx.Client
    def browser(**kwargs):
        if "inspect" in kwargs:
            return {"target":{"id":"go"}}
        assert kwargs["proposals"][0]["locator"]["value"]=="#go"
        return {"token":"b"*32,"options":kwargs["proposals"]*2}
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=transport,**kw)), \
         patch("qa_app.main.verify_locator",return_value={"matches":1,"visible":True}), \
         patch("qa_app.recording.BrowserRecorder.browser_command",side_effect=browser):
        assert client.post("/api/ollama/suggest",json=ACTION).json()["candidate"]["value"]=="go"
        assert len(client.post("/api/recording/locator-ai",json={"token":"a"*32}).json()["options"])==2


def test_compatible_model_without_key_or_structured_output(client):
    client.put(SETTINGS,json={**CONFIG,"base_url":"http://localhost:1234"}).raise_for_status()
    def serve(request):
        assert request.url.path=="/v1/chat/completions" and "Authorization" not in request.headers
        if "response_format" in json.loads(request.content):
            return httpx.Response(400,json={"error":"unsupported response_format"})
        return httpx.Response(200,json={"choices":[{"message":{"content":'{"by":"text","value":"Go"}'}}]})
    real=httpx.Client
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=httpx.MockTransport(serve),**kw)), \
         patch("qa_app.main.verify_locator",return_value={"matches":1,"visible":True}):
        assert client.post("/api/ollama/suggest",json=ACTION).json()["candidate"]["value"]=="Go"


@pytest.mark.parametrize("status",[307,401,429,500])
def test_provider_error_does_not_expose_key_or_follow_redirect(client,status):
    secret="example-private-token"
    client.put(SETTINGS,json={**CONFIG,"api_key":secret}).raise_for_status()
    calls=[]
    def serve(request):
        calls.append(request.url.host)
        return httpx.Response(status,headers={"Location":"https://other.example/v1"},text=secret)
    real=httpx.Client
    with patch("qa_app.ai_provider.httpx.Client",side_effect=lambda **kw:real(transport=httpx.MockTransport(serve),**kw)):
        response=client.post("/api/ollama/suggest",json=ACTION)
    assert response.status_code==503 and secret not in response.text
    assert calls==["models.example"]
