from __future__ import annotations

import sqlite3
import re
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image as PillowImage

from app.config import BASE_DIR, PRODUCT_IMAGE_DATA_PREFIX, PRODUCT_IMAGE_DIR
from app.product_media import resolve_product_image_thumb_path
from app.product_status import format_product_status
from app.modules.products.catalog_language import CATALOG_IMPORT_HEADERS
from app.modules.products.option_labels import OptionLabels, load_option_labels
from app.modules.products.domain import catalog_price_text


BLD_HEADERS = ["BLD NO.", "品牌", "产品名称", "OE Reference", "Other Reference", "车型", "Product Image", "Unit Price", "产品状态", "启用状态", "更新时间"]
BRAND_HEADERS = ["NO.", "SERIES", "BLD NO.", "ITEM", "OE Reference", "Other Reference", "Models", "Product Image", "Unit Price", "产品状态", "启用状态", "更新时间"]
CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")
IMAGE_MAX_WIDTH = 112
IMAGE_MAX_HEIGHT = 72
IMAGE_ROW_HEIGHT = 62


def _font_for(value, *, bold: bool = False) -> Font:
    text = "" if value is None else str(value)
    return Font(name="微软雅黑" if CHINESE_RE.search(text) else "Arial", size=10, bold=bold)


def _setup_sheet(sheet, headers: list[str]) -> None:
    sheet.append(headers)
    header_fill = PatternFill("solid", fgColor="D9EAF7")
    for cell in sheet[1]:
        cell.font = _font_for(cell.value, bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _finish_sheet(sheet, widths: list[int], image_rows: set[int] | None = None) -> None:
    image_rows = image_rows or set()
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    for row in sheet.iter_rows(min_row=2):
        max_lines = 1
        for cell in row:
            cell.font = _font_for(cell.value)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if isinstance(cell.value, str):
                # Editable labels are text even when they begin with "=" or look like errors.
                cell.data_type = "s"
                max_lines = max(max_lines, cell.value.count("\n") + 1)
        row_height = max(24, max_lines * 15)
        if row[0].row in image_rows:
            row_height = max(row_height, IMAGE_ROW_HEIGHT)
        sheet.row_dimensions[row[0].row].height = min(180, row_height)

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def _existing_path(path: Path) -> Path | None:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return None
    return resolved if resolved.is_file() else None


def _thumbnail_for_source(path: Path) -> Path | None:
    try:
        resolved = path.resolve()
        image_root = PRODUCT_IMAGE_DIR.resolve()
    except OSError:
        return None
    if resolved.parent == image_root:
        return resolve_product_image_thumb_path(resolved.name)
    static_image_root = (BASE_DIR / "static" / "product_images").resolve()
    if resolved.parent == static_image_root:
        for suffix in ("webp", "png", "jpg", "jpeg"):
            thumbnail = _existing_path(static_image_root / "thumbs" / f"{resolved.stem}.{suffix}")
            if thumbnail:
                return thumbnail
    return None


def _path_from_explicit_image(value: str) -> Path | None:
    explicit = value.strip()
    if not explicit or explicit.startswith(("http://", "https://")):
        return None

    if explicit.startswith(PRODUCT_IMAGE_DATA_PREFIX):
        return resolve_product_image_thumb_path(Path(explicit[len(PRODUCT_IMAGE_DATA_PREFIX) :]).name)

    if explicit.startswith("/product-images/"):
        return resolve_product_image_thumb_path(Path(explicit.removeprefix("/product-images/")).name)

    if explicit.startswith("/static/"):
        source = _existing_path(BASE_DIR / "static" / explicit.removeprefix("/static/"))
        return _thumbnail_for_source(source) if source else None

    relative = explicit.lstrip("/")
    for candidate in (
        BASE_DIR / "static" / relative,
        BASE_DIR / relative,
        PRODUCT_IMAGE_DIR / Path(relative).name,
    ):
        path = _existing_path(candidate)
        if path:
            return _thumbnail_for_source(path)
    return None


def _image_path(row) -> Path | None:
    explicit = row["image_path"] if "image_path" in row.keys() else ""
    if explicit:
        path = _path_from_explicit_image(str(explicit))
        if path:
            return path

    bld_no = str(row["bld_no"] or "").strip()
    if not bld_no:
        return None
    for suffix in ("webp", "jpg", "jpeg", "png"):
        for candidate in (
            PRODUCT_IMAGE_DIR / f"{bld_no}.{suffix}",
            BASE_DIR / "static" / "product_images" / f"{bld_no}.{suffix}",
        ):
            path = _existing_path(candidate)
            if path:
                thumbnail = _thumbnail_for_source(path)
                if thumbnail:
                    return thumbnail
    return None


def _build_excel_image(path: Path) -> ExcelImage | None:
    try:
        buffer = BytesIO()
        with PillowImage.open(path) as source:
            source.save(buffer, format="PNG", optimize=True)
        buffer.seek(0)
        image = ExcelImage(buffer)
    except Exception:
        return None

    if not image.width or not image.height:
        return None

    scale = min(IMAGE_MAX_WIDTH / image.width, IMAGE_MAX_HEIGHT / image.height)
    image.width = max(1, int(image.width * scale))
    image.height = max(1, int(image.height * scale))
    return image


def _add_sheet_images(sheet, image_refs: list[tuple[int, int, Path]]) -> None:
    for row_index, column_index, path in image_refs:
        image = _build_excel_image(path)
        if not image:
            continue
        sheet.add_image(image, f"{get_column_letter(column_index)}{row_index}")


def export_products_xlsx(
    conn: sqlite3.Connection,
    output_path: Path,
    include_inactive: bool = True,
    export_format: str = "bld",
    *,
    product_rows: Iterable[sqlite3.Row] | None = None,
    include_price: bool = True,
    language: str | None = None,
    include_source_fields: bool = False,
    labels: OptionLabels | None = None,
) -> Path:
    if language is not None and language not in {"en", "zh"}:
        raise ValueError("导出语言无效。")
    if not include_source_fields and language is not None and labels is None:
        labels = load_option_labels(conn)
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "产品目录"

    if product_rows is None:
        sql = "SELECT * FROM products"
        if not include_inactive:
            sql += " WHERE active = 1"
        if export_format == "brand":
            sql += " ORDER BY series COLLATE NOCASE, bld_no COLLATE BLD_NATURAL"
        else:
            sql += " ORDER BY bld_no COLLATE BLD_NATURAL"
        product_rows = conn.execute(sql)

    if export_format == "brand":
        headers = BRAND_HEADERS
    else:
        headers = BLD_HEADERS
    if language == "en":
        headers = [
            {"品牌": "Brand", "产品名称": "ITEM", "车型": "Models", "产品状态": "Product Status",
             "启用状态": "Active", "更新时间": "Updated At"}.get(header, header) for header in headers
        ]
    elif language == "zh":
        headers = [
            {"NO.": "序号", "SERIES": "品牌", "ITEM": "中文产品名称", "产品名称": "中文产品名称",
             "Models": "中文车型", "车型": "中文车型", "OE Reference": "OE 号",
             "Other Reference": "品牌号码", "Product Image": "产品图片", "Unit Price": "含税单价"}.get(header, header)
            for header in headers
        ]
    if not include_price:
        headers = [header for header in headers if header not in {"Unit Price", "含税单价"}]
    if include_source_fields:
        headers = [*headers, *CATALOG_IMPORT_HEADERS.values()]
    _setup_sheet(sheet, headers)

    image_col = 8 if export_format == "brand" else 7
    image_refs: list[tuple[int, int, Path]] = []
    image_rows: set[int] = set()

    missing_chinese_models = missing_chinese_names = 0
    for number, row in enumerate(product_rows, start=1):
        series, item = row["series"], row["item"]
        status = row["product_status"] if "product_status" in row.keys() else ""
        if labels and not include_source_fields:
            series = labels.brands(series, language or "en")
            item = labels.item(item, row["item_zh"], language or "en")
            status = labels.status(status, language or "zh")
        else:
            # Restore workbooks carry stored keys, never localized display labels.
            status = format_product_status(status, language or "zh")
        models = row["models_zh"] if language == "zh" else row["models"]
        missing_chinese_models += int(language == "zh" and not str(models or "").strip())
        missing_chinese_names += int(language == "zh" and not str(item or "").strip())
        image_path = _image_path(row)
        price_values = []
        if include_price:
            price = row["price_cny"]
            if price is not None and not include_source_fields:
                text = catalog_price_text(price)
                price = float(text) if text else None
            price_values.append(price)
        if export_format == "brand":
            sheet.append(
                [
                    number,
                    series,
                    row["bld_no"],
                    item,
                    row["oe_no_1"],
                    row["oe_no_2"],
                    models,
                    "",
                    *price_values,
                    status,
                    ("Active" if row["active"] else "Inactive") if language == "en" else ("启用" if row["active"] else "停用"),
                    row["updated_at"],
                ]
            )
        else:
            sheet.append(
                [
                    row["bld_no"],
                    series,
                    item,
                    row["oe_no_1"],
                    row["oe_no_2"],
                    models,
                    "",
                    *price_values,
                    status,
                    ("Active" if row["active"] else "Inactive") if language == "en" else ("启用" if row["active"] else "停用"),
                    row["updated_at"],
                ]
            )
        if include_source_fields:
            for offset, field in enumerate(CATALOG_IMPORT_HEADERS, start=1):
                sheet.cell(sheet.max_row, len(headers) - len(CATALOG_IMPORT_HEADERS) + offset, row[field])
        if image_path:
            image_refs.append((sheet.max_row, image_col, image_path))
            image_rows.add(sheet.max_row)

    widths = [10, 18, 16, 28, 34, 28, 34, 22, 12, 14, 10, 20] if export_format == "brand" else [14, 18, 28, 34, 28, 34, 22, 12, 14, 10, 20]
    if not include_price:
        del widths[(9 if export_format == "brand" else 8) - 1]
    if include_source_fields:
        widths.extend([28, 34, 16, 16])
    _finish_sheet(sheet, widths, image_rows)
    _add_sheet_images(sheet, image_refs)
    if include_price:
        price_col = 9 if export_format == "brand" else 8
        for cell in sheet.iter_cols(min_col=price_col, max_col=price_col, min_row=2):
            for item in cell:
                item.number_format = '¥#,##0.00'

    if language is not None:
        info = workbook.create_sheet("目录说明")
        info.append(["目录类型", "bld-catalog-display-v1"])
        info.append(["目录语言", language])
        info.append(["导出数量", sheet.max_row - 1])
        info.append(["中文车型未填写数量", missing_chinese_models])
        info.append(["中文名称未填写数量", missing_chinese_names])
        info.append(["说明", "中文空值保留为空；中文展示目录不可用于英文主数据导入。"])
        _finish_sheet(info, [26, 82])
    temporary_path = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(temporary_path)
        temporary_path.replace(output_path)
        return output_path
    finally:
        workbook.close()
        temporary_path.unlink(missing_ok=True)
