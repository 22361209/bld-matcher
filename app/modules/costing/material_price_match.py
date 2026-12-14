"""Use confirmed stamping identities or a single code on an explicitly marked stamping."""
from __future__ import annotations

from collections import defaultdict

from .line_categories import role_of


def _key(value):
    # "440" and "４４０" identify different materials and can imply different grades.
    return str(value or "").strip().casefold()


def is_stamping_charge_excluded(row: dict) -> bool:
    """Only manufacturing categories with weight pricing can use stamping rates."""
    source = row.get("weight_source") or row.get("grade_source") or {}
    return (role_of(row) not in {"weld", "assembly"} or row.get("mode") != "weight"
            or source.get("kind") not in (None, "stamping"))


class MaterialMatches:
    def __init__(self, materials):
        self.by_id = {}
        self.by_code = defaultdict(dict)
        for row in materials:
            identity = row["sync_id"]
            self.by_id[identity] = row
            for alias in row.get("aliases", []):
                self.by_id[alias] = row
            if row.get("master"):
                identity = "bom/" + row["master"]
                self.by_id[identity] = row
            # Several BOM uses of the same physical material share one identity.
            self.by_code[_key(row["code"])].setdefault(identity, row)

    def lookup(self, row):
        """Resolve a saved line without using its label or parent model."""
        if is_stamping_charge_excluded(row):
            return None, ""
        source = row.get("weight_source") or row.get("grade_source")
        if source:
            material = self.by_id.get(source["source_id"])
            if not material:
                return None, "原取重材料已停用或不存在"
            if material["code"] != source["product_code"]:
                return None, "原取重来源的材料编码已变化"
            return material, "已确认取重来源"
        if row.get("auto_grade_price"):
            return None, "自动单价缺少材料来源，请重新取重或手填单价后核对"
        if row.get("scrap_expected") is not True:
            return None, ""
        code = _key(row.get("product_code"))
        if not code:
            return None, "冲压件缺少材料编码，请确认取重来源"
        candidates = self.by_code.get(code)
        if not candidates:
            return None, "材料明细中没有此编码"
        if len(candidates) != 1:
            return None, "同编码的材料明细有多条，请确认取重来源"
        return next(iter(candidates.values())), "唯一材料编码"
