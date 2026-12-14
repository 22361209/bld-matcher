"""Stable pricing groups and configurable cost-sheet categories, independent of the purchase parts directory."""
from __future__ import annotations

from unicodedata import normalize

from .values import CostingConflict, CostingValidationError


CATEGORY_ROLES = {
    "焊接组件": "weld",
    "本体表面处理": "ecoat",
    "衬套组件": "assembly",
    "球头组件": "assembly",
    "成品总装": "assembly",
    "内包装": "inner",
    "外包装": "outer",
    "包装公共工费": "packing_shared",
    "成品运费": "freight",
}

BOXING_FEES = ("装箱", "装箱费", "装箱工费", "装箱人工", "装箱人工费", "装箱费用", "装箱加工费",
               "装箱制造费", "打包", "打包制造费")

CATEGORY_ALIASES = {
    "焊接组件": ("焊接本体", "焊接件", "主板", "副板", "加强板", "焊接管", "冲压件", "冲压工费", "焊接工费"),
    "本体表面处理": ("本体电泳", "电泳费", "喷塑"),
    "衬套组件": ("衬", "大衬套", "小衬套", "胶套", "衬套压装工费"),
    "球头组件": ("球头总成", "球销", "球座", "球壳", "防尘罩", "封板", "球头装配工费"),
    "成品总装": ("成品装配", "安装工费", "组装", "配件"),
    "内包装": ("内袋", "内盒", "内箱", "内衬", "内包装工费"),
    "外包装": ("纸箱", "外箱", "打包带", "外包装工费"),
    "包装公共工费": ("公共包装工费", "共用包装工费", "包装工费", *BOXING_FEES),
    "成品运费": ("运输费", "出货运费", "发货运费", "物流费"),
}

CATEGORY_SHORTCUTS = {
    "焊": "焊接组件", "表面": "本体表面处理", "衬": "衬套组件", "球": "球头组件", "总装": "成品总装",
    "内包": "内包装", "外包": "外包装", "公共": "包装公共工费", "运": "成品运费",
}
COMPONENTS = {"bushing": "衬套组件", "ball": "球头组件"}


def compact(value: str) -> str:
    return "".join(normalize("NFKC", value).split())


def group_of(item: dict) -> str:
    return item.get("category_group") or item.get("category") or ""


def role_of(item: dict) -> str | None:
    """Resolve the saved pricing group. Category keywords are for data entry only."""
    return CATEGORY_ROLES.get(group_of(item))


class CategoryCatalog:
    """Built-ins keep their original storage keys. Custom rows travel with their pricing group."""

    def __init__(self, overrides: list[dict] | None = None):
        self.entries = {
            name: {"id": name, "name": name, "group_key": name, "keywords": list(words),
                   "active": True, "version": 1, "builtin": True}
            for name, words in CATEGORY_ALIASES.items()
        }
        for entry in overrides or []:
            self.entries[entry["id"]] = {**entry, "builtin": entry["id"] in CATEGORY_ROLES}
        self.active = {row["name"]: row for row in self.entries.values() if row["active"]}
        self.defaults = {row["group_key"]: row["name"] for row in self.active.values() if row["builtin"]}
        self.aliases = {name: tuple(row["keywords"]) for name, row in self.active.items()}
        self.groups = {name: row["group_key"] for name, row in self.active.items()}
        self.disabled_terms = frozenset(
            compact(term) for row in self.entries.values() if not row["active"]
            for term in (row["name"], *row["keywords"])
        )
        self._names = {compact(name): name for name in self.active}
        self._words = {name: tuple(map(compact, words)) for name, words in self.aliases.items()}

    def display_name(self, item: dict) -> str:
        key = item.get("category_id") or item.get("category") or ""
        row = self.entries.get(key)
        if row and row["group_key"] == group_of(item):
            return row["name"]
        # A custom category from a different installation keeps its saved label.
        return item.get("category") or ""

    def context_name(self, item: dict) -> str:
        """A foreign label may coincide with an unrelated local group. Trust only the saved identity."""
        entry = self.entries.get(item.get("category_id") or item.get("category") or "")
        if entry and entry["group_key"] == group_of(item):
            return entry["name"] if entry["active"] else ""
        if item.get("category_id"):
            return self.defaults.get(group_of(item), "")
        return ""

    def match(self, value: str) -> str:
        term = compact(value)
        if not term or term in self.disabled_terms:
            return ""
        if term in self._names:
            return self._names[term]
        group = CATEGORY_SHORTCUTS.get(term, term)
        if group in CATEGORY_ROLES:
            return self.defaults.get(group, "")
        matches = [name for name, aliases in self._words.items() if term in aliases]
        if not matches:
            matches = [name for name, aliases in self._words.items()
                       if term in compact(name) or any(term in alias for alias in aliases)]
        return matches[0] if len(matches) == 1 else ""


def match_category(value: str) -> str:
    return CategoryCatalog().match(value)


def apply_categories(items: list[dict], raw_items: list, previous: dict | None = None, *,
                     catalog: CategoryCatalog, preview: bool = False) -> None:
    """Resolve display labels under the write lock, preserving unchanged rows by ID."""
    originals = {row["id"]: row for row in previous["items"]} if previous else {}
    for index, (item, raw) in enumerate(zip(items, raw_items, strict=True)):
        prior = originals.pop(item["id"], None)
        current = catalog.display_name(prior) if prior else ""
        original = (prior or {}).get("category") or ""
        for key in ("category_id", "category_group"):
            item.pop(key, None)
        selected = catalog.active.get(item["category"])
        explicit = "category_key" in raw or "category_version" in raw
        if explicit and (not selected or raw.get("category_key") != selected["id"]
                         or type(raw.get("category_version")) is not int or raw["category_version"] != selected["version"]):
            raise CostingConflict("成本类别已变化，请保留输入并重新打开核对。")
        same_key = selected and selected["id"] == ((prior or {}).get("category_id") or original)
        if prior and not explicit and selected and not same_key and item["category"] == original != current:
            # A stale page can resend a former name now attached to another group.
            raise CostingConflict("成本类别名称已被重新使用，请保留输入并重新打开核对。")
        unchanged = item["category"] in (original.strip(), current) and (not explicit or same_key)
        if prior and ("category" not in raw or unchanged):
            item["category"] = original
            if "category_id" in prior:
                item.update(category_id=prior["category_id"], category_group=prior["category_group"])
            continue
        name = catalog.match(item["category"])
        if preview and not name:
            item["category"] = ""
            continue
        if not name:
            raise CostingValidationError(f"第 {index + 1} 项类别无效。", f"items.{index}.category")
        entry = catalog.active[name]
        if entry["builtin"]:
            item["category"] = entry["group_key"]
        else:
            item.update(category=name, category_id=entry["id"], category_group=entry["group_key"])
