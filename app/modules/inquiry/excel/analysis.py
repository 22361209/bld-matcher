from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from app.matcher import ProductCatalog, compact_text, normalize_code, split_codes

from ..adjustments import (
    InquiryAdjustment,
    match_inquiry_row,
    ensure_adjustments_consumed,
    workbook_row_adjustment_key,
)
from ..domain import decimal_price, inquiry_labels
from .pricing import numeric_price
from .header_rows import read_only_xlsx_header, validate_header_rows
from .source_columns import SourceSheetColumns
from .reader import (
    _cell_from_values,
    cached_xlsx_rows,
    _combined_match_text,
    _customer_code_text,
    _find_xlsx_inquiry_columns_from_rows,
    _manual_match_columns,
    _row_match_values,
    header_signature,
)


PRODUCT_IMAGE_FIELDS = ("image_path", "image_path_2", "image_path_3", "image_path_4", "image_path_5")


def option_payload(row: dict) -> dict:
    """Raw view data for one selectable BLD option (conflict or variant)."""
    return {
        "bld_no": compact_text(row.get("BLD NO.")),
        "product_status": str(row.get("product_status") or "").strip(),
        **inquiry_labels(row),
        "price_cny": numeric_price(row.get("price_cny")),
        **{field: str(row.get(field) or "").strip() for field in PRODUCT_IMAGE_FIELDS},
    }


def annotate_row_summary_with_match_columns(
    row_summary: dict,
    match_values: list[tuple[str, object]],
    match,
) -> dict:
    if not match or not match_values or not match.matched_codes:
        return row_summary

    matched_keys = {normalize_code(code) for code in match.matched_codes if normalize_code(code)}
    if not matched_keys:
        return row_summary

    hits = []
    for label, value in match_values:
        for part in split_codes(value) or ([value] if normalize_code(value) else []):
            if normalize_code(part) in matched_keys:
                hits.append(f"{label}列：{part}")

    if not hits:
        return row_summary

    prefix = "命中列：" + "，".join(dict.fromkeys(hits))
    row_summary["match_note"] = f"{prefix}；{row_summary['match_note']}" if row_summary.get("match_note") else prefix
    return row_summary


def summary_row(
    row_number: int,
    inquiry_oe: object,
    inquiry_name: object,
    match,
    customer_product_code: str = "",
    variant_option_rows: list[dict] | None = None,
    *, cleared: bool = False, unavailable: str = "",
) -> dict:
    parts = split_codes(inquiry_oe)
    match_note = ""
    price_cny = None
    product_status = ""
    image_fields = {field: "" for field in PRODUCT_IMAGE_FIELDS}
    is_conflict = bool(match and match.candidate_rows)
    if match and not is_conflict:
        price_cny = decimal_price(match.row.get("price_cny"))
        product_status = str(match.row.get("product_status") or "").strip()
        image_fields = {
            field: str(match.row.get(field) or "").strip()
            for field in PRODUCT_IMAGE_FIELDS
        }

    if cleared:
        match_note = "已手动清除匹配"
    elif unavailable:
        match_note = unavailable
    elif len(parts) > 1:
        if match and match.matched_codes:
            notes = [f"命中号码：{', '.join(match.matched_codes)}"]
            if match.unmatched_codes:
                notes.append(f"未命中号码：{', '.join(match.unmatched_codes)}")
            if is_conflict:
                notes.append(f"命中 BLD：{match.bld_no}")
            match_note = "；".join(notes)
        elif not match:
            match_note = f"多个号码均未命中：{', '.join(parts)}"

    row = {
        "row": row_number,
        "oe": inquiry_oe,
        "name": inquiry_name,
        "customer_product_code": customer_product_code,
        "bld_no": match.bld_no if match else "",
        "price_cny": price_cny,
        "product_status": product_status,
        **(inquiry_labels(match.row) if match and not is_conflict else {}),
        **image_fields,
        "reason": match.reason if match else "未找到",
        "score": match.score if match else 0,
        "match_note": match_note,
        "matched_oe_codes": [],
        "unmatched_oe_codes": [],
        "adjustment_allowed": bool(match and not is_conflict),
        "conflict_candidates": [option_payload(row) for row in match.candidate_rows] if is_conflict else [],
        "variant_options": (
            [option_payload(row) for row in variant_option_rows]
            if match and not is_conflict and variant_option_rows
            else []
        ),
    }
    if match and len(parts) > 1 and match.matched_codes:
        row["matched_oe_codes"] = list(match.matched_codes)
        row["unmatched_oe_codes"] = list(match.unmatched_codes)
    elif not match and len(parts) > 1:
        row["unmatched_oe_codes"] = list(parts)
    return row


@dataclass(frozen=True, slots=True)
class SheetLayout:
    sheet_number: int
    first_data_row: int
    columns: dict[str, int]
    match_columns: list[int]
    repeated_header: dict[int, str] | None = None


def _empty_summary() -> dict:
    return {"total": 0, "matched": 0, "unmatched": 0, "rows": []}


