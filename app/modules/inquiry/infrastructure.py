from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from openpyxl import Workbook

from app.excel_io import generate_excel_with_bld, preview_inquiry_columns, sanitize_inquiry_workbook_if_needed
from app.helpers import clean_original_filename, safe_upload_name
from app.matcher import ProductCatalog
from app.product_status import (
    product_status_header_for_price_mode,
    product_status_language_for_price_mode,
)

from .domain import (
    PRICE_LABELS,
    PriceOptions,
    attach_product_details,
    augment_summary_with_bld_fragments,
    bld_fragment_summary,
    looks_like_bld_shorthand,
    status_label,
)
from .adjustments import InquiryAdjustment
from .excel.analysis import analyze_number_rows, analyze_xlsx_with_bld
from .excel.cleanup import WorkbookCleanupResult
from .excel.preview import PREVIEW_WINDOW_ROWS, preview_inquiry_rows
from .excel.pricing import xlsx_export_price


ALLOWED_WORKBOOK_SUFFIXES = frozenset({".xls", ".xlsx"})


def _plain_number_cells(numbers: list[str]) -> bool:
    # Keep XLSX semantics for formulas, error cells, XML controls and Excel size limits.
    return len(numbers) < 1_048_576 and all(
        0 < len(number) <= 32_767 and number.isascii() and number.isprintable()
        and not number.startswith(("=", "#"))
        for number in numbers
    )


