"""Customer product references participating in a catalog rename transaction."""
from __future__ import annotations

import sqlite3

from .domain import clean_bld_no


def check_catalog_rename(connection: sqlite3.Connection, old: str, new: str) -> None:
    affected, collisions = connection.execute(
        """SELECT COUNT(*), COUNT(target.id)
           FROM customer_products source
           LEFT JOIN customer_products target
             ON target.customer_id = source.customer_id AND target.bld_no = ? COLLATE NOCASE
           WHERE source.bld_no = ? COLLATE NOCASE""",
        (new, old),
    ).fetchone()
    if collisions:
        raise ValueError(f"同一客户的商品中已同时存在 {old} 和 {new}，请先核对客户商品后再迁移。")
    if affected:
        clean_bld_no(new)


def rename_catalog_references(
    connection: sqlite3.Connection, old: str, new: str, *, actor: str, timestamp: str,
) -> int:
    # Keep the stable product identity used by every customer drawing and its historical versions.
    return connection.execute(
        """UPDATE customer_products SET bld_no = ?, updated_by = ?, updated_at = ?
           WHERE bld_no = ? COLLATE NOCASE""",
        (new.upper(), actor, timestamp, old),
    ).rowcount
