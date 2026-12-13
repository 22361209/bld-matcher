from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import sqlite3
import threading
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.cell.cell import ERROR_CODES
from openpyxl.utils import get_column_letter

from app.database import connect
from app.matcher import compact_text
from app.platform.audit_store import log_event
from app.platform.clock import now_text
from app.platform.excel_cells import identifier_value
from app.platform.sync_identity import material_key, stable_sync_id

from .bom_common import positive
from .specification import _material_values_from_data
from .weights import validated_net_weight


_BOOTSTRAP_LOCK = threading.Lock()
_BOOTSTRAPPED_SOURCES: set[tuple[Path, Path, int | None]] = set()


def _part_key(row: dict) -> tuple[str, str]:
    return row["model"].strip().upper(), (row["code"] or row["part"] or "").strip().upper()


def _retain_net_weights(connection: sqlite3.Connection, rows: list[dict]) -> None:
    existing = [dict(row) for row in connection.execute(
        "SELECT model, code, part, sync_id, net_weight FROM material_items"
    )]
    by_sync_id = {row["sync_id"]: row for row in existing}
    by_part: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in existing:
        by_part[_part_key(row)].append(row)
    incoming_counts = Counter(_part_key(row) for row in rows)
    for row in rows:
        if row["net_weight"] is not None:
            continue
        prior = by_sync_id.get(row["sync_id"])
        if prior is None:
            part_key = _part_key(row)
            matches = by_part[part_key]
            if not any(match["net_weight"] is not None for match in matches):
                continue
            if len(matches) != 1 or incoming_counts[part_key] != 1:
                raise ValueError(f"材料 {row['model']} / {row['code']} 有多条记录，请在工作簿中明确填写净重。")
            prior = matches[0]
        row["net_weight"] = validated_net_weight(row, prior["net_weight"])


def _material_inputs(raw, cached, row_number, net_index, *, require_details):
    dimensions = {6: "下料只数", 8: "厚度", 9: "宽度", 10: "长度"}
    required = {0: "母件编码", **dimensions}
    if require_details:
        required.update({1: "子件编码", 4: "零件名称"})
    inputs = [0, 1, 2, 3, 4, *dimensions]
    if net_index is not None:
        inputs.append(net_index)
    if not any(compact_text(raw[i].value) for i in inputs):
        return None
    values = [cell.value for cell in cached]
    for index in inputs:
        cell = f"材料数据!{get_column_letter(index + 1)}{row_number}"
        value = values[index]
        if (cached[index].data_type == "e" or isinstance(value, bool)
                or (raw[index].data_type == "f" and (not compact_text(value) or value in ERROR_CODES))):
            raise ValueError(f"{cell} 没有有效结果，请核对，公式需用 Excel 重算并保存。")
        if index in required and not compact_text(value):
            raise ValueError(f"{cell} 缺少{required[index]}，请补齐材料明细。")
        if index in (0, 1):
            try:
                values[index] = identifier_value(value, cached[index].number_format)
            except ValueError as exc:
                raise ValueError(f"{cell} {exc}") from exc
        if index in dimensions:
            positive(value, cell + " " + dimensions[index])
    return values


