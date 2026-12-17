"""Master records and append-only supplier prices in the main cost database."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.platform.audit_store import log_event
from app.platform.clock import now_text

from .domain import CostingConflict
from .part_categories import CATEGORY_RULES, category_key
from .part_suppliers import supplier_key
from .repository import SQLiteCostingUnitOfWork


_SUPPLIERS = """
    SELECT s.id, s.name, s.contact, s.phone, s.email, s.version,
           (SELECT count(*) FROM (
               SELECT id FROM costing_parts WHERE supplier_id=s.id
               UNION SELECT part_id FROM costing_part_prices WHERE supplier_id=s.id
           )) AS part_count,
           (SELECT count(*) FROM costing_part_prices WHERE supplier_id=s.id) AS price_count
    FROM costing_part_suppliers s
"""

# Don't join the entire price history when displaying a list or looking up a part.
_SUMMARY = """
    SELECT p.id, p.code, coalesce(p.category, '') AS category, p.name, p.spec, p.material, p.finish,
           p.weight_g, p.supplier, p.supplier_id, p.version, coalesce((
        SELECT unit_price FROM costing_part_prices
        WHERE part_id = p.id AND supplier_id = p.supplier_id
        ORDER BY effective_date DESC, id DESC LIMIT 1
    ), '') AS unit_price
    FROM costing_parts p
