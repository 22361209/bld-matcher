from __future__ import annotations

from collections.abc import Generator, Iterable, Sequence
from contextlib import ExitStack, closing
from pathlib import Path
import re
from string import ascii_uppercase
from struct import unpack_from
from typing import Any, cast

from openpyxl import load_workbook
from openpyxl.cell.read_only import ReadOnlyCell
import xlrd
from xlrd.biffh import XL_EOF, XL_FORMULA_OPCODES, bofcodes

from app.matcher import normalize_code, split_codes
from app.platform.excel_cells import identifier_value, xls_number_format

from ..domain import InquiryValidationError


INQUIRY_HEADERS = {
    "name": {"物料名称", "产品名称", "名称", "ITEM", "PART"},
    "oe": {
        "OE号",
        "OE",
        "OE NO",
        "OE NO.",
        "OE号码",
        "OE REFERENCE",
        "OE REF",
        "号码",
        "查询号码",
        "客户号码",
        "BLD号",
        "BLD NO",
        "BLD NO.",
    },
    "description": {"物料描述", "描述", "DESCRIPTION", "DESC"},
}


def _norm_header(value: object) -> str:
    return str(value or "").strip().upper().replace(" ", "")


MANUAL_HEADER_ALIASES = {_norm_header(alias) for aliases in INQUIRY_HEADERS.values() for alias in aliases} | {
    _norm_header(alias)
    for alias in {
        "SN",
        "NO",
        "NO.",
        "序号",
        "编号",
        "数量",
        "客户号码",
        "客户编码",
        "号码",
        "料号",
        "客户料号",
        "客户参考",
        "参考号",
        "品牌号码",
        "OEM",
        "CODE",
        "PART NUMBER",
        "PART CODE",
        "REFERENCE",
        "ITEM NO",
        "ITEM NO.",
        "PART NO",
        "PART NO.",
        "QTY",
        "QUANTITY",
        "رقم",
        "كمية",
    }
}


def _looks_like_match_code(value: object, *, after_header_candidate: bool = False) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    text = str(value or "").strip()
    if not text:
        return False
    if re.fullmatch(r"[A-Za-z]+(?:[-_./][A-Za-z]+)+", text):
        return True
    if after_header_candidate and text.isascii() and text.isalpha():
        return True
    upper = text.upper()
    if re.search(r"[A-Z]{3,}\s+[A-Z]{3,}", upper):
        return False
    parts = split_codes(text)
    for part in parts:
        key = normalize_code(part)
        if any(char.isdigit() for char in key) and (len(key) >= 5 or part.isascii() and part.isalnum()):
            return True
    return False


def _is_manual_header_label(value: object) -> bool:
    label = _norm_header(value)
    return label.replace("-", "").replace("_", "") in MANUAL_HEADER_ALIASES or bool(
        re.fullmatch(r"OEM?(?:NO\.?|号)?[1-9]\d?", label) or re.fullmatch(r"(?:OE|OEM|REF)(?:/(?:OE|OEM|REF))+", label)
    )


