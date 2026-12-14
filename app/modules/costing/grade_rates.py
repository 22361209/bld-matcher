"""Append-only local steel prices. Read them in the caller's transaction."""
from __future__ import annotations

import sqlite3

from app.platform.audit_store import log_event


def ensure_grade_rates(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS costing_grade_rates (
            id INTEGER PRIMARY KEY,
            grade TEXT NOT NULL,
            price TEXT NOT NULL,
            actor TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS costing_grade_rates_latest ON costing_grade_rates(grade,id DESC)")


def read_grade_rates(connection: sqlite3.Connection) -> dict[str, str]:
    return dict(connection.execute("""
        SELECT grade,price FROM costing_grade_rates
        WHERE id IN (SELECT MAX(id) FROM costing_grade_rates GROUP BY grade)
    """))


def current_rate(connection: sqlite3.Connection, grade: str) -> tuple[int, str | None]:
    latest = connection.execute(
        "SELECT id,price FROM costing_grade_rates WHERE grade=? ORDER BY id DESC LIMIT 1", (grade,)
    ).fetchone()
    return (latest[0], latest[1]) if latest else (0, None)


def recent_rates(connection: sqlite3.Connection) -> list[dict]:
    rows = connection.execute(
        "SELECT grade,price,actor,created_at FROM costing_grade_rates ORDER BY id DESC LIMIT 30"
    )
    return [{"grade": grade, "price": price, "actor": actor, "created_at": time} for grade, price, actor, time in rows]


def append_grade_rate(connection: sqlite3.Connection, grade: str, price: str, previous: str | None,
                      *, actor: str, created_at: str) -> None:
    connection.execute(
        "INSERT INTO costing_grade_rates(grade,price,actor,created_at) VALUES (?,?,?,?)",
        (grade, price, actor, created_at),
    )
    # Only the price history above is restricted to cost managers.
    log_event(connection, "维护冲压材料单价", "costing_grade_rate", grade,
              detail="首次设置单价" if previous is None else "调整单价", actor=actor)