class WorkbookInquiryEngine:
    def __init__(
        self,
        *,
        base_dir: Path,
        upload_dir: Path,
        output_dir: Path,
    ) -> None:
        self.base_dir = base_dir.resolve()
        self.upload_dir = upload_dir.resolve()
        self.output_dir = output_dir.resolve()
        self.internal_upload_dir = self.upload_dir / "openclaw"
        self.internal_output_dir = self.output_dir / "openclaw"
        self.allowed_source_roots = (self.base_dir, self.upload_dir, self.output_dir)

    def internal_upload_path(self, filename: str, *, prefix: str) -> Path:
        self.internal_upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name = safe_upload_name(filename)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return self.internal_upload_dir / f"{prefix}-{timestamp}-{uuid4().hex}-{safe_name}"

    def resolve_source_path(self, raw_path: object) -> Path:
        if not raw_path:
            raise ValueError("请传 file_path，或以 multipart/form-data 上传 file。")
        source = Path(str(raw_path)).expanduser()
        source = (self.base_dir / source).resolve() if not source.is_absolute() else source.resolve()
        if not source.exists() or not source.is_file():
            raise ValueError(f"文件不存在：{source}")
        if source.suffix.lower() not in ALLOWED_WORKBOOK_SUFFIXES:
            raise ValueError("客户原始文件仅支持 .xls 或 .xlsx。")
        if not any(root == source or root in source.parents for root in self.allowed_source_roots):
            allowed = "、".join(str(root) for root in self.allowed_source_roots)
            raise ValueError(f"file_path 不在允许读取范围内。允许范围：{allowed}")
        return source

    def new_number_output_path(self, source_name: object) -> Path:
        return self._new_output_path(source_name, suffix=".xlsx", fallback="客户询价")

    def new_source_output_path(self, source_name: object, *, suffix: str, fallback: str) -> Path:
        return self._new_output_path(source_name, suffix=suffix, fallback=fallback)

    def _new_output_path(self, source_name: object, *, suffix: str, fallback: str) -> Path:
        name = clean_original_filename(str(source_name or ""), fallback_suffix="")
        stem = Path(name).stem.strip() or fallback
        filename = f"re{datetime.now().strftime('%y%m%d')}_{stem}{suffix}"
        return self.internal_output_dir / filename

    def write_numbers_workbook(self, numbers: list[str], path: Path) -> Path:
        workbook = Workbook()
        sheet = workbook.worksheets[0]
        sheet.title = "OpenClaw号码"
        sheet.append(["OE号"])
        for number in numbers:
            # Formula-like pasted entries were skipped by Excel's empty cache.
            # Keep their source row without introducing an unevaluated formula.
            sheet.append([None if number.startswith("=") and len(number) > 1 else number])
            if number.startswith("#"):
                sheet.cell(sheet.max_row, 1).data_type = "s"  # Typed input is text, not an Excel error cell.
        sheet.column_dimensions["A"].width = 28
        path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(path)
        workbook.close()
        return path

    def write_numbers_summary(self, summary: dict, output_path: Path, options: PriceOptions) -> None:
        workbook = Workbook()
        sheet = workbook.worksheets[0]
        sheet.title = "OpenClaw号码"
        headers = ["OE号", "BLD NO."]
        language = product_status_language_for_price_mode(options.price_mode)
        price_label = PRICE_LABELS.get(options.price_mode, "")
        if price_label:
            headers.append(price_label)
            headers.append(product_status_header_for_price_mode(options.price_mode))
        headers.extend(["匹配说明", "产品名称", "车型"])
        sheet.append(headers)
        for row_number, row in enumerate(summary.get("rows", []), start=2):
            values = [row.get("oe") or row.get("name") or "", row.get("bld_no") or ""]
            if price_label:
                values.append(xlsx_export_price(row.get("price_cny"), options))
                values.append(status_label(row, language))
            product = row.get("product") or {}
            name = product.get("item", "") if isinstance(product, dict) else ""
            if price_label and language == "zh":
                name = row.get("display_item_zh") or name
            values.extend(
                [
                    row.get("match_note") or row.get("reason") or "",
                    name,
                    product.get("models", "") if isinstance(product, dict) else "",
                ]
            )
            sheet.append(values)
            for index, value in enumerate(values, start=1):
                if isinstance(value, str):
                    sheet.cell(row_number, index).data_type = "s"
        for letter, width in {"A": 28, "B": 18, "C": 14, "D": 18, "E": 34, "F": 26, "G": 34}.items():
            sheet.column_dimensions[letter].width = width
        output_path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(output_path)
        workbook.close()

    def analyze_numbers(
        self,
        numbers: list[str],
        catalog: ProductCatalog,
        options: PriceOptions,
        *,
        persistent_source_path: Path | None = None,
        output_path: Path | None = None,
    ) -> tuple[dict, Path | None]:
        def analyze_number_workbook(path: Path) -> dict:
            self.write_numbers_workbook(numbers, path)
            return analyze_xlsx_with_bld(path, catalog, price_mode=options.price_mode, number_list=True)

        source_path = persistent_source_path
        # Editable web previews need a physical source row, even for a single fragment.
        editable_preview = source_path is not None and output_path is None
        if not editable_preview and len(numbers) == 1 and looks_like_bld_shorthand(numbers[0]):
            summary = bld_fragment_summary(catalog, numbers[0])
        else:
            if source_path is not None:
                summary = analyze_number_workbook(source_path)
            elif output_path is None and _plain_number_cells(numbers):
                summary = analyze_number_rows(numbers, catalog, price_mode=options.price_mode)
            else:
                with tempfile.TemporaryDirectory(prefix="bld-inquiry-analysis-") as temporary_dir:
                    summary = analyze_number_workbook(Path(temporary_dir) / "numbers.xlsx")
            summary = augment_summary_with_bld_fragments(summary, catalog)
        summary = attach_product_details(summary, catalog)
        if output_path is not None:
            self.write_numbers_summary(summary, output_path, options)
        return summary, source_path

    def analyze_workbook(
        self,
        source_path: Path,
        output_path: Path,
        catalog: ProductCatalog,
        *,
        match_column: object = None,
        write_output: bool,
        options: PriceOptions,
        customer_code_column: int | None = None,
        adjustments: dict[str, InquiryAdjustment] | None = None,
        include_source_columns: bool = False,
        header_rows: dict[int, int] | None = None,
    ) -> dict:
        return generate_excel_with_bld(
            source_path,
            output_path,
            catalog,
            match_column=match_column,
            write_output=write_output,
            customer_code_column=customer_code_column,
            adjustments=adjustments,
            include_source_columns=include_source_columns,
            header_rows=header_rows,
            price_mode=options.price_mode,
            exchange_rate=options.exchange_rate,
        )

    def sanitize(self, source_path: Path) -> WorkbookCleanupResult:
        return sanitize_inquiry_workbook_if_needed(
            source_path,
            self.internal_upload_path(source_path.name, prefix="source-cleaned"),
        )

    def preview(
        self, path: Path, *, max_rows: int | None = None, max_cols: int | None = 20, header_rows: dict[int, int] | None = None,
        match_columns: list[int] | None = None,
    ) -> dict:
        if max_rows is None:
            max_rows = PREVIEW_WINDOW_ROWS if max_cols is None else 8
        return preview_inquiry_columns(
            path, max_rows=max_rows, max_cols=max_cols, header_rows=header_rows, match_columns=match_columns,
        )

    def preview_rows(self, path: Path, sheet_number: int, start: int, end: int | None) -> dict:
        return preview_inquiry_rows(path, sheet_number, start, end)
