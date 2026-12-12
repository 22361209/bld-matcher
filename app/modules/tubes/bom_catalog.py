"""Tube references resolved inside the caller's BOM read or write transaction."""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from app.platform.record_revision import revision_time

from .domain import TubeCodeConflict


# Weight is optional. A borrowed part still needs its active source for the specification.
_SOURCE = "FROM tube_items t LEFT JOIN tube_items s ON s.code = t.borrowed_from"
_AVAILABLE = """t.active = 1 AND (COALESCE(t.borrowed_from, '') = ''
                OR (s.active = 1 AND COALESCE(s.borrowed_from, '') = ''))"""


def resolve_tube_code(connection: sqlite3.Connection, code: str, *, exact_detail: bool = False) -> str | None:
    """Resolve identity before considering active state or weight availability."""
    matches = [r[0] for r in connection.execute("SELECT code FROM tube_items WHERE code=? COLLATE NOCASE", (code,))]
    if len(matches) > 1:
        if exact_detail and code in matches:
            return code
        raise TubeCodeConflict(code)
    return matches[0] if matches else None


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


def normalize_imported_borrows(connection: sqlite3.Connection, imported_codes: set[str]) -> None:
    """Flatten the affected chains after merging. Local aliases may have been absent from the package."""
    parents = {}
    children = defaultdict(list)
    roots: dict[str, str | None] = {}
    spellings = defaultdict(set)
    for code, source, active in connection.execute("SELECT code, borrowed_from, active FROM tube_items"):
        parents[code] = source
        spellings[code.casefold()].add(code)
        if source:
            children[source].append(code)
        if not active:
            roots[code] = None
        elif not source:
            roots[code] = code

    affected = set(imported_codes)
    pending = list(affected)
    while pending:
        for alias in children[pending.pop()]:
            if alias not in affected:
                affected.add(alias)
                pending.append(alias)

    changes = []
    for code in sorted(affected):
        current = code
        path: set[str] = set()
        while current in parents and current not in roots:
            if current in path:
                raise ValueError(f"管件 {current} 的借用关系形成循环，请先核对来源管件。")
            path.add(current)
            current = parents[current]
        for identifier in (*path, current):
            variants = spellings[identifier.casefold()]
            if variants and variants != {identifier}:
                raise TubeCodeConflict(identifier)
        # A missing or disabled source may arrive in a later package. Never bypass it.
        root = roots.get(current)
        roots.update(dict.fromkeys(path, root))
        if root and root != code and parents[code] != root:
            changes.append((root, revision_time(), code))
    connection.executemany("UPDATE tube_items SET borrowed_from=?, updated_at=? WHERE code=?", changes)
