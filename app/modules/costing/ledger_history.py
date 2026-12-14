"""Reproduce immutable v8 revisions from saved inputs, without fetching today's prices."""
from app.modules.exact_money import fraction

from .component_usage import record_component_uses
from .domain import MISSING_BODY_ISSUE, NEGATIVE_NET_ISSUE, calculate_cost, with_pricing
from .migration_review import attach, is_pending
from .values import CostingValidationError, decimal_text, number, read_amount, set_amount


_METADATA = ("id", "version", "created_at", "updated_at", "created_by", "updated_by", "source")


def detail_snapshot(record: dict) -> dict:
    inputs = dict(record)
    inputs.pop("approved_cost", None)
    calculated = calculate_cost(inputs, preview=is_pending(record))
    record_component_uses(calculated, [{} for _ in calculated["items"]])
    return {**calculated, **{key: record[key] for key in _METADATA}}


def replay_snapshot(record: dict) -> dict:
    """Only an archived revision may have a historical whole-sheet override."""
    calculated = detail_snapshot(record)
    if record["source"] == "migrated" or "migration" in record or "migration_review" in record:
        if "approved_cost" in record or record["source"] != "migrated":
            raise CostingValidationError("迁入单不接受整单核定或其他来源。")
        if "migration" in record:
            return attach(calculated, record["migration"])
        if "migration_review" in record:
            calculated["migration_review"] = record["migration_review"]
        return calculated
    # Reproduce immutable v8 revisions written before the body requirement.
    # Live reads always apply displayed_cost, including after transfer.
    if MISSING_BODY_ISSUE in calculated["issues"] and MISSING_BODY_ISSUE not in record.get("issues", []):
        calculated["issues"].remove(MISSING_BODY_ISSUE)
        calculated["status"] = "draft" if calculated["issues"] else "ready"
        calculated = with_pricing(calculated)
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
