"""Portable option rows. Product references always use stable natural keys, never local IDs."""
from __future__ import annotations

import sqlite3

from app.platform.record_revision import revision_time

from .domain import PRODUCT_OPTION_KINDS
from .option_labels import Option, load_option_labels, stable_key


def export_option_rows(connection: sqlite3.Connection) -> list[dict]:
    entries = load_option_labels(connection).entries
    return [entries[key].portable() for key in sorted(entries)]


def clean_label(text: object) -> str:
    if not isinstance(text, str) or len(text) > 512 or any(ord(ch) < 32 for ch in text):
        raise ValueError("名称或状态应为不超过 512 个字符的单行文字。")
    value = text.strip()
    if value.startswith("="):
        raise ValueError("名称或状态不能以等号开头。")
    return value


def _validate_fields(data: dict) -> None:
    if set(data) != {"kind", "value", "en", "zh", "active", "sort_order", "merged_into", "confirmed"}:
        raise ValueError("双语基础信息字段不完整或包含未知字段。")
    if data["kind"] not in PRODUCT_OPTION_KINDS:
        raise ValueError("基础信息类别无效。")
    for field in ("en", "zh", "value", "merged_into"):
        if clean_label(data[field]) != data[field]:
            raise ValueError("基础信息含多余空白。")
    if not data["value"] or stable_key(data["kind"], data["value"]) != data["value"]:
        raise ValueError("基础信息关联键无效。")
    if not data["en"] and not data["zh"]:
        raise ValueError("中英文内容不能同时留空。")
    if data["kind"] != "product_status" and not data["en"]:
        raise ValueError("品牌和产品名称必须填写英文。")
    if data["kind"] == "brand" and "/" in data["en"]:
        raise ValueError("每行只能填写一个品牌。")
    if type(data["sort_order"]) is not int or not 0 <= data["sort_order"] <= 2147483647:
        raise ValueError("基础信息顺序无效。")
    if type(data["active"]) is not bool or type(data["confirmed"]) is not bool:
        raise ValueError("启用状态或译名确认状态无效。")


def validate_option_rows(rows: list[dict]) -> None:
    if not isinstance(rows, list):
        raise ValueError("双语基础信息格式无效。")
    by_key: dict[tuple[str, str], dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("双语基础信息行格式无效。")
        _validate_fields(row)
        key = (row["kind"], row["value"])
        if key in by_key:
            raise ValueError("双语基础信息中存在重复关联键。")
        by_key[key] = row
    for row in rows:
        if row["merged_into"]:
            target = by_key.get((row["kind"], row["merged_into"]))
            if row["active"] or not target or target["merged_into"]:
                raise ValueError("合并项应停用并指向同类的独立选项。")


def check_distinct_labels(rows: list[Option], previous: list[Option]) -> None:
    """Reject new ambiguous names, without blocking edits to unrelated legacy duplicates."""
    def collisions(options: list[Option]) -> set[tuple[str, str, str, str]]:
        seen: dict[tuple[str, str], str] = {}
        duplicates = set()
        for row in sorted(options, key=lambda r: (r.kind, r.value)):
            if row.merged_into:
                continue
            texts = [row.en, row.value]
            if row.kind == "product_status":
                texts.append(row.zh)
            for text in texts:
                if not text:
                    continue
                label = stable_key(row.kind, text).casefold()
                owner = seen.setdefault((row.kind, label), row.value)
                if owner != row.value:
                    duplicates.add((row.kind, label, owner, row.value))
        return duplicates

    duplicates = collisions(rows) - collisions(previous)
    if duplicates:
        name = sorted(duplicates)[0][1]
        raise ValueError(f"「{name}」与已有选项或原始名称重复，请使用合并。")


def write_option(connection: sqlite3.Connection, row: Option) -> int:
    params = (row.en, row.zh, int(row.active), row.sort_order, row.merged_into, int(row.confirmed), revision_time())
    if row.id:
        connection.execute(
            """UPDATE product_option_values SET label_en=?, label_zh=?, enabled=?, sort_order=?,
               merged_into=?, translation_confirmed=?, updated_at=? WHERE id=?""", (*params, row.id),
        )
        return row.id
    cursor = connection.execute(
        """INSERT INTO product_option_values
           (kind,value,label_en,label_zh,enabled,sort_order,merged_into,translation_confirmed,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""", (row.kind, row.value, *params),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def validate_option_merge(connection: sqlite3.Connection, rows: list[dict]) -> list[Option]:
    validate_option_rows(rows)
    existing = load_option_labels(connection).entries
    updated = existing.copy()
    for data in rows:
        key = (data["kind"], data["value"])
        updated[key] = Option(existing[key].id if key in existing else 0, **data)
    validate_option_rows([row.portable() for row in updated.values()])
    check_distinct_labels(list(updated.values()), list(existing.values()))
    return [row for key, row in updated.items() if row != existing.get(key)]


def apply_option_rows(connection: sqlite3.Connection, rows: list[dict]) -> None:
    """Join the caller's reviewed business package write, retaining local-only keys."""
    for row in validate_option_merge(connection, rows):
        write_option(connection, row)
