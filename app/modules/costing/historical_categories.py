"""Preserve the chosen pricing group when copying or converting a sheet."""
from __future__ import annotations

from .component_usage import special_use
from .line_categories import CATEGORY_ROLES, COMPONENTS, CategoryCatalog, group_of
from .values import CostingValidationError


def suggested_line_category(item: dict, *, catalog: CategoryCatalog | None = None, kind: str = "") -> str:
    """A copy needs its own confirmation of an exceptional use, never a guess from a name."""
    if kind == "arm" and special_use(item):
        return ""
    return (catalog or CategoryCatalog()).context_name(item)


def _manufacturing(item: dict) -> bool:
    return item.get("mode") != "adjustment" and CATEGORY_ROLES.get(group_of(item)) in {"weld", "assembly", "ecoat"}


def bushing_convert_ids(before: dict) -> list[str]:
    if before["kind"] == "bushing":
        return []
    return [item["id"] for item in before["items"]
            if group_of(item) != COMPONENTS["bushing"] and _manufacturing(item)]


def convert_to_bushing(before: dict, record: dict, catalog: CategoryCatalog, *, raw_items: list | None = None) -> None:
    """Convert original manufacturing lines only. Explicit edits win over the default."""
    if record["kind"] != "bushing" or before["kind"] == "bushing":
        return
    targets = set(bushing_convert_ids(before))
    prior = {row["id"]: row for row in before["items"]}
    group = COMPONENTS["bushing"]
    for index, row in enumerate(record["items"]):
        if row["id"] not in targets or not _manufacturing(row):
            continue
        raw = raw_items[index] if raw_items is not None else {}
        if raw.get("category_key") or group_of(row) != group_of(prior[row["id"]]):
            continue
        if group not in catalog.defaults:
            raise CostingValidationError("衬套组件已停用，请先启用后再修改产品类型。", "kind")
        row["category"] = group
        row.pop("category_id", None)
        row.pop("category_group", None)
