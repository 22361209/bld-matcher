"""Enforce structural pricing constraints without inferring a purpose from a project name."""
from __future__ import annotations

from .line_categories import role_of
from .values import CostingValidationError


DELIVERY = frozenset({"inner", "outer", "packing_shared", "freight"})


def validate_line(item: dict, *, index: int | None = None) -> None:
    """Estimates retain the pricing constraints of the parked source and mode."""
    role = role_of(item)
    source = (item.get("cost_source") or {}).get("kind")
    mode = item.get("estimate_mode") if item.get("mode") == "estimate" else item.get("mode")
    prefix = f"第{index}行" if index else ""
    if not role:
        raise CostingValidationError(prefix + "请选择有效的成本类别。", "category")
    if source in {"component", "tube"} and role not in {"weld", "assembly"}:
        raise CostingValidationError(prefix + "所选组件或管件必须归入制造明细，请核对类别。", "category")
    if (mode == "package" and role != "outer") or (mode == "freight" and role != "freight"):
        raise CostingValidationError(prefix + "计价方式与类别不符，请核对。", "category")
