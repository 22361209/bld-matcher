"""Compare the bilingual option list as one unit so merges never lose their targets."""
from __future__ import annotations

import sqlite3

from app.modules.products.option_labels import load_option_labels
from app.modules.products.option_transfer import apply_option_rows, export_option_rows, validate_option_merge
from app.modules.products.option_values import normalized_option_values

from ._authorization import SyncAccess
from ._schema import DATASETS


_KINDS = {"brand": "品牌", "item": "产品名称", "product_status": "产品状态"}
_PRODUCT_FIELDS = {"brand": "series", "item": "item", "product_status": "product_status"}


def _missing_references(products: list[dict], keys: set[tuple[str, str]]) -> dict[str, str]:
    missing = {}
    for row in products:
        absent = [
            f"{_KINDS[kind]}「{value}」"
            for kind, field in _PRODUCT_FIELDS.items()
            for value in normalized_option_values(kind, row.get(field))
            if (kind, value) not in keys
        ]
        if absent:
            missing[str(row["bld_no"])] = "、".join(absent)
    return missing


def check_package_references(products: list[dict], options: list[dict]) -> None:
    missing = _missing_references(products, {(o["kind"], o["value"]) for o in options})
    if missing:
        code, labels = next(iter(missing.items()))
        raise ValueError(f"数据包缺少产品 {code} 引用的{labels}，请在发送端核对后重新导出。")


def missing_local_options(connection: sqlite3.Connection, products: list[dict]) -> dict[str, str]:
    return _missing_references(products, set(load_option_labels(connection).entries))


def _describe(row: dict | None) -> str:
    if not row:
        return "未登记"
    labels = [row["en"] or "英文待补", row["zh"] or "中文待补"]
    labels.append("启用" if row["active"] else "停用")
    labels.append(f"第 {row['sort_order']} 位" if row["sort_order"] else "默认顺序")
    if row["merged_into"]:
        labels.append(f"合并至 {row['merged_into']}")
    if row["confirmed"]:
        labels.append("已确认")
    return " / ".join(labels)


def _plan(connection: sqlite3.Connection, rows: list[dict]) -> tuple[str, list[dict], str]:
    local = {(row["kind"], row["value"]): row for row in export_option_rows(connection)}
    fields: list[dict] = []
    conflict = False
    for row in rows:
        key = row["kind"], row["value"]
        original = local.get(key)
        if row != original:
            fields.append({
                "label": f"{_KINDS[key[0]]} · {key[1]}",
                "before": _describe(original), "after": _describe(row), "changed": True,
            })
            conflict |= original is not None
    if not fields:
        return "unchanged", [], ""
    # A label on an incoming key may already belong to a different local key.
    # The extra local keys are never removed to make a merge fit.
    try:
        validate_option_merge(connection, rows)
    except ValueError as exc:
        return "conflict", fields, f"请先核对两端的产品基础信息。{exc}"
    return ("conflict" if conflict else "new"), fields, ""


def _counts(status: str) -> dict[str, int]:
    return {key: int(status == key) for key in ("new", "updated", "conflict", "unchanged", "ignored_inactive")}


def preview_options(
    connection: sqlite3.Connection, rows: list[dict], access: SyncAccess | None,
    products: list[dict], product_summary: dict,
) -> dict:
    status, fields, problem = _plan(connection, rows)
    denied = access.row_denial("product_options", new=status == "new", identity_changed=False) if access else ""
    label = f"产品基础信息整套（{len(rows)} 项，其中 {len(fields)} 项有差异）"
    conflicts = []
    required = ""
    blocked = ""
    if status == "conflict":
        missing = missing_local_options(connection, products)
        mandatory = [r["key"] for r in product_summary["rows"] if r["status"] in ("new", "updated") and r["key"] in missing]
        if mandatory:
            first = mandatory[0]
            required = f"本机缺少产品 {first} 引用的{missing[first]}。本次有 {len(mandatory)} 个产品需同时采用包内基础信息。"
            if problem:
                blocked = problem
        # A product conflict is optional. Keep it local when its required
        # dictionary cannot be adopted, without blocking unrelated products.
        for product in product_summary["conflicts"]:
            if absent := missing.get(product["key"]):
                message = f"本机缺少{absent}。"
                if denied or problem:
                    product.update(selectable=False, reason=message + "无法采用包内基础信息，保留本机产品。")
                else:
                    product["option_requirement"] = message + "采用此产品时，请同时勾选包内整套基础信息。"
        if denied and not problem:
            action = "整包暂不能导入" if required else "保留本机基础信息"
            problem = f"缺少「{denied}」权限，{action}。"
        conflicts.append({
            "label": label, "key": "all", "fields": fields, "all_fields": fields,
            "selectable": not problem, "reason": problem,
        })
    return {
        "label": DATASETS["product_options"][2], "counts": _counts(status),
        "denied_required": denied if status == "new" or required else "",
        "required_for_products": required, "blocked": blocked,
        "rows": [{"label": label, "key": "all", "status": status}] if fields else [],
        "conflicts": conflicts, "option_changes": fields,
    }


def apply_options(
    connection: sqlite3.Connection, rows: list[dict], selected: set[str], access: SyncAccess | None,
) -> dict[str, int]:
    status, _fields, problem = _plan(connection, rows)
    if selected:
        if selected != {"all"} or status != "conflict" or problem:
            raise ValueError(problem or "产品基础信息的导入选择无效，请重新预览。")
        status = "updated"
    if status in ("new", "updated"):
        if access is not None:
            access.require("manage_product_options")
        apply_option_rows(connection, rows)
    return _counts(status)
