"""Validate the current or parked price and weight against the item code."""
from __future__ import annotations

from collections.abc import Mapping


def confirmed_sources(item: Mapping[str, object]) -> tuple[dict, ...]:
    """A parked weight and a confirmed price can both constrain the same row."""
    return tuple(source for key in ("grade_source", "weight_source", "estimate_weight")
                 if isinstance(source := item.get(key), dict))


def source_code_conflict(item: Mapping[str, object], proposed_code: object) -> bool:
    code = str(proposed_code or "").strip().casefold()
    return bool(code) and any(str(source.get("product_code") or "").strip().casefold() != code
                              for source in confirmed_sources(item))


def stamping_price_issue(item: Mapping[str, object]) -> str:
    """Reject any automatic price that lacks a verifiable source."""
    if source_code_conflict(item, item.get("product_code")):
        return "产品编码与原材料来源不符，请先核对编码。"
    if (item.get("mode") == "weight" and item.get("auto_grade_price")
            and not (item.get("weight_source") or item.get("grade_source"))):
        return "自动单价缺少材料来源，请重新取重或手填单价后核对。"
    return ""
