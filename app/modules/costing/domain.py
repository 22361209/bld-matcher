from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
from fractions import Fraction

from .cost_basis import parse_source
from .estimate_inputs import park_inputs
from .historical_categories import convert_to_bushing
from .line_categories import CATEGORY_ROLES, CATEGORY_SHORTCUTS, CategoryCatalog, apply_categories, compact
from .values import CostingConflict as CostingConflict
from .values import FIELD_LABELS, MAX_VALUE, CostingValidationError, decimal_text, number, text
from .weight_cost import prepare_scrap
from .quote_roles import validate_line

MAX_ITEMS = 500
SCRAP_PRECISION = 100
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


def with_pricing(record: Mapping[str, object]) -> dict:
    """Derive sale prices for saved and projected records without changing their metadata."""
    if not isinstance(record, Mapping):
        raise CostingValidationError("成本单格式无效。")
    override = number(record.get("suggested_tax_price_override"), "suggested_tax_price_override")
    minimum = None
    raw_net = record.get("net_cost")
    if raw_net is not None and raw_net != "":
        try:
            # Calculated costs can contain more digits than manually entered values.
            net = Decimal(str(raw_net))
        except InvalidOperation as exc:
            raise CostingValidationError("抵减后成本格式无效。", "net_cost") from exc
        if not net.is_finite() or net.copy_abs() > MAX_VALUE * 2:
            raise CostingValidationError("抵减后成本超出允许范围。", "net_cost")
        if net >= 0:
            with localcontext() as context:
                # A recurring 1/11 boundary may still be rounded in the stored net cost.
                # Never use a tolerance at a terminating boundary.
                context.prec = 140
                cent = Decimal("0.01")
                price = net * Decimal("1.375")
                minimum = price.quantize(cent, rounding=ROUND_CEILING)
                lower = minimum - cent
                if price != minimum and (lower * 100) % 11:
                    precision = SCRAP_PRECISION
                    unit = Decimal(1).scaleb(net.adjusted() + 1 - precision)
                    if net * 11 - lower * 8 <= unit * 11:
                        minimum = lower
    suggested = override if override is not None else minimum
    return {
        **record,
        "minimum_tax_price": decimal_text(minimum) if minimum is not None else None,
        "suggested_tax_price": decimal_text(suggested) if suggested is not None else None,
        "suggested_tax_price_override": decimal_text(override) if override is not None else None,
    }


displayed_cost = with_pricing


def source_snapshot(value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CostingValidationError("来源资料格式无效。", "source_info")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded) > 128_000:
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


def _decimal(amount: Decimal | Fraction) -> Decimal:
    if isinstance(amount, Decimal):
        return amount
    return Decimal(amount.numerator) / Decimal(amount.denominator)


def _total(values: dict[str, Decimal | None], mode: str, issues: list[str]) -> Decimal | Fraction | None:
    def need(key: str) -> Decimal:
        value = values[key]
        if value is None:
            label = "每箱装几只" if key == "units_per_box" else FIELD_LABELS[key]
            issues.append(f"请填写{label}")
            return Decimal(0)
        return value

    if mode in {"fixed", "adjustment", "estimate"}:
        result = need("amount")
    elif mode == "unit":
        result = need("unit_price") * need("quantity")
    elif mode == "weight":
        quantity = values["quantity"] if values["quantity"] is not None else Decimal(1)
        result = (need("unit_price") * need("weight") + (values["processing_fee"] or Decimal(0))) * quantity
    elif mode == "freight":
        result = need("unit_price") * need("weight")
    else:
        price, quantity, strap = need("unit_price"), need("units_per_box"), need("strap_rate")
        strap_length = Decimal(0)
        if strap:
            length, width, height = need("length"), need("width"), need("height")
            strap_length = (length + height) * 4 + (width + height) * 4 + (length + width) * 2
        if values["units_per_box"] is not None and quantity <= 0:
            raise CostingValidationError("每箱装几只必须大于 0。", "units_per_box")
        carton = price + strap_length * strap / 100
        result = Fraction(carton) / Fraction(quantity) if quantity else Decimal(0)
    if issues:
        return None
    if abs(result) > MAX_VALUE:
        raise CostingValidationError("计算金额超出允许范围。", "items")
    return result


def _subtotal(amounts: list[Decimal | Fraction]) -> Decimal:
    # Keep per-carton divisions exact until all contributions have been combined.
    if any(isinstance(amount, Fraction) for amount in amounts):
        return _decimal(sum((Fraction(amount) for amount in amounts), Fraction(0)))
    return sum(map(_decimal, amounts), Decimal(0))


