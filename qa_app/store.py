import json
import sqlite3
from pathlib import Path
from uuid import uuid4

from .schema import Scenario


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def all(self, table):
        if table not in ("cases", "runs"):
            raise ValueError("Unexpected table")
        with self.connect() as db:
            return [{"id": key, **json.loads(body)}
                    for key, body in db.execute(f"SELECT id,content FROM {table} ORDER BY rowid DESC")]

    def case(self, key):
        with self.connect() as db:
            row = db.execute("SELECT content FROM cases WHERE id=?", (key,)).fetchone()
        return Scenario.model_validate_json(row[0]) if row else None

    def save_case(self, case, key=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if case.precondition:
                before = db.execute("SELECT content FROM cases WHERE id=?", (case.precondition,)).fetchone()
                if not before or Scenario.model_validate_json(before[0]).role != "precondition":
                    raise ValueError("Выбранное предусловие не найдено.")
            if key is not None:
                rows = db.execute("SELECT id,content FROM cases WHERE id != ?", (key,))
                if case.role != "precondition" and any(json.loads(row[1]).get("precondition") == key for row in rows):
                    raise ValueError("Сначала отвяжите предусловие от тестов.")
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
            if any(json.loads(row[0]).get("precondition") == key for row in db.execute("SELECT content FROM cases")):
                raise ValueError("Сначала отвяжите предусловие от тестов.")
            if not db.execute("DELETE FROM cases WHERE id=?", (key,)).rowcount:
                raise KeyError(key)

    def save_run(self, key, content):
        with self.connect() as db:
            db.execute("INSERT INTO runs VALUES(?,?)", (key, json.dumps(content, ensure_ascii=False)))

    def setting(self, key):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key, value):
        with self.connect() as db:
            db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, value))
