"""Protect material masters that identify a tube by its external code."""
from __future__ import annotations

import sqlite3

from app.modules.tubes.bom_catalog import bom_tube_codes, require_bom_tube

from .bom_common import TUBE_KINDS


def bom_tube_references(connection: sqlite3.Connection) -> dict[str, bool]:
    """Resolve the current material masters, including aliases whose source may change during sync."""
    placeholders = ", ".join("?" for _ in TUBE_KINDS)
    available = bom_tube_codes(connection)
    return {
        row[0]: available.get(row[0], False)
        for row in connection.execute(f"SELECT code FROM bom_parts WHERE kind IN ({placeholders})", TUBE_KINDS)
    }


def validate_tube_import(connection: sqlite3.Connection, previous: dict[str, bool]) -> None:
    # Materials and tubes can arrive separately. Only reject newly broken local references.
    for code, available in bom_tube_references(connection).items():
        if not available and previous.get(code):
            raise ValueError(f"管件 {code} 已在生产 BOM 中建档，导入后管件或其借用来源将不可用。"
                             "请先核对管件启用状态和借用关系，整包导入已取消。")


def protect_tube_reference(connection: sqlite3.Connection, code: str) -> None:
    placeholders = ", ".join("?" for _ in TUBE_KINDS)
    if connection.execute(
        # Tube references resolve the literal code. Permit repair of an unreferenced case variant.
        f"SELECT 1 FROM bom_parts WHERE code = ? COLLATE BINARY AND kind IN ({placeholders})", (code, *TUBE_KINDS)
    ).fetchone():
        raise ValueError(f"管件 {code} 已在生产 BOM 中建档，请先处理对应物料和借用关系，再改号或停用。")


def check_assembly_tubes(connection: sqlite3.Connection, child: str) -> None:
    """A referenced subassembly can itself include tubes from a partial sync package."""
    placeholders = ", ".join("?" for _ in TUBE_KINDS)
    for row in connection.execute(
        f"""WITH RECURSIVE tree(code) AS (
            SELECT ? UNION SELECT b.child FROM bom_links b JOIN tree ON tree.code=b.parent WHERE b.active=1
        )
        SELECT p.code FROM tree JOIN bom_parts p ON p.code=tree.code WHERE p.kind IN ({placeholders})""",
        (child, *TUBE_KINDS),
    ):
        require_bom_tube(connection, row[0])
