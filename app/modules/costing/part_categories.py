"""Controlled vocabulary for purchase parts, independent of cost sheet categories."""
from __future__ import annotations

import unicodedata
from difflib import SequenceMatcher

from .domain import CostingConflict, CostingValidationError


CATEGORY_RULES = {
    "紧固件": ("螺栓", "螺母", "螺帽", "铆钉", "卡簧", "卡环", "挡圈", "档圈"),
    "橡胶件": ("衬套", "胶垫", "防尘罩", "防尘套"),
    "球销": ("球销", "球肖"),
    "球壳": ("球壳",),
    "塑料件": ("塑料保护套", "塑料护套"),
}


def active_rules(records: list[dict]) -> dict[str, tuple[str, ...]]:
    return {r["name"]: CATEGORY_RULES[r["preset"]] for r in records if r["preset"] in CATEGORY_RULES}


def suggested_category(part_name: str, rules: dict[str, tuple[str, ...]]) -> str:
    matches = [name for name, endings in rules.items() if part_name.strip().endswith(endings)]
    return matches[0] if len(matches) == 1 else ""


class SimilarCategories(CostingConflict):
    def __init__(self, similar: list[str]):
        super().__init__("已有以下相近类别，请核对。确实需要单独分类时再保存。")
        self.similar = similar


def _compact(name: str) -> str:
    name = unicodedata.normalize("NFKC", name).casefold()
    return "".join(c for c in name if c.isalnum()).removesuffix("类别").removesuffix("类")


def category_key(name: str) -> str:
    compact = _compact(name)
    # 橡胶、橡胶类、橡胶件 refer to the same group. Keep short words such as 配件 intact.
    key = compact.removesuffix("件") if len(compact) >= 3 else compact
    return "球销" if key == "球肖" else key


def _similar(name: str, other: str, preset: str | None) -> bool:
    key, existing = category_key(name), category_key(other)
    if min(len(key), len(existing)) >= 2 and (key in existing or existing in key):
        return True
    if preset and (key == category_key(preset) or any(key == category_key(term) for term in CATEGORY_RULES[preset])):
        return True
    return SequenceMatcher(None, _compact(name), _compact(other)).ratio() >= 2 / 3


def check_category_name(data: dict, categories: list[dict]) -> str:
    raw = data.get("name")
    name = raw.strip().replace("　", " ") if isinstance(raw, str) else ""
    if not name.isprintable() or len(name) > 40:
        raise CostingValidationError("类别名称须为单行文字，最多 40 个字符。", "name")
    name = " ".join(name.split())
    key = category_key(name)
    if not key or key == category_key("未分类"):
        raise CostingValidationError("请填写有效的类别名称。", "name")
    for row in categories:
        if key == category_key(row["name"]):
            raise CostingConflict(f"类别「{row['name']}」已存在，请直接选用。")
    similar = [row["name"] for row in categories if _similar(name, row["name"], row["preset"])]
    if similar and data.get("confirmed_similar") != similar:
        raise SimilarCategories(similar)
    return name
