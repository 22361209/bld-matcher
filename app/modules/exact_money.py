"""Exact business arithmetic. Decimal strings at the edges, integer ratios in between."""
from __future__ import annotations

from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from fractions import Fraction


def fraction(value: object) -> Fraction:
    """Parse a decimal input, including a legacy numeric column's decimal representation."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise ValueError("布尔值不能用于金额计算。")
    if isinstance(value, int):
        return Fraction(value)
    parsed = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    if not parsed.is_finite():
        raise ValueError("请提供有限数字。")
    if not parsed:
        return Fraction()
    # Bound exponent expansion before constructing powers of ten from untrusted input.
    digits = parsed.as_tuple()
    if len(digits.digits) > 2048 or abs(int(digits.exponent)) > 2048:
        raise ValueError("数值或精度超出计算范围。")
    return Fraction(parsed)


def quantize(value: Fraction, places: int, *, rounding: str = ROUND_HALF_UP) -> Decimal:
    """Settle an exact amount once. No intermediate decimal division or tolerance."""
    if not isinstance(value, Fraction) or not 0 <= places <= 100:
        raise ValueError("请核对结算分数和小数位数。")
    units, tail = divmod(abs(value.numerator) * 10**places, value.denominator)
    if rounding == ROUND_CEILING:
        up = value > 0 and tail > 0
    elif rounding in (ROUND_HALF_UP, ROUND_HALF_EVEN):
        twice = tail * 2
        up = twice > value.denominator or (
            twice == value.denominator and (rounding == ROUND_HALF_UP or units % 2 == 1)
        )
    else:
        raise ValueError("未知金额取整方式。")
    units += int(up)
    return Decimal((int(value < 0 and units != 0), Decimal(units).as_tuple().digits, -places))


def decimal_view(value: Fraction, *, precision: int = 100) -> Decimal:
    """Decimal projection for display and existing text fields only."""
    with localcontext() as context:
        context.prec = precision
        context.rounding = ROUND_HALF_EVEN
        return Decimal(value.numerator) / Decimal(value.denominator)


def exact_real(value: object, label: str = "数值") -> float:
    """Only project to SQLite REAL when its decimal readback preserves the input."""
    try:
        original = fraction(value)
        projected = float(original)
        restored = fraction(projected)
    except (DecimalException, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}必须是有限数字。") from exc
    if restored != original:
        raise ValueError(f"{label}超出可精确保存的范围，请核对小数位数。")
    return projected
