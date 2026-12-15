"""Transactional persistence for preserving an accepted cost workspace verbatim."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.platform.audit_store import log_event

from .domain import CostingConflict, CostingValidationError
from .repository import SQLiteCostingRepository
from .transfer_codec import encoded
from .transfer_rows import RowBuffer


RECORD_COLUMNS = ("id", "code", "kind", "name", "brand", "models", "status", "version", "created_at", "updated_at")
LEDGER_VERSION = 8


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def read_category_groups(connection: sqlite3.Connection) -> dict[str, str]:
    """Include disabled entries, which may still own historical lines."""
    return dict(connection.execute("SELECT id, group_key FROM costing_line_categories"))


def has_local_cutover(connection: sqlite3.Connection) -> bool:
    """The audit row commits with the replacement and survives ordinary runtime cleanup."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='costing_schema'").fetchone():
        return False  # The standalone trial database has no audit log or local cutover.
    return connection.execute(
        "SELECT 1 FROM audit_logs WHERE target_type='local_cost_cutover' LIMIT 1"
    ).fetchone() is not None


def read_content(connection: sqlite3.Connection) -> dict:
    records = RowBuffer(revisions=False)
    rows = connection.execute(
        "SELECT " + ",".join(RECORD_COLUMNS) + ",payload_json FROM costing_records ORDER BY id",
    )
    for row in rows:
        record = json.loads(row[-1])
        if not isinstance(record, dict) or any(record.get(key) != row[index] for index, key in enumerate(RECORD_COLUMNS)):
            raise CostingValidationError("成本索引与记录内容不一致，请先核对资料。")
        records.append(record, len(row[-1].encode()))
    # Verify the actual stored before image before reusing the previous after object.
    # Business sync may have inserted equivalent JSON with a different key order.
    revisions = RowBuffer(revisions=True)
    prior_id = prior_json = previous = None
    for row in connection.execute(
        "SELECT id,record_id,version,action,actor,created_at,before_json,after_json "
        "FROM costing_revisions ORDER BY record_id,version"
    ):
        if row[1] != prior_id:
            previous = prior_json = None
        if row[6] != prior_json and (
            row[6] is None or prior_json is None or encoded(json.loads(row[6])) != encoded(previous)
        ):
            raise CostingValidationError("成本修订的前后快照不一致，请先核对资料。")
        after = json.loads(row[7])
        revisions.append({"id": row[0], "record_id": row[1], "version": row[2], "action": row[3], "actor": row[4],
                          "created_at": row[5], "after": after}, len(row[7].encode()))
        prior_id, prior_json, previous = row[1], row[7], after
    references = connection.execute("SELECT name,payload_json FROM costing_reference_data").fetchall()
    if len(references) > 1 or references and references[0][0] != "workbook":
        raise CostingValidationError("成本参考资料格式无效。")
    reference_data = json.loads(references[0][1]) if references else None
    if references and not isinstance(reference_data, dict):
        raise CostingValidationError("已有成本参考行内容无效，不能当作空资料覆盖。")
    return {"format_version": LEDGER_VERSION, "records": records.finish(), "revisions": revisions.finish(),
            "references": reference_data}


class CostingTransferRepository:
    def __init__(self, path: Path, *, write: bool = False) -> None:
        self.path = Path(path)
        self.write = write
        self.connection: sqlite3.Connection | None = None

    def __enter__(self):
        mode = "rw" if self.write else "ro"
        self.connection = sqlite3.connect(self.path.resolve().as_uri() + f"?mode={mode}", uri=True, timeout=15)
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("BEGIN IMMEDIATE" if self.write else "BEGIN")
        return self

    def read_content(self) -> dict:
        assert self.connection is not None
        return read_content(self.connection)

    def category_groups(self) -> dict[str, str]:
        assert self.connection is not None
        return read_category_groups(self.connection)

    def restore(self, content: dict) -> None:
        assert self.connection is not None
        repository = SQLiteCostingRepository(self.connection)
        try:
            for record in content["records"]:
                repository.insert(record)
            for revision in content["revisions"]:
                self.connection.execute(
                    """INSERT INTO costing_revisions
                    (id,record_id,version,action,actor,created_at,before_json,after_json)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (revision["id"], revision["record_id"], revision["version"], revision["action"], revision["actor"],
                     revision["created_at"], _json(revision["before"]) if revision["before"] is not None else None,
                     _json(revision["after"])),
                )
            if content["references"] is not None:
                repository.save_references(content["references"])
        except sqlite3.IntegrityError as exc:
            raise CostingConflict("成本迁移数据存在重复或关联冲突，未写入任何资料。") from exc

    def audit(self, *, actor: str, digest: str, records: int, revisions: int) -> None:
        assert self.connection is not None
        if self.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_logs'").fetchone():
            log_event(self.connection, "接入规范成本资料", "costing_transfer", digest,
                      detail=f"保留 {records} 个型号、{revisions} 条修订及原始来源；未覆盖其他业务资料。", actor=actor)

    def cutover_done(self) -> bool:
        assert self.connection is not None
        return has_local_cutover(self.connection)

    def audit_cutover(self, actor: str, result: dict) -> None:
        assert self.connection is not None
        log_event(self.connection, "切换本机成本账本", "local_cost_cutover", "v8", actor=actor,
                  detail=f"替换 {result['old_records']} 单和 {result['old_revisions']} 条修订，"
                         f"接入 {result['records']} 单、{result['items']} 行，其他业务资料已核对。")

    def commit(self) -> None:
        assert self.connection is not None
        self.connection.commit()

    def __exit__(self, exc_type, exc, traceback) -> None:
        assert self.connection is not None
        try:
            self.connection.rollback()
        finally:
            self.connection.close()
