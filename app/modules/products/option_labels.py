"""Stable product keys and their separately editable display text."""
from __future__ import annotations

from dataclasses import dataclass
import re
import sqlite3

from app.product_status import canonical_product_status, format_product_status

from .brand_normalization import canonicalize_brands
from .catalog_brands import BRAND_TRANSLATIONS, ORIGINAL_BRAND_LABELS, catalog_brand_label
from .catalog_language import translated_item


def is_component_list(text: str) -> bool:
    return bool(re.fullmatch(r"(?:\d+\s*个?\s*(?:球头|衬套|橡胶垫)\s*)+", text))


def stable_key(kind: str, value: object) -> str:
    if kind == "product_status":
        return canonical_product_status(value)
    if kind == "brand":
        return canonicalize_brands(value)
    return " ".join(str(value or "").split())


def suggested_labels(kind: str, raw: str) -> tuple[str, str]:
    if kind == "brand":
        return raw, BRAND_TRANSLATIONS.get(raw, raw if raw in ORIGINAL_BRAND_LABELS else "")
    if kind == "item":
        return raw, translated_item(raw)
    # Only infer the wording for known component counts. Free text needs review.
    raw = " ".join(raw.split())
    if not is_component_list(raw):
        return ("", raw) if re.search(r"[\u3400-\u9fff]", raw) else (raw, "")
    zh = re.sub(r"(\d+)\s*(球头|衬套|橡胶垫)", r"\1个\2", raw)
    return format_product_status(raw, "en", multiline=False), format_product_status(zh, "zh", multiline=False)


@dataclass(frozen=True)
class Option:
    id: int
    kind: str
    value: str
    en: str
    zh: str
    active: bool = True
    sort_order: int = 0
    merged_into: str = ""
    confirmed: bool = False

    def portable(self) -> dict:
        return {
            "kind": self.kind, "value": self.value, "en": self.en, "zh": self.zh,
            "active": self.active, "sort_order": self.sort_order,
            "merged_into": self.merged_into, "confirmed": self.confirmed,
        }


class OptionLabels:
    def __init__(self, rows: list[Option] | None = None):
        self.entries = {(r.kind, r.value): r for r in rows or []}

    def find(self, kind: str, value: object) -> Option | None:
        row = self.entries.get((kind, stable_key(kind, value)))
        if row and row.merged_into:
            return self.entries.get((kind, row.merged_into))
        return row

    def key(self, kind: str, value: object) -> str:
        row = self.find(kind, value)
        return row.value if row else stable_key(kind, value)

    def brand(self, value: object, language: str) -> str:
        row = self.find("brand", value)
        if row:
            return (row.zh if language == "zh" else row.en) or row.en or row.value
        return catalog_brand_label(str(value or ""), language)

    def brand_keys(self, value: object) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.key("brand", part) for part in canonicalize_brands(value).splitlines()))

    def brands(self, value: object, language: str) -> str:
        return "\n".join(self.brand(part, language) for part in self.brand_keys(value))

    def item(self, value: object, item_zh: object, language: str) -> str:
        row = self.find("item", value)
        if language == "en":
            return row.en if row else str(value or "")
        if row and (row.confirmed or (row.zh and row.value != stable_key("item", value))):
            return row.zh
        # Until a conflict has been reviewed, preserve each product's own translation.
        return str(item_zh or (row.zh if row else ""))

    def status(self, value: object, language: str, *, multiline: bool = True) -> str:
        row = self.find("product_status", value)
        if not row:
            return format_product_status(value, language, multiline=multiline)
        if language == "zh":
            if is_component_list(row.zh):
                return format_product_status(row.zh, "zh", multiline=multiline)
            return row.zh or row.en
        if not row.en:
            return row.zh
        # Match the old two-line spreadsheet layout only for a list of component counts.
        if multiline and re.fullmatch(r"(?:\d+ (?:bushings?|ball joints?|rubber pads?)\s*)+", row.en, re.I):
            return re.sub(r" +(?=\d+ )", "\n", row.en)
        return row.en


def load_option_labels(connection: sqlite3.Connection) -> OptionLabels:
    rows = []
    for oid, kind, raw, en, zh, active, rank, target, confirmed in connection.execute(
        """SELECT id,kind,value,label_en,label_zh,enabled,sort_order,merged_into,translation_confirmed
           FROM product_option_values ORDER BY id"""
    ):
        if en is None or zh is None:
            en, zh = suggested_labels(kind, raw)
        rows.append(Option(oid, kind, stable_key(kind, raw), en, zh, bool(active), rank, target, bool(confirmed)))
    return OptionLabels(rows)
