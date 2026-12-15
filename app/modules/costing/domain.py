from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from fractions import Fraction

from app.modules.exact_money import fraction, quantize

from .cost_basis import parse_source
from .estimate_inputs import park_inputs
from .pricing_completeness import pricing_blocked, purchased_weld_only
from .historical_categories import convert_to_bushing
from .line_categories import CATEGORY_ROLES, CATEGORY_SHORTCUTS, CategoryCatalog, apply_categories, compact, role_of
from .values import CostingConflict as CostingConflict
from .values import FIELD_LABELS, MAX_VALUE, CostingValidationError, decimal_text, number, read_amount, set_amount, text
from .weight_cost import prepare_scrap, scrap_unresolved
from .quote_roles import validate_line

MISSING_BODY_ISSUE = "请添加产品本体制造明细"
NEGATIVE_NET_ISSUE = "废料抵减额超过明细合计，请核对"
MAX_ITEMS = 500
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
MODE_INPUTS = {
    "estimate": ("amount",), "fixed": ("amount",), "adjustment": ("amount",), "unit": ("unit_price", "quantity"),
    "weight": ("unit_price", "quantity", "weight", "processing_fee"), "freight": ("unit_price", "weight"),
    "package": ("unit_price", "units_per_box", "strap_rate", "length", "width", "height"),
}
MODES = frozenset(MODE_INPUTS)
COST_KIND_LABELS = {"arm": "控制臂", "ball": "悬挂球头", "bushing": "衬套"}
DEFAULT_MATERIAL_ATTRIBUTE = "自制"
MATERIAL_ATTRIBUTES = (DEFAULT_MATERIAL_ATTRIBUTE, "外购", "委外加工")
NUMERIC_FIELDS = (
    "amount", "unit_price", "quantity", "units_per_box", "weight", "processing_fee",
    "length", "width", "height", "strap_rate",
)


class CostingNotFound(LookupError):
    def __init__(self, message: str = "成本单不存在。") -> None:
        super().__init__(message)
        self.message = message
        self.code = "costing.not_found"


def has_body(items: list[dict]) -> bool:
    return any(role_of(row) in {"weld", "assembly"} and row.get("mode") != "adjustment" for row in items)


def with_pricing(record: Mapping[str, object], *, eligible: bool = True) -> dict:
    """Derive sale prices for saved and projected records without changing their metadata."""
    if not isinstance(record, Mapping):
        raise CostingValidationError("成本单格式无效。")
    override = number(record.get("suggested_tax_price_override"), "suggested_tax_price_override")
    minimum = None
    raw_net = record.get("net_cost")
    if raw_net is not None and raw_net != "":
        try:
            # Calculated costs can contain more digits than manually entered values.
            net = read_amount(record, "net_cost")
        except (InvalidOperation, ValueError) as exc:
            raise CostingValidationError("抵减后成本格式无效。", "net_cost") from exc
        if abs(net) > 2_000_000_000_000:
            raise CostingValidationError("抵减后成本超出允许范围。", "net_cost")
        if eligible and net >= 0:
            minimum = quantize(net * Fraction(11, 8), 2, rounding=ROUND_CEILING)
    suggested = override if override is not None else minimum
    return {
        **record,
        "minimum_tax_price": decimal_text(minimum) if minimum is not None else None,
        "suggested_tax_price": decimal_text(suggested) if suggested is not None else None,
        "suggested_tax_price_override": decimal_text(override) if override is not None else None,
    }


def displayed_cost(record: Mapping[str, object]) -> dict:
    """Apply the current pricing rule to both full sheets and compact list projections."""
    items = record.get("items")
    body = has_body(items) if isinstance(items, list) else record.get("_has_body") is True
    result = with_pricing(record, eligible=body)
    result.pop("_has_body", None)
    if result.pop("approved_cost", None) is not None:
        raise CostingConflict("请先完成成本明细升级。")
    result.pop("intake", None)
    result.pop("_incomplete", None)
    if pricing_blocked(record):
        result.update(status="draft", minimum_tax_price=None, suggested_tax_price=None)
        return result
    if not body:
        result["status"] = "draft"
        if result.get("items") and MISSING_BODY_ISSUE not in result["issues"]:
            result["issues"] = [*result["issues"], MISSING_BODY_ISSUE]
    return result


