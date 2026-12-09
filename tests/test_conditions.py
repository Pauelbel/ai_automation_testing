from unittest.mock import patch
import json

from fastapi.testclient import TestClient

from qa_app.main import create_app


def test_project_and_individual_conditions_are_ordered_and_batch_assignment_is_atomic(tmp_path):
    url = "http://localhost/demo"
    with TestClient(create_app(tmp_path), base_url="http://localhost") as client:
        def create(name, role="test", **fields):
            response = client.post("/api/cases", json={
                "name": name, "role": role, "url": url,
                "steps": [{"title": name, "action": "goto", "value": url}], **fields,
            })
            response.raise_for_status()
            return response.json()["id"]

        shared = create("Общий вход", "precondition", scope="all")
        login = create("Индивидуальный вход", "precondition")
        logout = create("Индивидуальный выход", "postcondition")
        shared_logout = create("Общий выход", "postcondition", scope="all")
        first = create("Первый", preconditions=[shared], postconditions=[shared_logout, logout])
        second = create("Второй")
        assign = f"/api/conditions/{login}/assign"
        assert client.post(assign, json={"tests": [first, "f"*32], "assigned": True}).status_code == 422
        assert login not in next(row for row in client.get("/api/cases").json() if row["id"] == first)["preconditions"]
        for _ in range(2):
            client.post(assign, json={"tests": [first, second], "assigned": True}).raise_for_status()
        with patch("qa_app.main.execute", return_value=[]) as run:
            client.post("/api/runs", json={"tests": [first, second]}).raise_for_status()
        (_, _, before, after), (_, _, other_before, other_after) = run.call_args.args[1]
        assert [item.name for item in before] == ["Общий вход", "Индивидуальный вход"]
        assert [item.name for item in after] == ["Индивидуальный выход", "Общий выход"]
        assert other_before == before and [item.name for item in other_after] == ["Общий выход"]
        assert client.delete(f"/api/cases/{login}").status_code == 422
        client.post(assign, json={"tests": [first, second], "assigned": False}).raise_for_status()
        client.delete(f"/api/cases/{login}").raise_for_status()


def test_recovered_draft_keeps_folder_and_setup_if_save_omits_them(tmp_path):
    from qa_app.recording import BrowserRecorder
    from qa_app.schema import Scenario
    from qa_app.store import Store

    store = Store(tmp_path / "project.sqlite3")
    folder = store.save_group("Покупки")["id"]
    step = {"title": "Открыть", "action": "goto", "value": "http://localhost/demo"}
    case = Scenario(name="Черновик", steps=[step], url=step["value"])
    condition = store.save_case(Scenario(name="Вход", role="precondition", steps=[step], url=step["value"]))
    path = tmp_path / "draft"
    path.mkdir()
    snapshot = dict(case.model_dump(), group=folder, preconditions=[condition], precondition=condition)
    for expected in (folder, None):
        (path / "draft.json").write_text(json.dumps(snapshot), encoding="utf-8")
        if expected is None:
            store.delete_group(folder)
        restored = BrowserRecorder(path)
        edited = Scenario(name="Сохранённый", steps=[step], url=step["value"])
        saved = store.case(restored.save(edited, store))
        assert saved.group == expected and saved.preconditions == [condition]


def test_legacy_list_edits_and_modern_arrays_round_trip_together(tmp_path):
    url = "http://localhost/demo"
    scenario = {"url": url, "name": "Тест", "steps": [{"title": "Открыть", "action": "goto", "value": url}]}
    with TestClient(create_app(tmp_path), base_url="http://localhost") as client:
        a, b, c = [client.post("/api/cases", json=dict(scenario, role="precondition")).json()["id"] for _ in range(3)]
        after = client.post("/api/cases", json=dict(scenario, role="postcondition")).json()["id"]
        key = client.post("/api/cases", json=dict(scenario, preconditions=[a,b], postcondition=after)).json()["id"]

        def edit(**changes):
            row = next(item for item in client.get("/api/cases").json() if item["id"] == key)
            row.pop("id")
            response = client.put(f"/api/cases/{key}", json=dict(row, **changes))
            response.raise_for_status()
            return response.json()

        assert edit(name="Новое имя")["preconditions"] == [a,b]
        legacy = dict(scenario, precondition=a, postcondition=after)
        assert client.put(f"/api/cases/{key}", json=legacy).json()["preconditions"] == [a,b]
        assert edit(precondition=c)["preconditions"] == [c]
        assert edit(precondition=None)["preconditions"] == []
        assert edit(preconditions=[b,a])["precondition"] == b
        assert edit(preconditions=[])["precondition"] is None
        edit(preconditions=[a,b])
        converted = edit(role="precondition", precondition=None, postcondition=None)
        assert converted["role"] == "precondition" and converted["preconditions"] == converted["postconditions"] == []
        edit(scope="all")
        assert edit(role="test")["scope"] == "selected"


def test_folder_run_validates_selection_and_unlocks_after_errors(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://localhost", raise_server_exceptions=False) as client:
        folder = client.post("/api/folders", json={"name": "Регрессия"}).json()["id"]
        assert client.post("/api/runs", json={"folder": folder}).status_code == 422
        step = {"title": "Открыть", "action": "goto", "value": "http://localhost/demo"}
        cases = [client.post("/api/cases", json={
            "url": step["value"], "name": str(i), "group": folder, "steps": [step] * 9,
        }).json()["id"] for i in range(21)]
        for invalid in ({}, {"tests": None}, {"tests": None, "folder": folder}, {"folder": None, "tests": cases[:1]},
                        {"tests": cases}, {"tests": cases[:20]}):
            assert client.post("/api/runs", json=invalid).status_code == 422
        with patch("qa_app.store.Store.browser_settings", side_effect=OSError):
            assert client.post("/api/runs", json={"folder": folder}).status_code == 500
        with patch("qa_app.main.execute", return_value=[]) as execute:
            client.post("/api/runs", json={"folder": folder}).raise_for_status()
            assert [row[0] for row in execute.call_args.args[1]] == cases
