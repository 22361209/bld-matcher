"""Cost schema shared by explicit trial and main-database migrations."""
from __future__ import annotations

import sqlite3


COSTING_TABLES = ("costing_records", "costing_revisions", "costing_reference_data", "costing_line_categories")
_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS costing_records (
    id TEXT PRIMARY KEY,
    code TEXT NOT NULL UNIQUE COLLATE NOCASE,
    kind TEXT NOT NULL CHECK(kind IN ({kinds})),
    name TEXT NOT NULL,
    brand TEXT NOT NULL,
    models TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ready', 'draft')),
    version INTEGER NOT NULL CHECK(version > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS costing_records_status ON costing_records(status, updated_at);
CREATE TABLE IF NOT EXISTS costing_revisions (
    id INTEGER PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES costing_records(id),
    version INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT NOT NULL,
    UNIQUE(record_id, version)
);
CREATE TABLE IF NOT EXISTS costing_reference_data (
    name TEXT PRIMARY KEY CHECK(name = 'workbook'),
    payload_json TEXT NOT NULL
);
"""
SCHEMA = _LEDGER_SCHEMA.format(kinds="'arm', 'ball', 'bushing'") + """
CREATE TABLE IF NOT EXISTS costing_line_categories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    group_key TEXT NOT NULL,
    keywords_json TEXT NOT NULL,
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    version INTEGER NOT NULL CHECK(version>0)
);
"""


def _install(connection: sqlite3.Connection, ddl: str) -> None:
    # executescript would implicitly commit the migration transaction.
    for statement in ddl.split(";"):
        if statement.strip():
            connection.execute(statement)


def install_legacy_schema(connection: sqlite3.Connection) -> None:
    """Keep the original migration 044 reproducible."""
    _install(connection, _LEDGER_SCHEMA.format(kinds="'arm', 'ball'"))


def install_schema(connection: sqlite3.Connection) -> None:
    """Upgrade the ledger inside the caller's migration transaction."""
    ledger = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='costing_records'").fetchone()
    rebuild = ledger is not None and "'bushing'" not in ledger[0]
    if rebuild:
        # SQLite cannot widen a CHECK in place. Keep both versions of the
        # parent table until the complete history references the new one.
        connection.execute("ALTER TABLE costing_revisions RENAME TO costing_revisions_062")
        connection.execute("ALTER TABLE costing_records RENAME TO costing_records_062")
        connection.execute("DROP INDEX IF EXISTS costing_records_status")
    _install(connection, SCHEMA)
    if rebuild:
        connection.execute("INSERT INTO costing_records SELECT * FROM costing_records_062")
        connection.execute("INSERT INTO costing_revisions SELECT * FROM costing_revisions_062")
        connection.execute("DROP TABLE costing_revisions_062")
        connection.execute("DROP TABLE costing_records_062")
        if connection.execute("PRAGMA foreign_key_check(costing_revisions)").fetchone():
            raise ValueError("成本修订存在缺失的成本单，请核对后再升级。")


def install_current_schema(connection: sqlite3.Connection) -> None:
    """Keep the complete pre-v8 ledger separate, without converting any financial facts."""
    if any(row[1] == "ledger_format" for row in connection.execute("PRAGMA table_info(costing_records)")):
        return
    if connection.execute("PRAGMA table_info(costing_records)").fetchone():
        connection.execute("DROP INDEX IF EXISTS costing_records_status")
        # SQLite keeps the original foreign key pointing to the renamed parent.
        for table in ("costing_records", "costing_revisions", "costing_reference_data"):
            connection.execute(f"ALTER TABLE {table} RENAME TO archive_{table}_064")
    _install(connection, SCHEMA)
    connection.execute("ALTER TABLE costing_records ADD COLUMN ledger_format INTEGER NOT NULL DEFAULT 8 CHECK (ledger_format=8)")
