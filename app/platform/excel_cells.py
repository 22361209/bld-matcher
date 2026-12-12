"""Shared input checks for saved Excel values, independent of business column names."""

from __future__ import annotations

import re
from datetime import date, time

import xlrd


MISSING_FORMULA_RESULT = "公式缺少计算结果，请用 Excel 重新计算并保存"


def xls_input_problem(cell) -> str:
    # BIFF represents an empty formula result as zero-length text. Ordinary
    # empty/cleared cells are EMPTY or BLANK; those remain valid optional fields.
    if cell.ctype == xlrd.XL_CELL_TEXT and cell.value == "":
        return MISSING_FORMULA_RESULT
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return "包含 Excel 错误值，请核对后重新计算并保存"
    return ""


def xls_number_format(sheet, cell) -> str:
    if cell.ctype == xlrd.XL_CELL_DATE:
        return "date"
    if cell.ctype != xlrd.XL_CELL_NUMBER or cell.xf_index is None:
        return ""
    key = sheet.book.xf_list[cell.xf_index].format_key
    return sheet.book.format_map[key].format_str


def identifier_value(value: object, number_format: str, *, strict: bool = True) -> object:
    """Restore an unambiguous zero-padded identifier, never format a monetary amount."""
    if isinstance(value, bool) or not isinstance(value, (float, int, date, time)):
        return value
    if isinstance(value, (float, int)):
        if number_format.lower() in {"", "general", "@"}:
            return value
        if re.fullmatch(r"0+", number_format) and value >= 0 and (isinstance(value, int) or value.is_integer()):
            digits = str(int(value))
            return digits.zfill(len(number_format)) if len(digits) < len(number_format) else value
    if strict:
        raise ValueError("号码显示格式无法确定，请核对后将该列转为保留完整号码的文本。")
    return value
