"""Manufacturing uses cost lines alone. Delivery and approved totals belong to other scopes."""
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .line_categories import CATEGORY_ROLES, COMPONENTS, group_of
from .quote_roles import DELIVERY
from .stamping_identity import stamping_price_issue
from .values import MAX_VALUE, CostingValidationError, decimal_text, text
from .weight_cost import automatic_scrap_credit


def component_group(sheet: dict) -> str:
    return COMPONENTS.get(sheet["kind"], "")


def scope_credit(sheet: dict, included: list[dict], removed: list[dict]) -> Decimal | None:
    """Recalculate once from retained stamping lines. Never prorate a manual deduction."""
    override = sheet.get("scrap_credit_override")
    if override is not None:
        credit = Decimal(override)
        if credit and any(row.get("scrap_expected") and (
                row.get("scrap_issue") or row.get("scrap_total_weight") is None
                or Decimal(row["scrap_total_weight"]) > 0) for row in removed):
            return None
        return credit
    weight = Decimal(0)
    for row in included:
        if not row.get("scrap_expected"):
            continue
        if row.get("scrap_issue") or row.get("scrap_total_weight") is None:
            return Decimal(0)
        weight += Decimal(row["scrap_total_weight"])
    return automatic_scrap_credit(weight * Decimal(sheet.get("scrap_unit_price") or "2"))


def manufacturing_cost(sheet: dict) -> str | None:
    """Ignore approved and suggested selling prices. A missing manufacturing line blocks reference."""
    with localcontext() as ctx:
        ctx.prec = 140
        subtotal = Decimal(0)
        included, removed = [], []
        for row in sheet["items"]:
            role = CATEGORY_ROLES.get(group_of(row))
            if not role or stamping_price_issue(row):
                return None
            if role in DELIVERY:
                removed.append(row)
                continue
            if row.get("line_total") in (None, ""):
                return None
            included.append(row)
            subtotal += Decimal(row["line_total"])
        credit = scope_credit(sheet, included, removed)
        if not included or credit is None:
            return None
        amount = subtotal - credit
        if not 0 <= amount <= MAX_VALUE:
            return None
        return decimal_text(amount.quantize(Decimal("1e-18"), rounding=ROUND_HALF_UP))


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