def _is_cover_title(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return bool(re.search(
        r"询价|报价|清单|订购单|采购单|采购订单|^\s*(?:使用说明|填写说明|说明|须知)|"
        r"\b(?:inquiry|enquiry|rfq|quotation|quote|request|order|listing|list|instructions?)\b|"
        r"[a-z]{3,}\s.*(?:19|20)\d\d[-./]\d{1,2}\b",
        value, re.IGNORECASE,
    ))


def _find_inquiry_columns(sheet) -> tuple[int, dict[str, int]]:
    rows = [sheet.row_values(index) for index in range(min(sheet.nrows, 20))]
    row, columns = _find_xlsx_inquiry_columns_from_rows(rows)
    return row - 1, {key: col - 1 for key, col in columns.items()}


def _column_label(index: int) -> str:
    label = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        label = ascii_uppercase[remainder] + label
    return label


def has_source_value(value: object) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _manual_match_columns(match_column: object) -> list[int]:
    if match_column is None:
        return []
    if isinstance(match_column, int | str):
        values = [match_column]
    elif isinstance(match_column, Iterable):
        values = list(match_column)
    else:
        values = [match_column]

    columns: list[int] = []
    seen = set()
    for value in values:
        try:
            index = int(cast(Any, value))
        except (TypeError, ValueError):
            continue
        if index < 0 or index in seen:
            continue
        seen.add(index)
        columns.append(index)
    return columns


def _combined_match_text(match_values: list[tuple[str, object]]) -> str:
    return "\n".join(str(value).strip() for _, value in match_values if value is not None and str(value).strip())


def header_signature(values: Iterable[object]) -> dict[int, str]:
    return {i: _norm_header(value) for i, value in enumerate(values) if has_source_value(value)}


def _xls_match_values(
    sheet,
    row_index: int,
    match_columns: list[int],
) -> list[tuple[str, object]]:
    values = []
    for column_index in match_columns:
        if 0 <= column_index < sheet.ncols:
            values.append((_column_label(column_index), _xls_cell_value(sheet, row_index, column_index)))
    return values


def _xls_cell_value(sheet, row_index: int, col_index: int, *, identifier: bool = True) -> object:
    if col_index >= sheet.row_len(row_index):
        return ""
    cell = sheet.cell(row_index, col_index)
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return ""
    if not identifier:
        return cell.value
    try:
        return identifier_value(cell.value, xls_number_format(sheet, cell))
    except ValueError as exc:
        position = f"工作表「{sheet.name}」的 {_column_label(col_index)}{row_index + 1}"
        raise InquiryValidationError("inquiry.identifier_format", f"{position} {exc}") from exc


def xls_empty_formulas(sheet) -> set[tuple[int, int]]:
    # xlrd exposes BIFF FORMULA result type 3 as "", just like real empty text.
    # Some writers also use type 3 for a missing cached result. Mark it as uncertain;
    # a saved STRING result of length zero (type 0) is a known empty value.
    book = sheet.book
    if book.mem is None:
        return set()
    pos = sheet._position
    end = min(len(book.mem), book.base + book.stream_len)
    depth = 0
    result_offset = 6 if book.biff_version >= 30 else 7
    cells = set()
    while pos + 4 <= end:
        code, length = unpack_from("<HH", book.mem, pos)
        pos += 4
        if pos + length > end:
            break
        if code == XL_EOF:
            if not depth:
                break
            depth -= 1
        elif code in bofcodes:
            depth += 1
        elif not depth and code in XL_FORMULA_OPCODES and length >= result_offset + 8:
            result = pos + result_offset
            if book.mem[result:result + 1] == b"\x03" and book.mem[result + 6:result + 8] == b"\xff\xff":
                row, col = unpack_from("<HH", book.mem, pos)
                if row < sheet.nrows and col < sheet.row_len(row) and sheet.cell_value(row, col) == "":
                    cells.add((row, col))
        pos += length
    return cells


def xls_input_issues(sheet, inputs: set[int]) -> dict[int, dict[int, str]]:
    issues: dict[int, dict[int, str]] = {}
    empty_formulas = None
    columns = sorted(inputs)
    for row in range(sheet.nrows):
        for col in columns:
            if col >= sheet.row_len(row):
                break
            cell = sheet.cell(row, col)
            if cell.ctype == xlrd.XL_CELL_ERROR:
                problem = f"错误值 {xlrd.error_text_from_code.get(cell.value, cell.value)}"
            elif cell.ctype == xlrd.XL_CELL_TEXT and cell.value == "":
                if empty_formulas is None:
                    empty_formulas = xls_empty_formulas(sheet)
                if (row, col) not in empty_formulas:
                    continue
                problem = "公式无可确认结果"
            else:
                continue
            issues.setdefault(row + 1, {})[col + 1] = problem
    return issues


def cached_xlsx_rows(
    path: Path, sheet, first_row: int, inputs: set[int] | None, *, identifiers: set[int] | None = None,
    issues: dict[int, dict[int, str]] | None = None, last_row: int | None = None,
) -> Generator[tuple, None, None]:
    """Read saved results. The column picker previews all columns before inputs are selected."""
    with ExitStack() as stack:
        formula_rows = None
        columns = sorted(inputs) if inputs is not None else None
        for number, row in enumerate(sheet.iter_rows(min_row=first_row, max_row=last_row), start=first_row):
            values = [cell.value for cell in row]
            # A styled blank and an uncached formula can both be numeric cells
            # with value None. An empty Excel string result (t="str") is valid.
            raw = None
            for column in columns if columns is not None else range(1, len(row) + 1):
                if column > len(row):
                    break
                cell = row[column - 1]
                if not isinstance(cell, ReadOnlyCell):
                    continue
                if cell.data_type == "e":
                    values[column - 1] = None
                    if issues is not None:
                        issues.setdefault(number, {})[column] = f"错误值 {cell.value}"
                    continue
                if issues is not None and cell.data_type == "n" and cell.value is None:
                    if formula_rows is None:
                        formulas = stack.enter_context(closing(load_workbook(path, read_only=True)))
                        original = formulas[sheet.title]
                        original.reset_dimensions()
                        formula_rows = enumerate(original.iter_rows(min_row=number), start=number)
                    if raw is None:
                        raw = next(cells for index, cells in formula_rows if index == number)
                    if raw[column - 1].data_type == "f":
                        issues.setdefault(number, {})[column] = "公式无计算结果"
                if inputs is not None and (not identifiers or column not in identifiers):
                    continue
                try:
                    values[column - 1] = identifier_value(cell.value, cell.number_format, strict=inputs is not None)
                except ValueError as exc:
                    raise InquiryValidationError(
                        "inquiry.identifier_format", f"工作表「{sheet.title}」的 {cell.coordinate} {exc}",
                    ) from exc
            yield tuple(values)


def _cell_from_values(row: Sequence, column_index: int) -> object:
    return row[column_index - 1] if 0 < column_index <= len(row) else ""


def _customer_code_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _row_match_values(
    values: tuple,
    match_columns: list[int],
) -> list[tuple[str, object]]:
    return [
        (_column_label(column_index - 1), _cell_from_values(values, column_index)) for column_index in match_columns
    ]


def _find_xlsx_inquiry_columns_from_rows(rows: Sequence[Sequence]) -> tuple[int, dict[str, int]]:
    aliases = {_norm_header(alias): key for key, names in INQUIRY_HEADERS.items() for alias in names}
    for row_index, row in enumerate(rows[:20], start=1):
        columns: dict[str, int] = {}
        duplicates = []
        for col_index, value in enumerate(row, start=1):
            key = aliases.get(_norm_header(value))
            if key:
                if key in columns:
                    duplicates.extend([_column_label(columns[key] - 1), _column_label(col_index - 1)])
                columns[key] = col_index
        if "oe" in columns:
            if duplicates:
                raise InquiryValidationError(
                    "inquiry.duplicate_columns",
                    f"第 {row_index} 行表头重复（{'、'.join(dict.fromkeys(duplicates))} 列），请指定匹配列 match_column。",
                )
            return row_index, columns
    raise ValueError("询价表没有找到可识别表头，需要包含 OE号。")
