"""Reproduce immutable v8 revisions from saved inputs, without fetching today's prices."""
from app.modules.exact_money import fraction

from .component_usage import record_component_uses
from .domain import NEGATIVE_NET_ISSUE, calculate_cost, with_pricing
from .line_categories import role_of
from .pricing_completeness import pricing_blocked
from .weight_cost import scrap_unresolved
from .intake import adopt, original_input
from .values import CostingValidationError, decimal_text, number, read_amount, set_amount


_METADATA = ("id", "version", "created_at", "updated_at", "created_by", "updated_by", "source")


def detail_snapshot(record: dict) -> dict:
    inputs = dict(record)
    inputs.pop("approved_cost", None)
    calculated = calculate_cost(inputs, preview=record["source"] == "migrated", use_saved_carton_basis=True)
    record_component_uses(calculated, [{} for _ in calculated["items"]])
    return {**calculated, **{key: record[key] for key in _METADATA}}


def _prior_totals(inputs: dict, *, before_body_rule=False) -> dict:
    """Recreate the old derived fields only for exact equality checks on saved v8 rows."""
    result = detail_snapshot(inputs)
    rows = result["items"]
    manual = result["scrap_credit_override"]
    issues = [f"第 {i} 项：{msg}" for i, row in enumerate(rows, 1) for msg in row["issues"]]
    if not rows:
        issues.append("请添加成本明细")
    if manual is None and result.get("credit_required"):
        issues.append("请填写实际废料抵减额，无抵减时填 0")
    result["known_subtotal"] = result["known_subtotal"] or "0"
    if any(row["line_total"] is None for row in rows):
        result.update(calculated_cost=None, effective_cost=None)
    if result["calculated_cost"] is None or result["scrap_credit"] is None or any(
        scrap_unresolved(row, manual) for row in rows
    ):
        set_amount(result, "net_cost", None)
    if result["net_cost"] is not None and read_amount(result, "net_cost") < 0:
        issues.append(NEGATIVE_NET_ISSUE)
    result.update(issues=issues, status="draft" if issues else "ready")
    result = with_pricing(result)
    if pricing_blocked(result):
        result.update(status="draft", minimum_tax_price=None, suggested_tax_price=None)
    elif not before_body_rule and not any(role_of(row) in {"weld", "assembly"} and row["mode"] != "adjustment"
                                        for row in rows):
        result.update(status="draft", minimum_tax_price=None, suggested_tax_price=result["suggested_tax_price_override"])
        if rows:
            result["issues"].append("请添加产品本体制造明细")
    return result


def replay_snapshot(record: dict) -> dict:
    """Accept only complete reproducible snapshots. Never merge fields from two rule sets."""
    if {"migration", "migration_review"} & record.keys():
        raise CostingValidationError("仅允许通过整批接入转换原始首版。")
    if record["source"] == "migrated" and "approved_cost" in record:
        raise CostingValidationError("迁入单不接受整单核定。")
    if "intake" in record:
        if "carton_basis" in record:
            raise CostingValidationError("接入首版不能包含新版纸箱计价依据。")
        original = original_input(record)
        current = adopt(original, detail_snapshot)
        return current if current == record else adopt(original, _prior_totals)
    calculated = detail_snapshot(record)
    # A marked revision can only use the current totals, never a legacy fallback.
    if calculated == record or "carton_basis" in record:
        return calculated
    before_body_rule = (record["source"] != "migrated" and "请添加产品本体制造明细" not in record.get("issues", []))
    calculated = _prior_totals(record, before_body_rule=before_body_rule)
    if "approved_cost" not in record:
        return calculated
    # Early v8 also stored an explicit null when no override was entered.
    approved = number(record["approved_cost"], "approved_cost")
    calculated["approved_cost"] = None
    if approved is not None:
        calculated.update(approved_cost=decimal_text(approved), effective_cost=decimal_text(approved))
        set_amount(calculated, "net_cost", fraction(approved) - read_amount(calculated, "scrap_credit"))
    # Preserve the original warning text even on old drafts with a null override.
    issues = [issue for issue in calculated["issues"] if issue != NEGATIVE_NET_ISSUE]
    if calculated["net_cost"] is not None and read_amount(calculated, "net_cost") < 0:
        issues.append("废料抵减额超过采用成本，请核对")
    calculated.update(issues=issues, status="draft" if issues else "ready")
    return with_pricing(calculated)
