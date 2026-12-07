import json
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .schema import BrowserSettings, Scenario


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS groups (id TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            yield connection

    def all(self, table):
        if table not in ("cases", "runs"):
            raise ValueError("Unexpected table")
        with self.connect() as db:
            return [{"id": key, **json.loads(body)}
                    for key, body in db.execute(f"SELECT id,content FROM {table} ORDER BY rowid DESC")]

    def groups(self):
        with self.connect() as db:
            return [{"id": key, "name": name} for key, name in db.execute(
                "SELECT id,name FROM groups ORDER BY rowid")]

    def save_group(self, name):
        key = uuid4().hex
        with self.connect() as db:
            db.execute("INSERT INTO groups VALUES (?,?)", (key, name))
        return {"id": key, "name": name}

    def delete_group(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("DELETE FROM groups WHERE id=?", (key,)).rowcount:
                raise KeyError(key)
            for case_key, raw in db.execute("SELECT id,content FROM cases").fetchall():
                case = json.loads(raw)
                if case.get("group") == key:
                    case["group"] = None
                    db.execute("UPDATE cases SET content=? WHERE id=?", (
                        json.dumps(case, ensure_ascii=False), case_key))

    def case(self, key):
        with self.connect() as db:
            row = db.execute("SELECT content FROM cases WHERE id=?", (key,)).fetchone()
        return Scenario.model_validate_json(row[0]) if row else None

    def save_case(self, case, key=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if case.group and not db.execute("SELECT 1 FROM groups WHERE id=?", (case.group,)).fetchone():
                raise ValueError("Группа не найдена в этом проекте.")
            for role, dependency in (("precondition", case.precondition), ("postcondition", case.postcondition)):
                if dependency is None:
                    continue
                row = db.execute("SELECT content FROM cases WHERE id=?", (dependency,)).fetchone()
                if not row or Scenario.model_validate_json(row[0]).role != role:
                    raise ValueError("Выбранное условие не найдено или имеет другой тип.")
            if key is not None:
                rows = db.execute("SELECT content FROM cases WHERE id != ?", (key,)).fetchall()
                for (raw,) in rows:
                    item = json.loads(raw)
                    if any(item.get(role) == key and case.role != role for role in ("precondition", "postcondition")):
                        raise ValueError("Сначала отвяжите это условие от тестов.")

                cursor = db.execute("UPDATE cases SET content=? WHERE id=?", (case.model_dump_json(), key))
                if not cursor.rowcount:
                    raise KeyError(key)
            else:
                key = uuid4().hex
                db.execute("INSERT INTO cases VALUES(?,?)", (key, case.model_dump_json()))
        return key

    def delete_case(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if any(key in (item.get("precondition"), item.get("postcondition"))
                   for (raw,) in db.execute("SELECT content FROM cases") for item in (json.loads(raw),)):
                raise ValueError("Сначала отвяжите это условие от тестов.")
            if not db.execute("DELETE FROM cases WHERE id=?", (key,)).rowcount:
                raise KeyError(key)

    def save_run(self, key, content):
        with self.connect() as db:
            db.execute("INSERT INTO runs VALUES(?,?)", (key, json.dumps(content, ensure_ascii=False)))

    def delete_run(self, key):
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise KeyError(key)
        folder = self.path.parent / "runs" / key
        with self.connect() as db:
            if not db.execute("DELETE FROM runs WHERE id=?", (key,)).rowcount:
                raise KeyError(key)
            # Reject links and junctions, and roll back the row if cleanup fails.
            if folder.resolve() != folder.absolute():
                raise OSError("Путь к результатам прогона изменён.")
            if folder.exists():
                shutil.rmtree(folder)

    def setting(self, key):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def browser_settings(self, channel):
        value = self.setting("browsers")
        return BrowserSettings.model_validate_json(value) if value else BrowserSettings(browser=channel)

    def set_setting(self, key, value):
        self.set_settings({key: value})

    def set_settings(self, values):
        with self.connect() as db:
            db.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           values.items())
