from __future__ import annotations

from decimal import Decimal

from openpyxl.compat.strings import safe_string

from app.product_status import format_product_status, product_status_language_for_price_mode

from ..domain import PRICE_EXPORT_MODES as PRICE_EXPORT_MODES
from ..domain import InquiryValidationError, PRICE_LABELS, PriceOptions, decimal_price, export_price


def xlsx_export_price(value: object, options: PriceOptions) -> int | float | None:
    """Reject a price if writing the numeric cell would change the settled amount."""
    price = export_price(value, options)
    if price is None:
        return None
    # XLSX uses openpyxl's 16-significant-digit text, then reads a numeric cell
    # as an integer or float. Compare the readback, since 0.07 writes as
    # 0.07000000000000001 but still reads back as 0.07.
    text = safe_string(price)
    restored = float(text) if any(c in text for c in ".eE") else int(text)
    if Decimal(str(restored)) != Decimal(str(price)):
        raise InquiryValidationError(
            "inquiry.xlsx_price_precision", "XLSX 无法精确保存该单价，请核对单价和汇率。",
        )
    return price


def price_export_header(price_mode: str) -> str:
    return PRICE_LABELS.get(price_mode, "")


def numeric_price(value: object) -> float | None:
    price = decimal_price(value)
    if price is None:
        return None
    return float(price)


def match_export_price(
    match,
    price_mode: str,
    exchange_rate: Decimal | float | None,
    tax_price_override: Decimal | None = None,
) -> float | int | None:
    if price_mode not in {"tax", "net", "usd"} or not match:
        return None
    if match.candidate_rows:
        return None

    price = tax_price_override if tax_price_override is not None else match.row.get("price_cny")
    return export_price(price, PriceOptions(price_mode, exchange_rate))


def match_export_status(match, price_mode: str) -> str:
    if price_mode not in {"tax", "net", "usd"} or not match or match.candidate_rows:
        return ""
    return format_product_status(
        match.row.get("product_status"),
        product_status_language_for_price_mode(price_mode),
    )
