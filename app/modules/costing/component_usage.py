"""An arm may use a component in another manufacturing group only after confirmation."""
from uuid import NAMESPACE_URL, uuid5

from .line_categories import COMPONENTS, group_of
from .values import CostingValidationError


def component_origin(kind: str, record_id: str) -> str:
    # Stable across transfers. A later type conversion must invalidate the binding.
    return uuid5(NAMESPACE_URL, f"bld:cost/{kind}/{record_id}").hex


def special_use(row: dict) -> dict | None:
    source = row.get("cost_source") or {}
    if source.get("kind") != "component":
        return None
    group = group_of(row)
    if not group:
        # Only previews can have an incomplete category. They cannot be priced or saved.
        return None
    for kind, expected in COMPONENTS.items():
        if component_origin(kind, source["id"]) == source["origin"]:
            if expected == group:
                return None
            return {"origin": source["origin"], "category": row.get("category_id") or group, "group": group}
    raise CostingValidationError("组件类型或来源无效，请重新选择。", "cost_source")


def record_component_uses(record: dict, raw_items: list) -> None:
    """A saved confirmation applies only to the same row, child and category."""
    for index, (row, raw) in enumerate(zip(record["items"], raw_items, strict=True), 1):
        info = row.get("source_info") or {}
        previous = info.get("component_use")
        use = special_use(row) if record["kind"] == "arm" else None
        if use == previous:
            continue
        if use:
            if raw.get("confirm_component_use") is not True or raw.get("category_key") != use["category"]:
                raise CostingValidationError(f"第{index}行与组件原类别不同，请重新确认实际用途。", "category")
            row["source_info"] = {**info, "component_use": use}
        elif previous is not None:
            row["source_info"] = {key: value for key, value in info.items() if key != "component_use"}
