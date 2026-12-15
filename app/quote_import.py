from __future__ import annotations

from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import re
from pathlib import Path

import xlrd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from .matcher import compact_text
from .modules.exact_money import fraction
from .platform.excel_cells import MISSING_FORMULA_RESULT, identifier_value, xls_input_problem, xls_number_format


HEADER_ALIASES = {
    "bld_no": {"BLD号", "BLD NO.", "BLD NO", "BLD"},
    "customer_product_code": {"客户产品编码", "客户编码", "客户料号", "CUSTOMER CODE", "CUSTOMER PART NO"},
    "tax_price": {"含税单价", "含税价格", "TAX PRICE", "TAX INCLUDED PRICE"},
    "net_price": {"不含税单价", "未税单价", "不含税价格", "NET PRICE"},
    "quote_date": {"日期", "报价日期", "DATE", "QUOTE DATE"},
    "remark": {"备注", "NOTE", "REMARK"},
}

REQUIRED_COLUMNS = {"bld_no"}
MAX_IMPORT_ROWS = 100_000
MAX_IMPORT_COLUMNS = 256


class QuoteSheetError(ValueError):
    """A worksheet problem that the operator can correct before resubmitting."""


def _norm_header(value: object) -> str:
    return re.sub(r"[^A-Z0-9\u4e00-\u9fff]+", "", str(value or "").upper())