def scope_subtotal(items: Iterable[dict]) -> Decimal:
    """Restore unrounded shares only for saved rows that match the current formula."""
    amounts: list[Decimal | Fraction] = []
    with localcontext() as context:
        context.prec = SCRAP_PRECISION
        for item in items:
            saved = Decimal(item["line_total"])
            if item.get("mode") == "package":
                values = {key: number(item.get(key), key) for key in MODE_INPUTS["package"]}
                share = _total(values, "package", [])
                if share is not None and _decimal(share) == saved:
                    amounts.append(share)
                    continue
            amounts.append(saved)
    return _subtotal(amounts)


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
        for field in ("spec", "supplier", "material_attribute", "product_code"):
            if field not in raw and field in prior:
                row[field] = prior[field]
    values = {
        field: number(raw.get(field), f"items.{index}.{field}", allow_negative=mode == "adjustment" and field == "amount")
        for field in NUMERIC_FIELDS
    }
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
    if item.get("review_note"):
        notes.append(item["review_note"])
    return notes


def calculate_cost(data: Mapping[str, object], *, previous: dict | None = None,
                   catalog: CategoryCatalog | None = None, preview: bool = False) -> dict:
    """Calculate each scope from normalized inputs and the saved source snapshots."""
    if not isinstance(data, Mapping):
        raise CostingValidationError("成本单格式无效。")
    result: dict = {
        field: text(data.get(field), field, 4000 if field == "remark" else 240)
        for field in ("code", "name", "brand", "models", "remark")
    }
    result["code"] = result["code"].upper()
    if not result["code"] or any(char.isspace() for char in result["code"]):
        raise CostingValidationError("请填写完整型号，型号中不能含空格。", "code")
    kind = text(data.get("kind", "arm"), "kind")
    if kind not in COST_KIND_LABELS:
        raise CostingValidationError(f"产品类型只支持{'或'.join(COST_KIND_LABELS.values())}。", "kind")
    result.update(kind=kind, source_info=source_snapshot(data.get("source_info")))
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
        if row["category"] or not preview:
            validate_line(row, index=index)
    scrap_header, scrap_amounts = prepare_scrap(data, previous, raw_items, row_inputs, previous_items)
    result.update(scrap_header)
    summary = {key: number(data.get(key), key) for key in ("approved_cost", "suggested_tax_price_override")}
    summary.update(scrap_amounts)
    with localcontext() as context:
        context.prec = SCRAP_PRECISION
        items = []
        amounts: list[Decimal | Fraction] = []
        for row, values in row_inputs:
            row_issues: list[str] = []
            line_total = _total(values, row["mode"], row_issues)
            row.update({key: decimal_text(value) if value is not None else None for key, value in values.items()})
            if line_total is not None:
                amounts.append(line_total)
            row["line_total"] = decimal_text(_decimal(line_total)) if line_total is not None else None
            row["issues"] = row_issues + _review_notes(row)
            if row.get("scrap_issue"):
                row["issues"].append(row["scrap_issue"])
            items.append(row)
        issues = [f"第 {index + 1} 项：{issue}" for index, row in enumerate(items) for issue in row["issues"]]
        if not items:
            issues.append("请添加成本明细")
        subtotal = _subtotal(amounts)
        if abs(subtotal) > MAX_VALUE:
            raise CostingValidationError("成本合计超出允许范围。", "items")
        approved, credit, theoretical = summary["approved_cost"], summary["scrap_credit"], summary["theoretical_scrap"]
        calculated = subtotal if items and all(row["line_total"] is not None for row in items) else None
        effective = approved if approved is not None else calculated
        net = effective - (credit or Decimal(0)) if effective is not None else None
        if net is not None and net < 0:
            issues.append("废料抵减额超过采用成本，请核对")
        result.update(
            items=items, issues=issues, status="draft" if issues else "ready",
            approved_cost=decimal_text(approved) if approved is not None else None,
            scrap_credit=decimal_text(credit) if credit is not None else None,
            theoretical_scrap=decimal_text(theoretical) if theoretical is not None else None,
            known_subtotal=decimal_text(subtotal),
            calculated_cost=decimal_text(calculated) if calculated is not None else None,
            effective_cost=decimal_text(effective) if effective is not None else None,
            net_cost=decimal_text(net) if net is not None else None,
            suggested_tax_price_override=data.get("suggested_tax_price_override"),
        )
    return with_pricing(result)
