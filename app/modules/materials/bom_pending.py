"""Unconverted material rows are still production requirements until explicitly reconciled."""
from __future__ import annotations

from app.platform.record_revision import record_revision


def merge_revision(rows):
    # pending_rows returns complete rows in stable identity order.
    return record_revision({"rows": rows})


def pending_rows(conn, *, parent=None, child=None, active_only=False, overlap=False, item_id=None):
    clauses = ["b.sync_id IS NULL", "a.origin IS NULL", "r.origin IS NULL"]
    params = []
    if active_only:
        clauses.append("m.active=1")
    if parent is not None:
        clauses.append("m.model=? COLLATE NOCASE")
        params.append(parent)
    if child is not None:
        clauses.append("m.code=? COLLATE NOCASE")
        params.append(child)
    if item_id is not None:
        clauses.append("m.id=?")
        params.append(item_id)
    extra, links = "", ""
    if overlap:
        extra = """,l.sync_id AS relation,l.qty,l.updated_at AS link_version,p.plate,p.pieces AS yield_count,
                   p.updated_at AS part_version"""
        links = """JOIN bom_links l ON l.active=1 AND l.parent=m.model COLLATE NOCASE
                   AND l.child=m.code COLLATE NOCASE JOIN bom_parts p ON p.code=l.child"""
    return [dict(r) for r in conn.execute(f"""SELECT m.* {extra} FROM material_items m {links}
        LEFT JOIN bom_links b ON b.origin=m.sync_id LEFT JOIN bom_source_aliases a ON a.origin=m.sync_id
        LEFT JOIN bom_removed_sources r ON r.origin=m.sync_id
        WHERE {' AND '.join(clauses)} ORDER BY m.model,m.code,m.id""", params)]


def pending_label(row):
    position = f"原表第 {row['source_row']} 行" if row["source_row"] else f"历史明细 #{row['id']}"
    return f"{row['model']} / {row['code'] or row['part'] or '缺少编码'}（{position}）"


def pending_warning(rows):
    if not rows:
        return ""
    affected = "、".join(pending_label(r) for r in rows[:8])
    suffix = f"等 {len(rows)} 行" if len(rows) > 8 else ""
    return f"{affected}{suffix} 仍参与出料，请先在“迁移核对”中确认历史明细和装配用量。"


def pending_overlaps(conn):
    """Recognize an untouched prior conflict by both source contents and actual assembly usage."""
    return {tuple(row.items()) for row in pending_rows(conn, active_only=True, overlap=True)}


def check_pending(conn, *, previous=(), **filters):
    rows = pending_rows(conn, active_only=True, **filters)
    warning = pending_warning([r for r in rows if tuple(r.items()) not in previous])
    if warning:
        raise ValueError(warning)
