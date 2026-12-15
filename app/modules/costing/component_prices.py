"""Reproduce each component price from its selected child revision, including detail refreshes."""
from __future__ import annotations

import hashlib

from .component_usage import component_origin
from .cost_basis import component_group, manufacturing_fraction
from .domain import calculate_cost, source_snapshot
from .transfer_codec import encoded
from .values import CostingValidationError, read_amount


def projection_id(changes: dict) -> str:
    return hashlib.sha256(encoded(changes)).hexdigest()


def refresh_basis(saved: dict, projected: dict, *, writing_child: bool, projections: dict) -> dict:
    if saved is projected:
        return {"version": saved["version"]}
    if writing_child:
        return {"version": saved["version"] + 1}
    # A detail refresh prices its dependencies without revising them. Store the
    # changed inputs once per revision even if 500 lines reference the same child.
    changes = {}
    for old, new in zip(saved["items"], projected["items"], strict=True):
        if any(old.get(k) != new.get(k) for k in ("unit_price", "unit_price_fraction")):
            price = {k: new[k] for k in ("unit_price", "unit_price_fraction") if k in new}
            if (new.get("cost_source") or {}).get("kind") == "component":
                price["component_price"] = new["source_info"]["component_price"]
            changes[old["id"]] = price
    proof = {"version": saved["version"]}
    # A parent-only refresh must be reproducible from the unchanged child and
    # the very same delta that the ledger will export. Check before saving it.
    replay = _projected_child(saved, changes, []) if changes else saved
    if manufacturing_fraction(replay) != manufacturing_fraction(projected):
        raise CostingValidationError("子单调价依据无法复算制造成本，请先更新子单。")
    if changes:
        token = projection_id(changes)
        projections[token] = changes
        proof["projection"] = token
    return proof


def retain_projections(sheet: dict, additions: dict | None = None) -> None:
    """Only keep evidence still reachable from this sheet, including parked prices."""
    available = {**sheet["source_info"].get("projections", {}), **(additions or {})}
    if not available:
        sheet["source_info"] = {}
        return
    pending = [row["source_info"].get("component_price", {}) for row in sheet["items"]]
    kept = {}
    while pending:
        token = pending.pop().get("projection")
        if token is None or token in kept:
            continue
        if token not in available:
            raise CostingValidationError("缺少子单调价依据，请重新核对。")
        changes = kept[token] = available[token]
        pending.extend(p["component_price"] for p in changes.values() if "component_price" in p)
    sheet["source_info"] = source_snapshot({"projections": kept}, header=True) if kept else {}


def _projected_child(child: dict, changes: dict, pending: list) -> dict:
    rows = []
    remaining = set(changes)
    for row in child["items"]:
        if row["id"] in remaining:
            remaining.remove(row["id"])
            price = changes[row["id"]]
            source = row.get("cost_source") or {}
            if (not isinstance(price, dict) or not isinstance(price.get("unit_price"), str)
                    or set(price) - {"unit_price", "unit_price_fraction", "component_price"}
                    or not (row.get("mode") == "weight" or row.get("mode") == "unit" and source)
                    or (source.get("kind") == "component") != ("component_price" in price)):
                raise CostingValidationError("子单的调价明细无效。")
            row = dict(row)
            row.pop("unit_price_fraction", None)
            row.update({k: v for k, v in price.items() if k != "component_price"})
            if "component_price" in price:
                pending.append((row, source, price["component_price"], False))
        rows.append(row)
    if remaining:
        raise CostingValidationError("子单的调价明细不存在。")
    # A historical child may have had a whole-sheet override. Component
    # prices have always used its manufacturing lines only.
    inputs = {**child, "items": rows}
    inputs.pop("approved_cost", None)
    result = calculate_cost(inputs, preview=True)
    # Unrelated rows may be incomplete. Every row claimed as repriced must
    # produce an amount, just as at the time of the refresh.
    if any(row["id"] in changes and row["line_total"] is None for row in result["items"]):
        raise CostingValidationError("子单的调价明细缺少单价、用量或重量。")
    return result


def component_lines(record):
    """Parked bindings also need the original child to be present when restored."""
    for line in record["items"]:
        source = line.get("cost_source")
        if source and source["kind"] == "component":
            yield line, source


def check_component_prices(parent: dict, history: dict, identities: set) -> set[tuple[str, int | None]]:
    """Collect the actual child revisions used by each price, including nested projections."""
    referenced: set[tuple[str, int | None]] = set()
    first = parent["version"] == 1
    normalized = first and parent["source"] in {"normalized", "migrated"}
    table = parent["source_info"].get("projections", {})
    if not isinstance(table, dict) or (not table and parent["source_info"]):
        raise CostingValidationError("子单调价依据格式无效。")
    # Check every changed dependency once, without expanding the full tree per line.
    checked, used = {}, set()
    pending = [(line, src, line["source_info"].get("component_price"), True)
               for line, src in component_lines(parent)]
    while pending:
        line, source, proof, direct = pending.pop()
        key = source["id"]
        if (key, source["code"], source["origin"]) not in identities:
            raise CostingValidationError(f"型号 {parent['code']} 引用的子单编号、型号或类型与修订历史不符。")
        if normalized and line["mode"] != "unit":
            raise CostingValidationError(f"型号 {parent['code']} 的首次整理记录须按件引用同批子单。")
        if not normalized and line["mode"] == "estimate" and line.get("unit_price") is None:
            # The identity is a note. No price was taken, and a future revision
            # of this child cannot invalidate the historical estimate.
            if proof is not None:
                raise CostingValidationError("未取单价的组件暂估不能携带取价依据。")
            referenced.add((key, None))
            continue
        if (not isinstance(proof, dict) or set(proof) - {"version", "projection"}
                or type(proof.get("version")) is not int or not 1 <= proof["version"] <= len(history[key])):
            raise CostingValidationError(f"型号 {parent['code']} 缺少有效的子单取价版本。")
        referenced.add((key, proof["version"]))
        token = proof.get("projection")
        if "projection" in proof and (not isinstance(token, str) or not token):
            raise CostingValidationError("子单的调价依据无效。")
        if token and first and direct and line["mode"] != "estimate":
            raise CostingValidationError("首次引用不能采用子单调价预览。")
        ref = (key, source["code"], source["origin"], proof["version"], token)
        if ref not in checked:
            child = history[key][proof["version"] - 1]["after"]
            if (not component_group(child) or child["code"] != source["code"]
                    or component_origin(child["kind"], key) != source["origin"]):
                raise CostingValidationError(f"型号 {parent['code']} 记录的子单取价版本与来源不符。")
            if normalized and (child["source"] != parent["source"] or proof["version"] != 1):
                raise CostingValidationError(f"型号 {parent['code']} 的首次整理记录须按件引用同批子单。")
            if token:
                changes = table.get(token)
                if not isinstance(changes, dict) or not changes or projection_id(changes) != token:
                    raise CostingValidationError("子单调价依据不完整或已变化。")
                used.add(token)
                child = _projected_child(child, changes, pending)
            checked[ref] = manufacturing_fraction(child)
        if line.get("unit_price") is None or read_amount(line, "unit_price") != checked[ref]:
            label = "首版制造成本" if normalized else "该版制造成本"
            raise CostingValidationError(f"型号 {parent['code']} 引用单价与子单 {source['code']} 的{label}不一致。")
    if used != set(table):
        raise CostingValidationError("包含未引用的子单调价依据。")
    return referenced
