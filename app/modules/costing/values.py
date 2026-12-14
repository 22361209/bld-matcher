"""Bounded numeric and text inputs shared across cost calculations."""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import re

from app.modules.exact_money import decimal_view, fraction, quantize


MAX_VALUE = Decimal("1000000000000")
_RATIO_LIMIT = 10**4000
FIELD_LABELS = {
    "amount": "金额", "unit_price": "单价", "quantity": "数量", "units_per_box": "每箱装几只", "weight": "重量",
    "processing_fee": "加工费", "length": "长", "width": "宽", "height": "高",
    "strap_rate": "打包带单价", "approved_cost": "核定成本", "scrap_credit": "废料抵减额",
    "theoretical_scrap": "理论废料金额", "suggested_tax_price_override": "建议含税单价",
    "scrap_unit_price": "废料单价", "scrap_credit_override": "手动实际抵减额",
    "gross_weight": "单件下料重量", "net_weight": "净重", "scrap_weight": "单件废料重量", "pieces": "下料只数",
}


class CostingConflict(RuntimeError):
    def __init__(self, message: str = "成本单已被修改或型号已存在，请刷新后重试。") -> None:
        super().__init__(message)
        self.message = message
        self.code = "costing.conflict"


class CostingValidationError(ValueError):
    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.code = "costing.invalid"


def decimal_text(value: Decimal | Fraction) -> str:
    if isinstance(value, Fraction):
        value = decimal_view(value)
    if value == 0:
        return "0"
    exponent = value.as_tuple().exponent
    return format(value, "f").rstrip("0").rstrip(".") if isinstance(exponent, int) and exponent < 0 else format(value, "f")


def text(value: object, field: str, limit: int = 240) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CostingValidationError(f"{field} 必须是文字。", field)
    result = value.strip()
    if len(result) > limit:
        raise CostingValidationError(f"{field} 最多允许 {limit} 个字符。", field)
    return result


def number(value: object, field: str, *, allow_negative: bool = False) -> Decimal | None:
    if value is None or value == "":
        return None
    label = FIELD_LABELS.get(field.split(".")[-1], field)
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise CostingValidationError(f"{label} 必须是数字。", field)
    if isinstance(value, str) and len(value) > 120:
        raise CostingValidationError(f"{label} 数值或精度超出范围。", field)
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise CostingValidationError(f"{label} 必须是数字。", field) from exc
    if not parsed.is_finite():
        raise CostingValidationError(f"{label} 必须是有限数字。", field)
    if not allow_negative and parsed < 0:
        raise CostingValidationError(f"{label} 不能为负数。", field)
    exponent = parsed.as_tuple().exponent
    if (parsed.copy_abs() > MAX_VALUE or not isinstance(exponent, int)
            or exponent < -18 or len(parsed.as_tuple().digits) > 31):
        raise CostingValidationError(f"{label} 数值或精度超出范围。", field)
    return parsed


def read_amount(row: Mapping, key: str, *, ratio_key: str | None = None) -> Fraction:
    """Read an exact snapshot. Only accept bounded, canonical integer ratios."""
    name = ratio_key or key + "_fraction"
    if name not in row or row[name] is None:
        return fraction(row[key])
    ratio = row[name]
    if isinstance(ratio, str) and re.fullmatch(r"-?[0-9]{1,4000}/[1-9][0-9]{0,3999}", ratio):
        amount = Fraction(ratio)
        if str(amount) == ratio:
            return amount
    raise CostingValidationError("精确分数无效或超出范围。", name)


def set_amount(row: dict, key: str, value: Fraction | None, *, places: int | None = None) -> None:
    """Keep a ratio only when the decimal projection cannot represent the exact result."""
    name = key + "_fraction"
    row.pop(name, None)
    if value is None:
        row[key] = None
        return
    view = decimal_view(value) if places is None else quantize(value, places)
    row[key] = decimal_text(view)
    if Fraction(view) != value:
        if abs(value.numerator) >= _RATIO_LIMIT or value.denominator >= _RATIO_LIMIT:
            raise CostingValidationError("精确分数超过存储范围，请核对输入。", key)
        row[name] = str(value)