def read_material_rows(material_path: Path, *, require_details=False) -> list[dict]:
    with (closing(load_workbook(material_path, read_only=True, data_only=True)) as workbook,
          closing(load_workbook(material_path, read_only=True)) as formulas):
        if "材料数据" not in workbook.sheetnames:
            raise ValueError("材料数据文件里找不到工作表：材料数据")
        sheet = workbook["材料数据"]
        original = formulas["材料数据"]
        sheet.reset_dimensions()
        original.reset_dimensions()
        timestamp = now_text()
        rows: list[dict[str, Any]] = []
        ordinals: dict[str, int] = {}
        headers = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
        normalized_headers = [
            compact_text(header).lower().translate(str.maketrans({" ": None, "（": "(", "）": ")"}))
            for header in headers
        ]
        net_labels = {"净重", "净重kg", "净重(kg)", "净重(kg/件)", "单件净重", "单件净重kg", "单件净重(kg)", "单件净重(kg/件)"}
        net_columns = [i for i, header in enumerate(normalized_headers) if header in net_labels]
        if len(net_columns) > 1:
            raise ValueError("材料数据含多个净重列，请保留一个明确的净重列。")
        net_index = net_columns[0] if net_columns else None
        width = max(11, (net_index or 0) + 1)
        cells = zip(original.iter_rows(min_row=2, max_col=width),
                    sheet.iter_rows(min_row=2, max_col=width), strict=True)
        for row_number, (raw, cached) in enumerate(cells, start=2):
            values = _material_inputs(raw, cached, row_number, net_index, require_details=require_details)
            if values is None:
                continue
            data = {
                "model": values[0],
                "code": values[1],
                "category": values[2],
                "car": values[3],
                "part": values[4],
                "spec_text": "",
                "pieces": values[6],
                "thickness": values[8],
                "width": values[9],
                "length": values[10],
                "active": 1,
            }
            row = _material_values_from_data(
                data,
                source=material_path.name,
                source_row=row_number,
                require_detail_fields=False,
            )
            try:
                row["net_weight"] = validated_net_weight(row, values[net_index] if net_index is not None else None)
            except ValueError as exc:
                assert net_index is not None
                raise ValueError(f"材料数据!{get_column_letter(net_index + 1)}{row_number}：{exc}") from exc
            key = material_key(row)
            ordinal = ordinals.get(key, 0) + 1
            ordinals[key] = ordinal
            row.update({"sync_id": stable_sync_id("material", key, ordinal), "created_at": timestamp, "updated_at": timestamp})
            rows.append(row)
    if not rows:
        raise ValueError("材料数据里没有可导入的明细。")
    return rows


def insert_material_rows(connection, rows):
    connection.executemany(
        """
        INSERT INTO material_items
          (model, code, category, car, part, spec_text, pieces, thickness, width, length,
           net_weight, material_grade, active, source, source_row, sync_id, created_at, updated_at)
        VALUES
          (:model, :code, :category, :car, :part, :spec_text, :pieces, :thickness, :width,
           :length, :net_weight, :material_grade, :active, :source, :source_row, :sync_id, :created_at, :updated_at)
        """,
        rows,
    )


def import_materials_from_excel(
    connection: sqlite3.Connection,
    material_path: Path,
    replace: bool = True,
    actor: str = "",
    *,
    commit: bool = True,
) -> int:
    rows = read_material_rows(material_path)
    if replace:
        started = not connection.in_transaction
        if started:
            connection.execute("BEGIN IMMEDIATE")
        try:
            _retain_net_weights(connection, rows)
        except ValueError:
            if started:
                connection.rollback()
            raise
        connection.execute("DELETE FROM material_items")
    insert_material_rows(connection, rows)
    log_event(
        connection,
        "导入材料数据",
        "material_data",
        material_path.name,
        f"导入 {len(rows)} 行材料明细",
        actor=actor,
    )
    if commit:
        connection.commit()
    return len(rows)


def bootstrap_materials_from_excel(database_path: Path, material_path: Path) -> None:
    source_mtime = material_path.stat().st_mtime_ns if material_path.exists() else None
    key = (database_path.resolve(), material_path.resolve(), source_mtime)
    with _BOOTSTRAP_LOCK:
        if key in _BOOTSTRAPPED_SOURCES:
            return
        with connect(database_path) as connection:
            if material_path.exists():
                connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT EXISTS(SELECT 1 FROM material_items) OR EXISTS(SELECT 1 FROM bom_parts)").fetchone()
            existing = int(row[0]) if row is not None else 0
            if existing == 0 and material_path.exists():
                import_materials_from_excel(
                    connection,
                    material_path,
                    replace=True,
                    actor="system",
                    commit=False,
                )
                from .bom_store import migrate_rows
                migrate_rows(connection)
                connection.commit()
        _BOOTSTRAPPED_SOURCES.add(key)