def _parse_price(value: object) -> str | None:
    text = re.sub(r"^[¥￥]\s*", "", compact_text(value))
    if not text or ("," in text and not re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?(?:[eE][+-]?\d+)?", text)):
        return None
    try:
        # Keep all source digits until the quote service settles the four-place unit price.
        amount = Decimal(text.replace(",", ""))
        fraction(amount)
        return str(amount)
    except (InvalidOperation, ValueError):
        return None


def _read_rows(path: Path) -> tuple[list[list[object]], dict[int, dict[int, str]], dict[tuple[int, int], str]]:
    # Preserve physical positions until we know which fields are identifiers.
    problems: dict[int, dict[int, str]] = {}
    formats: dict[tuple[int, int], str] = {}
    if path.suffix.lower() == ".xlsx":
        rows = []
        with (
            closing(load_workbook(path, read_only=True, data_only=True)) as values,
            closing(load_workbook(path, read_only=True)) as formulas,
        ):
            saved, source = values.worksheets[0], formulas.worksheets[0]
            saved.reset_dimensions()
            source.reset_dimensions()
            for number, (cached, original) in enumerate(zip(saved.iter_rows(), source.iter_rows(), strict=True), 1):
                row = []
                for index, (cell, raw) in enumerate(zip(cached, original, strict=True)):
                    if raw.value is None and cell.value is None:
                        continue
                    if number > MAX_IMPORT_ROWS or index >= MAX_IMPORT_COLUMNS:
                        raise QuoteSheetError(
                            f"报价表第 {number} 行 {get_column_letter(index + 1)} 列超出范围，"
                            f"请将数据整理到前 {MAX_IMPORT_ROWS} 行、前 {MAX_IMPORT_COLUMNS} 列。"
                        )
                    if cell.data_type == "e":
                        problems.setdefault(number, {})[index] = "包含 Excel 错误值"
                    elif raw.data_type == "f" and cell.value is None and cell.data_type != "str":
                        problems.setdefault(number, {})[index] = MISSING_FORMULA_RESULT
                    if cell.number_format and cell.number_format != "General":
                        formats[number, index] = cell.number_format
                    row.extend([None] * (index - len(row)))
                    row.append(cell.value)
                if number <= MAX_IMPORT_ROWS:
                    rows.append(row)
        return rows, problems, formats
    if path.suffix.lower() == ".xls":
        book = xlrd.open_workbook(str(path), formatting_info=True, ragged_rows=True, ignore_workbook_corruption=True)
        sheet = book.sheet_by_index(0)

        def value(row: int, column: int) -> object:
            cell = sheet.cell(row, column)
            if problem := xls_input_problem(cell):
                problems.setdefault(row + 1, {})[column] = problem
            if cell.ctype == xlrd.XL_CELL_ERROR:
                return "#ERROR!"
            if cell.ctype == xlrd.XL_CELL_BOOLEAN:
                return bool(cell.value)
            if cell.ctype == xlrd.XL_CELL_DATE:
                formats[row + 1, column] = "date"
                return xlrd.xldate_as_datetime(float(cell.value), book.datemode)
            fmt = xls_number_format(sheet, cell)
            if fmt and fmt != "General":
                formats[row + 1, column] = fmt
            return cell.value

        return [[value(r, c) for c in range(sheet.row_len(r))] for r in range(sheet.nrows)], problems, formats
    raise ValueError("报价记录导入仅支持 .xls 或 .xlsx。")


def _find_columns(rows: list[list[object]]) -> tuple[int, dict[str, int]]:
    aliases = {
        field: {_norm_header(alias) for alias in values}
        for field, values in HEADER_ALIASES.items()
    }
    for row_index, row in enumerate(rows[:20]):
        columns: dict[str, int] = {}
        duplicates: dict[str, list[int]] = {}
        for col_index, value in enumerate(row):
            key = _norm_header(value)
            for field, keys in aliases.items():
                if key in keys:
                    if field in columns:
                        duplicates.setdefault(field, [columns[field]]).append(col_index)
                    else:
                        columns[field] = col_index
        if REQUIRED_COLUMNS <= columns.keys() and ("tax_price" in columns or "net_price" in columns):
            if duplicates:
                groups = ["、".join(get_column_letter(col + 1) for col in group) + " 列"
                          for group in duplicates.values()]
                raise QuoteSheetError(
                    f"报价表第 {row_index + 1} 行表头重复（{'；'.join(groups)}），请为每个字段只保留一列后重新上传。"
                )
            return row_index, columns
    raise ValueError("没有找到 BLD号、含税单价/不含税单价表头。")


def _cell(row: list[object], columns: dict[str, int], field: str) -> object:
    index = columns.get(field)
    if index is None or index >= len(row):
        return ""
    return row[index]


def parse_quote_import_file(path: Path, *, customer_name: str, currency: str) -> dict:
    customer_name = compact_text(customer_name)
    currency = compact_text(currency).upper()
    if not customer_name:
        raise ValueError("客户不能为空。")
    if currency not in {"CNY", "USD", "EUR"}:
        raise ValueError("币种只允许 CNY/USD/EUR。")

    rows, problems, formats = _read_rows(path)
    header_row, columns = _find_columns(rows)
    preview = []
    counts = {"total": 0, "valid": 0, "invalid": 0}

    for row_number, row in enumerate(rows[header_row + 1 :], start=header_row + 2):
        for field in ("bld_no", "customer_product_code"):
            index = columns.get(field)
            if index is not None and (fmt := formats.get((row_number, index))):
                try:
                    row[index] = identifier_value(row[index], fmt)
                except ValueError as exc:
                    problems.setdefault(row_number, {})[index] = str(exc)
        bld_no = compact_text(_cell(row, columns, "bld_no"))
        tax_price = _parse_price(_cell(row, columns, "tax_price"))
        net_price = _parse_price(_cell(row, columns, "net_price"))
        errors = [
            f"{get_column_letter(index + 1)}{row_number} {reason}"
            for index, reason in problems.get(row_number, {}).items() if index in columns.values()
        ]
        if not errors and not any(compact_text(cell) for cell in row):
            continue

        if not bld_no:
            errors.append("BLD号不能为空")
        if tax_price is None and net_price is None:
            errors.append("含税单价或不含税单价至少填写一个")
        raw_date = _cell(row, columns, "quote_date")
        if isinstance(raw_date, datetime):
            raw_date = raw_date.date()
        for field, price in (("tax_price", tax_price), ("net_price", net_price)):
            if compact_text(_cell(row, columns, field)) and price is None:
                errors.append("单价必须是有效数字")
        data = {
            "customer_name": customer_name,
            "bld_no": bld_no,
            "customer_product_code": compact_text(_cell(row, columns, "customer_product_code")),
            "tax_price": tax_price,
            "net_price": net_price,
            "currency": currency,
            "quote_date": raw_date.isoformat() if isinstance(raw_date, date) else compact_text(raw_date),
            "source_type": "excel",
            "remark": compact_text(_cell(row, columns, "remark")),
        }
        status = "invalid" if errors else "valid"
        counts[status] += 1
        counts["total"] += 1
        preview.append({"row": row_number, "status": status, "error": "；".join(errors), **data})
    return {"counts": counts, "rows": preview}


def encode_rows(rows: list[dict]) -> str:
    return json.dumps(rows, ensure_ascii=False)


def decode_rows(payload: str) -> list[dict]:
    data = json.loads(payload)
    if not isinstance(data, list):
        raise ValueError("导入数据无效。")
    return data
