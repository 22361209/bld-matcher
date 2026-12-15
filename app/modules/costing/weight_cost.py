"""Cost-sheet stamping scrap and the source evidence for each selected weight."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN
from fractions import Fraction

from app.modules.exact_money import fraction, quantize

from .material_price_match import is_stamping_charge_excluded
from .values import MAX_VALUE, CostingValidationError, decimal_text, number, read_amount, set_amount, text


WEIGHT_SOURCE_FIELDS = {"kind", "product_code", "name", "model", "spec", "source_id", "pieces",
                        "gross_weight", "net_weight", "scrap_weight"}


def scrap_unresolved(row: dict, override: object) -> bool:
    """An explicit sheet credit can replace missing net weight, never a missing stamping identity."""
    if not row.get("scrap_expected") or (not row.get("scrap_issue") and row.get("scrap_total_weight") is not None):
        return False
    # _prepare_weight validated the snapshot, product code and selected gross weight.
    # A grade reference on a manually edited weight is not that snapshot.
    source = row.get("weight_source") or {}
    return not (
        override not in (None, "") and source.get("kind") == "stamping" and source.get("source_id")
        and row.get("product_code") and row.get("mode") == "weight" and source.get("net_weight") is None
        and row.get("material_attribute") in (None, "", "自制")
        and row.get("weight") and row["weight"] == source.get("gross_weight") and row.get("unit_price") not in (None, "")
    )


def scrap_amounts(rows, price, override):
    """Whole-sheet and manufacturing costs use the same saved weights."""
    weight = Fraction()
    complete = True
    for row in rows:
        if not row.get("scrap_expected"):
            continue
        if row.get("scrap_issue") or row.get("scrap_total_weight") is None:
            complete = False
        else:
            weight += read_amount(row, "scrap_total_weight")
    known = weight * fraction(price)
    theory = known if complete else None
    credit = fraction(override) if override is not None else max(Fraction(), (theory or Fraction()) - 1)
    return weight, known, theory, credit


def weight_snapshot(value: object) -> dict[str, str | None]:
    if not isinstance(value, dict) or set(value) - {"gross_fraction"} != WEIGHT_SOURCE_FIELDS:
        raise CostingValidationError("重量来源快照字段不完整。", "weight_source")
    source = {key: text(value[key], key, 500) for key in ("kind", "product_code", "name", "model", "spec", "source_id")}
    if source["kind"] != "stamping":
        raise CostingValidationError("仅可引用冲压件重量。", "weight_source")
    if not source["source_id"] or not source["product_code"]:
        raise CostingValidationError("冲压件编码或记录编号无效。", "weight_source")
    amounts = {key: number(value[key], key) for key in ("pieces", "gross_weight", "net_weight", "scrap_weight")}
    gross, net, scrap = amounts["gross_weight"], amounts["net_weight"], amounts["scrap_weight"]
    if not gross:
        raise CostingValidationError("来源下料重量无效。", "weight_source")
    exact = read_amount(value, "gross_weight", ratio_key="gross_fraction")
    if "gross_fraction" in value:
        if (exact == gross or exact <= 0 or exact > MAX_VALUE
                or quantize(exact, 18, rounding=ROUND_HALF_EVEN) != gross):
            raise CostingValidationError("来源下料重量与精确分数不符。", "weight_source")
        source["gross_fraction"] = value["gross_fraction"]
    if net is not None and (net <= 0 or net > exact):
        raise CostingValidationError("来源下料重量或净重无效。", "weight_source")
    expected = quantize(exact - fraction(net), 18, rounding=ROUND_HALF_EVEN) if net is not None else None
    if not amounts["pieces"] or expected != scrap:
        raise CostingValidationError("冲压件下料只数或废料重量与净重不符。", "weight_source")
    return {**source, **{key: decimal_text(v) if v is not None else None for key, v in amounts.items()}}


def copy_weight(item: dict) -> dict:
    """Do not issue a material token for manually weighted charges."""
    source = item.get("weight_source") or item.get("grade_source")
    if (item.get("mode") or "").strip() != "weight" or not (
        source or item.get("scrap_expected") or item.get("auto_grade_price")
    ):
        return item
    if not is_stamping_charge_excluded(item):
        return item
    copied = {**item, "weight_source": None, "scrap_expected": False}
    copied.pop("auto_grade_price", None)
    copied.pop("grade_source", None)
    return copied


def _retain_rate_source(row, raw, prior):
    """Manual weight and parked estimates retain a verified grade identity, never a scrap quantity."""
    if row["mode"] not in ("weight", "estimate") or row.get("cost_source"):
        return
    keys = ("kind", "source_id", "product_code")
    source = raw.get("grade_source")
    if source is not None:
        if not isinstance(source, dict) or set(source) != set(keys):
            raise CostingValidationError("冲压材料单价来源格式无效。", "grade_source")
        source = {key: text(source[key], "grade_source", 500) for key in keys}
        if source["kind"] != "stamping" or not all(source.values()):
            raise CostingValidationError("冲压材料单价来源不完整。", "grade_source")
    elif "grade_source" not in raw:
        source = prior.get("grade_source") or prior.get("weight_source")
    if not source or source["kind"] != "stamping":
        return
    code = row.get("product_code", prior.get("product_code", ""))
    if not code:
        # Never infer a missing code from the name or the price source.
        if not raw.get("grade_source") and (not prior.get("grade_source")
                or prior.get("product_code")):
            return
    if code and code.casefold() != source["product_code"].casefold():
        return
    if is_stamping_charge_excluded({**row, "mode": "weight", "weight_source": source}):
        return
    row["grade_source"] = {key: source[key] for key in keys}


def _prepare_weight(row, values, raw, prior):
    existing = prior.get("weight_source")
    supplied = raw.get("weight_source", existing)
    saved = prior.get("scrap_expected", False)
    if prior.get("mode") == "estimate" and prior.get("estimate_mode") == "weight":
        saved = prior.get("estimate_scrap_expected", saved)
    expected = raw.get("scrap_expected", saved)
    if not isinstance(expected, bool):
        raise CostingValidationError("冲压件待核对标记必须为布尔值。", "scrap_expected")
    source = weight_snapshot(supplied) if supplied is not None else None
    if source:
        code = row.get("product_code", prior.get("product_code", ""))
        matches = str(source["product_code"]).casefold() == code.casefold() and row["mode"] == "weight"
        if supplied == existing and (not matches or number(source["gross_weight"], "weight") != values["weight"]):
            source = None
        elif not matches:
            raise CostingValidationError("请按当前行的产品编码和计价方式重新取重。", "weight_source")
        else:
            values["weight"] = number(source["gross_weight"], "weight")
    if source is None:
        _retain_rate_source(row, raw, prior)
        # A saved manual weight has only the grade identity left. Check the
        # locked row even if a stale editor also dropped its grade token.
        bound = existing or saved
        parked = row.get("estimate_mode") == "weight"
        review = row.get("estimate_scrap_expected") if parked else expected
        if (bound and not review and (row["mode"] == "weight" or parked)
                and row.get("product_code", "").casefold() == prior.get("product_code", "").casefold()
                and not is_stamping_charge_excluded({**row, "mode": "weight"})):
            field = "estimate_scrap_expected" if parked else "scrap_expected"
            raise CostingValidationError("冲压件取重依据已清除，请重新取重或确认手填重量并核对废料。", field)
    expected = row["mode"] == "weight" and (bool(source) or expected)
    if expected and is_stamping_charge_excluded({**row, "weight_source": source}):
        if source:
            raise CostingValidationError("费用行请手动填写重量，不能引用材料重量。", "weight_source")
        expected = False
    row.update(weight_source=source, scrap_expected=expected)
    each = None
    if expected and source and source["net_weight"] is not None:
        each = read_amount(source, "gross_weight", ratio_key="gross_fraction") - fraction(source["net_weight"])
    qty = fraction(values["quantity"]) if values["quantity"] is not None else Fraction(1)
    extended = each * qty if each is not None else None
    issue = ""
    if expected and each is None:
        if not row.get("product_code", prior.get("product_code")):
            issue = "冲压件缺产品编码，待取重核算废料"
        elif not source:
            issue = "冲压件重量来源待确认，废料待核算"
        else:
            issue = "冲压件缺净重，废料待核算"
    row.update(scrap_weight=decimal_text(each) if each is not None else None, scrap_issue=issue)
    set_amount(row, "scrap_total_weight", extended)


def prepare_scrap(data, previous, raw_items, row_inputs, previous_items):
    if data.get("scrap_mode", "auto") != "auto":
        raise CostingValidationError("请按新规则核算废料，人工抵减使用手动实际额。", "scrap_mode")
    for raw, (row, values) in zip(raw_items, row_inputs, strict=True):
        _prepare_weight(row, values, raw, previous_items.get(row["id"], {}))
    price = number(data.get("scrap_unit_price"), "scrap_unit_price")
    if price is None:
        price = Decimal(2)
    override = number(data.get("scrap_credit_override"), "scrap_credit_override")
    weight, known, theory, credit = scrap_amounts((row for row, _ in row_inputs), price, override)
    if weight > MAX_VALUE or known > MAX_VALUE:
        raise CostingValidationError("冲压件废料合计超出允许范围。", "scrap_unit_price")
    return {
        "scrap_mode": "auto", "scrap_unit_price": decimal_text(price),
        "scrap_credit_override": decimal_text(override) if override is not None else None,
        "scrap_complete": theory is not None, "scrap_known_weight": decimal_text(weight), "scrap_known_amount": decimal_text(known),
    }, {"theoretical_scrap": theory, "scrap_credit": credit}
