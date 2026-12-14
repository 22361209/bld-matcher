from __future__ import annotations

from datetime import datetime
from decimal import InvalidOperation
from zoneinfo import ZoneInfo

from app.modules.exact_money import fraction, quantize

from .cost_basis import manufacturing_fraction
from .values import decimal_text, read_amount


def editor_manufacturing(record: dict) -> None:
    """Render the exact amount once. The 18-place reference is a separate projection."""
    exact = manufacturing_fraction(record)
    record["manufacturing_cost"] = None if exact is None else decimal_text(quantize(exact, 18))
    if exact is not None:
        record["manufacturing_cost_display"] = format(quantize(exact, 4), "f")


def editor_unit_price(row: dict) -> None:
    if row.get("unit_price_fraction"):
        row["unit_price_display"] = format(quantize(read_amount(row, "unit_price"), 4), "f")


def cost_time(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "—"
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            return moment.strftime("%Y-%m-%d %H:%M")
        return moment.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "—"


def format_cost_money(value: object) -> str:
    if value is None or value == "":
        return "—"
    try:
        return format(quantize(fraction(value), 4), ",.4f")
    except (InvalidOperation, ValueError):
        return "—"
