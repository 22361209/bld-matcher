from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping

from app.matcher import CatalogMatch, ProductCatalog, compact_text, normalize_code


@dataclass(frozen=True, slots=True)
class InquiryAdjustment:
    expected_bld_no: str = ""
    target_bld_no: str = ""
    tax_price: Decimal | None = None
    query: str = ""
    clear_match: bool = False


def workbook_row_adjustment_key(sheet_number: int, row_number: int) -> str:
    """Return the stable identity of one physical workbook row."""
    if sheet_number < 1 or row_number < 1:
        raise ValueError("工作表和源行号必须从 1 开始。")
    return f"sheet:{sheet_number}:row:{row_number}"


def fragment_candidate_adjustment_key(source_key: str, candidate_number: int) -> str:
    """Give an expanded BLD fragment candidate a display-only key."""
    if not source_key or candidate_number < 1:
        raise ValueError("片段候选定位无效。")
    return f"{source_key}:fragment:{candidate_number}"


def corrected_query(value: object) -> str:
    if not isinstance(value, str) or len(value) > 5000 or not value.strip():
        raise ValueError("请填写匹配号码，最多 5000 个字符。")
    return value.strip()


def parse_adjustments(value: object) -> dict[str, InquiryAdjustment]:
    if not isinstance(value, Mapping):
        raise ValueError("本次报价调整数据无效，请重新查询后再试。")
    parsed: dict[str, InquiryAdjustment] = {}
    for key, raw in value.items():
        if not isinstance(raw, Mapping):
            raise ValueError("本次报价调整数据无效，请重新查询后再试。")
        expected_bld_no = compact_text(raw.get("expected_bld_no"))
        target_bld_no = compact_text(raw.get("target_bld_no"))
        query = corrected_query(raw["query"]) if "query" in raw else ""
        clear_match = raw.get("clear_match", False)
        if not isinstance(clear_match, bool):
            raise ValueError("清除匹配设置无效。")
        raw_price = raw.get("tax_price")
        tax_price = None
        if raw_price not in (None, ""):
            try:
                tax_price = Decimal(str(raw_price))
            except (InvalidOperation, ValueError):
                raise ValueError("报价含税单价必须是有效数字。") from None
            if not tax_price.is_finite() or tax_price < 0 or tax_price > Decimal("99999999.99"):
                raise ValueError("报价含税单价必须在 0 到 99999999.99 之间。")
            try:
                quantized_price = tax_price.quantize(Decimal("0.01"))
            except InvalidOperation:
                raise ValueError("报价含税单价必须是有效数字。") from None
            if tax_price != quantized_price:
                raise ValueError("报价含税单价最多保留两位小数。")
            tax_price = quantized_price
        if clear_match and (target_bld_no or tax_price is not None):
            raise ValueError("清除匹配时不能同时指定产品或单价。")
        if query or clear_match or target_bld_no or tax_price is not None:
            if not expected_bld_no and (clear_match or target_bld_no or tax_price is not None):
                raise ValueError("本次报价调整缺少原匹配产品，请重新查询后再试。")
            parsed[str(key)] = InquiryAdjustment(
                expected_bld_no=expected_bld_no,
                target_bld_no=target_bld_no,
                tax_price=tax_price,
                query=query,
                clear_match=clear_match,
            )
    return parsed


def ensure_adjustments_consumed(
    adjustments: Mapping[str, InquiryAdjustment] | None,
    consumed_keys: set[str],
) -> None:
    if adjustments and set(adjustments) != consumed_keys:
        raise ValueError("查询结果已变化，请重新查询后再调整产品或单价。")


def apply_adjustment(
    catalog: ProductCatalog,
    match: CatalogMatch | None,
    adjustment: InquiryAdjustment | None,
    *, include_tax_note: bool = True,
) -> tuple[CatalogMatch | None, Decimal | None, str]:
    if adjustment is None:
        return match, None, ""
    if match is None and adjustment.query and not adjustment.expected_bld_no:
        return None, None, ""
    if match is None:
        raise ValueError("只有唯一命中的产品可以进行本次报价调整。")
    conflict_candidates: tuple[str, ...] = ()
    if " / " in match.bld_no:
        conflict_candidates = tuple(
            part.strip() for part in match.bld_no.split(" / ") if normalize_code(part)
        )
    if normalize_code(adjustment.expected_bld_no) != normalize_code(match.bld_no):
        raise ValueError("查询结果已变化，请重新查询后再调整产品或单价。")

    if adjustment.clear_match:
        return None, None, ""
    adjusted_match = match
    note = ""
    if adjustment.target_bld_no:
        if conflict_candidates and normalize_code(adjustment.target_bld_no) not in {
            normalize_code(candidate) for candidate in conflict_candidates
        }:
            raise ValueError("只能在本行命中的候选 BLD 中选择实际产品。")
        target = catalog.by_bld.get(normalize_code(adjustment.target_bld_no))
        if target is None:
            raise ValueError(f"指定产品 {adjustment.target_bld_no} 不存在或已停用。")
        target_bld_no = compact_text(target.get("BLD NO."))
        if normalize_code(target_bld_no) != normalize_code(match.bld_no):
            adjusted_match = CatalogMatch(
                target_bld_no,
                match.score,
                match.reason,
                target,
                matched_codes=match.matched_codes,
                unmatched_codes=match.unmatched_codes,
            )
            note = f"本次报价指定：{match.bld_no} → {target_bld_no}"
    elif conflict_candidates and (not adjustment.query or adjustment.tax_price is not None):
        raise ValueError("多个候选 BLD 的命中行需要先选定实际产品，再调整单价。")
    if include_tax_note and adjustment.tax_price is not None:
        price_note = f"本次报价含税单价：¥{adjustment.tax_price:.2f}"
        note = f"{note}；{price_note}" if note else price_note
    return adjusted_match, adjustment.tax_price, note


def match_inquiry_row(
    catalog: ProductCatalog, name, oe, description, adjustment: InquiryAdjustment | None, *, price_mode: str,
):
    if adjustment and adjustment.query:
        oe = adjustment.query
        match = catalog.match("", oe)
    else:
        match = catalog.match(name, oe, description)
    return oe, *apply_adjustment(catalog, match, adjustment, include_tax_note=price_mode == "tax")
