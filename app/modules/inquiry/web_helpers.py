from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from uuid import uuid4

from flask import request, url_for

from app.helpers import column_display, download_name, result_output_path, user_upload_dir
from app.modules.inquiry.adjustments import InquiryAdjustment, parse_adjustments
from app.modules.inquiry.domain import PRICE_EXPORT_MODES, PriceOptions, parse_price_options


def _source_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def seal_inquiry_source(path: Path) -> Path:
    """Publish a private, immutable preview source identified by its content and upload ID."""
    sealed = path.with_name(f"{path.stem[:160]}-sha256-{_source_digest(path)}{path.suffix}")
    path.replace(sealed)
    return sealed


def validated_user_upload_path() -> Path | None:
    upload_path = Path(request.form.get("upload_path", "")).resolve()
    user_upload_root = user_upload_dir(create=False).resolve()
    if user_upload_root not in upload_path.parents or not upload_path.is_file():
        return None
    # An older tab may already point at a different workbook after a name collision.
    digest = re.search(r"-sha256-([0-9a-f]{64})$", upload_path.stem)
    if not digest:
        return None
    if not (request.endpoint == "back_to_match_column" and request.form.get("preview_action") == "rows"):
        try:
            if digest[1] != _source_digest(upload_path):
                return None
        except OSError:
            return None
    return upload_path


def normalized_workbook_output_path(output_path: Path, source_suffix: str) -> Path:
    normalized_suffix = str(source_suffix or output_path.suffix).lower()
    if normalized_suffix in {".xls", ".xlsx"}:
        return output_path.with_suffix(normalized_suffix)
    return output_path


def quote_output_paths(original_filename: str, fallback_suffix: str) -> tuple[Path, Path]:
    """Return request-unique final and temporary quote attachment paths."""
    base_path = normalized_workbook_output_path(
        result_output_path(original_filename, fallback_suffix=fallback_suffix),
        fallback_suffix,
    )
    request_id = uuid4().hex
    output_path = base_path.with_name(f"{base_path.stem}-{request_id}{base_path.suffix}")
    temporary_path = output_path.with_name(f".{output_path.stem}.tmp{output_path.suffix}")
    return output_path, temporary_path


def workbook_download_paths(base_path: Path, return_link: bool) -> tuple[Path, Path]:
    output_path = base_path.parent / uuid4().hex / base_path.name if return_link else base_path
    return output_path, output_path.with_name(f".export-{uuid4().hex}{base_path.suffix}")


def workbook_download_link(output_path: Path) -> dict[str, str]:
    return {
        "download_url": url_for("download", name=download_name(output_path)),
        "download_filename": output_path.name,
    }


def match_columns_from_request(*, required: bool) -> list[int] | None:
    raw_values = request.form.getlist("match_columns")
    if not raw_values:
        raw_values = [request.form.get("match_column", "")]

    columns: list[int] = []
    seen = set()
    for value in raw_values:
        text = str(value or "").strip()
        if not text:
            continue
        try:
            column = int(text)
        except ValueError:
            return None
        if column < 0 or column in seen:
            continue
        seen.add(column)
        columns.append(column)

    if required and not columns:
        return None
    return columns


def selected_match_columns() -> list[int] | None:
    return match_columns_from_request(required=True)


def optional_match_columns() -> list[int]:
    return match_columns_from_request(required=False) or []


def header_rows_from_request(upload_path: Path) -> dict[int, int]:
    maximum_row = 65536 if upload_path.suffix.lower() == ".xls" else 1048576
    headers = {}
    for key in request.form:
        if not key.startswith("header_row_"):
            continue
        sheet = key.removeprefix("header_row_")
        if not re.fullmatch(r"[1-9][0-9]{0,9}", sheet) or int(sheet) > 4294967295:
            raise ValueError("表头设置中的工作表编号无效。")
        values = request.form.getlist(key)
        if len(values) != 1:
            raise ValueError(f"第 {sheet} 张工作表只能选择一种表头设置。")
        mode = values[0].strip()
        if not mode:
            continue
        if mode == "0":
            headers[int(sheet)] = 0
            continue
        if mode == "manual":
            numbers = request.form.getlist(f"header_number_{sheet}")
            mode = numbers[0].strip() if len(numbers) == 1 else ""
        if not re.fullmatch(r"[0-9]{1,7}", mode) or not 1 <= int(mode) <= maximum_row:
            raise ValueError(f"第 {sheet} 张工作表的表头行号无效，请填写 1 至 {maximum_row} 的整数，或选择无表头。")
        headers[int(sheet)] = int(mode)
    return headers


def customer_code_column_from_request() -> int | None:
    raw = request.form.get("customer_code_column", "").strip()
    if not raw:
        return None
    try:
        column = int(raw)
    except ValueError:
        return None
    return column if column >= 0 else None


def match_column_payload(match_columns: list[int]) -> int | list[int] | None:
    if not match_columns:
        return None
    if len(match_columns) == 1:
        return match_columns[0]
    return match_columns


def match_columns_display(match_columns: list[int]) -> str:
    return "、".join(column_display(column) for column in match_columns)


def price_options_from_request() -> PriceOptions:
    mode = request.form.get("price_mode", "none").strip() or "none"
    if mode not in PRICE_EXPORT_MODES:
        mode = "none"

    raw_rate = request.form.get("exchange_rate", "").strip()
    return parse_price_options({"price_mode": mode, "exchange_rate": raw_rate})


def price_log_text(price_options: PriceOptions) -> str:
    mode = price_options.price_mode
    if mode == "usd":
        return f"；导出美金价，汇率 {price_options.exchange_rate}"
    if mode == "tax":
        return "；导出含税单价"
    if mode == "net":
        return "；导出不含税单价"
    return ""


def quote_choices_from_request() -> dict[str, str]:
    try:
        choices = json.loads(request.form.get("quote_price_choices", "{}"))
    except json.JSONDecodeError:
        raise ValueError("报价选择无效，请重新确认。") from None
    if not isinstance(choices, dict) or not all(isinstance(value, str) for value in choices.values()):
        raise ValueError("报价选择无效，请重新确认。")
    return choices


def adjustments_from_request() -> dict[str, InquiryAdjustment]:
    raw = request.form.get("inquiry_adjustments", "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw, parse_float=Decimal)
    except (ValueError, InvalidOperation, RecursionError) as exc:
        raise ValueError("本次报价调整数据无效，请重新查询后再试。") from exc
    return parse_adjustments(payload)