"""


@contextmanager
def part_store(path: Path, *, write: bool = False, transaction=None):
    with SQLiteCostingUnitOfWork(path, write=write, transaction=transaction) as work:
        assert work.connection is not None
        work.connection.row_factory = sqlite3.Row
        yield PartsRepository(work.connection)
        if write:
            work.commit()


class PartsRepository:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def suppliers(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute(_SUPPLIERS + " ORDER BY name")]

    def supplier(self, supplier_id: int | None, name: str = "") -> dict | None:
        if supplier_id is not None:
            row = self.connection.execute(_SUPPLIERS + " WHERE id=?", (supplier_id,)).fetchone()
        else:
            row = self.connection.execute(_SUPPLIERS + " WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def supplier_names(self, exclude_id: int | None) -> list[str]:
        rows = self.connection.execute("SELECT name FROM costing_part_suppliers WHERE id IS NOT ? ORDER BY name",
                                       (exclude_id,))
        return [row["name"] for row in rows]

    def persist_supplier(self, supplier: dict, actor: str, *, renamed: bool) -> int:
        supplier = {**supplier, "normalized": supplier_key(supplier["name"])}
        if "id" in supplier:
            cursor = self.connection.execute("""
                UPDATE costing_part_suppliers SET name=:name,
                    normalized=CASE WHEN name=:name THEN normalized ELSE :normalized END,
                    contact=:contact, phone=:phone, email=:email, version=version+1
                WHERE id=:id AND version=:version
            """, supplier)
            if not cursor.rowcount:
                raise CostingConflict("供应商资料已变更，请重新打开核对。")
            supplier_id = supplier["id"]
            if renamed:
                # Invalidate open part forms even for a non-preferred supplier.
                # The original company name in each price stays untouched.
                self.connection.execute("""
                    UPDATE costing_parts
                    SET supplier=CASE WHEN supplier_id=:id THEN :name ELSE supplier END, version=version+1
                    WHERE supplier_id=:id OR id IN (SELECT part_id FROM costing_part_prices WHERE supplier_id=:id)
                """, supplier)
            action = "修改零件供应商抬头" if renamed else "修改零件供应商资料"
        else:
            cursor = self.connection.execute("""
                INSERT INTO costing_part_suppliers(name, normalized, contact, phone, email)
                VALUES (:name, :normalized, :contact, :phone, :email) ON CONFLICT DO NOTHING
            """, supplier)
            if not cursor.rowcount:
                raise CostingConflict("该供应商已登记，请直接选用。")
            supplier_id = cursor.lastrowid
            assert supplier_id is not None
            action = "新增零件供应商"
        log_event(self.connection, action, "costing_part_supplier", str(supplier_id),
                  detail=f"版本 {supplier.get('version', 0) + 1}", actor=actor)
        return supplier_id

    def delete_supplier(self, record: dict, actor: str) -> None:
        cursor = self.connection.execute("DELETE FROM costing_part_suppliers WHERE id=:id AND version=:version", record)
        if not cursor.rowcount:
            raise CostingConflict("供应商资料已变更，请重新打开核对。")
        log_event(self.connection, "删除零件供应商", "costing_part_supplier", str(record["id"]), actor=actor)

    def categories(self, *, counts: bool = False) -> list[dict]:
        fields = "id, name, preset, version"
        if counts:
            fields += ", (SELECT count(*) FROM costing_parts WHERE category=c.name) AS part_count"
        rows = self.connection.execute(f"SELECT {fields} FROM costing_part_categories c ORDER BY id")
        return [dict(row) for row in rows]

    def persist_category(self, name: str, current: dict | None, actor: str) -> None:
        preset = current["preset"] if current else None
        if not preset and name in CATEGORY_RULES:
            taken = self.connection.execute("SELECT 1 FROM costing_part_categories WHERE preset=?", (name,)).fetchone()
            if not taken:
                preset = name
        if current:
            if current["name"] == name:
                return
            # The category foreign key cascades the new name. Stale part edits
            # must be rejected even if the user subsequently renames it back.
            cursor = self.connection.execute("""
                UPDATE costing_part_categories SET name=?, normalized=?, preset=?, version=version+1
                WHERE id=? AND version=?
            """, (name, category_key(name), preset, current["id"], current["version"]))
            if not cursor.rowcount:
                raise CostingConflict("类别已变更，请重新打开核对。")
            self.connection.execute("UPDATE costing_parts SET version=version+1 WHERE category=?", (name,))
            log_event(self.connection, "修改零件类别", "costing_part_category", str(current["id"]),
                      detail=f"{current['name']} → {name}", actor=actor)
        else:
            cursor = self.connection.execute("""
                INSERT INTO costing_part_categories(name, normalized, preset) VALUES (?, ?, ?) ON CONFLICT DO NOTHING
            """, (name, category_key(name), preset))
            if not cursor.rowcount:
                raise CostingConflict("该零件类别已存在，请刷新后直接选用。")
            log_event(self.connection, "新增零件类别", "costing_part_category", str(cursor.lastrowid),
                      detail=name, actor=actor)

    def delete_category(self, record: dict, actor: str) -> None:
        cursor = self.connection.execute("DELETE FROM costing_part_categories WHERE id=:id AND version=:version", record)
        if not cursor.rowcount:
            raise CostingConflict("类别已变更，请重新打开核对。")
        log_event(self.connection, "删除零件类别", "costing_part_category", str(record["id"]),
                  detail=record["name"], actor=actor)

    def find(self, query: str, *, lookup: bool = False) -> list[dict]:
        sql = _SUMMARY
        if query:
            keys = ("code", "name", "category", "spec")
            if not lookup:
                keys += ("material", "finish", "supplier")
            sql += " WHERE " + " OR ".join(f"instr(upper(p.{key}), upper(:q))" for key in keys)
        if lookup:
            sql += """ ORDER BY p.code = :q DESC, instr(upper(p.code), upper(:q)) = 1 DESC,
                        p.name = :q DESC, p.code LIMIT 20"""
        else:
            sql += " ORDER BY p.code"
        return [dict(row) for row in self.connection.execute(sql, {"q": query})]

    def get(self, part_id: int) -> dict | None:
        row = self.connection.execute(_SUMMARY + " WHERE p.id=?", (part_id,)).fetchone()
        return dict(row) if row else None

    def get_by_code(self, code: str) -> dict | None:
        cursor = self.connection.cursor()
        cursor.row_factory = sqlite3.Row
        row = cursor.execute(_SUMMARY + " WHERE p.code=?", (code,)).fetchone()
        return dict(row) if row else None

    def history(self, part_id: int) -> list[dict]:
        rows = self.connection.execute("""
            SELECT s.name AS supplier, q.supplier AS quoted_supplier, q.supplier_id,
                   q.unit_price, q.weight_g, q.effective_date, q.created_at, q.actor
            FROM costing_part_prices q JOIN costing_part_suppliers s ON s.id=q.supplier_id
            WHERE q.part_id=? ORDER BY q.effective_date DESC, q.id DESC
        """, (part_id,))
        return [dict(row) for row in rows]

    def persist(self, part: dict, price: dict | None, actor: str) -> int:
        if "id" in part:
            cursor = self.connection.execute("""
                UPDATE costing_parts SET category=nullif(:category, ''), name=:name, spec=:spec,
                    material=:material, finish=:finish,
                    weight_g=:weight_g, supplier=:supplier, supplier_id=:supplier_id, version=version+1
                WHERE id=:id AND version=:version
            """, part)
            if cursor.rowcount != 1:
                raise CostingConflict("零件资料已变更，请重新打开核对。")
            part_id = part["id"]
            action = "修改零件资料"
        else:
            cursor = self.connection.execute("""
                INSERT INTO costing_parts (code, category, name, spec, material, finish, weight_g,
                                           supplier, supplier_id, version)
                VALUES (:code, nullif(:category, ''), :name, :spec, :material, :finish, :weight_g,
                        :supplier, :supplier_id, 1)
                ON CONFLICT(code) DO NOTHING
            """, part)
            if not cursor.rowcount:
                raise CostingConflict(f"零件编码 {part['code']} 已存在，请在已有零件中维护报价。")
            part_id = cursor.lastrowid
            assert part_id is not None
            action = "新增零件资料"
        if price:
            self.connection.execute("""
                INSERT INTO costing_part_prices
                    (part_id, supplier, supplier_id, unit_price, weight_g, effective_date, created_at, actor)
                VALUES (:id, :supplier, :supplier_id, :unit_price, :weight_g, :effective_date, :created_at, :actor)
            """, {**price, "id": part_id, "weight_g": part["weight_g"], "created_at": now_text(), "actor": actor})
        # General audit viewers need not have cost detail permission.
        log_event(self.connection, action, "costing_part", part["code"],
                  detail=f"版本 {part.get('version', 0) + 1}" + ("，追加供应商报价" if price else ""), actor=actor)
        return part_id
