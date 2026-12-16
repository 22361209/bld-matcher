"""Recheck picker keys inside the product write, including for copies."""
from __future__ import annotations

import sqlite3

from app.platform.record_revision import EditConflict

from .domain import ProductRecord
from .option_editor import picker_revision
from .option_labels import load_option_labels, stable_key
from .option_values import normalized_option_values


def resolve_selection(
    connection: sqlite3.Connection, values: dict, current: ProductRecord | None, copy_source: ProductRecord | None,
) -> dict:
    labels = load_option_labels(connection)
    modern = "option_revision" in values
    require_registered = values.pop("_require_registered_options", False) or modern
    if modern and values.pop("option_revision") != picker_revision(labels):
        raise EditConflict("基础信息已更新，请重新打开产品核对双语选项。")
    for kind, field in (("brand", "series"), ("item", "item"), ("product_status", "product_status")):
        prior = getattr(current, field, "") if current else ""
        previous = normalized_option_values(kind, prior)
        submitted = normalized_option_values(kind, values.get(field))
        if modern and copy_source:
            # A copy starts a new association. Follow only aliases from the verified source.
            original = normalized_option_values(kind, getattr(copy_source, field))
            submitted = list(dict.fromkeys(labels.key(kind, k) if k in original else k for k in submitted))
        for key in submitted:
            option = labels.entries.get((kind, key))
            if not option and require_registered:
                raise ValueError("请从下拉选项中选择，或先新增双语选项。")
            if key not in previous:
                if option and (not option.active or option.merged_into):
                    raise ValueError("选项已停用或合并，请重新选择。")
        if modern and submitted == previous:
            values[field] = prior
        elif modern:
            values[field] = "\n".join(submitted)
    # A different name cannot inherit the previous name's Chinese translation.
    item = values.get("item") or values.get("ITEM") or ""
    unchanged = current and stable_key("item", current.item) == stable_key("item", item)
    if modern:
        values.pop("item_zh", None)
    if not unchanged and "item_zh" not in values:
        if choice := labels.find("item", item):
            if modern and copy_source and stable_key("item", copy_source.item) == choice.value:
                values["item_zh"] = labels.item(copy_source.item, copy_source.item_zh, "zh")
            else:
                values["item_zh"] = choice.zh
        elif current:
            values["item_zh"] = ""
    return values