def source_snapshot(value: object, *, header: bool = False) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CostingValidationError("来源资料格式无效。", "source_info")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        # Per-line metadata stays bounded. Shared projections are budgeted once
        # as part of the complete revision at the persistence/transfer boundary.
        if len(encoded) > 128_000 and not (header and set(value) == {"projections"}):
            raise CostingValidationError("来源资料过大。", "source_info")
        return json.loads(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, CostingValidationError):
            raise
        raise CostingValidationError("来源资料格式无效。", "source_info") from exc


def reference_snapshot(value: object) -> dict:
    """Carton and rate references have a separate bounded byte budget."""
    if not isinstance(value, dict):
        raise CostingValidationError("参考资料格式无效。", "references")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_REFERENCE_BYTES:
            raise CostingValidationError("参考资料超过 8 MiB，请减少无关内容后导入。", "references")
        return json.loads(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, CostingValidationError):
            raise
        raise CostingValidationError("参考资料格式无效。", "references") from exc


def _total(row: dict, values: dict[str, Decimal | None], issues: list[str]) -> Fraction | None:
    mode = row["mode"]

    def need(key: str) -> Fraction:
        value = values[key]
        if value is None:
            label = "每箱装几只" if key == "units_per_box" else FIELD_LABELS[key]
            issues.append(f"请填写{label}")
            return Fraction()
        if key == "weight" and row.get("weight_source"):
            return read_amount(row["weight_source"], "gross_weight", ratio_key="gross_fraction")
        if key == "unit_price" and "unit_price_fraction" in row:
            return read_amount(row, "unit_price")
        return fraction(value)

    if mode in {"fixed", "adjustment", "estimate"}:
        result = need("amount")
    elif mode == "unit":
        result = need("unit_price") * need("quantity")
    elif mode == "weight":
        quantity = need("quantity") if values["quantity"] is not None else Fraction(1)
        result = (need("unit_price") * need("weight") + fraction(values["processing_fee"] or 0)) * quantity
    elif mode == "freight":
        result = need("unit_price") * need("weight")
    else:
        price, quantity, strap = need("unit_price"), need("units_per_box"), need("strap_rate")
        strap_length = Fraction()
        if strap:
            length, width, height = need("length"), need("width"), need("height")
            strap_length = (length + height) * 4 + (width + height) * 4 + (length + width) * 2
        if values["units_per_box"] is not None and quantity <= 0:
            raise CostingValidationError("每箱装几只必须大于 0。", "units_per_box")
        carton = price + strap_length * strap / 100
        result = carton / quantity if quantity else Fraction()
    if issues:
        return None
    if abs(result) > MAX_VALUE:
        raise CostingValidationError("计算金额超出允许范围。", "items")
    return result