def _append_rows(
    summary: dict,
    catalog: ProductCatalog,
    rows: Iterable[tuple],
    layout: SheetLayout,
    *,
    price_mode: str,
    customer_code_column: int | None = None,
    adjustments: dict[str, InquiryAdjustment] | None = None,
    source: SourceSheetColumns | None = None,
) -> set[str]:
    consumed_adjustment_keys: set[str] = set()
    columns = layout.columns
    for row_index, values in enumerate(rows, start=layout.first_data_row):
        inquiry_name = _cell_from_values(values, columns["name"]) if "name" in columns else ""
        customer_product_code = (
            _customer_code_text(_cell_from_values(values, customer_code_column + 1))
            if customer_code_column is not None
            else ""
        )
        match_values = _row_match_values(values, layout.match_columns)
        if layout.repeated_header and header_signature(values) == layout.repeated_header:
            continue
        inquiry_oe = _combined_match_text(match_values)
        inquiry_desc = _cell_from_values(values, columns["description"]) if "description" in columns else ""
        if not inquiry_oe and not str(inquiry_name or "").strip():
            continue
        adjustment_key = workbook_row_adjustment_key(layout.sheet_number, row_index)
        adjustment = (adjustments or {}).get(adjustment_key)
        inquiry_oe, match, tax_price_override, adjustment_note = match_inquiry_row(
            catalog, inquiry_name, inquiry_oe, inquiry_desc, adjustment, price_mode=price_mode,
        )
        if adjustment and adjustment.query:
            match_values = []
        if adjustment is not None:
            consumed_adjustment_keys.add(adjustment_key)
        summary["total"] += 1
        if match:
            summary["matched"] += 1
            row_summary = annotate_row_summary_with_match_columns(
                summary_row(
                    row_index,
                    inquiry_oe,
                    inquiry_name,
                    match,
                    customer_product_code,
                    variant_option_rows=catalog.inquiry_options_for(match, inquiry_oe),
                ),
                match_values,
                match,
            )
            row_summary["adjustment_key"] = adjustment_key
            if tax_price_override is not None:
                row_summary["price_cny"] = tax_price_override
            if adjustment_note:
                row_summary["match_note"] = (
                    f"{row_summary['match_note']}；{adjustment_note}"
                    if row_summary.get("match_note")
                    else adjustment_note
                )
        else:
            summary["unmatched"] += 1
            row_summary = summary_row(
                row_index, inquiry_oe, inquiry_name, None, customer_product_code,
                cleared=bool(adjustment and adjustment.clear_match), unavailable=catalog.unavailable_reason(inquiry_oe),
            )
            row_summary["adjustment_key"] = adjustment_key
        if source is not None:
            source.attach_row(row_summary, values)
        summary["rows"].append(row_summary)
    return consumed_adjustment_keys


def analyze_number_rows(numbers: list[str], catalog: ProductCatalog, *, price_mode: str) -> dict:
    """Use the same OE column and physical row numbers as write_numbers_workbook."""
    summary = _empty_summary()
    layout = SheetLayout(sheet_number=1, first_data_row=2, columns={"oe": 1}, match_columns=[1])
    _append_rows(summary, catalog, ((number,) for number in numbers), layout, price_mode=price_mode)
    return summary


def analyze_xlsx_with_bld(
    inquiry_path: Path,
    catalog: ProductCatalog,
    match_column: object = None,
    price_mode: str = "none",
    exchange_rate: Decimal | float | None = None,
    customer_code_column: int | None = None,
    adjustments: dict[str, InquiryAdjustment] | None = None,
    include_source_columns: bool = False,
    header_rows: dict[int, int] | None = None,
    *,
    number_list: bool = False,
    write_sheet: Callable[[SheetLayout, list[dict], set[int]], None] | None = None,
) -> dict:
    workbook = load_workbook(inquiry_path, read_only=True, data_only=True)
    try:
        summary = _empty_summary()
        if include_source_columns:
            summary["source_sheets"] = []
        consumed_adjustment_keys: set[str] = set()
        manual_match_columns = _manual_match_columns(match_column)
        validate_header_rows(header_rows, len(workbook.worksheets), manual_match_columns)

        for sheet_number, sheet in enumerate(workbook.worksheets, start=1):
            sheet.reset_dimensions()
            override = (header_rows or {}).get(sheet_number)
            issues = {} if manual_match_columns or write_sheet else None
            if not manual_match_columns:
                first_rows = list(sheet.iter_rows(min_row=1, max_row=20, values_only=True))
                if not first_rows:
                    continue
                header_row, columns = _find_xlsx_inquiry_columns_from_rows(first_rows)
                headers = first_rows[header_row - 1]
                selected_match_columns = [columns["oe"]]
            else:
                selected_match_columns = [column + 1 for column in manual_match_columns]
                header_row, headers = read_only_xlsx_header(
                    inquiry_path, sheet, manual_match_columns, override, include_headers=True, issues=issues,
                )
                if header_row is None:
                    continue
                columns = {}

            source = None
            if include_source_columns:
                unnamed_match = not header_row and len(manual_match_columns) == 1
                source = SourceSheetColumns(
                    sheet_number, sheet.title, headers,
                    unnamed_match_column=manual_match_columns[0] if unnamed_match else None,
                )
            first_data_row = header_row + 1
            identifiers = set(selected_match_columns)
            if customer_code_column is not None:
                identifiers.add(customer_code_column + 1)
            inputs = identifiers.union(columns.values())
            layout = SheetLayout(
                sheet_number, first_data_row, columns, selected_match_columns,
                repeated_header=None if number_list or not header_row else header_signature(headers),
            )
            first_result = len(summary["rows"])
            with closing(cached_xlsx_rows(
                inquiry_path, sheet, first_data_row, inputs, identifiers=identifiers, issues=issues,
            )) as rows:
                consumed_adjustment_keys.update(_append_rows(
                    summary, catalog, rows, layout, price_mode=price_mode, customer_code_column=customer_code_column,
                    adjustments=adjustments, source=source,
                ))
            if write_sheet:
                assert issues is not None  # Export always inspects input issues.
                warnings = {number for number, cells in issues.items() if identifiers.intersection(cells)}
                write_sheet(layout, summary["rows"][first_result:], warnings)
            if source is not None:
                source.append_to(summary["source_sheets"])

        ensure_adjustments_consumed(adjustments, consumed_adjustment_keys)
        return summary
    finally:
        workbook.close()
