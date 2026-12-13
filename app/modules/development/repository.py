from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.platform.audit_store import log_event
from app.platform.clock import now_text

from .domain import fail, validate_aggregate
from .ownership import has_accounts

TABLES = {name: f"development_{name}" for name in
          ("projects", "branches", "tasks", "components", "operations", "suppliers", "sources")}


class SQLiteDevelopmentRepository:
    def __init__(self, connection):
        self.connection = connection

    def bind_owner(self, branch_id):
        if not has_accounts(self.connection):
            return
        self.connection.execute("DELETE FROM development_branch_owners WHERE branch_id=?", (branch_id,))
        self.connection.execute("""INSERT INTO development_branch_owners(branch_id,user_id)
            SELECT b.id,u.id FROM development_branches b JOIN users u ON u.username=b.owner_username
            WHERE b.id=? AND u.active=1""", (branch_id,))

    def matches_owner(self, branch_id, actor, actor_user_id):
        if not has_accounts(self.connection):
            return actor_user_id is None
        return self.connection.execute("""SELECT 1 FROM development_branch_owners o JOIN users u ON o.user_id=u.id
            WHERE o.branch_id=? AND u.username=? AND u.active=1 AND (? IS NULL OR u.id=?)""",
            (branch_id, actor, actor_user_id, actor_user_id)).fetchone() is not None

    def active_owner_id(self, username):
        row = self.connection.execute("SELECT id FROM users WHERE username=? AND active=1", (username,)).fetchone()
        return row["id"] if row else None

    def get(self, kind, identifier):
        row = self.connection.execute(f"SELECT * FROM {TABLES[kind]} WHERE id=?", (identifier,)).fetchone()
        return dict(row) if row else None

    def rows(self, kind, *, project_id=None):
        where = " WHERE project_id=?" if project_id else ""
        rows = self.connection.execute(f"SELECT * FROM {TABLES[kind]}{where} ORDER BY id",
                                       (project_id,) if project_id else ()).fetchall()
        return [dict(row) for row in rows]

    def _columns(self, kind):
        return {row[1] for row in self.connection.execute(f"PRAGMA table_info({TABLES[kind]})")}

    def insert(self, kind, data):
        if not set(data) <= self._columns(kind):
            fail("开发记录含有未知字段。")
        columns = list(data)
        placeholders = ",".join("?" for _ in columns)
        self.connection.execute(f"INSERT INTO {TABLES[kind]} ({','.join(columns)}) VALUES ({placeholders})",
                                tuple(data[key] for key in columns))

    def update(self, kind, identifier, data):
        if not set(data) <= self._columns(kind) or "id" in data:
            fail("开发记录更新字段无效。")
        if not data:
            return
        clauses = ",".join(f"{key}=?" for key in data)
        self.connection.execute(f"UPDATE {TABLES[kind]} SET {clauses} WHERE id=?", (*data.values(), identifier))

    def project_headers(self, *, worksheet, include_archived, query):
        where = ["1"] if include_archived else ["p.archived = 0"]
        if worksheet is not None:
            where.append("w.project_id IS NOT NULL" if worksheet else "w.project_id IS NULL")
        # Search legacy branch codes in the same order as export_aggregate, without
        # opening each component tree. Python casefold also covers non-ASCII names.
        codes: dict[str, list[str]] = {}
        if query and worksheet is not True:
            for row in self.connection.execute("SELECT project_id,code FROM development_branches ORDER BY id"):
                codes.setdefault(row["project_id"], []).append(row["code"])
        result = []
        for row in self.connection.execute(f"""
            SELECT p.*, w.project_id IS NOT NULL AS has_sheet,
                   json_extract(w.content, '$.started') AS started,
                   json_extract(w.content, '$.completed') AS completed
            FROM development_projects p LEFT JOIN development_worksheets w ON w.project_id = p.id
            WHERE {' AND '.join(where)} ORDER BY p.updated_at DESC, p.id DESC"""):
            if query:
                fields = [row["core_number"], row["title"], row["owner_username"], *codes.get(row["id"], ())]
                if query not in " ".join(fields).casefold():
                    continue
            result.append(dict(row))
        return result

    def worksheets(self, project_ids):
        result = {}
        for start in range(0, len(project_ids), 500):
            batch = project_ids[start:start + 500]
            placeholders = ",".join("?" for _ in batch)
            for row in self.connection.execute(
                f"SELECT project_id,content FROM development_worksheets WHERE project_id IN ({placeholders})", batch,
            ):
                result[row["project_id"]] = json.loads(row["content"])
        return result

    def get_worksheet(self, project_id):
        row = self.connection.execute("SELECT content FROM development_worksheets WHERE project_id=?", (project_id,)).fetchone()
        return json.loads(row["content"]) if row else None

    def save_worksheet(self, project_id, sheet):
        self.connection.execute("""INSERT INTO development_worksheets(project_id, content) VALUES (?, ?)
            ON CONFLICT(project_id) DO UPDATE SET content=excluded.content""",
            (project_id, json.dumps(sheet, ensure_ascii=False, separators=(",", ":"))))

    def claim_project(self, project_id, expected_version, *, worksheet=False):
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN IMMEDIATE")
        project = self.get("projects", project_id)
        if not project:
            fail("开发单不存在。", code="development.not_found")
        if project["archived"]:
            fail("开发单已归档，资料保留且只读。", code="development.archived")
        if (self.get_worksheet(project_id) is not None) != worksheet:
            fail("请使用当前开发单对应的登记页面。", code="development.wrong_form")
        try:
            version = int(expected_version)
        except (TypeError, ValueError, OverflowError):
            version = 0
        if isinstance(expected_version, bool) or str(version) != str(expected_version) or version != project["version"]:
            fail("开发资料已由其他人更新，请刷新后重试。", code="development.version_conflict")
        self.connection.execute("UPDATE development_projects SET version=version+1,updated_at=? WHERE id=?",
                                (now_text(), project_id))
        return project

    def export_aggregate(self, project_id):
        project = self.get("projects", project_id)
        if not project:
            fail("开发单不存在。", code="development.not_found")
        result: dict = {"project": project}
        sheet = self.get_worksheet(project_id)
        if sheet is not None:
            result["worksheet"] = sheet
        for kind in ("branches", "tasks", "components", "operations"):
            result[kind] = self.rows(kind, project_id=project_id)
        supplier_ids = {row["supplier_id"] for row in result["tasks"] if row["supplier_id"]}
        result["suppliers"] = [self.get("suppliers", identifier) for identifier in sorted(supplier_ids)]
        source_ids = {row["borrowed_source_id"] for row in result["components"] if row["borrowed_source_id"]}
        result["sources"] = [self.get("sources", identifier) for identifier in sorted(source_ids)]
        return result

    def invalidate_confirmations(self, project_id, branch_ids=None):
        sql = """UPDATE development_branches SET confirmed_by='',confirmed_at='',actual_date='',updated_at=?
                 WHERE project_id=?"""
        args = [now_text(), project_id]
        if branch_ids is not None:
            if not branch_ids:
                return
            sql += f" AND id IN ({','.join('?' for _ in branch_ids)})"
            args.extend(branch_ids)
        self.connection.execute(sql, args)

    def invalidate_for_target(self, project_id, target_type, target_id):
        targets = [(target_type, target_id)]
        if target_type == "document":
            targets = self.connection.execute(
                "SELECT target_type, target_id FROM development_document_links WHERE project_id=? AND document_id=?",
                (project_id, target_id),
            ).fetchall()
        branches, tasks = set(), set()
        for kind, identifier in targets:
            if kind == "project":
                self.invalidate_confirmations(project_id)
                return
            if kind == "branch":
                branches.add(identifier)
            elif kind == "task":
                tasks.add(identifier)
            elif kind == "operation":
                operation = self.get("operations", identifier)
                if operation and operation["project_id"] == project_id:
                    tasks.add(operation["task_id"])
        if tasks:
            branches.update(row["branch_id"] for row in self.rows("components", project_id=project_id)
                            if not row["archived"] and row["task_id"] in tasks)
        self.invalidate_confirmations(project_id, sorted(branches))

    def delete_legacy_project(self, project_id):
        for kind in ("document_links", "document_revisions", "documents", "operations",
                     "components", "tasks", "branches"):
            self.connection.execute(f"DELETE FROM development_{kind} WHERE project_id=?", (project_id,))
        self.connection.execute("DELETE FROM development_projects WHERE id=?", (project_id,))

    def has_released_drawing(self, project_id, task_id, *, target_type="task"):
        from .document_repository import SQLiteDevelopmentDocumentRepository
        return SQLiteDevelopmentDocumentRepository(self.connection).has_released_drawing(project_id, target_type, task_id)

    def audit(self, action, project_id, detail, *, actor):
        log_event(self.connection, action, "development_project", project_id, detail, actor=actor)

    def copy_document_links(self, project_id, target_type, source_id, target_id, *, actor):
        from .document_repository import SQLiteDevelopmentDocumentRepository
        SQLiteDevelopmentDocumentRepository(self.connection).copy_target_links(
            project_id, target_type, source_id, target_id, actor=actor)

    def import_aggregate(self, data, *, allowed_supplier_updates=(), invalidate_branches=()):
        validate_aggregate(data)
        project_id = data["project"]["id"]
        # A UUID has one owning aggregate forever. Never let an imported row steal it.
        for kind in ("branches", "tasks", "components", "operations"):
            for row in data.get(kind, []):
                existing = self.get(kind, row["id"])
                if existing and existing["project_id"] != project_id:
                    fail("永久标识已属于其他开发单。", code="development.identity_conflict")
        for supplier in data.get("suppliers", []):
            existing = self.get("suppliers", supplier["id"])
            if existing and existing != supplier and supplier["id"] not in allowed_supplier_updates:
                fail("供应商主档已变化，请先处理供应商冲突。", code="development.supplier_conflict")
        for source in data.get("sources", []):
            existing = self.get("sources", source["id"])
            if existing and existing != source:
                fail("同一借用来源永久标识的内容不同，不能替换。", code="development.source_identity_conflict")
        # Deferrable self FK permits parent rows to arrive in any order.
        incoming_project = dict(data["project"])
        current_project = self.get("projects", project_id)
        if current_project:
            if (self.get_worksheet(project_id) is not None) != ("worksheet" in data):
                fail("同一开发单不能更改登记格式。", code="development.identity_conflict")
            incoming_project["version"] = max(current_project["version"], incoming_project["version"]) + 1
        for kind, rows in (("suppliers", data.get("suppliers", [])), ("sources", data.get("sources", [])), ("projects", [incoming_project]),
                           *((kind, data.get(kind, [])) for kind in ("branches", "tasks", "components", "operations"))):
            for row in rows:
                existing = self.get(kind, row["id"])
                if existing:
                    if (kind == "branches" and existing["owner_username"] != row["owner_username"]
                            and has_accounts(self.connection)):
                        self.connection.execute("DELETE FROM development_branch_owners WHERE branch_id=?", (row["id"],))
                    self.update(kind, row["id"], {key: value for key, value in row.items() if key != "id"})
                else:
                    self.insert(kind, row)
        if "worksheet" in data:
            self.save_worksheet(project_id, data["worksheet"])
        if invalidate_branches:
            self.invalidate_confirmations(project_id, invalidate_branches)
        validate_aggregate(self.export_aggregate(project_id))


