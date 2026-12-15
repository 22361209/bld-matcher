from __future__ import annotations

import sqlite3
import re
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import cast

from app.database import connect
from app.modules.materials.tube_references import protect_tube_reference
from app.platform.audit_store import log_event
from app.platform.clock import now_text
from app.platform.record_revision import EditConflict, record_revision, revision_time

from .bom_catalog import normalize_imported_borrows, read_bom_catalog, resolve_tube_code
from .domain import (
    TUBE_TYPES, TubeCodeConflict, TubeImportRow, clean_text, normalize_spec_search, number_or_none, validate_unique_rows,
)
from .weights import MANUAL_WEIGHT_CODES, WEIGHT_INPUTS, normalize_weight_values


def _link_key(code: str) -> str:
    # Short opaque labels let a form remember both endpoints without embedding
    # other tubes' codes. The edit revision signs the complete snapshot.
    return record_revision({"tube_code": code.casefold()})[:24]


class TubeRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def bom_catalog(self):
        return read_bom_catalog(self.connection)

    def costing_matches(self, code: str, *, exact_detail: bool = False) -> list[dict]:
        """A borrowed code uses the same active source row that the tube list displays."""
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")
        identity = resolve_tube_code(self.connection, code.strip(), exact_detail=exact_detail)
        if not identity:
            return []
        rows = self.connection.execute(
            """SELECT item.code, COALESCE(source.code, item.code) AS source_code,
                      CASE WHEN item.borrowed_from != '' THEN source.weight_kg ELSE item.weight_kg END AS weight_kg,
                      COALESCE(source.spec_text, item.spec_text) AS spec_text,
                      COALESCE(source.tube_type, item.tube_type) AS tube_type
               FROM tube_items AS item
               LEFT JOIN tube_items AS source ON source.code = item.borrowed_from AND source.active = 1
                   AND COALESCE(source.borrowed_from, '') = ''
               WHERE item.code = ? AND item.active = 1""", (identity,),
        )
        result = [dict(row) for row in rows]
        if result and result[0]["source_code"] != identity and not exact_detail:
            resolve_tube_code(self.connection, result[0]["source_code"])
        return result

    def list(self, *, filters: Mapping[str, object], limit: int, offset: int) -> list[dict[str, object]]:
        clauses, parameters = self._where(filters, item_alias="item")
        where = " AND ".join(clauses)
        parameters.extend([limit, offset])
        return [
            dict(row)
            for row in self.connection.execute(
                f"""
                SELECT id, code, tube_type, spec_text,
                       CASE WHEN item.borrowed_from = '' THEN item.weight_kg END AS weight_kg, tolerance_mm,
                       consumption_mm, outer_diameter_mm, inner_diameter_mm, blank_length_text, weight_mode, weight_length_mm,
                       inner_diameter_tolerance, purchase_base, borrowed_from, note, active,
                       COALESCE((
                         SELECT GROUP_CONCAT(alias.code, '、')
                         FROM tube_items AS alias
                         WHERE alias.active = 1 AND alias.borrowed_from = item.code
                       ), '') AS borrowed_codes
                FROM tube_items AS item
                WHERE {where}
                ORDER BY item.code COLLATE BLD_NATURAL
                LIMIT ? OFFSET ?
                """,
                parameters,
            ).fetchall()
        ]

    def count(self, *, filters: Mapping[str, object]) -> int:
        clauses, parameters = self._where(filters, item_alias="item")
        return int(self.connection.execute(f"SELECT COUNT(*) FROM tube_items AS item WHERE {' AND '.join(clauses)}", parameters).fetchone()[0])

    @staticmethod
    def _where(filters: Mapping[str, object], *, item_alias: str = "") -> tuple[list[str], list[object]]:
        prefix = f"{item_alias}." if item_alias else ""
        clauses = [
            f"{prefix}active = 1",
            f"({prefix}borrowed_from = '' OR NOT EXISTS (SELECT 1 FROM tube_items AS source WHERE source.active = 1 AND source.code = {prefix}borrowed_from))",
        ]
        parameters: list[object] = []
        query = str(filters.get("query", "")).strip()
        if query.strip():
            needle = f"%{query}%"
            spec_needle = f"%{normalize_spec_search(query)}%"
            clauses.append(
                f"({prefix}code LIKE ? OR REPLACE(REPLACE(REPLACE(REPLACE({prefix}spec_text, ' ', ''), '*', '×'), 'x', '×'), 'X', '×') LIKE ? OR {prefix}borrowed_from LIKE ? OR {prefix}note LIKE ? OR EXISTS (SELECT 1 FROM tube_items AS alias WHERE alias.active = 1 AND alias.borrowed_from = {prefix}code AND alias.code LIKE ?))"
            )
            parameters.extend([needle, spec_needle, needle, needle, needle])
        for column, key in (
            ("tube_type", "tube_types"),
            ("blank_length_text", "blank_lengths"),
            ("inner_diameter_tolerance", "inner_tolerances"),
            ("purchase_base", "purchase_bases"),
            ("tolerance_mm", "tolerances"),
            ("consumption_mm", "consumptions"),
        ):
            values = cast(tuple[object, ...], filters.get(key, ()))
            if values:
                clauses.append(f"{prefix}{column} IN ({', '.join('?' for _ in values)})")
                parameters.extend(values)
        for column, key, operator in (("weight_kg", "weight_eq", "="), ("weight_kg", "weight_min", ">="), ("weight_kg", "weight_max", "<="), ("outer_diameter_mm", "outer_diameter", "="), ("inner_diameter_mm", "inner_diameter", "=")):
            value = filters.get(key)
            if value is not None:
                field = f"{prefix}{column}"
                if column == "weight_kg":
                    field = f"(CASE WHEN {prefix}borrowed_from = '' THEN {field} END)"
                clauses.append(f"{field} {operator} ?")
                parameters.append(value)
        return clauses, parameters

    def type_counts(self) -> dict[str, int]:
        counts = {tube_type: 0 for tube_type in TUBE_TYPES}
        for row in self.connection.execute("SELECT item.tube_type, COUNT(*) AS count FROM tube_items AS item WHERE item.active = 1 AND (item.borrowed_from = '' OR NOT EXISTS (SELECT 1 FROM tube_items AS source WHERE source.active = 1 AND source.code = item.borrowed_from)) GROUP BY item.tube_type"):
            if row["tube_type"] in counts:
                counts[row["tube_type"]] = int(row["count"])
        return counts

    def number_counts(self, column: str) -> list[dict[str, object]]:
        if column not in {"tolerance_mm", "consumption_mm"}:
            raise ValueError("不支持的管件数值筛选列。")
        return [
            {"value": float(row["value"]), "label": f"{float(row['value']):g}", "count": int(row["count"])}
            for row in self.connection.execute(
                f"SELECT item.{column} AS value, COUNT(*) AS count FROM tube_items AS item WHERE item.active = 1 AND (item.borrowed_from = '' OR NOT EXISTS (SELECT 1 FROM tube_items AS source WHERE source.active = 1 AND source.code = item.borrowed_from)) AND item.{column} IS NOT NULL GROUP BY item.{column} ORDER BY item.{column}"
            )
        ]

    def value_counts(self, column: str) -> list[dict[str, object]]:
        if column not in {"blank_length_text", "inner_diameter_tolerance", "purchase_base"}:
            raise ValueError("不支持的管件筛选列。")
        return [
            {"value": str(row["value"]), "label": str(row["value"]), "count": int(row["count"])}
            for row in self.connection.execute(
                f"SELECT item.{column} AS value, COUNT(*) AS count FROM tube_items AS item WHERE item.active = 1 AND (item.borrowed_from = '' OR NOT EXISTS (SELECT 1 FROM tube_items AS source WHERE source.active = 1 AND source.code = item.borrowed_from)) AND item.{column} IS NOT NULL AND item.{column} != '' GROUP BY item.{column} ORDER BY item.{column}"
            )
        ]

    def get(self, item_id: int, *, for_edit: bool = False) -> dict[str, object] | None:
        if for_edit and not self.connection.in_transaction:
            self.connection.execute("BEGIN")
        row = self.connection.execute("SELECT * FROM tube_items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        if not item["borrowed_from"]:
            item["borrowed_codes"] = "\n".join(
                record["code"]
                for record in self.connection.execute(
                    "SELECT code FROM tube_items WHERE borrowed_from = ? ORDER BY code COLLATE BLD_NATURAL",
                    (item["code"],),
                )
            )
        if for_edit:
            links = "v2:" + ".".join(sorted(self._borrowing_links()))
            item["revision"] = f"{self._edit_revision(item, links)}.{links}"
        return item

    def _edit_revision(self, item: Mapping[str, object], links: str) -> str:
        # A source edit can also detach or rename its aliases. A borrowed tube
        # depends on its source even if the alias row itself did not change.
        related = self.connection.execute(
            "SELECT * FROM tube_items WHERE borrowed_from = ? OR code = ? ORDER BY id",
            (item["code"], item["borrowed_from"]),
        )
        return record_revision({"item": item, "related": [dict(row) for row in related], "links": links})

    def _borrowing_links(self) -> set[str]:
        return {
            f"{_link_key(code)}:{_link_key(source)}"
            for code, source in self.connection.execute(
                "SELECT code, borrowed_from FROM tube_items WHERE borrowed_from != ''"
            )
        }

    def _borrowed_codes(self, raw_codes: object, source_code: str) -> set[str]:
        return {
            resolve_tube_code(self.connection, code) or code.upper()
            for code in re.split(r"[\s,，、;；]+", clean_text(raw_codes))
            if code and code.upper() != source_code.upper()
        }

    def _check_revision(self, item: dict | None, data: Mapping[str, object], expected: str) -> None:
        if not expected:
            raise EditConflict("此页面缺少管件版本，请重新打开编辑页后再保存。")
        revision, _, links = expected.partition(".")
        if not item or not links.startswith("v2:") or revision != self._edit_revision(item, links):
            raise EditConflict("管件或关联管件已变更，请重新打开编辑页核对后再保存。")
        # Only consult the wider relationship snapshot for newly claimed codes.
        # Two source editors may both have added the same alias to their forms.
        additions = self._borrowed_codes(data.get("borrowed_codes"), clean_text(data.get("code")))
        additions -= self._borrowed_codes(item.get("borrowed_codes"), item["code"])
        source = clean_text(data.get("borrowed_from"))
        if source:
            source = resolve_tube_code(self.connection, source) or source
        if source and source != item["borrowed_from"]:
            additions.add(source)
        if additions:
            # Include removed links as well as transfers. Unrelated edits do
            # not invalidate a claim for an independent alias.
            original = set(filter(None, links[3:].split(".")))
            changed = original.symmetric_difference(self._borrowing_links())
            involved = {_link_key(code) for code in additions}
            if any(involved.intersection(link.split(":")) for link in changed):
                raise EditConflict("借用关系已变更，请重新打开编辑页核对借用编号后再保存。")

    def save(self, data: Mapping[str, object], *, actor: str, expected_revision: str | None = None) -> int:
        code = clean_text(data.get("code"))
        tube_type = clean_text(data.get("tube_type"))
        spec_text = clean_text(data.get("spec_text"))
        item_id = clean_text(data.get("id"))
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN IMMEDIATE")
        existing = self.get(int(item_id)) if item_id else None
        if expected_revision is not None and (item_id or expected_revision):
            self._check_revision(existing, data, expected_revision)
        if not code or not tube_type or not spec_text:
            raise ValueError("编号、类型和规格不能为空。")
        if tube_type not in TUBE_TYPES:
            raise ValueError("管件类型无效。")
        if not existing or existing["code"] != code:
            other = self.connection.execute(
                "SELECT code FROM tube_items WHERE code = ? COLLATE NOCASE AND id != ?", (code, int(item_id or 0)),
            ).fetchone()
            if other and other["code"] != code:
                raise TubeCodeConflict(code)
            if other:
                raise ValueError(f"管件编号 {code} 已存在，请核对编号。")
        borrowed_from = self._borrow_root(clean_text(data.get("borrowed_from")))
        if borrowed_from and borrowed_from.upper() == code.upper():
            raise ValueError("管件不能借用自身编号。")
        active = int(str(data.get("active", "1")).strip().lower() not in {"0", "false"})
        if existing and (existing["code"] != code or (existing["active"] and not active)):
            protect_tube_reference(self.connection, str(existing["code"]))
        # Also protect aliases when their source is disabled or switched to an inactive source.
        if not active or (borrowed_from and not read_bom_catalog(self.connection, borrowed_from)):
            affected = self._descendant_codes(str(existing["code"])) if existing else set()
            if borrowed_from:
                affected.add(code)
            else:
                for alias in self._borrowed_codes(data.get("borrowed_codes"), code):
                    affected.add(alias)
                    affected.update(self._descendant_codes(alias))
            for alias in affected:
                protect_tube_reference(self.connection, alias)
        # Borrowed forms can omit read-only inputs. Preserve them without inferring new dimensions.
        if borrowed_from and existing is not None:
            # The displayed source weight never edits the alias's own manual snapshot.
            data = {**dict(existing), **data, "weight_kg": existing["weight_kg"]}
        elif existing is not None:
            data = {**{key: existing[key] for key in WEIGHT_INPUTS}, **data}
        weight_values = normalize_weight_values({**data, "borrowed_from": borrowed_from}, dict(existing) if existing else None)
        values = (
            code,
            tube_type,
            spec_text,
            weight_values["weight_kg"],
            weight_values["weight_mode"],
            weight_values["weight_length_mm"],
            number_or_none(data.get("tolerance_mm"), WEIGHT_INPUTS["tolerance_mm"]),
            number_or_none(data.get("consumption_mm"), WEIGHT_INPUTS["consumption_mm"]),
            number_or_none(data.get("outer_diameter_mm"), WEIGHT_INPUTS["outer_diameter_mm"]),
            number_or_none(data.get("inner_diameter_mm"), WEIGHT_INPUTS["inner_diameter_mm"]),
            clean_text(data.get("blank_length_text")),
            clean_text(data.get("inner_diameter_tolerance")),
            max(1, int(number_or_none(data.get("purchase_base")) or 1)),
            borrowed_from,
            clean_text(data.get("note")),
            active,
            revision_time(),
        )
        if item_id:
            cursor = self.connection.execute(
                """
                UPDATE tube_items
                SET code = ?, tube_type = ?, spec_text = ?, weight_kg = ?, weight_mode = ?, weight_length_mm = ?, tolerance_mm = ?,
                    consumption_mm = ?, outer_diameter_mm = ?, inner_diameter_mm = ?, blank_length_text = ?, inner_diameter_tolerance = ?, purchase_base = ?, borrowed_from = ?, note = ?, active = ?, updated_at = ?
                WHERE id = ?
                """,
                (*values, int(item_id)),
            )
            if cursor.rowcount != 1:
                raise ValueError("管件不存在。")
            result_id = int(item_id)
            action = "编辑管件"
        else:
            now = now_text()
            cursor = self.connection.execute(
                """
                INSERT INTO tube_items (
                  code, tube_type, spec_text, weight_kg, weight_mode, weight_length_mm, tolerance_mm, consumption_mm,
                  outer_diameter_mm, inner_diameter_mm, blank_length_text, inner_diameter_tolerance, purchase_base,
                  borrowed_from, note, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*values[:-1], now, values[-1]),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("管件写入后没有返回 ID。")
            result_id = int(cursor.lastrowid)
            action = "新增管件"
        is_source_item = not borrowed_from and not clean_text(existing["borrowed_from"] if existing is not None else "")
        if existing is not None and not existing["borrowed_from"] and existing["code"] != code:
            self.connection.execute("UPDATE tube_items SET borrowed_from = ?, updated_at = ? WHERE borrowed_from = ?", (code, revision_time(), existing["code"]))
        if borrowed_from:
            self._move_descendants_to_root(parent_code=code, root_code=borrowed_from)
        if is_source_item and "borrowed_codes" in data:
            self._sync_borrowed_codes(source_code=code, raw_codes=data.get("borrowed_codes"))
        log_event(self.connection, action, "tube_item", code, f"类型 {tube_type}，规格 {spec_text}", actor=actor)
        return result_id

    def _borrow_root(self, raw_code: str) -> str:
        if not raw_code:
            return ""
        current_code = raw_code
        visited_codes: set[str] = set()
        while True:
            current_code = resolve_tube_code(self.connection, current_code) or current_code
            if current_code in visited_codes:
                raise ValueError("借用关系不能形成循环，请选择原始管件编号。")
            visited_codes.add(current_code)
            row = self.connection.execute("SELECT code, borrowed_from FROM tube_items WHERE code = ?", (current_code,)).fetchone()
            if row is None:
                raise ValueError(f"借用来源编号不存在：{current_code}。")
            borrowed_from = clean_text(row["borrowed_from"])
            if not borrowed_from:
                return clean_text(row["code"])
            current_code = borrowed_from

    def _descendant_codes(self, parent_code: str) -> set[str]:
        descendants: set[str] = set()
        pending = [parent_code]
        while pending:
            current_code = pending.pop()
            children = [
                clean_text(row["code"])
                for row in self.connection.execute("SELECT code FROM tube_items WHERE borrowed_from = ?", (current_code,))
            ]
            for child_code in children:
                if child_code and child_code not in descendants:
                    descendants.add(child_code)
                    pending.append(child_code)
        return descendants

    def _move_descendants_to_root(self, *, parent_code: str, root_code: str) -> None:
        descendants = self._descendant_codes(parent_code)
        if not descendants:
            return
        self.connection.execute(
            f"UPDATE tube_items SET borrowed_from = ?, updated_at = ? WHERE code IN ({', '.join('?' for _ in descendants)})",
            (root_code, revision_time(), *sorted(descendants)),
        )

    def _sync_borrowed_codes(self, *, source_code: str, raw_codes: object) -> None:
        desired_codes = self._borrowed_codes(raw_codes, source_code)
        current_codes = {
            row["code"]
            for row in self.connection.execute("SELECT code FROM tube_items WHERE borrowed_from = ?", (source_code,))
        }
        removed_codes = current_codes - desired_codes
        for removed_code in removed_codes:
            detached_codes = {removed_code, *self._descendant_codes(removed_code)}
            for code in sorted(detached_codes):
                row = self.connection.execute("SELECT * FROM tube_items WHERE code=?", (code,)).fetchone()
                weight = row["weight_kg"]
                if row["weight_mode"] == "auto":
                    weight = normalize_weight_values(dict(row, borrowed_from=""))["weight_kg"]
                self.connection.execute(
                    "UPDATE tube_items SET borrowed_from='', weight_kg=?, updated_at=? WHERE code=?",
                    (weight, revision_time(row["updated_at"]), code),
                )
        for borrowed_code in sorted(desired_codes):
            exists = self.connection.execute("SELECT 1 FROM tube_items WHERE code = ?", (borrowed_code,)).fetchone()
            if exists is not None:
                self.connection.execute("UPDATE tube_items SET borrowed_from = ?, updated_at = ? WHERE code = ?", (source_code, revision_time(), borrowed_code))
                self._move_descendants_to_root(parent_code=borrowed_code, root_code=source_code)
                continue
            # A new alias inherits the dimensions, never an automatic weight's
            # REAL projection. Detachment recomputes it unless the code is manual-only.
            self.connection.execute(
                """
                INSERT INTO tube_items (
                  code, tube_type, spec_text, weight_kg, weight_mode, weight_length_mm, tolerance_mm, consumption_mm,
                  outer_diameter_mm, inner_diameter_mm, blank_length_text, inner_diameter_tolerance,
                  purchase_base, borrowed_from, note, active, created_at, updated_at
                )
                SELECT ?, tube_type, spec_text, CASE WHEN weight_mode='manual' THEN weight_kg END,
                       CASE WHEN ? THEN 'manual' ELSE weight_mode END, weight_length_mm, tolerance_mm, consumption_mm,
                       outer_diameter_mm, inner_diameter_mm, blank_length_text, inner_diameter_tolerance,
                       purchase_base, ?, note, active, ?, ?
                FROM tube_items WHERE code = ?
                """,
                (borrowed_code, borrowed_code.upper() in MANUAL_WEIGHT_CODES, source_code,
                 now_text(), revision_time(), source_code),
            )

    def import_rows(self, rows: list[TubeImportRow], *, actor: str) -> int:
        validate_unique_rows(rows)
        now = now_text()
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN IMMEDIATE")
        for row in rows:
            existing = self.connection.execute("SELECT weight_mode,weight_kg FROM tube_items WHERE code = ?", (row.code,)).fetchone()
            if existing is not None and existing["weight_mode"] == "auto":
                raise ValueError(f"管件 {row.code} 已启用自动计重，请在管件编辑页核对参数后更新，不能用旧式导入覆盖。")
            weight = row.verified_weight(existing["weight_kg"] if existing else None)
            self.connection.execute(
                """
                INSERT INTO tube_items (
                  code, tube_type, spec_text, weight_kg, weight_length_mm, tolerance_mm, consumption_mm,
                  outer_diameter_mm, inner_diameter_mm, blank_length_text, inner_diameter_tolerance, purchase_base,
                  borrowed_from, note, source_sheet, source_row, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                  tube_type = excluded.tube_type,
                  spec_text = excluded.spec_text,
                  weight_kg = excluded.weight_kg,
                  weight_length_mm = excluded.weight_length_mm,
                  tolerance_mm = excluded.tolerance_mm,
                  consumption_mm = excluded.consumption_mm,
                  outer_diameter_mm = excluded.outer_diameter_mm,
                  inner_diameter_mm = excluded.inner_diameter_mm,
                  blank_length_text = excluded.blank_length_text,
                  inner_diameter_tolerance = excluded.inner_diameter_tolerance,
                  purchase_base = excluded.purchase_base,
                  borrowed_from = excluded.borrowed_from,
                  note = excluded.note,
                  source_sheet = excluded.source_sheet,
                  source_row = excluded.source_row,
                  active = 1,
                  updated_at = excluded.updated_at
                """,
                (
                    row.code,
                    row.tube_type,
                    row.spec_text,
                    weight,
                    row.weight_length_mm,
                    row.tolerance_mm,
                    row.consumption_mm,
                    row.outer_diameter_mm,
                    row.inner_diameter_mm,
                    row.blank_length_text,
                    row.inner_diameter_tolerance,
                    row.purchase_base,
                    row.borrowed_from,
                    row.note,
                    row.source_sheet,
                    row.source_row,
                    now,
                    now,
                ),
            )
        self._resolve_workbook_sources(rows)
        normalize_imported_borrows(self.connection, {row.code for row in rows})
        log_event(self.connection, "导入管件明细", "tube_import", "2026", f"导入或更新 {len(rows)} 条管件明细", actor=actor)
        return len(rows)

    def _resolve_workbook_sources(self, rows: list[TubeImportRow]) -> None:
        # Resolve abbreviations only once all rows, including later sources, exist.
        spellings = {}
        for row in rows:
            source = row.borrowed_from
            if not source:
                continue
            if source not in spellings:
                actual = resolve_tube_code(self.connection, source)
                if not actual:
                    raise ValueError(f"2026 第 {row.source_row} 行 {row.code} 未找到借用来源 {source}，请核对完整编号。")
                spellings[source] = actual
            if row.abbreviated_borrow:
                variants = self.connection.execute(
                    "SELECT code FROM tube_items WHERE code LIKE ? AND code NOT IN (?,?)",
                    (source + "%", spellings[source], row.code),
                )
                if any(not code[len(source)].isdigit() for (code,) in variants):
                    raise ValueError(f"2026 第 {row.source_row} 行 {row.code} 借用简写无法唯一确认，请填写完整来源编号。")
        self.connection.executemany(
            "UPDATE tube_items SET borrowed_from=? WHERE code=? AND borrowed_from=?",
            [(actual, row.code, row.borrowed_from) for row in rows
             if (actual := spellings.get(row.borrowed_from)) and actual != row.borrowed_from],
        )


class TubeUnitOfWork:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.connection: sqlite3.Connection | None = None
        self.repository: TubeRepository
        self._committed = False

    def __enter__(self) -> TubeUnitOfWork:
        self.connection = connect(self.database_path)
        self.repository = TubeRepository(self.connection)
        self._committed = False
        return self

    def commit(self) -> None:
        if self.connection is None:
            raise RuntimeError("Tube unit of work is not active.")
        self.connection.commit()
        self._committed = True

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> None:
        if self.connection is None:
            return
        if exc_type is not None or not self._committed:
            self.connection.rollback()
        self.connection.close()
        self.connection = None
