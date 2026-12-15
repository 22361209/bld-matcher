"""Manufacturing uses cost lines alone. Delivery costs belong to the full sheet."""
from fractions import Fraction

from app.modules.exact_money import quantize

from .line_categories import COMPONENTS, role_of
from .quote_roles import DELIVERY
from .values import MAX_VALUE, CostingValidationError, decimal_text, read_amount, text
from .weight_cost import scrap_amounts


def component_group(sheet: dict) -> str:
    return COMPONENTS.get(sheet["kind"], "")


def _manufacturing_credit(sheet: dict, included: list[dict], removed: list[dict]) -> Fraction | None:
    """Use the manufacturing lines only. Never prorate a manual deduction."""
    override = sheet.get("scrap_credit_override")
    if override is None and sheet.get("credit_required"):
        return Fraction()  # No deduction was adopted.
    price = sheet.get("scrap_unit_price")
    _, _, _, credit = scrap_amounts(included, "2" if price is None else price, override)
    if override is not None and credit and any(row.get("scrap_expected") and (
            row.get("scrap_issue") or row.get("scrap_total_weight") is None
            or read_amount(row, "scrap_total_weight") > 0) for row in removed):
        return None
    return credit


def subtotal_of(rows) -> Fraction | None:
    """Zero is a recorded amount. A row without a result contributes nothing."""
    amounts = (read_amount(row, "line_total") for row in rows if row.get("line_total") not in (None, ""))
    first = next(amounts, None)
    return sum(amounts, first) if first is not None else None


def manufacturing_fraction(sheet: dict) -> Fraction | None:
    """Only explicitly classified manufacturing amounts travel to the parent."""
    included, removed = [], []
    for row in sheet["items"]:
        role = role_of(row)
        (included if role and role not in DELIVERY else removed).append(row)
    subtotal = subtotal_of(included)
    if subtotal is None:
        return None
    credit = _manufacturing_credit(sheet, included, removed)
    if credit is None or credit < 0:
        return None
    amount = subtotal - credit
    return amount if 0 <= amount <= MAX_VALUE else None


def manufacturing_cost(sheet: dict) -> str | None:
    amount = manufacturing_fraction(sheet)
    return decimal_text(quantize(amount, 18)) if amount is not None else None


def parse_source(raw: object) -> dict | None:
    if raw is None:
        return None
    keys = {"kind", "id", "code", "supplier_id", "origin"}
    if not isinstance(raw, dict) or set(raw) != keys:
        raise CostingValidationError("价格来源格式无效，请重新选择。", "cost_source")
    src = {key: text(raw[key], "cost_source") for key in sorted(keys)}
    if (src["kind"] not in {"part", "tube", "component"} or not all(src[k] for k in keys - {"supplier_id"})
            or (src["kind"] != "part" and src["supplier_id"])):
        raise CostingValidationError("价格来源不完整，请重新选择。", "cost_source")
    return src
