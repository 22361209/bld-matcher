from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
from fractions import Fraction

from .line_categories import CATEGORY_ROLES
from .quote_roles import QUOTE_ROLES
from .values import CostingConflict as CostingConflict
from .values import FIELD_LABELS, MAX_VALUE, CostingValidationError, decimal_text, number, text
from .weight_cost import SCRAP_HEADER_FIELDS, SCRAP_ROW_FIELDS, prepare_scrap

MAX_ITEMS = 500
LEGACY_PRECISION = 50
SCRAP_PRECISION = 100
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
MODE_INPUTS = {
    "fixed": ("amount",), "adjustment": ("amount",), "unit": ("unit_price", "quantity"),
    "weight": ("unit_price", "quantity", "weight", "processing_fee"), "freight": ("unit_price", "weight"),
    "package": ("unit_price", "quantity", "strap_rate", "length", "width", "height"),
}
MODES = frozenset(MODE_INPUTS)
COST_KIND_LABELS = {"arm": "控制臂", "ball": "悬挂球头", "bushing": "衬套"}
DEFAULT_MATERIAL_ATTRIBUTE = "自制"
MATERIAL_ATTRIBUTES = (DEFAULT_MATERIAL_ATTRIBUTE, "外购", "委外加工")
NUMERIC_FIELDS = (
    "amount", "unit_price", "quantity", "weight", "processing_fee",
    "length", "width", "height", "strap_rate",
)


class CostingNotFound(LookupError):
    def __init__(self, message: str = "成本单不存在。") -> None:
        super().__init__(message)
        self.message = message
        self.code = "costing.not_found"


def with_pricing(record: Mapping[str, object]) -> dict:
    """Derive sale prices for current or legacy records without changing their metadata."""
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
                    precision = SCRAP_PRECISION if record.get("scrap_mode") == "auto" else LEGACY_PRECISION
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


def old_pending_scrap(record: Mapping[str, object]) -> bool:
    # Previous automatic snapshots withheld the applied deduction and net cost together.
    # SQLite's scalar filter projection represents JSON false as 0.
    return (record.get("scrap_mode") == "auto" and record.get("scrap_complete") == 0
            and record.get("scrap_credit_override") is None and record.get("scrap_credit") is None
            and record.get("net_cost") is None and record.get("theoretical_scrap") is None)


def displayed_cost(record: Mapping[str, object]) -> dict:
    """Expose the applied deduction and current prices while retaining stored accounting history."""
    if old_pending_scrap(record):
        basis = record.get("approved_cost")
        if basis is None:
            basis = record.get("calculated_cost")
        record = {**record, "scrap_credit": "0", "net_cost": basis}
    return with_pricing(record)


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
    """A whole workbook's reference tables have a separate bounded byte budget."""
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
            label = "每箱装几只" if key == "quantity" and mode == "package" else FIELD_LABELS[key]
            issues.append(f"请填写{label}")
            return Decimal(0)
        return value

    if mode in {"fixed", "adjustment"}:
        result = need("amount")
    elif mode == "unit":
        result = need("unit_price") * need("quantity")
    elif mode == "weight":
        quantity = values["quantity"] if values["quantity"] is not None else Decimal(1)
        result = (need("unit_price") * need("weight") + (values["processing_fee"] or Decimal(0))) * quantity
    elif mode == "freight":
        result = need("unit_price") * need("weight")
    else:
        price, quantity, strap = need("unit_price"), need("quantity"), need("strap_rate")
        strap_length = Decimal(0)
        if strap:
            length, width, height = need("length"), need("width"), need("height")
            strap_length = (length + height) * 4 + (width + height) * 4 + (length + width) * 2
        if values["quantity"] is not None and quantity <= 0:
            raise CostingValidationError("每箱装几只必须大于 0。", "quantity")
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


def scope_subtotal(items: Iterable[dict], *, auto: bool) -> Decimal:
    """Restore unrounded shares only for saved rows that match the current formula."""
    amounts: list[Decimal | Fraction] = []
    with localcontext() as context:
        context.prec = SCRAP_PRECISION if auto else LEGACY_PRECISION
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
        for field in ("id", "category", "name", "part_code", "supplier", "remark", "review_note")
    }
    # Internal recalculations and validated sync snapshots carry both fields.
    # HTTP selections are validated separately. Only the service can assign a pricing group.
    if "category_id" in raw or "category_group" in raw:
        identity = text(raw.get("category_id"), "category_id")
        group = text(raw.get("category_group"), "category_group")
        if len(identity) != 32 or not all(c in "0123456789abcdef" for c in identity) or group not in CATEGORY_ROLES:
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
    role = text(raw.get("quote_role", (prior or {}).get("quote_role")), f"items.{index}.quote_role")
    if role:
        if role not in QUOTE_ROLES:
            raise CostingValidationError("请选择有效的报价归类。", f"items.{index}.quote_role")
        row["quote_role"] = role
    if prior is not None and "supplier" not in raw:
        row["supplier"] = prior.get("supplier", "")
    # Historical snapshots can omit or pad a mode. Older editors omitted every
    # numeric input for an unrecognized mode. Explicit blanks still clear a cell.
    if (prior and prior.get("mode") != mode and raw.get("mode") == prior.get("mode")
            and not any(key in raw for key in MODE_INPUTS[mode])):
        raw = {**{key: prior.get(key) for key in MODE_INPUTS[mode]}, **raw}
    values = {
        field: number(raw.get(field), f"items.{index}.{field}", allow_negative=mode == "adjustment" and field == "amount")
        for field in NUMERIC_FIELDS
    }
    row["source_info"] = source_snapshot(raw.get("source_info"))
    return row, values