def _item_inputs(raw: object, index: int, previous_items: dict) -> tuple[dict, dict[str, Decimal | None]]:
    if not isinstance(raw, Mapping):
        raise CostingValidationError("成本明细必须是对象。", f"items.{index}")
    row: dict = {
        field: text(raw.get(field), f"items.{index}.{field}", 2000 if field in {"remark", "review_note"} else 240)
        for field in ("id", "category", "name", "spec", "supplier", "remark", "review_note")
    }
    if {"quote_role", "part_code", "pair_kind", "peer_item_id", "estimate_link"} & raw.keys():
        raise CostingValidationError("请使用单一类别和编码，规格单独填写。", f"items.{index}")
    # Internal recalculations and validated sync snapshots carry both fields.
    # HTTP selections are validated separately. Only the service can assign a pricing group.
    if "category_id" in raw or "category_group" in raw:
        identity = text(raw.get("category_id"), "category_id")
        group = text(raw.get("category_group"), "category_group")
        label = compact(row["category"])
        if (len(identity) != 32 or any(c not in "0123456789abcdef" for c in identity) or group not in CATEGORY_ROLES
                or not label or len(row["category"]) > 40 or not row["category"].isprintable()
                or label in CATEGORY_ROLES or label in CATEGORY_SHORTCUTS):
            raise CostingValidationError("成本明细的类别或报价归属无效。", f"items.{index}.category")
        row.update(category_id=identity, category_group=group)
    if "product_code" in raw:
        row["product_code"] = text(raw["product_code"], f"items.{index}.product_code")
    if "material_attribute" in raw:
        field = f"items.{index}.material_attribute"
        attribute = text(raw["material_attribute"], field)
        if attribute and attribute not in MATERIAL_ATTRIBUTES:
            raise CostingValidationError(f"物料属性可留空或选择{'、'.join(MATERIAL_ATTRIBUTES)}。", field)
        row["material_attribute"] = attribute
    mode = text(raw.get("mode", "fixed"), "mode")
    if mode not in MODES:
        raise CostingValidationError("不支持的计价方式。", f"items.{index}.mode")
    row["mode"] = mode
    prior = previous_items.get(row["id"])
    source = parse_source(raw.get("cost_source", (prior or {}).get("cost_source")))
    if source:
        if mode not in ("unit", "estimate") or row.get("product_code", (prior or {}).get("product_code")) != source["code"]:
            raise CostingValidationError("请核对价格来源、编码及计价方式，或先解除引用。", "cost_source")
        row["cost_source"] = source
    if mode == "estimate":
        parked = raw.get("estimate_mode")
        if "estimate_mode" not in raw and prior:
            previous_mode = text(prior.get("mode", "fixed"), "mode")
            parked = prior.get("estimate_mode") if previous_mode == "estimate" else previous_mode
            if source:
                parked = "unit"
        if parked is not None or "estimate_mode" in raw:
            if (not isinstance(parked, str) or parked not in MODES or parked == "estimate"
                    or (source and parked != "unit")):
                raise CostingValidationError("暂估明细的原计价方式无效。", f"items.{index}.estimate_mode")
            row["estimate_mode"] = parked
        park_inputs(row, raw, prior)
    if prior is not None:
        for field in ("spec", "supplier", "material_attribute", "product_code", "review_note"):
            if field not in raw and field in prior:
                row[field] = prior[field]
    values = {
        field: number(raw.get(field), f"items.{index}.{field}", allow_negative=mode == "adjustment" and field == "amount")
        for field in NUMERIC_FIELDS
    }
    if "unit_price_fraction" in raw:
        if not isinstance(raw["unit_price_fraction"], str):
            raise CostingValidationError("来源单价的精确分数无效。", "unit_price")
        exact = read_amount(raw, "unit_price")
        if (not source or source["kind"] not in ("component", "tube") or not 0 <= exact <= MAX_VALUE
                or exact == values["unit_price"] or quantize(exact, 18) != values["unit_price"]):
            raise CostingValidationError("来源单价与精确分数不符。", "unit_price")
        row["unit_price_fraction"] = raw["unit_price_fraction"]
    base_mode = row.get("estimate_mode") if mode == "estimate" else mode
    if base_mode == "package" and values["quantity"] is not None:
        raise CostingValidationError("装箱数与每件用量不能混用。", "units_per_box")
    if "auto_grade_price" in raw and type(raw["auto_grade_price"]) is not bool:
        raise CostingValidationError("材料自动单价标记无效。", "auto_grade_price")
    if raw.get("auto_grade_price") and mode in ("weight", "estimate") and not source and values["unit_price"] is not None:
        row["auto_grade_price"] = True
    row["source_info"] = source_snapshot(raw.get("source_info"))
    return row, values


def _review_notes(item: dict) -> list[str]:
    notes = [] if item.get("name") else ["请填写成本项名称"]
    if not item["category"]:
        notes.append("请选择有效的成本类别")
    if item.get("review_note"):
        notes.append(item["review_note"])
    return notes


