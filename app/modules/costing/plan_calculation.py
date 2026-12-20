"""Read-only projections of saved cost sheets; never used for ordinary costing."""
from fractions import Fraction

from .cost_basis import subtotal_of
from .line_categories import CATEGORY_ROLES, group_of, role_of
from .quote_roles import DELIVERY
from .service import CostingService
from .values import CostingValidationError, decimal_text, read_amount
from .weight_cost import scrap_amounts


def find_models(service: CostingService, query: str) -> dict:
    if not query.strip():
        return {"models": [], "more": False}
    exact = service.find_exact_model(query)
    if exact is not None:
        return {"models": [exact], "more": False}
    result = service.list(q=query, page_size=20, summary_only=True)
    return {
        "models": [{key: row[key] for key in ("id", "code", "kind")} for row in result["records"]],
        "more": result["total"] > len(result["records"]),
    }


def _may_contribute_scrap(row: dict) -> bool:
    return bool(row.get("scrap_expected")) and (
        bool(row.get("scrap_issue")) or row.get("scrap_total_weight") is None
        or read_amount(row, "scrap_total_weight") > 0
    )


def _credit(sheet: dict, included: list[dict], excluded: list[dict]) -> tuple[Fraction | None, str]:
    override = sheet.get("scrap_credit_override")
    if override not in (None, ""):
        adopted = read_amount(sheet, "scrap_credit")
        if not adopted:
            return adopted, ""
        removed_manufacturing = [row for row in excluded if role_of(row) not in DELIVERY]
        # If only delivery rows are removed, the original manufacturing scope is unchanged.
        if not removed_manufacturing:
            return adopted, ""
        # Only saved evidence can narrow a sheet-level manual amount. A missing
        # net weight can be why the amount was entered by hand in the first place.
        included_evidence = any(_may_contribute_scrap(row) for row in included)
        excluded_risk = any(role_of(row) is None or _may_contribute_scrap(row)
                            for row in removed_manufacturing)
        if included_evidence and not excluded_risk:
            return adopted, ""
        return None, "无法确认原单手填抵减全部属于所选明细，本次未扣减。"
    if not excluded:
        # Full coverage must reproduce the exact saved basis, even for old snapshots.
        return (read_amount(sheet, "scrap_credit"), "") if sheet.get("scrap_credit") is not None else (
            None, "原单没有已确定的废料抵减，本次未扣减。"
        )
    if not any(row.get("scrap_expected") for row in included):
        return Fraction(), ""
    if sheet.get("credit_required"):
        return None, "原单废料抵减待核算，本次未扣减。"
    price = sheet.get("scrap_unit_price")
    _, _, theory, credit = scrap_amounts(included, "2" if price is None else price, None)
    if theory is None:
        return None, "选中的冲压明细缺少废料依据，本次未扣减。"
    return credit, ""


def calculate_plan(service: CostingService, record_id: str, groups: list[str]) -> dict:
    selected = set(groups)
    if not selected or not selected <= CATEGORY_ROLES.keys():
        raise CostingValidationError("请选择有效的核算类别。", "group")
    sheet = service.get(record_id)
    included, excluded = [], []
    for row in sheet["items"]:
        (included if group_of(row) in selected else excluded).append(row)
    subtotal = subtotal_of(included)
    rows = []
    for group in CATEGORY_ROLES:
        if group not in selected:
            continue
        lines = [row for row in included if group_of(row) == group]
        amount = subtotal_of(lines)
        rows.append({"group": group, "amount": decimal_text(amount) if amount is not None else None,
                     "line_count": len(lines),
                     "missing_count": sum(row.get("line_total") in (None, "") for row in lines)})
    credit, note = _credit(sheet, included, excluded) if subtotal is not None else (None, "")
    net = subtotal - (credit or Fraction()) if subtotal is not None else None
    return {
        "code": sheet["code"],
        "groups": rows,
        "subtotal": decimal_text(subtotal) if subtotal is not None else None,
        "scrap_credit": decimal_text(credit) if credit is not None else None,
        "net_cost": decimal_text(net) if net is not None else None,
        "note": note,
        "unclassified_count": sum(group_of(row) not in CATEGORY_ROLES for row in excluded),
    }
