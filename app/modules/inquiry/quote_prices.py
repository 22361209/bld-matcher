"""Resolve conflicting prices before publishing an inquiry workbook and its quotes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation

from app.matcher import compact_text

from .adjustments import InquiryAdjustment
from .domain import PRICE_LABELS, PriceOptions, decimal_price, export_price


class PreviewChanged(ValueError):
    """The rows calculated on the server differ from the ones the operator saw."""


def preview_values(rows: list[dict], *, prices: bool) -> dict[str, list]:
    result = {}
    for row in rows:
        key, _, fragment = row["adjustment_key"].partition(":fragment:")
        # Fragment suggestions are display-only until a user rematches that source row.
        price = row.get("price_cny") if prices and not fragment else None
        result[key] = [
            "" if fragment else row.get("bld_no", ""),
            price,
            row.get("customer_product_code") or "",
        ]
    return result


def check_preview(
    rows: list[dict], raw: str, adjustments: dict[str, InquiryAdjustment], *, prices: bool, pasted: bool = False,
) -> None:
    """Use browser values only as preconditions. The workbook remains the source for the write."""
    try:
        expected = json.loads(raw, parse_float=Decimal)
    except (ValueError, InvalidOperation, RecursionError):
        expected = None
    actual = preview_values(rows, prices=prices)
    if not isinstance(expected, dict) or expected.keys() != actual.keys():
        raise PreviewChanged("询价预览已失效或行数已变化，请重新查询后核对。")
    for key, values in actual.items():
        previous = expected[key]
        if not isinstance(previous, list) or len(previous) != 3:
            raise PreviewChanged("询价预览格式无效，请重新查询后核对。")
        adjusted = adjustments.get(key)
        if adjusted:
            if adjusted.clear_match:
                previous[:2] = ["", None]
            elif adjusted.target_bld_no:
                previous[0] = adjusted.target_bld_no
            if prices and adjusted.tax_price is not None:
                previous[1] = adjusted.tax_price
        if previous[1] is not None:
            previous[1] = decimal_price(previous[1])
            if previous[1] is None:
                raise PreviewChanged("询价预览单价无效，请重新查询后核对。")
        values[1] = decimal_price(values[1])
        if previous != values:
            sheet, row = key.removeprefix("sheet:").split(":row:", 1)
            location = f"粘贴号码第 {int(row) - 1} 行" if pasted else f"第 {sheet} 张工作表第 {row} 行"
            raise PreviewChanged(f"{location}的型号、单价或客户编码已变化，请重新查询后核对。")


class QuotePriceConflict(ValueError):
    def __init__(self, conflicts: list[dict], *, changed: bool) -> None:
        super().__init__("报价选项已变化，请重新选择。" if changed else "同一产品有不同单价，请逐组确认。")
        self.conflicts = conflicts


@dataclass(frozen=True, slots=True)
class _Line:
    source: str
    bld_no: str
    customer_code: str
    tax_price: Decimal
    price: int | float


def _lines(rows: list[dict], options: PriceOptions) -> list[_Line]:
    result = []
    for row in rows:
        bld_no = compact_text(row.get("bld_no"))
        tax_price = row.get("price_cny")
        if not bld_no or row.get("conflict_candidates") or tax_price is None:
            continue
        price = export_price(tax_price, options)
        if price is None:
            raise ValueError(f"{bld_no} 无法计算单价，请核对后重试。")
        result.append(_Line(
            row["adjustment_key"], bld_no, compact_text(row.get("customer_product_code")),
            Decimal(str(tax_price)), price,
        ))
    return result


def _conflict_groups(lines: list[_Line], customer: str, options: PriceOptions) -> dict[str, dict[int | float, list[_Line]]]:
    groups: dict[tuple[str, str], dict[int | float, list[_Line]]] = {}
    for line in lines:
        group = groups.setdefault((line.bld_no, line.customer_code), {})
        group.setdefault(line.price, []).append(line)
    conflicts = {}
    for (bld_no, code), prices in groups.items():
        if len(prices) < 2:
            continue
        # Bind a choice to the actual rows and prices it was offered for, including "keep all".
        values = [(line.source, line.price, str(line.tax_price)) for rows in prices.values() for line in rows]
        key = json.dumps([customer, bld_no, code, options.price_mode, str(options.exchange_rate), values])
        conflicts[hashlib.sha256(key.encode()).hexdigest()] = prices
    return conflicts


def _price_option(rows: list[_Line], mode: str) -> dict:
    price = rows[0].price
    label = f"{price:.0f}" if mode == "net" else f"{price:.2f}"
    return {
        "value": rows[0].source,
        "label": f"{PRICE_LABELS[mode]} {label}",
        "sources": [row.source for row in rows],
    }


def prepare_quote_rows(
    export: Callable[[dict[str, InquiryAdjustment]], list[dict]],
    adjustments: dict[str, InquiryAdjustment],
    options: PriceOptions,
    customer: str,
    choices: dict[str, str],
    *,
    preview: str,
    pasted: bool = False,
) -> tuple[list[dict], int]:
    rows = export(adjustments)
    check_preview(rows, preview, adjustments, prices=True, pasted=pasted)
    lines = _lines(rows, options)
    groups = _conflict_groups(lines, customer, options)
    if choices.keys() != groups.keys() or any(
        choices[key] != "all" and choices[key] not in {group[0].source for group in prices.values()}
        for key, prices in groups.items()
    ):
        if not groups:
            raise ValueError("报价选项已失效，请重新核对后写入。")
        conflicts = []
        for key, prices in groups.items():
            first = next(iter(prices.values()))[0]
            conflicts.append({
                "key": key,
                "bld_no": first.bld_no,
                "customer_product_code": first.customer_code,
                "options": [_price_option(group, options.price_mode) for group in prices.values()],
            })
        raise QuotePriceConflict(conflicts, changed=bool(choices))

    # Never take a price from the browser. Apply the selected source row's original
    # tax price to the other rows, preserving any product or query corrections.
    revised = adjustments.copy()
    selected: dict[str, _Line] = {}
    for key, prices in groups.items():
        if choices[key] == "all":
            continue
        choice = next(group[0] for group in prices.values() if group[0].source == choices[key])
        for group in prices.values():
            for line in group:
                if line.price == choice.price:
                    continue
                current = revised.get(line.source, InquiryAdjustment(expected_bld_no=line.bld_no))
                revised[line.source] = replace(current, tax_price=choice.tax_price)
                selected[line.source] = replace(line, tax_price=choice.tax_price, price=choice.price)
    if selected:
        final_rows = export(revised)
        expected = [selected.get(line.source, line) for line in lines]
        if len(final_rows) != len(rows) or _lines(final_rows, options) != expected:
            raise ValueError("生成附件时匹配结果或单价已变化，请重新核对后写入。")
        lines = expected

    unique = dict.fromkeys((line.bld_no, line.customer_code, line.price) for line in lines)
    field = "net_price" if options.price_mode == "net" else "tax_price"
    currency = "USD" if options.price_mode == "usd" else "CNY"
    return [
        {"bld_no": bld_no, "customer_product_code": code, field: price, "currency": currency}
        for bld_no, code, price in unique
    ], len(rows) - len(lines)
