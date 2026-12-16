"""Migration 067, run under the migration writer lock. Never rewrite product snapshots."""
from __future__ import annotations

from collections import defaultdict
import sqlite3

from .option_labels import stable_key, suggested_labels
from .option_transfer import clean_label
from .option_values import normalized_option_values


def _suggestion(raw: str) -> str:
    try:
        return clean_label(" ".join(raw.split()))
    except ValueError:
        # The original text remains available on the product for manual review.
        return ""


def install_bilingual_options(connection: sqlite3.Connection) -> None:
    columns = {r[1] for r in connection.execute("PRAGMA table_info(product_option_values)")}
    products = {r[1] for r in connection.execute("PRAGMA table_info(products)")}
    # Standalone ledgers can have a code/price table but no product catalog.
    if not columns and not products.intersection({"series", "item"}):
        return
    if not columns:
        raise RuntimeError("产品目录缺少基础选项表，请先核对数据库结构。")
    for column, spec in (
        ("label_en", "TEXT"),
        ("label_zh", "TEXT"),
        ("enabled", "INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))"),
        ("merged_into", "TEXT NOT NULL DEFAULT ''"),
        ("translation_confirmed", "INTEGER NOT NULL DEFAULT 0 CHECK(translation_confirmed IN (0,1))"),
    ):
        if column not in columns:
            connection.execute(f"ALTER TABLE product_option_values ADD COLUMN {column} {spec}")

    # A previous vocabulary rename could have left products without a selectable option.
    keys = {(kind, stable_key(kind, raw)) for kind, raw in connection.execute(
        "SELECT kind, value FROM product_option_values"
    )}
    missing: set[tuple[str, str]] = set()
    translations: dict[str, set[str]] = defaultdict(set)
    status_text: dict[str, set[str]] = defaultdict(set)
    source = connection.execute("SELECT series,item,item_zh,product_status FROM products") if products else ()
    for series, item, zh, status in source:
        for kind, raw in (("brand", series), ("item", item), ("product_status", status)):
            for value in normalized_option_values(kind, raw):
                if (kind, value) not in keys:
                    missing.add((kind, value))
        if str(zh or "").strip():
            translations[stable_key("item", item)].add(str(zh).strip())
        if status and " " in (text := _suggestion(status)):
            status_text[stable_key("product_status", status)].add(text)
    connection.executemany(
        "INSERT OR IGNORE INTO product_option_values(kind,value) VALUES (?,?)", sorted(missing),
    )
    for oid, kind, value in connection.execute(
        "SELECT id,kind,value FROM product_option_values WHERE label_en IS NULL AND label_zh IS NULL"
    ).fetchall():
        en, zh = suggested_labels(kind, value)
        if kind == "item" and (known := translations.get(stable_key(kind, value))):
            zh = _suggestion(next(iter(known))) if len(known) == 1 else ""
        if kind == "product_status" and value == stable_key(kind, value) and not (en and zh):
            # Older registrations removed all spaces, even in English sentences.
            if spellings := status_text.get(value):
                en, zh = suggested_labels(kind, min(spellings))
        connection.execute("UPDATE product_option_values SET label_en=?,label_zh=? WHERE id=?", (en, zh, oid))
