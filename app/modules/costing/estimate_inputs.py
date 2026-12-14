"""Keep the original pricing inputs separate from a whole-line estimate."""
from __future__ import annotations

from collections.abc import Mapping

from .values import CostingValidationError, decimal_text, number, text
from .weight_cost import weight_snapshot


def park_inputs(row: dict, raw: Mapping, prior: Mapping | None) -> None:
    """Numeric inputs already survive on the row, except for the reused amount cell."""
    saved = prior or {}
    mode = row.get("estimate_mode")
    if "estimate_scrap_expected" in raw and mode != "weight":
        raise CostingValidationError("只有按重暂估行可保留冲压件待核对标记。", "estimate_scrap_expected")
    if mode in ("fixed", "adjustment"):
        value = saved.get("amount") if saved and saved.get("mode", "fixed") == mode else None
        value = raw.get("estimate_amount", saved.get("estimate_amount", value))
        amount = number(value, "amount", allow_negative=mode == "adjustment")
        if amount is not None:
            row["estimate_amount"] = decimal_text(amount)
    if mode == "weight":
        # An unresolved stamping still needs scrap review after resuming.
        # Its saved weight may be entirely manual, just like a non-stamping fee.
        saved_flag = saved.get("estimate_scrap_expected", saved.get("scrap_expected", raw.get("scrap_expected", False)))
        expected = raw.get("estimate_scrap_expected", saved_flag)
        if not isinstance(expected, bool):
            raise CostingValidationError("暂估前的冲压件待核对标记必须为布尔值。", "estimate_scrap_expected")
        row["estimate_scrap_expected"] = expected
        source = raw.get("estimate_weight", saved.get("estimate_weight") or saved.get("weight_source"))
        if source:
            snapshot = weight_snapshot(source)
            if (str(snapshot["product_code"]).casefold() == str(row.get("product_code", saved.get("product_code", ""))).casefold()
                    and number(snapshot["gross_weight"], "weight") == number(raw.get("weight", saved.get("weight")), "weight")):
                row["estimate_weight"] = snapshot


def restored_inputs(raw_items: list, before: dict) -> list:
    """Only restore evidence from the locked revision, never from client-supplied snapshots."""
    prior = {item["id"]: item for item in before["items"]}
    result = []
    for raw in raw_items:
        old = prior.get(raw.get("id")) if isinstance(raw, Mapping) and isinstance(raw.get("id"), str) else None
        if old:
            mode = text(raw.get("mode", "fixed"), "mode")
            previous = text(old.get("mode", "fixed"), "mode")
            if mode == "estimate":
                raw = dict(raw)
                parked = raw.get("estimate_mode", old.get("estimate_mode") if previous == "estimate" else previous)
                if raw.get("cost_source", old.get("cost_source")):
                    parked = "unit"
                # Older clients send only the visible input while estimating.
                if parked == (old.get("estimate_mode") if previous == "estimate" else previous):
                    if "unit_price" not in raw and "grade_source" not in raw and old.get("auto_grade_price"):
                        raw.setdefault("auto_grade_price", True)
                    for field in ("unit_price", "quantity", "units_per_box", "weight", "processing_fee",
                                  "length", "width", "height", "strap_rate"):
                        if field in old:
                            raw.setdefault(field, old[field])
            elif previous == "estimate" and mode == old.get("estimate_mode"):
                raw = dict(raw)
                if mode in ("fixed", "adjustment") and "estimate_amount" in old:
                    # A full snapshot may still include the parked mode and estimated amount.
                    # The editor drops estimate_mode on exit. Its explicit amount always wins.
                    if "amount" not in raw or ("estimate_mode" in raw and raw["amount"] == old.get("amount")):
                        raw["amount"] = old["estimate_amount"]
                if mode == "weight" and "estimate_mode" in raw and "estimate_scrap_expected" in old:
                    # A full parked snapshot always has scrap_expected=False while suspended.
                    raw["scrap_expected"] = old["estimate_scrap_expected"]
                if mode == "weight" and "weight_source" not in raw and old.get("estimate_weight"):
                    source = old["estimate_weight"]
                    code = text(raw.get("product_code", old.get("product_code")), "product_code")
                    if (code.casefold() == source["product_code"].casefold()
                            and number(raw.get("weight"), "weight") == number(source["gross_weight"], "weight")):
                        raw["weight_source"] = source
        result.append(raw)
    return result


def restored_stamps(sheet: dict, before: dict | None, raw_items) -> list[dict]:
    """Only turning a parked price or weight back on requires a live material."""
    if not raw_items:
        return []
    parked = {row["id"] for row in (before or {}).get("items", []) if text(row.get("mode"), "mode") == "estimate"}
    sources = []
    for row, raw in zip(sheet["items"], raw_items, strict=True):
        if row.get("mode") != "weight" or not (row.get("id") in parked or raw.get("_restoring_estimate")):
            continue
        source = row.get("weight_source") or row.get("grade_source")
        if source and source["kind"] == "stamping":
            sources.append(source)
    return sources
