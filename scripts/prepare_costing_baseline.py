"""Compile an explicitly reviewed first revision offline. No DB, old-format reader or upload."""
from __future__ import annotations

import argparse
from decimal import Decimal
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from app.modules.costing.component_usage import component_origin, record_component_uses
from app.modules.costing.cost_basis import component_group, manufacturing_cost, manufacturing_fraction
from app.modules.costing.domain import DEFAULT_MATERIAL_ATTRIBUTE, NUMERIC_FIELDS, CostingValidationError, calculate_cost, text
from app.modules.costing.transfer_codec import transfer_chunks
from app.modules.costing.transfer_repository import LEDGER_VERSION
from app.modules.costing.transfer_service import _validated_snapshot, snapshot_digest
from app.modules.costing.values import number
from app.modules.exact_money import quantize

HEADER = {"code", "kind", "name", "brand", "models", "remark", "approved_cost", "suggested_tax_price_override",
          "scrap_unit_price", "scrap_credit_override", "items", "expected_net", "expected_manufacturing"}
LINE = {"category", "category_id", "category_group", "name", "spec", "product_code", "supplier", "material_attribute",
        "remark", "mode", "estimate_mode", "estimate_amount", "review_note", "component", "confirm_component_use",
        "cost_source", "grade_source", "auto_grade_price", "weight_source", "estimate_weight", "scrap_expected",
        "estimate_scrap_expected", "unit_price_fraction", *NUMERIC_FIELDS}


def _fields(row, allowed):
    if not isinstance(row, dict) or set(row) - allowed:
        raise CostingValidationError("整理清单格式或字段无效，请核对编码、类别、计价依据和对应关系。")


def _line(raw, resolved):
    line = {"material_attribute": DEFAULT_MATERIAL_ATTRIBUTE, **raw}
    source = line.get("cost_source")
    if "unit_price_fraction" in line and (not isinstance(source, dict) or source.get("kind") != "tube"):
        raise CostingValidationError("只有直接引用的管件可填写精确件价，组件价格由子单复算。")
    if line.pop("component", False):
        if "cost_source" in line or "unit_price" in line or line.get("mode") != "unit":
            raise CostingValidationError("引用子单请明确按件计价，不能另填来源或单价。")
        child = resolved[line["product_code"]]
        if not component_group(child):
            raise CostingValidationError("只允许引用球头或衬套的制造成本。")
        line.update(unit_price=manufacturing_cost(child), source_info={"component_price": {"version": 1}}, cost_source={
            "kind": "component", "id": child["id"], "code": child["code"], "supplier_id": "",
            "origin": component_origin(child["kind"], child["id"]),
        })
        exact = manufacturing_fraction(child)
        if exact is not None and Fraction(line["unit_price"]) != exact:
            line["unit_price_fraction"] = str(exact)
    elif "cost_source" in line:
        src = line["cost_source"]
        if not isinstance(src, dict) or src.get("kind") not in ("part", "tube"):
            raise CostingValidationError("请明确标记自制子单，外购件或管件须有核实过的来源。")
    return line


def _matches(actual, expected):
    # The reconciliation file accepts at most 18 decimals. Keep recurring
    # carton fractions at full ledger precision for the actual sale price.
    return actual is not None and quantize(Fraction(actual), 18) == number(expected, "核对金额")


def build_baseline(document: dict) -> dict:
    _fields(document, {"batch", "actor", "date", "sheets", "references"})
    batch, actor = (text(document.get(k), k) for k in ("batch", "actor"))
    sheets, date = document.get("sheets"), document.get("date")
    if not batch or not actor or not isinstance(sheets, list) or not sheets:
        raise CostingValidationError("请提供确认批次、核对人、含时区时间和成本单。")
    inputs, deps = {}, {}
    for sheet in sheets:
        _fields(sheet, HEADER)
        code = text(sheet.get("code"), "code").upper()
        if code in inputs or not sheet.get("kind") or not isinstance(sheet.get("items"), list):
            raise CostingValidationError("型号重复或缺少产品类型、明细。")
        inputs[code], deps[code] = sheet, set()
        for row in sheet["items"]:
            _fields(row, LINE)
            if type(row.get("component", False)) is not bool:
                raise CostingValidationError("自制子单引用标记必须为布尔值。")
            if row.get("component"):
                deps[code].add(text(row.get("product_code"), "product_code"))
    try:
        # Different process hash seeds must not change the first revision numbers.
        order = tuple(TopologicalSorter({code: sorted(children) for code, children in deps.items()}).static_order())
    except CycleError as exc:
        raise CostingValidationError("整理清单存在循环引用。") from exc
    resolved, revisions = {}, []
    for code in order:
        if code not in inputs:
            raise CostingValidationError(f"整理清单缺少引用的子单 {code}。")
        sheet = inputs[code]
        rows = [_line(row, resolved) for row in sheet["items"]]
        record = calculate_cost({**sheet, "items": rows})
        record_component_uses(record, [{**r, "category_key": r.get("category_id", r["category"])} for r in rows])
        cost = manufacturing_fraction(record)
        if (record["status"] != "ready" or cost is None or record["net_cost"] is None
                or not _matches(record.get("net_cost_fraction") or record["net_cost"], sheet.get("expected_net"))
                or not _matches(cost, sheet.get("expected_manufacturing"))):
            raise CostingValidationError(f"{code} 有待核项或成本、制造成本复算不一致。")
        key = uuid5(NAMESPACE_URL, json.dumps(["cost-baseline", batch, code]))
        record.update(id=key.hex, version=1, source="normalized", created_at=date, updated_at=date,
                      created_by=actor, updated_by=actor)
        for index, row in enumerate(record["items"], 1):
            row["id"] = uuid5(key, str(index)).hex
        resolved[code] = record
        revisions.append(dict(id=len(revisions) + 1, record_id=key.hex, version=1, action="import",
                              actor=actor, created_at=date, before=None, after=record))
    content = dict(format_version=LEDGER_VERSION, records=list(resolved.values()),
                   revisions=revisions, references=document.get("references"))
    return _validated_snapshot({**content, "digest": snapshot_digest(content)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reviewed", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    # Do not round a monetary literal and its independent check through the same float.
    document = json.loads(args.reviewed.read_text(encoding="utf-8"), parse_float=Decimal)
    if isinstance(document, dict) and "references" in document:
        # Reference options are transmitted as plain JSON. Decimal prices there
        # use text, while codes in the input sheets must still be actual strings.
        document["references"] = json.loads(json.dumps(document["references"], default=str))
    snapshot = build_baseline(document)
    with args.output.open("xb") as output:
        output.writelines(transfer_chunks(snapshot))
    print(len(snapshot["records"]), snapshot["digest"])


if __name__ == "__main__":
    main()
