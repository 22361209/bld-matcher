"""Plan the same field-level updates for preview and for a locked application."""
from __future__ import annotations

import hashlib
import json

from .domain import calculate_cost
from .historical_categories import suggested_line_category
from .line_categories import group_of
from .line_identity import inspect_line_identity
from .material_attributes import suggested_material_attribute
from .ports import CostingRepository


def _identity(item: dict) -> dict:
    return {key: item.get(key, "") for key in ("category", "name", "product_code", "material_attribute")}


def plan_line_codes(repository: CostingRepository) -> tuple[dict, list[tuple[dict, dict]]]:
    catalog = repository.category_catalog()
    updates: list[tuple[dict, dict]] = []
    samples: list[dict] = []
    reviews: list[dict] = []
    attributes = {"外购": 0, "自制": 0, "委外加工": 0}
    categories: dict[tuple[str, str], dict] = {}
    changed_items = cartons = codes = 0
    digest = hashlib.sha256()
    for record in repository.list(q="", kind="", status="", sort="code", limit=-1, offset=0):
        items = list(record["items"])
        changes: list = []
        resolved = set()
        for index, item in enumerate(items, start=1):
            category = catalog.display_name(item)
            suggested = suggested_line_category(item, catalog=catalog, kind=record["kind"])
            group = categories.setdefault((category, suggested), {
                "category": category, "suggested": suggested, "count": 0,
                "code": record["code"], "record_id": record["id"], "index": index,
            })
            group["count"] += 1
            patch, reason = inspect_line_identity(item)
            if record.get("pair") and (patch or "material_attribute" not in item):
                reason = "此项属于已配对型号，请在成本详情核对并保存"
                reviews.append({"code": record["code"], "record_id": record["id"], "index": index,
                                **_identity(item), "reason": reason})
                continue
            if reason:
                reviews.append({"code": record["code"], "record_id": record["id"], "index": index,
                                **_identity(item), "reason": reason})
            if not patch and "material_attribute" in item:
                continue
            revised = {**item, **patch}
            if patch:
                if revised["name"] == "纸箱" and group_of(revised) == "外包装":
                    cartons += 1
                else:
                    codes += 1
            if "material_attribute" not in item:
                attribute = suggested_material_attribute(revised)
                attributes[attribute] += 1
                patch["material_attribute"] = revised["material_attribute"] = attribute
            if not item.get("name") and revised["name"] and "请填写成本项名称" in item.get("issues", []):
                revised["issues"] = [issue for issue in item["issues"] if issue != "请填写成本项名称"]
                resolved.add(f"第 {index} 项：请填写成本项名称")
            items[index - 1] = revised
            changes.append([item["id"], patch])
            changed_items += 1
            if len(samples) < 30:
                samples.append({"code": record["code"], "index": index,
                                "before": _identity(item), "after": _identity(revised)})
        if changes:
            after = {**record, "items": items}
            if resolved:
                after["issues"] = [issue for issue in record["issues"] if issue not in resolved]
                after["status"] = "draft" if after["issues"] else "ready"
            if record.get("scrap_mode") == "auto":
                after.update(calculate_cost(after, previous=record))
            updates.append((record, after))
            fingerprint = [record["id"], record["version"], changes]
            digest.update(json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    result = {"records": len(updates), "items": changed_items, "cartons": cartons, "codes": codes, "attributes": attributes,
              "categories": sorted(categories.values(), key=lambda row: (row["category"], -row["count"])),
              "samples": samples, "reviews": reviews, "digest": digest.hexdigest()}
    return result, updates
