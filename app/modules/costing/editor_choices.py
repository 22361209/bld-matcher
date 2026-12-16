"""Choices and initial values supplied to the cost sheet editor."""

from .line_categories import CATEGORY_SHORTCUTS, CategoryCatalog
from .values import CostingValidationError, decimal_text, number


_TEMPLATE_LINES = {
    "arm": (
        ("主板", "焊接组件"), ("冲压工费", "焊接组件"), ("焊接管", "焊接组件"), ("焊接工费", "焊接组件"),
        ("焊接物料", "焊接组件"),
        ("电泳", "本体表面处理"), ("衬套", "衬套组件"), ("安装工费", "成品总装"),
        ("内包装", "内包装"), ("纸箱", "外包装"), ("包装工费", "包装公共工费"), ("运费", "成品运费"),
    ),
    "bushing": (("内管", "衬套组件"), ("外管", "衬套组件"), ("橡胶", "衬套组件"), ("硫化工费", "衬套组件")),
    "ball": (("球销", "球头组件"), ("球座", "球头组件"), ("防尘罩", "球头组件"),
             ("封板", "球头组件"), ("安装工费", "球头组件")),
}


_TUBE_NAMES = {"焊接管", "内管", "外管"}
_BY_PIECE = _TUBE_NAMES | {"衬套", "球销", "球座", "防尘罩", "封板"}
_TEMPLATE_ATTRIBUTES = {**dict.fromkeys(_TUBE_NAMES, ""), "电泳": "委外加工",
                        **dict.fromkeys(("衬套", "球座", "球销", "防尘罩", "内包装", "纸箱"), "外购")}
_TEMPLATE_MODES = {"主板": "weight", "电泳": "weight", "运费": "freight", "纸箱": "package",
                   **dict.fromkeys(_BY_PIECE, "unit")}


def _priced_reference(group, entry):
    """Project an unambiguous price for the editor only. Keep the original transfer intact."""
    option = dict(entry)
    prices = set()
    for field in ("amount", "unit_price"):
        raw = option.pop(field, None)
        if isinstance(raw, str) and not raw.strip():
            continue
        try:
            value = number(raw, field)
        except CostingValidationError:
            return None
        if value is not None:
            prices.add(value)
    if len(prices) != 1:
        return None
    field, unit = ("unit_price", "元/箱") if group == "cartons" else ("amount", "元/行")
    return {**option, field: decimal_text(prices.pop()), "price_unit": unit}


def editor_choices(references: dict, catalog: CategoryCatalog | None = None) -> dict:
    catalog = catalog or CategoryCatalog()
    choices = {}
    for group in ("cartons", "rates"):
        entries = references.get(group)
        choices[group] = []
        if not isinstance(entries, list):
            continue
        for raw in entries:
            if not isinstance(raw, dict) or (entry := _priced_reference(group, raw)) is None:
                continue
            key = "外包装" if group == "cartons" else entry.get("category")
            category = catalog.defaults.get(key, "") if isinstance(key, str) else ""
            attribute = "外购" if group == "cartons" else entry.get("material_attribute", "")
            choices[group].append({**entry, "category": category, "material_attribute": attribute})
    templates = {}
    for kind, lines in _TEMPLATE_LINES.items():
        items = [{"name": name, "category": category} for name, category in lines]
        for item in items:
            name = item["name"]
            item["mode"] = _TEMPLATE_MODES.get(name, "fixed")
            if item["mode"] == "package":
                item["units_per_box"] = ""
            item["material_attribute"] = _TEMPLATE_ATTRIBUTES.get(name, "自制")
            if name == "主板":
                item["scrap_expected"] = True
            item["category"] = catalog.defaults.get(item["category"], "")
        templates[kind] = items
    return {**choices, "templates": templates,
            "category_keys": {name: entry["id"] for name, entry in catalog.active.items()},
            "category_versions": {entry["id"]: entry["version"] for entry in catalog.active.values()},
            "category_disabled_terms": sorted(catalog.disabled_terms),
            "category_aliases": catalog.aliases, "category_groups": catalog.groups,
            "category_defaults": catalog.defaults, "category_shortcuts": CATEGORY_SHORTCUTS}
