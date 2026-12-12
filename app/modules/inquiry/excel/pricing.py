from __future__ import annotations

from decimal import Decimal

from app.product_status import format_product_status, product_status_language_for_price_mode

from ..domain import PRICE_EXPORT_MODES as PRICE_EXPORT_MODES
from ..domain import PRICE_LABELS, PriceOptions, decimal_price, export_price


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
    exchange_rate: float | None,
    tax_price_override: Decimal | None = None,
) -> float | int | None:
    if price_mode not in {"tax", "net", "usd"} or not match:
        return None
    if " / " in (match.bld_no or ""):
        return None

    price = tax_price_override if tax_price_override is not None else match.row.get("price_cny")
    return export_price(price, PriceOptions(price_mode, exchange_rate))


def match_export_status(match, price_mode: str) -> str:
    if price_mode not in {"tax", "net", "usd"} or not match or " / " in (match.bld_no or ""):
        return ""
    return format_product_status(
        match.row.get("product_status"),
        product_status_language_for_price_mode(price_mode),
    )
