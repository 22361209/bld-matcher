from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook
import xlrd
import xlwt

from app.matcher import ProductCatalog
from app.product_status import product_status_header_for_price_mode, product_status_language_for_price_mode

from ..adjustments import InquiryAdjustment, match_inquiry_row, ensure_adjustments_consumed, workbook_row_adjustment_key
from ..domain import PriceOptions, status_label
from .analysis import SheetLayout, analyze_xlsx_with_bld, annotate_row_summary_with_match_columns, summary_row
from .cleanup import trim_unused_row_dimensions
from .headerless_export import (
    copy_xls_for_export, prepend_xlsx_header, source_column_titles, update_xlsx_header_references,
)
from .header_rows import xls_manual_headers
from .output_style import INQUIRY_WARNING_FILL, match_column_fonts, write_result_row
from .output_columns import prepare_xls_output_columns, prepare_xlsx_output_columns, xls_source_columns, xlsx_source_cells
from .pricing import match_export_price, match_export_status, price_export_header, xlsx_export_price
from .source_columns import SourceSheetColumns, xls_source_values
from .reader import (
    _combined_match_text,
    _customer_code_text,
    _find_inquiry_columns,
    _manual_match_columns,
    header_signature,
    _xls_cell_value,
    _xls_match_values,
    xls_input_issues,
)


_XLS_WARNING_STYLE = xlwt.easyxf("pattern: pattern solid, fore_colour yellow;")


