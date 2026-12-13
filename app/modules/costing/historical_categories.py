"""Category handling for historical sheets, copies and explicit product-type changes."""
from __future__ import annotations

from .line_categories import CATEGORY_ALIASES, CATEGORY_ROLES, COMPONENTS, CONTEXT_TERMS, CategoryCatalog, compact, group_of
from .quote_roles import FREIGHT_WORDS, LEGACY_BUSHINGS, line_quote_role, mixed_components, quote_group
from .values import CostingValidationError


# An old heading can mean several different things. In particular, 配件 and
# 安装 do not distinguish general assembly from work on a single component.
_LEGACY_COMPONENTS = {
    "球头组件": {"球头组件", "球头", "球头总成", "球销", "球座", "球壳", "防尘罩", "封板"},
    "衬套组件": {"衬套组件", *LEGACY_BUSHINGS},
    "成品总装": {"成品总装", "成品装配"},
}


def suggested_line_category(item: dict, *, catalog: CategoryCatalog | None = None, kind: str = "") -> str:
    catalog = catalog or CategoryCatalog()
    role = line_quote_role(item)
    group = group_of(item)
    if role in ("weld", "assembly") and mixed_components(item.get("name") or ""):
        return ""
    if role == "assembly" and compact(group) in LEGACY_BUSHINGS and quote_group(item) != "衬套组件":
        return ""
    if CATEGORY_ROLES.get(group) == role:
        # The copy editor removes manual assignments even for an unchanged
        # built-in or custom category. Ask for review if that changes its role.
        if item.get("quote_role") and line_quote_role({**item, "quote_role": ""}) != role:
            return ""
        key = item.get("category_id") or group
        entry = catalog.entries.get(key)
        if entry and entry["active"] and entry["group_key"] == group:
            return entry["name"]
        return ""
    if role in ("assembly", "weld", "ecoat") and kind in COMPONENTS and not item.get("quote_role"):
        return catalog.defaults.get(COMPONENTS[kind], "")
    return catalog.defaults.get(_legacy_category(item), "")


def _legacy_category(item: dict) -> str:
    role = line_quote_role(item)
    name = item.get("name") or ""
    category = compact(group_of(item))
    if role == "assembly":
        candidates = {key for key, headings in _LEGACY_COMPONENTS.items()
                      if category in headings or name in headings
                      or key != "成品总装" and name in CATEGORY_ALIASES[key]}
        if len(candidates) != 1:
            return ""
        proposed = candidates.pop()
    else:
        proposed = next((key for key, value in CATEGORY_ROLES.items() if value == role), "")
    if not proposed:
        return ""
    # A copy starts without the original's manual override. Never change the
    # pricing scope by dropping an override or hiding a bundled charge.
    inferred = line_quote_role({**item, "category": proposed, "category_group": "", "quote_role": ""})
    return proposed if inferred == role else ""


BUSHING_EXCLUDED_TERMS = (
    *FREIGHT_WORDS, "包装", "内包", "外包", "打包", "箱", "袋", "盒", "泡沫", "珍珠棉", "缠绕膜",
)


def _manufacturing(item: dict) -> bool:
    """Protect shipping and packaging even on legacy sheets with broad or misspelled headings."""
    if (item.get("mode") or "").strip() in ("package", "freight", "adjustment"):
        return False
    category, name = compact(group_of(item)), compact(item.get("name") or "")
    if any(word in category or word in name for word in BUSHING_EXCLUDED_TERMS):
        return False
    role = line_quote_role(item)
    if role == "unknown":
        # Legacy rows such as 其他 / 管件 carry positive evidence only in the project name.
        return any(term in category or term in name for term in CONTEXT_TERMS)
    return role in ("weld", "assembly", "ecoat")


def bushing_convert_ids(before: dict) -> list[str]:
    if before["kind"] == "bushing" or before.get("pair"):
        return []
    return [item["id"] for item in before["items"]
            if group_of(item) != COMPONENTS["bushing"] and _manufacturing(item)]


def convert_to_bushing(before: dict, record: dict, catalog: CategoryCatalog, *, raw_items: list | None = None) -> None:
    """Only convert existing manufacturing lines on this sheet's explicit transition."""
    if record["kind"] != "bushing" or before["kind"] == "bushing":
        return
    targets = set(bushing_convert_ids(before))
    prior = {row["id"]: row for row in before["items"]}
    group = COMPONENTS["bushing"]
    for index, item in enumerate(record["items"]):
        if item["id"] not in targets or not _manufacturing(item):
            continue
        # An explicit selection wins, even when the user chose the original category again.
        # Older clients resend every display label, or change just the kind with no items.
        raw = raw_items[index] if raw_items is not None else {}
        if raw.get("category_key"):
            # The editor clears the override on conversion. Reselecting the original
            # category must not resurrect it through the domain's missing-field fallback.
            if "quote_role" not in raw:
                item.pop("quote_role", None)
            continue
        original = prior[item["id"]]
        label = (raw.get("category") or "").strip()
        if label and label not in (
            (original.get("category") or "").strip(), catalog.display_name(original),
        ):
            continue
        if group not in catalog.defaults:
            raise CostingValidationError("衬套组件已停用，请先启用后再修改产品类型。", "kind")
        if group_of(item) != group:
            item["category"] = group
            item.pop("category_id", None)
            item.pop("category_group", None)
        item.pop("quote_role", None)
