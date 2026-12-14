import json
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .schema import BrowserSettings, CasePatch, Scenario
from .manual import revision, snapshot_hash
from .passwords import seal, seal_variable, unseal_variable


# Expressions shared by the indexes and queries, including rows saved before
# the role and group fields existed.
CASE_ROLE = "coalesce(json_extract(content, '$.role'), 'test')"
CASE_FOLDER = "json_extract(content, '$.group')"


class CaseConflict(ValueError):
    pass


class ProjectConditions:
    """Condition definitions in the same database snapshot as the selected tests."""
    def __init__(self, db):
        self.cases = {}
        self.shared = {"precondition": [], "postcondition": []}
        for key, raw in db.execute(
            f"SELECT id,content FROM cases WHERE {CASE_ROLE} IN ('precondition','postcondition') ORDER BY rowid"
        ):
            item = json.loads(raw)
            self.cases[key] = item
            if item.get("scope") == "all":
                self.shared[item["role"]].append(key)

    def resolve(self, role, assigned):
        shared = self.shared[role]
        shared_set = set(shared)
        individual = [key for key in dict.fromkeys(assigned) if key not in shared_set]
        keys = shared + individual if role == "precondition" else individual + shared
        for key in keys:
            if self.cases.get(key, {}).get("role") != role:
                raise ValueError("Выбранное условие не найдено или имеет другой тип.")
        return keys


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS manual_cases (
                    id TEXT PRIMARY KEY, source_id TEXT UNIQUE REFERENCES cases(id) ON DELETE SET NULL,
                    revision TEXT, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS groups (id TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS variables (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, folded_name TEXT NOT NULL UNIQUE, token TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if "parent_id" not in {row[1] for row in db.execute("PRAGMA table_info(groups)")}:
                db.execute("ALTER TABLE groups ADD COLUMN parent_id TEXT REFERENCES groups(id)")
            if "position" not in {row[1] for row in db.execute("PRAGMA table_info(groups)")}:
                db.execute("ALTER TABLE groups ADD COLUMN position INTEGER")
            db.execute("CREATE INDEX IF NOT EXISTS groups_parent ON groups(parent_id)")
            db.execute(f"CREATE INDEX IF NOT EXISTS cases_role ON cases({CASE_ROLE})")
            db.execute(f"CREATE INDEX IF NOT EXISTS cases_folder ON cases({CASE_ROLE}, {CASE_FOLDER})")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                self._upgrade_manual_revisions(db)
                db.execute("PRAGMA user_version=1")
            if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                db.execute("""CREATE TABLE IF NOT EXISTS case_results (
                    sequence INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    case_id TEXT NOT NULL, status TEXT NOT NULL, UNIQUE(run_id,case_id))""")
                db.execute("CREATE INDEX IF NOT EXISTS case_results_by_case ON case_results(case_id,sequence)")
                db.execute("""INSERT OR IGNORE INTO case_results(run_id,case_id,status)
                    SELECT runs.id, test.value->>'$.case_id', test.value->>'$.status'
                    FROM runs, json_each(runs.content,'$.tests') AS test
                    WHERE test.value->>'$.status' IN ('passed','failed') ORDER BY runs.rowid""")
                db.execute("PRAGMA user_version=2")
            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                db.execute("""CREATE TABLE IF NOT EXISTS ai_models (
                    id INTEGER PRIMARY KEY, base_url TEXT NOT NULL, model TEXT NOT NULL,
                    UNIQUE(base_url, model))""")
                db.execute("""INSERT OR IGNORE INTO ai_models(base_url,model)
                    SELECT '',value FROM settings WHERE key='model' AND value!=''""")
                previous = db.execute("SELECT value FROM settings WHERE key='openai' AND value!=''").fetchone()
                if previous:
                    config = json.loads(previous[0])
                    db.execute("INSERT OR IGNORE INTO ai_models(base_url,model) VALUES(?,?)",
                               (config["base_url"], config["model"]))
                    db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)",
                               ("ai_endpoint:" + config["base_url"], previous[0]))
                db.execute("PRAGMA user_version=3")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection

    def all(self, table):
        if table not in ("cases", "runs"):
            raise ValueError("Unexpected table")
        with self.connect() as db:
            return [{"id": key, **json.loads(body)}
                    for key, body in db.execute(f"SELECT id,content FROM {table} ORDER BY rowid DESC")]

    @staticmethod
    def _variable_usage(db):
        return dict(db.execute("""
            SELECT step.value->>'$.variable_id' AS variable_id, count(DISTINCT cases.id)
            FROM cases, json_each(cases.content, '$.steps') AS step
            WHERE variable_id IS NOT NULL GROUP BY variable_id
        """))

    def variables(self):
        with self.connect() as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT id,name FROM variables ORDER BY rowid").fetchall()
            usage = self._variable_usage(db) if rows else {}
            return [{"id": key, "name": name, "usage_count": usage.get(key, 0)} for key, name in rows]

    def save_variable(self, name, value, key=None):
        create = key is None
        if create:
            key = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            token = seal_variable(value, self.path.parent, key) if value is not None else None
            # SQLite NOCASE does not fold Cyrillic letters.
            try:
                if create:
                    db.execute("INSERT INTO variables (id,name,folded_name,token) VALUES (?,?,?,?)",
                               (key, name, name.casefold(), token))
                elif not db.execute("UPDATE variables SET name=?,folded_name=?,token=coalesce(?,token) WHERE id=?",
                                    (name, name.casefold(), token, key)).rowcount:
                    raise KeyError(key)
            except sqlite3.IntegrityError:
                raise ValueError("Переменная с таким именем уже есть в проекте.") from None
            usage = 0 if create else self._variable_usage(db).get(key, 0)
            return {"id": key, "name": name, "usage_count": usage}

    def delete_variable(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if key in self._variable_usage(db):
                raise ValueError("Сначала отвяжите переменную от всех сценариев.")
            if not db.execute("DELETE FROM variables WHERE id=?", (key,)).rowcount:
                raise KeyError(key)

    def groups(self):
        with self.connect() as db:
            return [{"id": key, "name": name, "parent_id": parent} for key, name, parent in db.execute(
                "SELECT id,name,parent_id FROM groups ORDER BY coalesce(position,rowid),rowid")]

    @staticmethod
    def _require_folder(db, key):
        if key is not None and not db.execute("SELECT 1 FROM groups WHERE id=?", (key,)).fetchone():
            raise ValueError("Папка не найдена в этом проекте.")

    def folder_exists(self, key):
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM groups WHERE id=?", (key,)).fetchone())

    def save_group(self, name, parent=None):
        key = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_folder(db, parent)
            position = db.execute("SELECT coalesce(max(coalesce(position,rowid)),0)+1 FROM groups WHERE parent_id IS ?", (parent,)).fetchone()[0]
            db.execute("INSERT INTO groups (id,name,parent_id,position) VALUES (?,?,?,?)", (key, name, parent, position))
        return {"id": key, "name": name, "parent_id": parent}

    def place_group(self, key, parent, before):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_folder(db, key)
            self._require_folder(db, parent)
            # Поднимаемся до корня, чтобы папка не попала внутрь своей ветки.
            cursor, visited = parent, {key}
            while cursor is not None:
                if cursor in visited:
                    raise ValueError("Нельзя перенести папку в себя или свою подпапку.")
                visited.add(cursor)
                cursor = db.execute("SELECT parent_id FROM groups WHERE id=?", (cursor,)).fetchone()[0]
            siblings = [row[0] for row in db.execute(
                "SELECT id FROM groups WHERE parent_id IS ? AND id<>? ORDER BY coalesce(position,rowid),rowid",
                (parent, key))]
            if before is not None and before not in siblings:
                raise ValueError("Выбранная позиция не находится в этой ветке проекта.")
            index = siblings.index(before) if before is not None else len(siblings)
            siblings.insert(index, key)
            db.execute("UPDATE groups SET parent_id=? WHERE id=?", (parent, key))
            db.executemany("UPDATE groups SET position=? WHERE id=?", enumerate(siblings))

    def delete_group(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            parent = db.execute("SELECT parent_id FROM groups WHERE id=?", (key,)).fetchone()
            if not parent:
                raise KeyError(key)
            db.execute("UPDATE groups SET parent_id=? WHERE parent_id=?", (parent[0], key))
            db.execute(f"""UPDATE cases SET content=json_set(content, '$.group', NULL)
                           WHERE {CASE_ROLE} IN ('test','precondition','postcondition') AND {CASE_FOLDER}=?""", (key,))
            db.execute("DELETE FROM groups WHERE id=?", (key,))

    def case_page(self, folder, page, size):
        where = f"WHERE {CASE_ROLE}='test'"
        args = []
        with self.connect() as db:
            db.execute("BEGIN")
            if folder != "all":
                key = None if folder == "unfiled" else folder
                self._require_folder(db, key)
                where += f" AND {CASE_FOLDER} IS ?"
                args.append(key)
            counts = {"test": 0, "precondition": 0, "postcondition": 0}
            counts.update(db.execute(f"SELECT {CASE_ROLE}, count(*) FROM cases GROUP BY {CASE_ROLE}"))
            total = counts["test"] if folder == "all" else db.execute(
                f"SELECT count(*) FROM cases {where}", args).fetchone()[0]
            page = min(page, max(1, (total + size - 1) // size))
            rows = db.execute(f"SELECT id,content FROM cases {where} ORDER BY rowid DESC LIMIT ? OFFSET ?",
                              [*args, size, (page - 1) * size])
            items = [dict(Scenario.model_validate_json(raw).model_dump(), id=key) for key, raw in rows]
            latest = db.execute("""SELECT case_id,status FROM case_results WHERE sequence IN (
                SELECT (SELECT sequence FROM case_results WHERE case_id=entry.value ORDER BY sequence DESC LIMIT 1)
                FROM json_each(?) AS entry)""", (json.dumps([item["id"] for item in items]),))
            return {"items": items, "page": page, "size": size, "total": total, "counts": counts,
                    "last_statuses": dict(latest)}

    def conditions(self):
        with self.connect() as db:
            return [dict(Scenario.model_validate_json(raw).model_dump(), id=key) for key, raw in db.execute(
                f"SELECT id,content FROM cases WHERE {CASE_ROLE} IN ('precondition','postcondition') ORDER BY rowid")]

    def export_cases(self):
        with self.connect() as db:
            return {key: Scenario.model_validate_json(raw) for key, raw in db.execute(
                "SELECT id,content FROM cases ORDER BY rowid")}

    def move_tests(self, tests, folder):
        keys = list(dict.fromkeys(tests))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_folder(db, folder)
            changed = db.executemany(f"""UPDATE cases SET content=json_set(content, '$.group', ?)
                WHERE id=? AND {CASE_ROLE}='test'""", ((folder, key) for key in keys))
            if changed.rowcount != len(keys):
                raise ValueError("Один из выбранных тестов не найден в проекте.")
        return len(keys)

    def case(self, key):
        with self.connect() as db:
            row = db.execute("SELECT content FROM cases WHERE id=?", (key,)).fetchone()
        return Scenario.model_validate_json(row[0]) if row else None

    @staticmethod
    def _protect_assignments(db, key, role):
        if role not in ("precondition", "postcondition"):
            return
        referenced = db.execute("""
            SELECT 1 FROM cases WHERE json_extract(content, ?) = ?
            OR EXISTS (SELECT 1 FROM json_each(content, ?) WHERE value = ?) LIMIT 1
        """, ("$." + role, key, "$." + role + "s", key)).fetchone()
        if referenced:
            raise ValueError("Сначала отвяжите это условие от тестов.")

    def assign_condition(self, condition_id, targets, assigned):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT json_extract(content,'$.role') FROM cases WHERE id=?", (condition_id,)).fetchone()
            if not row or row[0] not in ("precondition", "postcondition"):
                raise ValueError("Условие не найдено в проекте.")
            role = row[0]
            for key in dict.fromkeys(targets):
                row = db.execute("SELECT content FROM cases WHERE id=?", (key,)).fetchone()
                if not row:
                    raise ValueError("Один из выбранных тестов не найден в проекте.")
                case = Scenario.model_validate_json(row[0])
                if case.role != "test":
                    raise ValueError("Условия можно назначить только тестам.")
                ids = getattr(case, role + "s")
                if assigned and condition_id not in ids:
                    ids.append(condition_id)
                elif not assigned and condition_id in ids:
                    ids.remove(condition_id)
                setattr(case, role, ids[0] if ids else None)
                db.execute("UPDATE cases SET content=? WHERE id=?", (case.model_dump_json(), key))

    def recording_setup(self, assigned):
        with self.connect() as db:
            catalog = ProjectConditions(db)
        ids = catalog.resolve("precondition", assigned)
        return ids, catalog.cases[ids[0]]["url"] if ids else None

    @staticmethod
    def _variable_tokens(db, case):
        keys = {step.variable_id for step in case.steps if step.variable_id}
        if not keys:
            return {}
        tokens = dict(db.execute("SELECT id,token FROM variables WHERE id IN (SELECT value FROM json_each(?))",
                                 (json.dumps(list(keys)),)))
        if len(tokens) != len(keys):
            raise ValueError("Переменная не найдена в этом проекте.")
        return tokens

    def _resolve_variables(self, db, case):
        tokens = self._variable_tokens(db, case)
        if not tokens:
            return case
        steps = []
        for step in case.steps:
            if step.variable_id:
                value = unseal_variable(tokens[step.variable_id], self.path.parent, step.variable_id)
                password = seal(value, self.path.parent, case.url, step.input_origin or case.url)
                step = step.model_copy(update={"variable_id": None, "password_token": password})
            steps.append(step)
        return case.model_copy(update={"steps": steps})

    def resolve_variables(self, case: Scenario) -> Scenario:
        with self.connect() as db:
            return self._resolve_variables(db, case)

    def locator_setup(self, case, step_index):
        """Snapshot only actions that will actually execute, including inherited setup."""
        with self.connect() as db:
            db.execute("BEGIN")
            before = []
            if case.role == "test":
                catalog = ProjectConditions(db)
                for key in catalog.resolve("precondition", case.preconditions):
                    before.append(Scenario.model_validate(catalog.cases[key]))
            if step_index + sum(len(item.steps) for item in before) > 160:
                raise ValueError("Для подбора локатора нужно выполнить больше 160 шагов.")
            prefix = case.model_copy(update={"steps": case.steps[:step_index]})
            return self._resolve_variables(db, prefix), [self._resolve_variables(db, item) for item in before]

    def run_selection(self, request):
        with self.connect() as db:
            db.execute("BEGIN")
            catalog = ProjectConditions(db)
            conditions = {}

            def condition(key):
                if key not in conditions:
                    conditions[key] = self._resolve_variables(db, Scenario.model_validate(catalog.cases[key]))
                return conditions[key]

            selection = []
            if "folder" in request.model_fields_set:
                self._require_folder(db, request.folder)
                rows = db.execute(f"""SELECT id,content FROM cases WHERE {CASE_ROLE}='test'
                                      AND {CASE_FOLDER} IS ? ORDER BY rowid""", (request.folder,))
            else:
                keys = list(dict.fromkeys(request.tests))
                rows = db.execute("""SELECT entry.value,cases.content FROM json_each(?) AS entry
                                     LEFT JOIN cases ON cases.id=entry.value ORDER BY entry.key""", (json.dumps(keys),))
            for key, raw in rows:
                if raw is None:
                    raise ValueError("Один из выбранных тестов не найден.")
                case = Scenario.model_validate_json(raw)
                if case.role != "test":
                    raise ValueError("Выберите тесты, а не условия.")
                before = [condition(k) for k in catalog.resolve("precondition", case.preconditions)]
                after = [condition(k) for k in catalog.resolve("postcondition", case.postconditions)]
                selection.append((key, self._resolve_variables(db, case), before, after))
            if not selection:
                raise ValueError("В этой папке нет тестов для запуска.")
        return selection

    def _validate_case_links(self, db, case, key=None):
        self._require_folder(db, case.group)
        self._variable_tokens(db, case)
        for role in ("precondition", "postcondition"):
            for dependency in getattr(case, role + "s"):
                row = db.execute("SELECT json_extract(content,'$.role') FROM cases WHERE id=?", (dependency,)).fetchone()
                if dependency == key or not row or row[0] != role:
                    raise ValueError("Выбранное условие не найдено или имеет другой тип.")

    @staticmethod
    def _apply_patch(current, patch):
        fields = patch.changes.model_fields_set
        if any(getattr(current, field) != getattr(patch.previous, field) for field in fields):
            if fields.isdisjoint({"name", "url", "steps"}):
                raise CaseConflict("Условия или расположение сценария уже изменились. "
                                   "Обнови страницу и повтори действие.")
            raise CaseConflict("Это поле уже изменили в другой вкладке. Изменения не сохранены. "
                               "Скопируй правки и обнови страницу.")
        data = current.model_dump()
        for field in fields:
            data[field] = getattr(patch.changes, field)
        # Rebuild the legacy aliases even when the user clears the last assignment.
        for role in ("precondition", "postcondition"):
            if role + "s" in fields:
                data.pop(role, None)
        return Scenario.model_validate(data)

    def edit_case(self, key, fields):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT content FROM cases WHERE id=?", (key,)).fetchone()
            if not row:
                raise KeyError(key)
            previous = Scenario.model_validate_json(row[0])
            case = self._apply_patch(previous, fields) if isinstance(fields, CasePatch) else fields.resolve_edit(previous)
            self._validate_case_links(db, case, key)
            if previous.role != case.role:
                self._protect_assignments(db, key, previous.role)
            db.execute("UPDATE cases SET content=? WHERE id=?", (case.model_dump_json(), key))
            if case.role != "test":
                db.execute("UPDATE manual_cases SET source_id=NULL WHERE source_id=?", (key,))
        return case

    def save_case(self, case, key=None, *, from_draft=False):
        if key is not None:
            self.edit_case(key, case)
            return key
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if from_draft and case.group and not db.execute("SELECT 1 FROM groups WHERE id=?", (case.group,)).fetchone():
                case.group = None
            self._validate_case_links(db, case)
            key = uuid4().hex
            db.execute("INSERT INTO cases VALUES(?,?)", (key, case.model_dump_json()))
        return key

    def delete_case(self, key):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT json_extract(content,'$.role') FROM cases WHERE id=?", (key,)).fetchone()
            if old:
                self._protect_assignments(db, key, old[0])
            if not db.execute("DELETE FROM cases WHERE id=?", (key,)).rowcount:
                raise KeyError(key)

    @staticmethod
    def _manual_source(db, key, catalog=None):
        def read(case_id):
            row = db.execute("SELECT content FROM cases WHERE id=?", (case_id,)).fetchone()
            return json.loads(row[0]) if row else None
        case = read(key)
        if not case or case.get("role","test") != "test":
            raise KeyError(key)
        catalog = catalog or ProjectConditions(db)
        def condition(role):
            assigned = case.get(role + "s") or ([case[role]] if case.get(role) else [])
            ids = catalog.resolve(role, assigned)
            if len(ids) < 2:
                return catalog.cases[ids[0]] if ids else None
            items = [catalog.cases[k] for k in ids]
            return {"name": ", ".join(item["name"] for item in items),
                    "steps": [step for item in items for step in item["steps"]]}
        return {"test":case, "before":condition("precondition"), "after":condition("postcondition")}

    def manual_source(self, key):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._manual_source(db, key)

    def _upgrade_manual_revisions(self, db):
        rows = db.execute("SELECT id,source_id,revision FROM manual_cases WHERE source_id IS NOT NULL").fetchall()
        if rows:
            catalog = ProjectConditions(db)
            for key, source, old_revision in rows:
                parts = self._manual_source(db, source, catalog)
                if snapshot_hash(parts) == old_revision:
                    db.execute("UPDATE manual_cases SET revision=? WHERE id=?", (revision(parts), key))

    def manuals(self):
        with self.connect() as db:
            db.execute("BEGIN")
            catalog = ProjectConditions(db)
            return [self._manual_item(db, row, catalog) for row in db.execute(
                "SELECT id,source_id,revision,content FROM manual_cases ORDER BY rowid DESC")]

    def manual_for_source(self, source):
        with self.connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT id,source_id,revision,content FROM manual_cases WHERE source_id=?",
                             (source,)).fetchone()
            return self._manual_item(db, row) if row else None

    def _manual_item(self, db, row, catalog=None):
        key, source, rev, raw = row
        parts = self._manual_source(db, source, catalog) if source else None
        return dict(json.loads(raw), id=key, source_id=source, revision=rev,
                    source_name=parts["test"]["name"] if parts else None, stale=bool(parts and rev != revision(parts)))

    def save_manual(self, case, key=None):
        body = case.model_dump_json(exclude={"source_id", "revision"})
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if key:
                old = db.execute("SELECT source_id,revision FROM manual_cases WHERE id=?", (key,)).fetchone()
                if not old:
                    raise KeyError(key)
                if old[0] != case.source_id:
                    raise ValueError("Связь с автотестом изменилась. Открой ручной тест заново.")
            parts = self._manual_source(db, case.source_id)
            if (not key or old[1] != case.revision) and revision(parts) != case.revision:
                raise ValueError("Автотест изменился. Обнови черновик.")
            if key:
                db.execute("UPDATE manual_cases SET content=?,revision=? WHERE id=?", (body, case.revision, key))
            else:
                key = uuid4().hex
                try:
                    db.execute("INSERT INTO manual_cases VALUES (?,?,?,?)", (key,case.source_id,case.revision,body))
                except sqlite3.IntegrityError:
                    raise ValueError("У этого автотеста уже есть ручной тест-кейс. Нажми «Ручной тест-кейс» в редакторе автотеста.") from None
        return key

    def delete_manual(self, key):
        with self.connect() as db:
            return bool(db.execute("DELETE FROM manual_cases WHERE id=?", (key,)).rowcount)

    def save_run(self, key, content):
        with self.connect() as db:
            db.execute("INSERT INTO runs VALUES(?,?)", (key, json.dumps(content, ensure_ascii=False)))
            db.executemany("INSERT INTO case_results(run_id,case_id,status) VALUES(?,?,?)",
                           ((key, test["case_id"], test["status"]) for test in content["tests"]
                            if test.get("case_id") and test["status"] in ("passed","failed")))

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

    def settings(self, *keys):
        placeholders = ",".join("?" for _ in keys)
        with self.connect() as db:
            return dict(db.execute(f"SELECT key,value FROM settings WHERE key IN ({placeholders})", keys))

    def setting(self, key):
        return self.settings(key).get(key)

    def browser_settings(self, channel):
        value = self.setting("browsers")
        return BrowserSettings.model_validate_json(value) if value else BrowserSettings(browser=channel)

    def set_setting(self, key, value):
        self.set_settings({key: value})

    def set_settings(self, values):
        with self.connect() as db:
            db.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           values.items())
