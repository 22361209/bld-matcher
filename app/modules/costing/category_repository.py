"""The local dictionary is independent of the immutable cost-sheet revisions."""
from __future__ import annotations

import json
import sqlite3

from app.platform.audit_store import log_event

from .line_categories import CategoryCatalog


class CategoryRepository:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def catalog(self) -> CategoryCatalog:
        entries = self.connection.execute("""
            SELECT id, name, group_key, keywords_json, active, version
            FROM costing_line_categories ORDER BY rowid
        """)
        return CategoryCatalog([{"id": key, "name": name, "group_key": group, "keywords": json.loads(keywords),
                                 "active": bool(active), "version": version}
                                for key, name, group, keywords, active, version in entries])

    def used_keys(self) -> set[str]:
        # Every current sheet also has a revision. Include both to protect imported legacy sheets.
        return {row[0] for row in self.connection.execute("""
            SELECT DISTINCT coalesce(json_extract(i.value, '$.category_id'), json_extract(i.value, '$.category'))
            FROM costing_revisions r, json_each(r.after_json, '$.items') i
            UNION
            SELECT DISTINCT coalesce(json_extract(i.value, '$.category_id'), json_extract(i.value, '$.category'))
            FROM costing_records r, json_each(r.payload_json, '$.items') i
        """)}

    def persist(self, entry: dict, action: str, actor: str) -> None:
        # All writes run under BEGIN IMMEDIATE, after validating the version inside the lock.
        if action == "delete":
            self.connection.execute("DELETE FROM costing_line_categories WHERE id=?", (entry["id"],))
        else:
            self.connection.execute("""
                INSERT INTO costing_line_categories(id, name, group_key, keywords_json, active, version)
                VALUES (:id, :name, :group_key, :keywords_json, :active, :version)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, keywords_json=excluded.keywords_json,
                    active=excluded.active, version=excluded.version
            """, {**entry, "keywords_json": json.dumps(entry["keywords"], ensure_ascii=False)})
        verb = {"create": "新增", "update": "修改", "enable": "启用", "disable": "停用", "delete": "删除"}[action]
        log_event(self.connection, verb + "成本类别", "costing_line_category", entry["id"],
                  detail=f"版本 {entry['version']}", actor=actor)
