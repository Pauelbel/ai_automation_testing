"""Load the maintained example projects without changing existing scenarios."""
import argparse
import json
from pathlib import Path

from qa_app.schema import Scenario
from qa_app.workspace import Workspace

ROOT = Path(__file__).parent
FILES = ("quality_lab.json", "sauce_demo.json", "the_internet.json")


def validate(source):
    raw = json.loads(source.read_text(encoding="utf-8-sig"))
    assert isinstance(raw["name"], str) and raw["name"]
    assert isinstance(raw["groups"], list) and all(isinstance(g, str) and g for g in raw["groups"])
    by_key = {}
    seen_names = set()
    for entry in raw["cases"]:
        key = entry["key"]
        assert key not in by_key and entry["name"] not in seen_names, "Duplicate example"
        assert not entry.get("group") or entry["group"] in raw["groups"], "Unknown group"
        candidate = {k:v for k,v in entry.items() if k not in {"key","group","precondition","postcondition"}}
        by_key[key] = Scenario.model_validate(candidate)
        seen_names.add(entry["name"])
    assert sum(case.role=="test" for case in by_key.values()) == 10, "Expected 10 tests"
    for entry in raw["cases"]:
        for phase in ("precondition","postcondition"):
            if not entry.get(phase):
                continue
            assert by_key[entry["key"]].role == "test"
            assert by_key[entry[phase]].role == phase, "Unknown or mismatched condition"
    return raw


def import_examples(data, sources):
    workspace = Workspace(data)
    for source in sources:
        available = workspace.list()
        project = next((p for p in available if p["name"]==source["name"]), None)
        if project is None:
            project = workspace.create(source["name"])
        store, _ = workspace.open(project["id"])
        groups = {g["name"]:g["id"] for g in store.groups()}
        for name in source["groups"]:
            if name not in groups:
                groups[name] = store.save_group(name)["id"]
        existing = {case["name"]:case for case in store.all("cases")}
        ids = {}
        created = 0
        for entry in sorted(source["cases"], key=lambda item:item.get("role","test")=="test"):
            found = existing.get(entry["name"])
            if found:
                if found["role"] != entry.get("role","test"):
                    raise ValueError(f"Есть сценарий с другим типом: {entry['name']}")
                ids[entry["key"]] = found["id"]
                continue
            payload = {k:v for k,v in entry.items() if k not in {"key","group","precondition","postcondition"}}
            payload["group"] = groups.get(entry.get("group"))
            for phase in ("precondition","postcondition"):
                payload[phase] = ids.get(entry.get(phase))
            ids[entry["key"]] = store.save_case(Scenario.model_validate(payload))
            created += 1
        print(f"{source['name']}: {created} новых сценариев, существующие не изменены.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".qa-data"))
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args()
    sources = [validate(ROOT / file) for file in FILES]
    if args.validate:
        print("Проверены три проекта: по десять тестов плюс необходимые условия.")
    else:
        import_examples(args.data_dir.resolve(), sources)


if __name__ == "__main__":
    main()
