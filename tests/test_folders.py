import json
import sqlite3
from unittest.mock import patch

from fastapi.testclient import TestClient

from qa_app.main import create_app
from qa_app.store import Store


def test_existing_groups_become_folders_and_old_cases_stay_accessible(tmp_path):
    path = tmp_path / "index.sqlite3"
    folder, test, unfiled = (char * 32 for char in "abc")
    scenario = {"url": "https://example.test", "name": "Вход",
                "steps": [{"action": "goto", "title": "Открыть", "value": "https://example.test"}]}
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE groups (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
        db.execute("CREATE TABLE cases (id TEXT PRIMARY KEY, content TEXT NOT NULL)")
        db.execute("INSERT INTO groups VALUES (?,?)", (folder, "Модуль"))
        db.executemany("INSERT INTO cases VALUES (?,?)", [
            (test, json.dumps(dict(scenario, group=folder))), (unfiled, json.dumps(scenario))])
        db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, content TEXT NOT NULL)")
        db.executemany("INSERT INTO runs VALUES (?,?)", [
            (run, json.dumps({"tests":[{"case_id":test,"status":status}]}))
            for run, status in [("e"*32, "failed"), ("d"*32, "passed")]])
    for _ in range(2):
        store = Store(path)
        assert store.groups() == [{"id": folder, "name": "Модуль", "parent_id": None}]
        assert [item["id"] for item in store.case_page(folder, 1, 1)["items"]] == [test]
        page = store.case_page("unfiled", 1, 1)
        assert [item["id"] for item in page["items"]] == [unfiled]
        assert page["counts"]["test"] == 2
        assert page["items"][0]["role"] == "test" and page["items"][0]["group"] is None
        assert page["last_statuses"] == {}
        assert store.case_page(folder, 1, 1)["last_statuses"] == {test:"passed"}
    store.delete_run("d"*32)
    assert store.case_page(folder, 1, 1)["last_statuses"] == {test:"failed"}


def test_folder_pagination_atomic_moves_and_project_isolation(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        parent = client.post("/api/groups", json={"name": "Сайт"}).json()["id"]
        child = client.post("/api/folders", json={"name": "Корзина", "parent_id": parent}).json()
        assert child["parent_id"] == parent
        other = client.post("/api/projects", json={"name": "Другой сайт"}).json()["id"]
        other_headers = {"X-QA-Project": other}
        assert client.post("/api/folders", headers=other_headers,
                           json={"name": "Чужая", "parent_id": parent}).status_code == 422
        assert client.get("/api/case-page", headers=other_headers, params={"folder": parent}).status_code == 404

        url = "https://example.test"
        template = {"name": "Открыть сайт", "url": url, "steps": [{"action": "goto", "title": "Открыть", "value": url}]}
        setup = client.post("/api/cases", json=dict(template, role="precondition")).json()["id"]
        ids = [client.post("/api/cases", json=dict(template, group=parent, precondition=setup)).json()["id"]
               for _ in range(3)]
        page = client.get("/api/case-page", params={"folder": parent, "page": 2, "size": 2}).json()
        assert [item["id"] for item in page["items"]] == ids[:1]
        assert (page["page"], page["total"], page["counts"]) == (2, 3, {"test": 3, "precondition": 1, "postcondition": 0})
        assert client.get("/api/case-page").json()["items"] == []
        assert client.get("/api/case-page", params={"folder": "all"}).json()["total"] == 3
        assert client.get("/api/conditions").json()[0]["id"] == setup

        def move(tests, folder):
            return client.post("/api/cases/move", json={"tests": tests, "folder": folder})

        assert move([ids[0], setup], child["id"]).status_code == 422
        assert client.get("/api/cases/" + ids[0]).json()["group"] == parent
        assert move(ids[:2], child["id"]).json() == {"moved": 2}
        assert client.get("/api/cases/" + ids[0]).json()["precondition"] == setup
        assert client.get("/api/case-page", params={"folder": parent}).json()["total"] == 1
        with patch("qa_app.main.execute", return_value=[]) as run:
            client.post("/api/runs", json={"folder": child["id"]}).raise_for_status()
            assert [row[0] for row in run.call_args.args[1]] == ids[:2]
        client.delete("/api/folders/" + parent).raise_for_status()
        assert client.get("/api/folders").json() == [dict(child, parent_id=None)]
        assert client.get("/api/case-page").json()["items"][0]["id"] == ids[-1]
        assert move(ids[:2], None).json() == {"moved": 2}
        assert client.post("/api/runs", json={"folder": child["id"]}).status_code == 422
        assert client.get("/api/case-page").json()["total"] == 3



def test_reorder_folder_keeps_subtree_and_rejects_cross_project_and_cycles(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        def folder(name, parent=None, headers=None):
            return client.post("/api/folders", headers=headers, json={"name": name, "parent_id": parent}).json()["id"]

        source, peer, target = [folder(name) for name in ("Исходная", "Сосед", "Цель")]
        child = folder("Подпапка", source)
        url = "https://example.test"
        case = client.post("/api/cases", json={"name": "Тест", "group": child, "url": url,
            "steps": [{"action": "goto", "title": "Открыть", "value": url}]}).json()["id"]
        other_project = client.post("/api/projects", json={"name": "Другой проект"}).json()["id"]
        foreign = folder("Чужая", headers={"X-QA-Project": other_project})

        def move(key, parent=None, before=None):
            return client.patch("/api/folders/" + key, json={"parent_id": parent, "before_id": before})

        assert move(source, child).status_code == 422
        assert move(source, foreign).status_code == 422
        assert move(foreign, target).status_code == 422
        assert move(source, target, peer).status_code == 422
        assert move(source, target).status_code == 200
        assert move(source, before=peer).status_code == 200
        assert move(peer, before=source).status_code == 200
        rows = client.get("/api/folders").json()
        assert [x["id"] for x in rows if x["parent_id"] is None] == [peer, source, target]
        assert next(x for x in rows if x["id"] == child)["parent_id"] == source
        assert client.get("/api/cases/" + case).json()["group"] == child