class SQLiteDevelopmentUnitOfWork:
    def __init__(self, database_path: Path, *, connection_factory=None):
        self.database_path = Path(database_path)
        self.connection_factory = connection_factory
        self.connection = None

    def __enter__(self):
        # Runtime paths are opened read/write only; this never creates a database or migrates on request.
        if self.connection_factory:
            self.connection = self.connection_factory(self.database_path)
        else:
            self.connection = sqlite3.connect(f"{self.database_path.resolve().as_uri()}?mode=rw", uri=True, timeout=5)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.repository = SQLiteDevelopmentRepository(self.connection)
        from .document_repository import SQLiteDevelopmentDocumentRepository
        self.documents = SQLiteDevelopmentDocumentRepository(self.connection)
        return self

    def commit(self):
        assert self.connection is not None
        self.connection.commit()

    @property
    def in_transaction(self):
        assert self.connection is not None
        return self.connection.in_transaction

    def begin(self, *, write=True):
        assert self.connection is not None
        self.connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")

    def __exit__(self, exc_type, exc, traceback):
        assert self.connection is not None
        self.connection.rollback()
        self.connection.close()


def sync_export_aggregates(connection):
    repository = SQLiteDevelopmentRepository(connection)
    return [repository.export_aggregate(row["id"]) for row in repository.rows("projects")]


def sync_validate_aggregate(data):
    validate_aggregate(data)


def sync_import_aggregate(connection, data, *, allowed_supplier_updates=(), invalidate_branches=()):
    SQLiteDevelopmentRepository(connection).import_aggregate(
        data, allowed_supplier_updates=allowed_supplier_updates, invalidate_branches=invalidate_branches,
    )
