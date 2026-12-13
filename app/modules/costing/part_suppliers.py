"""Supplier identity and contact details for the purchase price directory."""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from .domain import CostingConflict, CostingValidationError


_FIELDS = {"name": ("单位抬头", 200), "contact": ("联系人", 80), "phone": ("联系电话", 60), "email": ("邮箱", 200)}
_COMPANY_SUFFIX = re.compile(r"(?:股份有限公司|有限责任公司|有限公司|公司|工厂|厂)$")


class SimilarSuppliers(CostingConflict):
    def __init__(self, similar: list[str]):
        super().__init__("已有以下相近的单位抬头，请核对是否为同一家供应商。")
        self.similar = similar


def supplier_key(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", name).casefold() if c.isalnum())


def _similar(left: str, right: str) -> bool:
    a, b = (_COMPANY_SUFFIX.sub("", key) for key in (left, right))
    if min(len(a), len(b)) < 2:
        return False
    return a in b or b in a or SequenceMatcher(None, a, b).ratio() >= 0.75


def supplier_fields(data: dict, current: dict | None) -> dict:
    result = {}
    for field, (label, size) in _FIELDS.items():
        raw = data.get(field, (current or {}).get(field, ""))
        if raw is None:
            raw = ""
        if not isinstance(raw, str):
            raise CostingValidationError(f"请核对{label}。", field)
        value = raw.strip().replace("　", " ")
        if not value.isprintable() or len(value) > size:
            raise CostingValidationError(f"{label}须为单行文字，最多 {size} 个字符。", field)
        result[field] = value
    if not supplier_key(result["name"]):
        raise CostingValidationError("请填写单位抬头。", "name")
    if result["email"] and not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", result["email"]):
        raise CostingValidationError("请填写有效的邮箱地址。", "email")
    return result


def check_supplier_name(name: str, names: list[str], confirmed: object) -> None:
    key = supplier_key(name)
    similar = []
    for existing in names:
        other = supplier_key(existing)
        if key == other:
            raise CostingConflict(f"供应商「{existing}」已登记，请直接选用。")
        if _similar(key, other):
            similar.append(existing)
    if similar and confirmed != similar:
        raise SimilarSuppliers(similar)
