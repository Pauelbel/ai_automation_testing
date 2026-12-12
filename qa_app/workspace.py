import re
import shutil
from collections import Counter
from contextlib import contextmanager
from threading import RLock
from uuid import uuid4

from .recording import BrowserRecorder
from .store import Store

DEFAULT_PROJECT = "0" * 32


class Workspace:
    """A project owns its own scenarios, reports, settings and recorder."""
    def __init__(self, path):
        self.path = path.resolve()
        self.lock = RLock()
        self.stores = {}
        self.recorders = {}
        self.users = Counter()
        self.index = Store(path / "workspace.sqlite3")
        with self.index.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS pending_cleanup (id TEXT PRIMARY KEY)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(projects)")}
            if not columns:
                db.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
                db.execute("INSERT INTO projects VALUES (?,?)", (DEFAULT_PROJECT, "Основной"))
            elif "deleted" in columns:
                db.execute("INSERT INTO pending_cleanup SELECT id FROM projects WHERE deleted != 0")
                db.execute("DELETE FROM projects WHERE deleted != 0")
                db.execute("ALTER TABLE projects DROP COLUMN deleted")
            pending = db.execute("SELECT id FROM pending_cleanup").fetchall()
        for (key,) in pending:
            self._remove_files(key)

    def list(self):
        with self.index.connect() as db:
            return [{"id": key, "name": name}
                    for key, name in db.execute("SELECT id,name FROM projects ORDER BY rowid")]

    def create(self, name):
        key = uuid4().hex
        with self.index.connect() as db:
            db.execute("INSERT INTO projects(id,name) VALUES (?,?)", (key, name))
        return {"id": key, "name": name}

    def folder(self, key):
        return self.path if key == DEFAULT_PROJECT else self.path / "projects" / key

    def open(self, key):
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise KeyError(key)
        with self.lock:
            with self.index.connect() as db:
                row = db.execute("SELECT 1 FROM projects WHERE id=?", (key,)).fetchone()
                if not row:
                    raise KeyError(key)
            if key not in self.stores:
                self.stores[key] = Store(self.folder(key) / "index.sqlite3")
                self.recorders[key] = BrowserRecorder(self.folder(key) / "recording-draft")
            return self.stores[key], self.recorders[key]

    @contextmanager
    def use(self, key):
        with self.lock:
            self.open(key)
            self.users[key] += 1
        try:
            yield key
        finally:
            with self.lock:
                self.users[key] -= 1
                if not self.users[key]:
                    del self.users[key]

    def _remove_files(self, key):
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise ValueError("Некорректный идентификатор проекта.")
        if key == DEFAULT_PROJECT:
            # The original project shares the workspace root with the catalog.
            paths = [self.path / name for name in (
                "runs", "recording-draft", "recording-logs", "index.sqlite3", "index.sqlite3-wal",
                "index.sqlite3-shm", "index.sqlite3-journal")]
        else:
            paths = [self.folder(key)]
        for path in paths:
            if path.resolve() != path or not path.is_relative_to(self.path) or path == self.path:
                raise OSError("Путь к данным проекта изменён.")
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        with self.index.connect() as db:
            db.execute("DELETE FROM pending_cleanup WHERE id=?", (key,))

    def delete(self, key):
        with self.lock:
            if self.users[key]:
                raise ValueError("Дождитесь окончания операции с проектом.")
            recorder = self.recorders.get(key)
            if recorder and recorder.status() == "recording":
                raise ValueError("Сначала сохраните или отмените запись в этом проекте.")
            with self.index.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("DELETE FROM projects WHERE id=?", (key,)).rowcount:
                    db.execute("INSERT INTO pending_cleanup VALUES (?)", (key,))
                elif not db.execute("SELECT 1 FROM pending_cleanup WHERE id=?", (key,)).fetchone():
                    raise KeyError(key)
            self.recorders.pop(key, None)
            self.stores.pop(key, None)
            self._remove_files(key)
