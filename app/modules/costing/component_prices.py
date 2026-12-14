"""Tie a component unit price to the child revision used at selection or refresh."""
from __future__ import annotations

from .component_usage import component_origin
from .cost_basis import component_group, manufacturing_fraction
from .domain import calculate_cost
from .values import CostingValidationError, read_amount


def refresh_basis(saved: dict, projected: dict, *, writing_child: bool) -> dict:
    if saved is projected:
        return {"version": saved["version"]}
    if writing_child:
        return {"version": saved["version"] + 1}
    # A single-sheet refresh prices its dependencies without revising them.
    # Retain only the price inputs that differ from the stored child revision.
    changes = {}
    for old, new in zip(saved["items"], projected["items"], strict=True):
        if any(old.get(k) != new.get(k) for k in ("unit_price", "unit_price_fraction")):
            changes[old["id"]] = {k: new[k] for k in ("unit_price", "unit_price_fraction") if k in new}
    return {"version": saved["version"], **({"projection": changes} if changes else {})}


def _projected_child(child: dict, changes: object) -> dict:
    if not isinstance(changes, dict) or not changes:
        raise CostingValidationError("子单的调价明细无效。")
    rows = []
    remaining = set(changes)
    for row in child["items"]:
        if row["id"] in remaining:
            remaining.remove(row["id"])
            price = changes[row["id"]]
            if (not isinstance(price, dict) or not isinstance(price.get("unit_price"), str)
                    or set(price) - {"unit_price", "unit_price_fraction"}
                    or not (row.get("mode") == "weight" or row.get("mode") == "unit" and row.get("cost_source"))):
                raise CostingValidationError("子单的调价明细无效。")
            row = dict(row)
            row.pop("unit_price_fraction", None)
            row.update(price)
        rows.append(row)
    if remaining:
        raise CostingValidationError("子单的调价明细不存在。")
    return calculate_cost({**child, "items": rows})


def component_lines(record):
    """Parked bindings also need the original child to be present when restored."""
    for line in record["items"]:
        source = line.get("cost_source")
        if source and source["kind"] == "component":
            yield line, source


def check_component_prices(parent: dict, history: dict, identities: set) -> None:
    first = parent["version"] == 1
    normalized = first and parent["source"] == "normalized"
    for line, source in component_lines(parent):
        key = source["id"]
        if (key, source["code"], source["origin"]) not in identities:
            raise CostingValidationError(f"型号 {parent['code']} 引用的子单编号、型号或类型与修订历史不符。")
        if not normalized and line["mode"] == "estimate" and line.get("unit_price") is None:
            continue
        proof = line["source_info"].get("component_price")
        if (not isinstance(proof, dict) or set(proof) - {"version", "projection"}
                or type(proof.get("version")) is not int or not 1 <= proof["version"] <= len(history[key])):
            raise CostingValidationError(f"型号 {parent['code']} 缺少有效的子单取价版本。")
        child = history[key][proof["version"] - 1]["after"]
        if (not component_group(child) or child["code"] != source["code"]
                or component_origin(child["kind"], key) != source["origin"]):
            raise CostingValidationError(f"型号 {parent['code']} 记录的子单取价版本与来源不符。")
        if normalized and (child["source"] != "normalized" or proof["version"] != 1 or line["mode"] != "unit"):
            raise CostingValidationError(f"型号 {parent['code']} 的首次整理记录须按件引用同批子单。")
        if "projection" in proof:
            if first and line["mode"] != "estimate":
                raise CostingValidationError("首次引用不能采用子单调价预览。")
            child = _projected_child(child, proof["projection"])
        if line.get("unit_price") is None or read_amount(line, "unit_price") != manufacturing_fraction(child):
            label = "首版制造成本" if normalized else "该版制造成本"
            raise CostingValidationError(f"型号 {parent['code']} 引用单价与子单 {child['code']} 的{label}不一致。")
