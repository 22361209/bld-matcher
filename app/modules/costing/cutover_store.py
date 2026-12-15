"""Storage boundary for the one-off, authorized local ledger replacement (ADR 0072)."""
from __future__ import annotations

import hashlib
import sqlite3

from .transfer_repository import LEDGER_VERSION, RECORD_COLUMNS, CostingTransferRepository
from .values import CostingValidationError


_LEDGER = {"costing_records", "costing_revisions"}
_WRITTEN = _LEDGER | {"audit_logs"}
_MAIN = _WRITTEN | {
    "schema_migrations", "products", "users", "quote_records", "costing_source_identity",
    "costing_reference_data", "costing_line_categories", "costing_grade_rates", "costing_parts",
    "archive_costing_records_064", "archive_costing_revisions_064", "archive_costing_reference_data_064",
}


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT name FROM main.sqlite_schema WHERE type='table' ORDER BY name COLLATE BINARY"
    )]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def protected_state(conn: sqlite3.Connection) -> str:
    """Compare table contents without exposing them or depending on row or page order."""
    result = hashlib.sha256()
    for table in _tables(conn):
        if table in _WRITTEN or (table.startswith("sqlite_") and table != "sqlite_sequence"):
            continue
        sql = f"SELECT * FROM main.{_quoted(table)}"
        if table == "sqlite_sequence":
            # Login adds an audit row between backup and the authenticated preview.
            sql += " WHERE name <> 'audit_logs'"
        rows = conn.execute(sql)
        # SQLite native types have distinct tuple representations, including NULL and BLOB.
        # Sort only fixed-size hashes, retaining duplicate rows even without a primary key.
        hashes = sorted(hashlib.sha256(repr(tuple(row)).encode()).digest() for row in rows)
        header = (table, tuple(column[0] for column in rows.description), len(hashes))
        result.update(hashlib.sha256(repr(header).encode()).digest())
        for digest in hashes:
            result.update(digest)
    return result.hexdigest()


def check_layout(conn: sqlite3.Connection) -> None:
    """Fail closed on trial databases, unknown ledger layouts or collateral writes."""
    tables = _tables(conn)
    if (not _MAIN.issubset(tables) or "costing_schema" in tables
            or conn.execute("SELECT 1 FROM sqlite_temp_schema LIMIT 1").fetchone()
            or any(row[1] not in {"main", "temp"} for row in conn.execute("PRAGMA database_list"))):
        raise CostingValidationError("需要独立连接到已升级的本机主库，不能切换当前数据库。")
    migrations = {row[0] for row in conn.execute("SELECT id FROM schema_migrations")}
    if not {"065_costing_structured_ledger", "066_costing_detail_cost"} <= migrations:
        raise CostingValidationError("本机成本账本迁移未完成。")
    columns = {
        "costing_records": (*RECORD_COLUMNS, "payload_json", "ledger_format"),
        "costing_revisions": ("id", "record_id", "version", "action", "actor", "created_at", "before_json", "after_json"),
        "audit_logs": ("id", "action", "target_type", "target_key", "actor", "detail", "created_at"),
    }
    for table, expected in columns.items():
        fields = list(conn.execute(f"PRAGMA main.table_xinfo({_quoted(table)})"))
        actual = tuple(field[1] for field in fields)
        # Migration 001 appended actor to an existing audit log. Fresh installations
        # place it before detail instead. Both versions use explicit column names.
        if table == "audit_logs" and actual == ("id", "action", "target_type", "target_key", "detail", "created_at", "actor"):
            expected = actual
        if actual != expected or fields[0][5] != 1 or any(field[6] for field in fields):
            raise CostingValidationError("成本账本或审计表结构不符，不能切换。")
        if table == "costing_records" and (not fields[-1][3] or fields[-1][4] != str(LEDGER_VERSION)):
            raise CostingValidationError("成本账本格式版本不符。")
    if conn.execute("SELECT 1 FROM costing_records WHERE ledger_format IS NOT ? LIMIT 1", (LEDGER_VERSION,)).fetchone():
        raise CostingValidationError("成本账本含有不同版本的资料。")
    if conn.execute("SELECT 1 FROM costing_reference_data LIMIT 1").fetchone():
        raise CostingValidationError("已有成本参考资料，需先单独核对。")
    if any(row[0].casefold() in _WRITTEN for row in conn.execute(
            "SELECT tbl_name FROM main.sqlite_schema WHERE type='trigger'")):
        raise CostingValidationError("成本或审计表存在额外触发器，不能切换。")
    links = []
    for table in tables:
        for fk in conn.execute(f"PRAGMA main.foreign_key_list({_quoted(table)})"):
            if table in _WRITTEN or fk[2].casefold() in _WRITTEN:
                links.append((table, *tuple(fk)[2:7]))
    if links != [("costing_revisions", "costing_records", "record_id", "id", "NO ACTION", "NO ACTION")]:
        raise CostingValidationError("成本或审计表存在非预期外键关系，不能切换。")


def replace_rows(repository: CostingTransferRepository, snapshot: dict) -> None:
    """Use the repository's BEGIN IMMEDIATE. The caller verifies, audits and commits."""
    conn = repository.connection
    if (not repository.write or conn is None or not conn.in_transaction
            or not conn.execute("PRAGMA foreign_keys").fetchone()[0]):
        raise CostingValidationError("切换必须使用启用外键保护的写事务。")
    if snapshot["references"] is not None or not snapshot["records"] or not snapshot["revisions"]:
        raise CostingValidationError("切换需要完整成本首版，不接受额外参考资料。")
    check_layout(conn)

    def authorize(operation, table, column, database, trigger):
        if operation in (sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT):
            return sqlite3.SQLITE_OK
        if (operation in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE)
                and database == "main" and table in _LEDGER and trigger is None):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(authorize)
    try:
        conn.execute("DELETE FROM costing_revisions")
        conn.execute("DELETE FROM costing_records")
        repository.restore(snapshot)
    finally:
        conn.set_authorizer(None)
    if conn.execute("PRAGMA main.foreign_key_check").fetchone():
        raise CostingValidationError("切换后存在缺失的外键引用，不能提交。")
