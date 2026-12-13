"""Choices and initial values supplied to the cost sheet editor."""

from .line_categories import CATEGORY_SHORTCUTS, CONTEXT_TERMS, CategoryCatalog
from .quote_roles import QUOTE_ROLES
from .material_attributes import suggested_material_attribute


_TEMPLATE_LINES = {
    "arm": (
        ("主板", "焊接组件"), ("冲压工费", "焊接组件"), ("焊接管", "焊接组件"), ("焊接工费", "焊接组件"),
        ("电泳", "本体表面处理"), ("衬套", "衬套组件"), ("安装工费", "成品总装"),
        ("内包装", "内包装"), ("纸箱", "外包装"), ("运费", "成品运费"),
    ),
    "bushing": (("内管", "衬套组件"), ("外管", "衬套组件"), ("橡胶", "衬套组件"), ("硫化工费", "衬套组件")),
    "ball": (("球销", "球头组件"), ("球座", "球头组件"), ("防尘罩", "球头组件"),
             ("封板", "球头组件"), ("安装工费", "球头组件")),
}


def editor_choices(references: dict, catalog: CategoryCatalog | None = None) -> dict:
    catalog = catalog or CategoryCatalog()
    choices = {}
    for group in ("cartons", "rates"):
        entries = references.get(group)
        choices[group] = []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            identity = {"name": "纸箱", "category": catalog.defaults.get("外包装", "")} if group == "cartons" else {
                "name": entry.get("name"), "category": catalog.match(str(entry.get("name") or "")),
            }
            group_key = catalog.groups.get(identity["category"], "")
            attribute = suggested_material_attribute({**identity, "category": group_key})
            choices[group].append({**entry, "category": identity["category"], "material_attribute": attribute})
    templates = {}
    for kind, lines in _TEMPLATE_LINES.items():
        items = [{"name": name, "category": category} for name, category in lines]
        for item in items:
            item["material_attribute"] = suggested_material_attribute(item)
            item["category"] = catalog.defaults.get(item["category"], "")
        templates[kind] = items
    return {**choices, "templates": templates, "quote_roles": QUOTE_ROLES,
            "category_keys": {name: entry["id"] for name, entry in catalog.active.items()},
            "category_versions": {entry["id"]: entry["version"] for entry in catalog.active.values()},
            "category_disabled_terms": sorted(catalog.disabled_terms),
            "category_aliases": catalog.aliases, "category_groups": catalog.groups,
            "category_defaults": catalog.defaults, "category_context_terms": CONTEXT_TERMS,
            "category_shortcuts": CATEGORY_SHORTCUTS}