def _review_notes(item: dict) -> list[str]:
    notes = [] if item.get("name") else ["请填写成本项名称"]
    if item.get("review_note"):
        notes.append(item["review_note"])
    return notes


def _replace_review_notes(issues: list[str], old: list[str], new: list[str], prefix: str = "") -> list[str]:
    # Manual notes follow calculated warnings. Remove only their own occurrences
    # in case a note has exactly the same wording as a numeric warning.
    remaining = list(reversed(issues))
    for note in reversed(old):
        if prefix + note in remaining:
            remaining.remove(prefix + note)
    return list(reversed(remaining)) + [prefix + note for note in new]


def _metadata_update(before: dict, header: dict, summary: dict, row_inputs: list, raw_items: list) -> dict | None:
    """Preserve the locked record's financial snapshot when its calculation inputs match."""
    if (len(before["items"]) != len(row_inputs)
            or any(before.get(key) != header.get(key) for key in SCRAP_HEADER_FIELDS)):
        return None
    for key, value in summary.items():
        prior_value = before.get(key)
        if header.get("scrap_mode") == "auto" and key in ("scrap_credit", "theoretical_scrap"):
            prior_value = Decimal(prior_value) if prior_value is not None else None
        else:
            prior_value = number(prior_value, key, allow_negative=key == "theoretical_scrap")
        if prior_value != value:
            return None
    items = []
    issues = before["issues"]
    for index, (prior, (row, values), raw) in enumerate(zip(before["items"], row_inputs, raw_items)):
        mode = row["mode"]
        if (row["id"] != prior["id"] or mode != text(prior.get("mode", "fixed"), "mode")
                or any(prior.get(key) != row.get(key) for key in SCRAP_ROW_FIELDS)
                or ("product_code" in row and row["product_code"] != text(prior.get("product_code"), "product_code"))):
            return None
        item = {**prior, **row, "source_info": prior.get("source_info", {})}
        if "category_id" not in row:
            item.pop("category_id", None)
            item.pop("category_group", None)
        if "quote_role" not in row:
            item.pop("quote_role", None)
        for field in ("mode", "product_code"):
            if field in prior:
                item[field] = prior[field]
        for key, value in values.items():
            if key not in MODE_INPUTS[mode] and key not in raw:
                continue  # Older editors only submit fields active for the current mode.
            if number(prior.get(key), key, allow_negative=mode == "adjustment" and key == "amount") != value:
                if key in MODE_INPUTS[mode]:
                    return None
                item[key] = decimal_text(value) if value is not None else None
        old_notes, new_notes = _review_notes(prior), _review_notes(item)
        if old_notes != new_notes:
            item["issues"] = _replace_review_notes(prior["issues"], old_notes, new_notes)
            issues = _replace_review_notes(issues, old_notes, new_notes, f"第 {index + 1} 项：")
        items.append(item)
    status = before["status"] if issues == before["issues"] else ("draft" if issues else "ready")
    return {**before, **header, "items": items, "issues": issues, "status": status}


def calculate_cost(data: Mapping[str, object], *, previous: dict | None = None) -> dict:
    """Validate inputs and evaluate amounts, retaining financial history on metadata-only edits."""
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
    scrap_header, scrap_amounts = prepare_scrap(data, previous, raw_items, row_inputs, previous_items)
    result.update(scrap_header)
    summary = {
        key: number(data.get(key), key, allow_negative=key == "theoretical_scrap")
        for key in ("approved_cost", "scrap_credit", "theoretical_scrap", "suggested_tax_price_override")
        if key not in scrap_amounts
    }
    summary.update(scrap_amounts)
    if previous is not None:
        if old_pending_scrap(previous):
            # Text-only edits must retain the stored line totals even when the old summary was blank.
            previous = displayed_cost(previous)
        preserved = _metadata_update(previous, result, summary, row_inputs, raw_items)
        if preserved is not None:
            return preserved
    with localcontext() as context:
        context.prec = SCRAP_PRECISION if scrap_header else LEGACY_PRECISION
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
        if theoretical is not None and theoretical < 0:
            issues.append("理论废料金额为负，请核对毛重、净重及原表来源")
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