def generate_xls_with_bld(
    inquiry_path: Path,
    output_path: Path,
    catalog: ProductCatalog,
    match_column: object = None,
    write_output: bool = True,
    price_mode: str = "none",
    exchange_rate: Decimal | float | None = None,
    customer_code_column: int | None = None,
    adjustments: dict[str, InquiryAdjustment] | None = None,
    include_source_columns: bool = False,
    header_rows: dict[int, int] | None = None,
) -> dict:
    manual_match_columns = _manual_match_columns(match_column)
    inspect_inputs = bool(manual_match_columns or write_output)
    warning_rows_by_sheet = {}
    automatic_headers = {}
    with xlrd.open_workbook(
        str(inquiry_path),
        formatting_info=True,
        ragged_rows=True,
        ignore_workbook_corruption=True,
        on_demand=inspect_inputs,
    ) as book:
        sheets = book.sheets()
        manual_headers = xls_manual_headers(book, manual_match_columns, header_rows)
        if inspect_inputs:
            for sheet in sheets:
                if not sheet.nrows:
                    continue
                if manual_match_columns:
                    selected = set(manual_match_columns)
                else:
                    automatic_headers[sheet.name] = _find_inquiry_columns(sheet)
                    selected = {automatic_headers[sheet.name][1]["oe"]}
                inputs = selected.copy()
                if customer_code_column is not None:
                    inputs.add(customer_code_column)
                issues = xls_input_issues(sheet, inputs)
                if write_output:
                    warning_rows_by_sheet[sheet.name] = set(issues)
                if manual_match_columns and any(
                    col - 1 in selected for row in issues.values() for col in row
                ):
                    manual_headers.setdefault(sheet.name, None)
        writable = copy_xls_for_export(book, manual_headers) if write_output else None
    summary = {"total": 0, "matched": 0, "unmatched": 0, "rows": []}
    if include_source_columns and not write_output:
        summary["source_sheets"] = []
    consumed_adjustment_keys: set[str] = set()
    for sheet_index, source_sheet in enumerate(sheets):
        target_sheet = writable.get_sheet(sheet_index) if writable else None
        if source_sheet.nrows == 0 or (manual_match_columns and source_sheet.name not in manual_headers):
            continue

        if not manual_match_columns:
            header_row, columns = automatic_headers.get(source_sheet.name) or _find_inquiry_columns(source_sheet)
            selected_match_columns = [columns["oe"]]
        else:
            header_row = manual_headers[source_sheet.name]
            columns = {}
            selected_match_columns = manual_match_columns
        source = None
        if "source_sheets" in summary:
            headers = xls_source_values(source_sheet, header_row, book.datemode) if header_row is not None else ()
            unnamed_match = selected_match_columns[0] if header_row is None and len(selected_match_columns) == 1 else None
            source = SourceSheetColumns(sheet_index + 1, source_sheet.name, headers, unnamed_match_column=unnamed_match)
        row_offset = int(header_row is None)
        source_header = -1 if header_row is None else header_row
        price_header = price_export_header(price_mode)
        status_header = product_status_header_for_price_mode(price_mode) if price_header else ""
        output_col = 0
        if target_sheet:
            used = xls_source_columns(source_sheet)
            output_col = prepare_xls_output_columns(source_sheet, target_sheet, used, source_header, 4 if price_header else 2)
            if row_offset:
                for column, title in source_column_titles(used, selected_match_columns, base=0):
                    target_sheet.write(0, column, title)
        status_col = output_col + 2 if price_header else None
        note_col = output_col + 3 if status_header else (output_col + 2 if price_header else output_col + 1)
        if target_sheet:
            output_header = source_header + row_offset
            target_sheet.write(output_header, output_col, "BLD NO.")
            if price_header:
                target_sheet.write(output_header, output_col + 1, price_header)
            if status_header and status_col is not None:
                target_sheet.write(output_header, status_col, status_header)
            target_sheet.write(output_header, note_col, "匹配说明")

        repeated_header = header_signature(source_sheet.row_values(source_header)) if header_row is not None else None
        warning_rows = warning_rows_by_sheet.get(source_sheet.name, ())
        for row_index in range(source_header + 1, source_sheet.nrows):
            output_row = row_index + row_offset
            inquiry_name = _xls_cell_value(source_sheet, row_index, columns["name"], identifier=False) if "name" in columns else ""
            customer_product_code = (
                _customer_code_text(_xls_cell_value(source_sheet, row_index, customer_code_column))
                if customer_code_column is not None and customer_code_column < source_sheet.ncols
                else ""
            )
            match_values = _xls_match_values(
                source_sheet,
                row_index,
                selected_match_columns,
            )
            if repeated_header and header_signature(source_sheet.row_values(row_index)) == repeated_header:
                continue
            inquiry_oe = _combined_match_text(match_values)
            inquiry_desc = (
                _xls_cell_value(source_sheet, row_index, columns["description"], identifier=False) if "description" in columns else ""
            )
            warning = row_index + 1 in warning_rows
            if not inquiry_oe and not str(inquiry_name).strip():
                if target_sheet and warning:
                    target_sheet.write(output_row, output_col, "", _XLS_WARNING_STYLE)
                continue

            adjustment_key = workbook_row_adjustment_key(sheet_index + 1, row_index + 1)
            adjustment = (adjustments or {}).get(adjustment_key)
            inquiry_oe, match, tax_price_override, adjustment_note = match_inquiry_row(
                catalog, inquiry_name, inquiry_oe, inquiry_desc, adjustment, price_mode=price_mode,
            )
            if adjustment and adjustment.query:
                match_values = []
            if adjustment is not None:
                consumed_adjustment_keys.add(adjustment_key)
            summary["total"] += 1
            if target_sheet:
                style = _XLS_WARNING_STYLE if warning else xlwt.Style.default_style
                target_sheet.write(output_row, output_col, match.bld_no if match else "", style)
            if match:
                if target_sheet:
                    if price_header:
                        price = match_export_price(match, price_mode, exchange_rate, tax_price_override)
                        target_sheet.write(
                            output_row,
                            output_col + 1,
                            "" if price is None else price,
                        )
                    if status_header and status_col is not None:
                        target_sheet.write(
                            output_row,
                            status_col,
                            match_export_status(match, price_mode),
                        )
                summary["matched"] += 1
                row_summary = annotate_row_summary_with_match_columns(
                    summary_row(row_index + 1, inquiry_oe, inquiry_name, match, customer_product_code,
                                variant_option_rows=catalog.inquiry_options_for(match, inquiry_oe)),
                    match_values,
                    match,
                )
                if tax_price_override is not None:
                    row_summary["price_cny"] = tax_price_override
                if adjustment_note:
                    row_summary["match_note"] = (
                        f"{row_summary['match_note']}；{adjustment_note}"
                        if row_summary.get("match_note")
                        else adjustment_note
                    )
            else:
                if target_sheet:
                    if price_header:
                        target_sheet.write(output_row, output_col + 1, "")
                    if status_header and status_col is not None:
                        target_sheet.write(output_row, status_col, "")
                summary["unmatched"] += 1
                row_summary = summary_row(
                    row_index + 1, inquiry_oe, inquiry_name, None, customer_product_code,
                    cleared=bool(adjustment and adjustment.clear_match), unavailable=catalog.unavailable_reason(inquiry_oe),
                )
            row_summary["adjustment_key"] = adjustment_key
            if target_sheet:
                target_sheet.write(output_row, note_col, row_summary["match_note"])
            if source is not None:
                source.attach_row(row_summary, xls_source_values(source_sheet, row_index, book.datemode))
            summary["rows"].append(row_summary)
        if source is not None:
            source.append_to(summary["source_sheets"])

    ensure_adjustments_consumed(adjustments, consumed_adjustment_keys)
    if writable:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        writable.save(str(output_path))
    return summary


