"""Read-only comparison of two sale-price formulas on saved cost bases."""
from decimal import ROUND_CEILING
from fractions import Fraction

from app.modules.exact_money import quantize

from .cost_basis import subtotal_of
from .domain import SALE_PRICE_FACTOR
from .values import decimal_text, read_amount

DEFAULT_FORMULA = "before"
FORMULAS = frozenset({"before", "after"})
PAGE_SIZE = 50


def compare_prices(basis: dict) -> dict:
    credit = read_amount(basis, "scrap_credit") if basis.get("scrap_credit") is not None else None
    adopted = credit if credit is not None else Fraction()
    if basis.get("net_cost") is not None:
        net = read_amount(basis, "net_cost")
        subtotal = net + adopted
    else:
        subtotal = subtotal_of(basis.get("_amounts", ()))
        net = None if subtotal is None else subtotal - adopted
    before, after = None, None
    # Match the formal lower-price guard even if the alternate formula could
    # give a positive price on a sheet whose recorded scrap exceeds its cost.
    if subtotal is not None and net is not None and net >= 0:
        before = decimal_text(quantize(net * SALE_PRICE_FACTOR, 2, rounding=ROUND_CEILING))
        after = decimal_text(quantize(subtotal * SALE_PRICE_FACTOR - adopted, 2, rounding=ROUND_CEILING))
    return {
        "code": basis["code"],
        "subtotal": None if subtotal is None else decimal_text(subtotal),
        "scrap_credit": None if credit is None else decimal_text(credit),
        "before": before,
        "after": after,
    }
