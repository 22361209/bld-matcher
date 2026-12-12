"""Tube references resolved inside the caller's BOM read or write transaction."""
from __future__ import annotations

import sqlite3


# Weight is optional. A borrowed part still needs its active source for the specification.
_SOURCE = "FROM tube_items t LEFT JOIN tube_items s ON s.code = t.borrowed_from"
_AVAILABLE = """t.active = 1 AND (COALESCE(t.borrowed_from, '') = ''
                OR (s.active = 1 AND COALESCE(s.borrowed_from, '') = ''))"""


def bom_tube_codes(connection: sqlite3.Connection) -> dict[str, bool]:
    return {row[0]: bool(row[1]) for row in connection.execute(f"SELECT t.code, {_AVAILABLE} {_SOURCE}")}


def read_bom_catalog(connection: sqlite3.Connection, code: str | None = None) -> list[dict]:
    sql = f"""
        SELECT t.code, COALESCE(s.tube_type, t.tube_type) AS tube_type,
               COALESCE(s.spec_text, t.spec_text) AS spec_text
        {_SOURCE} WHERE {_AVAILABLE}
    """
    if code is not None:
        return [dict(row) for row in connection.execute(sql + " AND t.code = ?", (code,))]
    return [dict(row) for row in connection.execute(sql + " ORDER BY t.code")]


def unavailable_tube(code: str) -> ValueError:
    return ValueError(f"管件 {code} 或其借用来源缺失或已停用，请先建立管件资料、启用或同步后再试。")


def require_bom_tube(connection: sqlite3.Connection, code: str) -> None:
    if not read_bom_catalog(connection, code):
        raise unavailable_tube(code)