def generate_xlsx_with_bld(
    inquiry_path: Path,
    output_path: Path,
    catalog: ProductCatalog,
    match_column: object = None,
    write_output: bool = True,
    price_mode: str = "none",
    exchange_rate: Decimal | float | None = None,
    customer_code_column: int | None = None,
    adjustments: dict[str, InquiryAdjustment] | None = None,
    include_source_columns: bool = False,
    header_rows: dict[int, int] | None = None,
) -> dict:
    # The writable copy retains formulas and styles. Matching and quoting use
    # exactly the same cached inputs, headers and adjustments as the preview.
    workbook = load_workbook(inquiry_path) if write_output else None
    shifted_sheets = set()
    options = PriceOptions(price_mode, exchange_rate)
    price_header = price_export_header(price_mode)
    language = product_status_language_for_price_mode(price_mode)
    headers = ["BLD NO."]
    if price_header:
        headers.extend([price_header, product_status_header_for_price_mode(price_mode)])
    headers.append("匹配说明")

    def write_sheet(layout: SheetLayout, rows: list[dict], warning_rows: set[int]) -> None:
        assert workbook is not None
        sheet = workbook.worksheets[layout.sheet_number - 1]
        header_row = layout.first_data_row - 1
        last_data_rows, data_end_row = xlsx_source_cells(sheet)
        output_col = prepare_xlsx_output_columns(sheet, last_data_rows, header_row or 1, data_end_row, len(headers))
        column_fonts = match_column_fonts(sheet, layout.match_columns)
        for row in rows:
            values = [row["bld_no"]]
            if price_header:
                values.extend([
                    xlsx_export_price(row["price_cny"], options),
                    status_label(row, language),
                ])
            values.append(row["match_note"])
            write_result_row(
                sheet, row["row"], output_col, column_fonts, values,
                price_format=("0" if price_mode == "net" else "0.00") if price_header else None,
            )
        for number in warning_rows:
            sheet.cell(number, output_col).fill = INQUIRY_WARNING_FILL
        if not header_row:
            prepend_xlsx_header(sheet)
            shifted_sheets.add(sheet.title.casefold())
            for column, title in source_column_titles(last_data_rows, layout.match_columns, base=1):
                write_result_row(sheet, 1, column, column_fonts, [title])
        write_result_row(sheet, header_row or 1, output_col, column_fonts, headers)
        trim_unused_row_dimensions(sheet, sheet.max_row)

    try:
        summary = analyze_xlsx_with_bld(
            inquiry_path,
            catalog,
            match_column=match_column,
            price_mode=price_mode,
            exchange_rate=exchange_rate,
            customer_code_column=customer_code_column,
            adjustments=adjustments,
            include_source_columns=include_source_columns,
            header_rows=header_rows,
            write_sheet=write_sheet if workbook is not None else None,
        )
        if workbook is None:
            return summary
        output_path.parent.mkdir(parents=True, exist_ok=True)
        update_xlsx_header_references(workbook, shifted_sheets)
        workbook.save(output_path)
        return summary
    finally:
        if workbook is not None:
            workbook.close()


def generate_excel_with_bld(
    inquiry_path: Path,
    output_path: Path,
    catalog: ProductCatalog,
    match_column: object = None,
    write_output: bool = True,
    price_mode: str = "none",
    exchange_rate: Decimal | float | None = None,
    customer_code_column: int | None = None,
    adjustments: dict[str, InquiryAdjustment] | None = None,
    include_source_columns: bool = False,
    header_rows: dict[int, int] | None = None,
) -> dict:
    suffix = inquiry_path.suffix.lower()
    generators = {".xls": generate_xls_with_bld, ".xlsx": generate_xlsx_with_bld}
    if suffix not in generators:
        raise ValueError("客户询价文件仅支持 .xls 或 .xlsx。")
    return generators[suffix](
        inquiry_path,
        output_path.with_suffix(suffix),
        catalog,
        match_column=match_column,
        write_output=write_output,
        price_mode=price_mode,
        exchange_rate=exchange_rate,
        customer_code_column=customer_code_column,
        adjustments=adjustments,
        include_source_columns=include_source_columns,
        header_rows=header_rows,
    )
