"""Local tube purchase prices and read-only cost-sheet candidates."""
from __future__ import annotations

import sqlite3
from decimal import Decimal, DecimalException
from fractions import Fraction
from uuid import NAMESPACE_URL, uuid5

from app.modules.exact_money import fraction, quantize

from .weights import exact_single_weight
from .bom_catalog import resolve_tube_code
from .domain import TubeCodeConflict, normalize_spec_search


_MAX = Decimal("1000000000000")
PURCHASED = "外购"
SUBCONTRACTED = "委外加工"


def ensure_tube_costs(connection: sqlite3.Connection) -> None:
    """Keep prices out of tube_items and every ordinary tube data package."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tube_item_costs (
            tube_id INTEGER PRIMARY KEY REFERENCES tube_items(id) ON DELETE CASCADE,
            material_attribute TEXT NOT NULL CHECK(material_attribute IN ('外购', '委外加工')),
            purchase_price TEXT, raw_price TEXT, processing_fee TEXT,
            version INTEGER NOT NULL CHECK(version > 0),
            updated_at TEXT NOT NULL, updated_by TEXT NOT NULL,
            CHECK ((material_attribute = '外购' AND purchase_price IS NOT NULL
                      AND raw_price IS NULL AND processing_fee IS NULL)
                OR (material_attribute = '委外加工' AND purchase_price IS NULL
                      AND raw_price IS NOT NULL AND processing_fee IS NOT NULL))
        )
    """)
    # Older catalogue writers may open SQLite without PRAGMA foreign_keys.
    connection.execute("""
        CREATE TRIGGER IF NOT EXISTS tube_costs_delete AFTER DELETE ON tube_items
        BEGIN
            DELETE FROM tube_item_costs WHERE tube_id=OLD.id;
        END
    """)


def _text(value: Decimal) -> str:
    if not value:
        return "0"
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def price_input(value: object, label: str) -> str:
    raw = str(value if value is not None else "").strip()
    if not raw:
        raise ValueError(f"请填写{label}。")
    if len(raw) > 64 or not raw.isascii() or not raw.replace(".", "", 1).isdigit():
        raise ValueError(f"{label}须为非负数。")
    amount = Decimal(raw)
    if amount > _MAX or len(raw.partition(".")[2]) > 18:
        raise ValueError(f"{label}超出核算范围或超过 18 位小数。")
    return _text(amount)


def _unit_fraction(row: dict) -> Fraction | None:
    if row["material_attribute"] == PURCHASED:
        return fraction(row["purchase_price"]) if row["purchase_price"] else None
    if row["weight_kg"] is None:
        return None
    try:
        weight = exact_single_weight(row) if row.get("weight_mode") == "auto" else fraction(row["weight_kg"])
        if weight is None or not 0 < weight <= _MAX:
            return None
        amount = weight * fraction(row["raw_price"]) + fraction(row["processing_fee"])
        return amount if 0 <= amount <= _MAX else None
    except (DecimalException, ValueError):
        return None


def apply_unit_cost(row: dict) -> None:
    row.pop("unit_price_fraction", None)
    amount = _unit_fraction(row)
    displayed = quantize(amount, 18) if amount is not None else None
    row["unit_price"] = "" if displayed is None or (amount and not displayed) else _text(displayed)
    if row["unit_price"] and displayed != amount:
        row["unit_price_fraction"] = str(amount)


def unit_cost(row: dict) -> str:
    data = dict(row)
    apply_unit_cost(data)
    return data["unit_price"]


def cost_rows(connection: sqlite3.Connection, *, code: str | None = None,
              source_only: bool = False, item_id: int | None = None) -> list[dict]:
    """Apply the same active, direct-source rule as tube weight and BOM lookups."""
    conditions = ["t.active=1", "s.active=1", "coalesce(s.borrowed_from,'')=''"]
    args = []
    if source_only:
        conditions.append("t.id=s.id")
    if item_id is not None:
        conditions.append("t.id=?")
        args.append(item_id)
    if code is not None:
        conditions.append("t.code=?")
        args.append(code)
    cursor = connection.execute(f"""
        SELECT t.id, t.code, t.created_at, s.id AS source_row_id, s.code AS source_code,
               s.created_at AS source_created_at, s.tube_type AS name, s.spec_text AS spec,
               s.weight_kg, s.weight_mode, s.outer_diameter_mm, s.inner_diameter_mm, s.weight_length_mm,
               s.tolerance_mm, s.consumption_mm, s.updated_at AS tube_updated_at,
               COALESCE(c.material_attribute, '外购') AS material_attribute, c.purchase_price,
               c.raw_price, c.processing_fee, COALESCE(c.version, 0) AS version
        FROM tube_items t
        JOIN tube_items s ON s.code=COALESCE(NULLIF(t.borrowed_from,''),t.code)
        LEFT JOIN tube_item_costs c ON c.tube_id=s.id
        WHERE {' AND '.join(conditions)}
        ORDER BY t.code COLLATE NOCASE, t.id
    """, args)
    columns = [column[0] for column in cursor.description]
    result = []
    for data in cursor:
        row = dict(zip(columns, data, strict=True))
        apply_unit_cost(row)
        result.append(row)
    return result


def tube_cost_candidates(connection: sqlite3.Connection, query: str, *, exact: bool = False,
                         skip_conflicts: bool = False) -> list[dict]:
    """Borrowed names share their active source's prices, never an inactive private price."""
    query = query.strip()
    if exact and not query:
        return []
    code = resolve_tube_code(connection, query) if exact else None
    if exact and not code:
        return []
    needle = query.casefold()
    spec = normalize_spec_search(query).casefold()
    # Check historical case collisions, including inactive codes, in a single
    # query instead of resolving every result individually.
    conflicts = set() if exact else {r[0].casefold() for r in connection.execute(
        "SELECT code FROM tube_items GROUP BY code COLLATE NOCASE HAVING count(*)>1"
    )}
    candidates = []
    for row in cost_rows(connection, code=code):
        if (not exact and needle not in row["code"].casefold() and needle not in row["name"].casefold()
                and spec not in normalize_spec_search(row["spec"]).casefold()):
            continue
        if exact and row["id"] != row["source_row_id"]:
            resolve_tube_code(connection, row["source_code"])
        conflict = next((row[key] for key in ("code", "source_code") if row[key].casefold() in conflicts), None)
        if conflict:
            # In a mixed search, unrelated ambiguous matches must not hide
            # valid parts. An exact code, including an alias, still needs review.
            if skip_conflicts and row["code"].casefold() != needle:
                continue
            raise TubeCodeConflict(conflict)
        # IDs survive renames and price edits. Reassigning a borrowed code or
        # deleting and recreating it produces a different price source.
        identity = f"{row['id']}/{row['created_at']}/{row['source_row_id']}/{row['source_created_at']}"
        candidates.append({**{key: row[key] for key in ("code", "name", "spec", "unit_price", "material_attribute")},
                           **({"unit_price_fraction": row["unit_price_fraction"]} if "unit_price_fraction" in row else {}),
                           "supplier": "", "source_id": uuid5(NAMESPACE_URL, "bld:tube/" + identity).hex})
    candidates.sort(key=lambda row: row["code"].casefold() != needle)
    return candidates
