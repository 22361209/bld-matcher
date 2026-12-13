"""Costing part directory migrations, run inside the main migration transaction."""
from __future__ import annotations

import sqlite3

from .part_categories import CATEGORY_RULES, category_key, suggested_category
from .part_suppliers import supplier_key


def install_parts(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE costing_parts (
            id INTEGER PRIMARY KEY,
            code TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK(length(code) > 0),
            name TEXT NOT NULL CHECK(length(name) > 0),
            spec TEXT NOT NULL, material TEXT NOT NULL, finish TEXT NOT NULL,
            weight_g TEXT NOT NULL, supplier TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version > 0)
        )
    """)
    connection.execute("""
        CREATE TABLE costing_part_prices (
            id INTEGER PRIMARY KEY,
            part_id INTEGER NOT NULL REFERENCES costing_parts(id),
            supplier TEXT NOT NULL CHECK(length(supplier) > 0),
            unit_price TEXT NOT NULL, weight_g TEXT NOT NULL,
            effective_date TEXT NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX costing_part_latest_price
        ON costing_part_prices(part_id, supplier, effective_date DESC, id DESC)
    """)


def install_part_categories(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE costing_part_categories (
            name TEXT PRIMARY KEY NOT NULL CHECK(length(name) BETWEEN 1 AND 40),
            normalized TEXT NOT NULL UNIQUE CHECK(length(normalized) > 0)
        )
    """)
    connection.executemany(
        "INSERT INTO costing_part_categories(name, normalized) VALUES (?, ?)",
        [(name, category_key(name)) for name in CATEGORY_RULES],
    )
    connection.execute("ALTER TABLE costing_parts ADD COLUMN category TEXT REFERENCES costing_part_categories(name)")
    parts = connection.execute("SELECT id, name FROM costing_parts").fetchall()
    connection.executemany(
        "UPDATE costing_parts SET category=?, version=version+1 WHERE id=?",
        [(category, part_id) for part_id, name in parts if (category := suggested_category(name, CATEGORY_RULES))],
    )


def install_part_suppliers(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE costing_part_suppliers (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE CHECK(length(name) BETWEEN 1 AND 200),
            normalized TEXT UNIQUE, contact TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0)
        )
    """)
    names = connection.execute("""
        SELECT supplier FROM costing_parts WHERE supplier <> ''
        UNION SELECT supplier FROM costing_part_prices ORDER BY supplier
    """).fetchall()
    # Preserve every historical spelling and its prices. Only the first spelling
    # reserves the shared key, so no additional variant can be registered.
    reserved: set[str] = set()
    for (name,) in names:
        key = supplier_key(name)
        connection.execute("INSERT INTO costing_part_suppliers(name, normalized) VALUES (?, ?)",
                           (name, None if key in reserved else key))
        reserved.add(key)
    for table in ("costing_parts", "costing_part_prices"):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN supplier_id INTEGER REFERENCES costing_part_suppliers(id)")
        connection.execute(f"""
            UPDATE {table} SET supplier_id=(
                SELECT id FROM costing_part_suppliers WHERE name={table}.supplier
            ) WHERE supplier <> ''
        """)
    connection.execute("DROP INDEX costing_part_latest_price")
    connection.execute("""
        CREATE INDEX costing_part_latest_price
        ON costing_part_prices(part_id, supplier_id, effective_date DESC, id DESC)
    """)


def enable_directory_maintenance(connection: sqlite3.Connection) -> None:
    # An open edit form must never target a new record after a delete. Keep
    # existing IDs, including the category display order, and prevent reuse.
    connection.execute("ALTER TABLE costing_part_categories RENAME TO old_part_categories")
    connection.execute("ALTER TABLE costing_part_suppliers RENAME TO old_part_suppliers")
    connection.execute("""
        CREATE TABLE costing_part_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE CHECK(length(name) BETWEEN 1 AND 40),
            normalized TEXT NOT NULL UNIQUE CHECK(length(normalized) > 0),
            preset TEXT UNIQUE, version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0)
        )
    """)
    connection.execute("""
        INSERT INTO costing_part_categories(id, name, normalized)
        SELECT rowid, name, normalized FROM old_part_categories
    """)
    connection.executemany("UPDATE costing_part_categories SET preset=name WHERE name=?",
                           [(name,) for name in CATEGORY_RULES])
    connection.execute("""
        CREATE TABLE costing_part_suppliers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE CHECK(length(name) BETWEEN 1 AND 200),
            normalized TEXT UNIQUE, contact TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0)
        )
    """)
    connection.execute("""
        INSERT INTO costing_part_suppliers(id, name, normalized, contact, phone, email, version)
        SELECT id, name, normalized, contact, phone, email, version FROM old_part_suppliers
    """)
    # Rebind only the foreign keys while both sets of parents are present.
    # Foreign key enforcement stays on throughout the upgrade.
    connection.execute("DROP INDEX costing_part_latest_price")
    for table, column, reference in (
        ("costing_parts", "category", "TEXT REFERENCES costing_part_categories(name) ON UPDATE CASCADE"),
        ("costing_parts", "supplier_id", "INTEGER REFERENCES costing_part_suppliers(id)"),
        ("costing_part_prices", "supplier_id", "INTEGER REFERENCES costing_part_suppliers(id)"),
    ):
        connection.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO old_{column}")
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {reference}")
        connection.execute(f"UPDATE {table} SET {column}=old_{column} WHERE old_{column} IS NOT NULL")
        connection.execute(f"ALTER TABLE {table} DROP COLUMN old_{column}")
    connection.execute("DROP TABLE old_part_categories")
    connection.execute("DROP TABLE old_part_suppliers")
    connection.execute("""
        CREATE INDEX costing_part_latest_price
        ON costing_part_prices(part_id, supplier_id, effective_date DESC, id DESC)
    """)
    connection.execute("CREATE INDEX costing_parts_category ON costing_parts(category)")
    connection.execute("CREATE INDEX costing_parts_supplier ON costing_parts(supplier_id)")
    connection.execute("CREATE INDEX costing_prices_supplier ON costing_part_prices(supplier_id, part_id)")
