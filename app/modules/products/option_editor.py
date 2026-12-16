"""Review a whole category against the exact list and usage counts the editor opened."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
import json
import sqlite3

from app.platform.record_revision import EditConflict, record_revision

from .domain import PRODUCT_OPTION_KINDS
from .option_labels import Option, OptionLabels, load_option_labels, stable_key
from .option_transfer import check_distinct_labels, clean_label, validate_option_rows, write_option


def picker_revision(labels: OptionLabels) -> str:
    return record_revision({"options": [(o.id, o.portable()) for o in labels.entries.values()]})


class OptionSnapshot:
    def __init__(self, connection: sqlite3.Connection, *, managing: bool):
        self.labels = load_option_labels(connection)
        self.by_id = {opt.id: opt for opt in self.labels.entries.values()}
        self.usage: Counter[int] = Counter()
        self.frequency: Counter[int] = Counter()
        self.names: dict[int, Counter[str]] = defaultdict(Counter)
        self.managing = managing
        for series, item, zh, status, active in connection.execute(
            "SELECT series,item,item_zh,product_status,active FROM products"
        ):
            name = self.labels.find("item", item)
            if name and active:
                self.frequency[name.id] += 1
            if not managing:
                continue
            if name:
                self.usage[name.id] += 1
                # A merged source already has a reviewed destination. Its old
                # wording must not reopen the destination's translation review.
                if zh and zh.strip() and name.value == stable_key("item", item):
                    self.names[name.id][zh.strip()] += 1
            state = self.labels.find("product_status", status)
            if state:
                self.usage[state.id] += 1
            for key in self.labels.brand_keys(series):
                if brand := self.labels.find("brand", key):
                    self.usage[brand.id] += 1
        revision = picker_revision(self.labels)
        if managing:
            revision = record_revision({"revision": revision, "usage": self.usage, "names": self.names})
        self.revision = revision

    def check(self, revision: str) -> None:
        if not revision or self.revision != revision:
            raise EditConflict("基础信息或关联情况已变更，请刷新后核对。")

    def conflict(self, option: Option) -> bool:
        names = self.names.get(option.id)
        return bool(names and not option.confirmed and (len(names) > 1 or option.zh not in names))

    def payload(self) -> dict:
        rows = []
        for opt in sorted(self.by_id.values(), key=lambda o: (
            o.kind, o.sort_order == 0, o.sort_order, -self.frequency[o.id], o.value.casefold(), o.id,
        )):
            target = self.labels.entries.get((opt.kind, opt.merged_into))
            row: dict = dict(
                id=opt.id, kind=opt.kind, value=opt.value, en=opt.en, zh=opt.zh, active=opt.active,
                confirmed=opt.confirmed,
                merged_into=target.id if target else None,
            )
            if self.managing:
                row["usage_count"] = self.usage[opt.id]
                row["conflicts"] = [
                    {"zh": text, "count": n} for text, n in sorted(self.names[opt.id].items())
                ] if self.conflict(opt) else []
            rows.append(row)
        return {"rows": rows, "revision": self.revision}

    def allow_delete(self, oid: int) -> None:
        opt = self.by_id[oid]
        if opt.merged_into or self.usage[oid] or any(
            r.kind == opt.kind and r.merged_into == opt.value for r in self.by_id.values()
        ):
            raise ValueError("已有产品或合并项关联，不能删除。可改为停用或合并。")


def _edited_text(value: object, previous: str = "") -> str:
    if value == previous:
        return previous
    text = " ".join(clean_label(value).split())
    if len(text) > 256:
        raise ValueError("单个名称或状态不能超过 256 个字符。")
    return text


def _new_option(kind: str, en: str, zh: str, rank: int) -> Option:
    if kind not in PRODUCT_OPTION_KINDS:
        raise ValueError("基础信息类别无效。")
    if kind == "product_status" and not zh:
        raise ValueError("请填写中文状态。")
    value = stable_key(kind, zh if kind == "product_status" else en)
    if kind == "brand" and value != en.upper():
        raise ValueError(f"请使用规范的单个品牌名称「{value}」。")
    return Option(0, kind, value, en, zh, sort_order=rank, confirmed=bool(zh))


def add_bilingual_option(connection: sqlite3.Connection, snapshot: OptionSnapshot, kind: str, en: str, zh: str) -> int:
    existing = [r for r in snapshot.by_id.values() if r.kind == kind]
    rank = max((r.sort_order for r in existing), default=0)
    row = _new_option(kind, _edited_text(en), _edited_text(zh), rank + 1 if rank else 0)
    if (kind, row.value) in snapshot.labels.entries:
        raise ValueError("该选项已存在，请从列表选择或核对停用项。")
    validate_option_rows([row.portable()])
    check_distinct_labels([*existing, row], existing)
    return write_option(connection, row)


def _updated_option(snapshot: OptionSnapshot, opt: Option, data: dict, rank: int) -> Option:
    en, zh = _edited_text(data.get("en"), opt.en), _edited_text(data.get("zh"), opt.zh)
    if not zh and opt.zh and opt.kind == "product_status":
        raise ValueError("请保留中文状态。")
    confirm = data.get("confirm_translation") is True
    if snapshot.conflict(opt) and (zh != opt.zh or data.get("merged_into") is not None) and not confirm:
        raise ValueError(f"「{opt.en}」有不同的旧译名，请核对后再确认。")
    if confirm and not zh and not data.get("merged_into"):
        raise ValueError("统一前请填写中文译名。")
    target_id = data.get("merged_into")
    target = None
    if target_id is not None:
        if type(target_id) is not int or not (target := snapshot.by_id.get(target_id)) or target.kind != opt.kind:
            raise ValueError("请选择同一类别的合并目标。")
    return replace(
        opt, en=en, zh=zh, active=data["active"] and not target, sort_order=rank,
        confirmed=opt.confirmed or confirm or zh != opt.zh,
        merged_into=target.value if target else "",
    )


def save_category(
    connection: sqlite3.Connection, snapshot: OptionSnapshot, kind: str, rows: list[dict], deleted_ids: list[int],
) -> str:
    if kind not in PRODUCT_OPTION_KINDS or not isinstance(rows, list) or not isinstance(deleted_ids, list):
        raise ValueError("基础信息类别或行数据无效。")
    if any(type(i) is not int for i in deleted_ids) or len(set(deleted_ids)) != len(deleted_ids):
        raise ValueError("删除列表无效。")
    existing = [o for o in snapshot.by_id.values() if o.kind == kind]
    remaining = {r.id: r for r in existing if not r.merged_into}
    updated: list[Option] = []
    rank = 0
    for data in rows:
        if not isinstance(data, dict) or type(data.get("active")) is not bool or "id" not in data:
            raise ValueError("选项行无效。")
        oid = data["id"]
        if data.get("merged_into") is None:
            rank += 1
        if oid is None:
            row = _new_option(kind, _edited_text(data.get("en")), _edited_text(data.get("zh")), rank)
            if data.get("merged_into") is not None or (kind, row.value) in snapshot.labels.entries:
                raise ValueError("该选项已存在或新增项不能直接合并。")
            updated.append(replace(row, active=data["active"]))
        elif type(oid) is int and oid in remaining:
            updated.append(_updated_option(snapshot, remaining.pop(oid), data, rank))
        else:
            raise ValueError("选项已失效、重复或不属于当前类别。")
    if set(remaining) != set(deleted_ids):
        raise ValueError("未收到完整列表，请核对后再保存。")
    for oid in remaining:
        snapshot.allow_delete(oid)
    by_key = {o.value: o for o in updated}
    for row in updated:
        if row.merged_into:
            target = by_key.get(row.merged_into)
            if not target or not target.active or target.merged_into or not target.id:
                raise ValueError("请合并到已有的启用选项，不可循环或连续合并。")
            if snapshot.conflict(target) and not target.confirmed:
                raise ValueError("请先核对合并目标的中文译名。")
            if kind == "item" and not target.zh and (
                snapshot.by_id[row.id].zh or snapshot.names.get(row.id)
            ):
                raise ValueError("请先填写合并目标的中文译名，以免丢失原有译名。")
    for alias in existing:
        if alias.merged_into:
            target = by_key[alias.merged_into]
            updated.append(replace(alias, merged_into=target.merged_into or target.value))
    validate_option_rows([o.portable() for o in updated])
    check_distinct_labels(updated, existing)
    changes: list[dict] = []
    for oid, removed in remaining.items():
        connection.execute("DELETE FROM product_option_values WHERE id=?", (oid,))
        changes.append({"删除": removed.portable()})
    for row in updated:
        before = snapshot.by_id.get(row.id)
        if row != before:
            write_option(connection, row)
            changes.append({"原值": before.portable() if before else None, "新值": row.portable()})
    return json.dumps(changes, ensure_ascii=False, separators=(",", ":"))