def calculate_cost(data: Mapping[str, object], *, previous: dict | None = None,
                   catalog: CategoryCatalog | None = None, preview: bool = False,
                   resolve_sources: Callable[[dict], None] | None = None) -> dict:
    """Calculate the whole sheet from normalized inputs and the saved source snapshots."""
    if not isinstance(data, Mapping):
        raise CostingValidationError("成本单格式无效。")
    if data.get("approved_cost") is not None:
        raise CostingValidationError("成本只按明细计算，请移除整单核定字段。", "approved_cost")
    result: dict = {
        field: text(data.get(field), field, 4000 if field == "remark" else 240)
        for field in ("code", "name", "brand", "models", "remark")
    }
    result["code"] = text(result["code"].upper(), "code")
    if not result["code"] or any(char.isspace() for char in result["code"]):
        raise CostingValidationError("请填写完整型号，型号中不能含空格。", "code")
    kind = text(data.get("kind", "arm"), "kind")
    if kind not in COST_KIND_LABELS:
        raise CostingValidationError(f"产品类型只支持{'或'.join(COST_KIND_LABELS.values())}。", "kind")
    result.update(kind=kind, source_info=source_snapshot(data.get("source_info"), header=True))
    raw_items = data.get("items", [])
    if not isinstance(raw_items, list) or len(raw_items) > MAX_ITEMS:
        raise CostingValidationError(f"每张成本单最多允许 {MAX_ITEMS} 项明细。", "items")
    previous_items = {row["id"]: row for row in previous["items"]} if previous else {}
    row_inputs = [_item_inputs(raw, index, previous_items) for index, raw in enumerate(raw_items)]
    if catalog is not None:
        # Evaluate scrap against the selected group, never a display name such as 冲压材料费.
        # Snapshots and internal recalculations already contain stable category identities.
        lines = [row for row, _ in row_inputs]
        supplied = raw_items if not previous or raw_items is not previous["items"] else None
        if supplied is not None:
            apply_categories(lines, supplied, previous, catalog=catalog, preview=preview)
        if previous:
            convert_to_bushing(previous, {"kind": kind, "items": lines}, catalog, raw_items=supplied)
    for index, (row, _) in enumerate(row_inputs, 1):
        kept_blank = row["id"] in previous_items and not previous_items[row["id"]]["category"]
        if row["category"] or not (preview or kept_blank):
            validate_line(row, index=index)
    scrap_header, scrap_amounts = prepare_scrap(data, previous, raw_items, row_inputs, previous_items)
    result.update(scrap_header)
    credit, theoretical = scrap_amounts["scrap_credit"], scrap_amounts["theoretical_scrap"]
    items = [row for row, _ in row_inputs]
    for row, values in row_inputs:
        row.update({key: decimal_text(value) if value is not None else None for key, value in values.items()})
    if resolve_sources:
        # Only the transaction that owns the catalogue may attach exact unit prices.
        result["items"] = items
        resolve_sources(result)
    subtotal = Fraction()
    for row, values in row_inputs:
        row_issues: list[str] = []
        line_total = _total(row, values, row_issues)
        if line_total is not None:
            subtotal += line_total
        set_amount(row, "line_total", line_total)
        row["issues"] = row_issues + _review_notes(row)
        if scrap_unresolved(row, result["scrap_credit_override"]):
            row["issues"].append(row["scrap_issue"])
    issues = [f"第 {index + 1} 项：{issue}" for index, row in enumerate(items) for issue in row["issues"]]
    if not items:
        issues.append("请添加成本明细")
    if abs(subtotal) > MAX_VALUE:
        raise CostingValidationError("成本合计超出允许范围。", "items")
    calculated = subtotal if items and all(row["line_total"] is not None for row in items) else None
    if data.get("credit_required") and not purchased_weld_only(items):
        result["credit_required"] = True
    manual = result["scrap_credit_override"]
    if manual is None and result.get("credit_required"):
        issues.append("请填写实际废料抵减额，无抵减时填 0")
    unresolved = any(scrap_unresolved(row, manual) for row in items)
    if unresolved or (manual is None and result.get("credit_required")):
        result["scrap_complete"] = False
        if manual is None:
            credit = None
    net = calculated - credit if calculated is not None and credit is not None and not unresolved else None
    if net is not None and net < 0:
        issues.append(NEGATIVE_NET_ISSUE)
    result.update(
        items=items, issues=issues, status="draft" if issues else "ready",
        theoretical_scrap=decimal_text(theoretical) if theoretical is not None else None,
        known_subtotal=decimal_text(subtotal),
        calculated_cost=decimal_text(calculated) if calculated is not None else None,
        effective_cost=decimal_text(calculated) if calculated is not None else None,
        suggested_tax_price_override=data.get("suggested_tax_price_override"),
    )
    set_amount(result, "scrap_credit", credit)
    set_amount(result, "net_cost", net)
    return displayed_cost(result)
