from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping, SupportsIndex, SupportsInt

from app.matcher import (
    CatalogMatch,
    ProductCatalog,
    compact_text,
    normalize_code,
    psa_352x_key,
    split_codes,
)
from app.modules.exact_money import exact_real, fraction, quantize
from app.product_status import (
    format_product_status,
    product_status_language_for_price_mode,
)

from .adjustments import fragment_candidate_adjustment_key


PRICE_EXPORT_MODES = frozenset({"none", "tax", "net", "usd"})
PRICE_LABELS = {
    "none": "",
    "tax": "含税单价",
    "net": "不含税单价",
    "usd": "美金价",
}
BLD_FRAGMENT_MIN_LENGTH = 4
BLD_FRAGMENT_LIMIT = 80
QUICK_SEARCH_MIN_LENGTH = 4
QUICK_SEARCH_LIMIT = 80


class InquiryValidationError(ValueError):
    def __init__(self, code: str, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class CatalogUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PriceOptions:
    price_mode: str
    exchange_rate: Decimal | float | None = None
    exchange_rate_text: str = ""

    def as_kwargs(self) -> dict[str, object]:
        return {
            "price_mode": self.price_mode,
            "exchange_rate": self.exchange_rate,
        }


@dataclass(frozen=True, slots=True)
class InquiryLimits:
    rows: int = 200
    unmatched: int = 100


@dataclass(frozen=True, slots=True)
class QuickCandidate:
    match: CatalogMatch
    match_type: str
    hit_code: str
    hit_label: str


def payload_value(payload: Mapping[str, object], *names: str, default=None):
    for name in names:
        value = payload.get(name)
        if value not in (None, ""):
            return value
    return default


def parse_bool(value: object, *, default: bool) -> bool:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_int(value: object, *, default: int, minimum: int, maximum: int) -> int:
    if not isinstance(value, (str, bytes, bytearray, SupportsInt, SupportsIndex)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def parse_limits(payload: Mapping[str, object]) -> InquiryLimits:
    return InquiryLimits(
        rows=parse_int(payload_value(payload, "rows_limit"), default=200, minimum=0, maximum=1000),
        unmatched=parse_int(
            payload_value(payload, "unmatched_limit"),
            default=100,
            minimum=0,
            maximum=1000,
        ),
    )


def parse_match_column(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, int):
        if value < 0:
            raise InquiryValidationError("inquiry.invalid_column", "match_column 不能小于 0。")
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if re.fullmatch(r"[A-Za-z]+", text):
        index = 0
        for char in text.upper():
            index = index * 26 + (ord(char) - ord("A") + 1)
        return index - 1
    raise InquiryValidationError(
        "inquiry.invalid_column",
        "match_column 需要传 0 起始列号，或 Excel 列字母，例如 A。",
    )


def parse_match_columns(payload: Mapping[str, object]) -> object:
    raw_columns = payload_value(payload, "match_columns", "columns")
    if raw_columns not in (None, ""):
        if isinstance(raw_columns, str):
            values = [part.strip() for part in re.split(r"[,，;；\s]+", raw_columns) if part.strip()]
        elif isinstance(raw_columns, (list, tuple)):
            values = list(raw_columns)
        else:
            values = [raw_columns]
        columns: list[int] = []
        seen: set[int] = set()
        for value in values:
            column = parse_match_column(value)
            if column is None or column in seen:
                continue
            seen.add(column)
            columns.append(column)
        return columns
    return parse_match_column(payload_value(payload, "match_column", "column"))


def parse_exchange_rate(value: object) -> Decimal:
    try:
        rate = Decimal(str(value).strip())
        fraction(rate)  # Bound expansion of untrusted exponents.
    except (InvalidOperation, ValueError):
        raise InquiryValidationError(
            "inquiry.invalid_exchange_rate", "选择美金价时，请填写有效汇率（exchange_rate）。",
        ) from None
    if rate <= 0 or not -324 <= rate.adjusted() <= 308:
        raise InquiryValidationError(
            "inquiry.invalid_exchange_rate", "美金价汇率（exchange_rate）必须为大于 0 的有限数字。",
        )
    return rate


def parse_price_options(payload: Mapping[str, object], *, default: str = "tax") -> PriceOptions:
    mode = str(payload_value(payload, "price_mode", default=default) or default).strip().lower()
    if mode not in PRICE_EXPORT_MODES:
        raise InquiryValidationError(
            "inquiry.invalid_price_mode",
            "price_mode 仅支持 none、tax、net、usd。",
        )
    raw_rate = str(payload_value(payload, "exchange_rate", default="")).strip()
    rate = parse_exchange_rate(raw_rate) if mode == "usd" or raw_rate else None
    return PriceOptions(mode, rate if mode == "usd" else None, raw_rate)


def split_text_codes(text: str) -> list[str]:
    text = str(text or "").strip()
    if not text:
        return []
    return [part for part in re.split(r"[\s,，;；、/]+", text) if normalize_code(part)]


def extract_numbers(payload: Mapping[str, object]) -> tuple[list[str], list[str]]:
    raw_numbers = payload_value(payload, "numbers", "codes", default=[])
    raw_text = payload_value(payload, "text", "query", default="")
    values: list[object] = []
    if isinstance(raw_numbers, str):
        values.extend(split_text_codes(raw_numbers))
    elif isinstance(raw_numbers, (list, tuple)):
        values.extend(raw_numbers)
    elif raw_numbers:
        values.append(raw_numbers)
    if raw_text:
        values.extend(split_text_codes(str(raw_text)))
    numbers: list[str] = []
    invalid: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        if not normalize_code(text):
            invalid.append(text)
            continue
        numbers.append(text)
    return numbers, invalid


def decimal_price(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        price = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    # Malformed legacy records must not fail a whole worksheet during quantization.
    return price if price.is_finite() and 0 <= price <= Decimal("99999999.99") else None


def export_price(value: object, options: PriceOptions) -> int | float | None:
    """Round once, after conversion, for API results, workbook cells and stored quotes."""
    price = decimal_price(value)
    if price is None or options.price_mode == "none":
        return None
    try:
        exact = fraction(price)
    except ValueError:
        return None
    if options.price_mode == "tax":
        return exact_real(quantize(exact, 2), "含税单价")
    # The tax-inclusive price is 110% of net. USD must use the unrounded net.
    net = exact * 10 / 11
    if options.price_mode == "net":
        return int(quantize(net, 0))
    if options.price_mode == "usd":
        rate = fraction(parse_exchange_rate(options.exchange_rate))
        settled = quantize(net / rate, 2)
        try:
            return exact_real(settled, "美金价")
        except ValueError as exc:
            raise InquiryValidationError(
                "inquiry.invalid_exchange_rate", "美金价超出可计算范围，请核对汇率和单价。",
            ) from exc
    return None


def inquiry_labels(row: dict) -> dict[str, str]:
    """Copy the resolved labels alongside the immutable match data for later rendering."""
    return {k: row[k] for k in ("display_status_zh", "display_status_en", "display_item_zh") if k in row}


def status_label(row: dict, language: str, *, multiline: bool = True) -> str:
    text = row.get(f"display_status_{language}")
    if text is None:
        # In-memory catalogs and old spreadsheets only contain the Chinese source text.
        return format_product_status(row.get("product_status"), language, multiline=multiline)
    return text if multiline else " ".join(text.splitlines())


def product_payload(row: dict | None) -> dict | None:
    if not row:
        return None
    image_paths = [
        compact_text(row.get(key))
        for key in ("image_path", "image_path_2", "image_path_3", "image_path_4", "image_path_5")
        if compact_text(row.get(key))
    ]
    return {
        "bld_no": compact_text(row.get("BLD NO.")),
        "series": row.get("display_series", row.get("SERIES")) or "",
        "item": row.get("display_item", row.get("ITEM")) or "",
        "oe_no_1": row.get("OE NO.1") or "",
        "oe_no_2": row.get("OE NO.2") or "",
        "models": row.get("Models") or "",
        "price_cny": row.get("price_cny"),
        "product_status": row.get("display_status_zh", row.get("product_status")) or "",
        "image_paths": image_paths,
    }


def attach_product_details(summary: dict, catalog: ProductCatalog) -> dict:
    rows = []
    for row in summary.get("rows", []):
        if row.get("product") or not row.get("bld_no") or row.get("conflict_candidates"):
            rows.append(row)
            continue
        product_row = catalog.bld_row(row.get("bld_no"))
        if product_row:
            row = dict(row)
            row["product"] = product_payload(product_row)
        rows.append(row)
    detailed = dict(summary)
    detailed["rows"] = rows
    return detailed


def bld_fragment_matches(catalog: ProductCatalog, query: object) -> list[dict]:
    key = normalize_code(query)
    if len(key) < BLD_FRAGMENT_MIN_LENGTH or catalog.unavailable_reason(query):
        return []
    matches = []
    for row in catalog.rows:
        bld_no = compact_text(row.get("BLD NO."))
        bld_key = normalize_code(bld_no)
        if not bld_key or key not in bld_key:
            continue
        matches.append(
            {
                "row": None,
                "oe": query,
                "name": "",
                "bld_no": bld_no,
                "price_cny": row.get("price_cny"),
                "product_status": row.get("product_status") or "",
                **inquiry_labels(row),
                "image_path": row.get("image_path") or "",
                "image_path_2": row.get("image_path_2") or "",
                "image_path_3": row.get("image_path_3") or "",
                "image_path_4": row.get("image_path_4") or "",
                "image_path_5": row.get("image_path_5") or "",
                "reason": "BLD NO. 精准命中" if key == bld_key else "BLD NO. 片段命中",
                "score": 96 if key == bld_key else 86,
                "match_note": f"命中 BLD号：{bld_no}",
                "matched_oe_codes": [],
                "unmatched_oe_codes": [],
                "product": product_payload(row),
                "adjustment_allowed": False,
            }
        )
    return sorted(matches, key=lambda item: normalize_code(item["bld_no"]))[:BLD_FRAGMENT_LIMIT]


def looks_like_bld_shorthand(query: object) -> bool:
    # K-prefixed numbers can be complete models or brand aliases. The regular
    # matcher still expands unmatched numbers into fragments.
    return bool(re.fullmatch(r"\d{4}", normalize_code(query)))


def bld_fragment_summary(catalog: ProductCatalog, query: object) -> dict:
    rows = bld_fragment_matches(catalog, query)
    source_key = f"query:{normalize_code(query) or 'value'}:row:2"
    if not rows:
        return {
            "total": 1,
            "matched": 0,
            "unmatched": 1,
            "rows": [
                {
                    "row": 2,
                    "oe": query,
                    "name": "",
                    "bld_no": "",
                    "price_cny": None,
                    "reason": catalog.unavailable_reason(query) or "未找到",
                    "score": 0,
                    "match_note": "",
                    "matched_oe_codes": [],
                    "unmatched_oe_codes": [],
                    "adjustment_key": source_key,
                    "adjustment_allowed": False,
                }
            ],
        }
    for candidate_number, row in enumerate(rows, start=1):
        row["row"] = 2
        row["adjustment_key"] = fragment_candidate_adjustment_key(source_key, candidate_number)
        row["adjustment_allowed"] = False
    return {"total": len(rows), "matched": len(rows), "unmatched": 0, "rows": rows}


def augment_summary_with_bld_fragments(summary: dict, catalog: ProductCatalog) -> dict:
    rows = []
    matched = 0
    unmatched = 0
    for row in summary.get("rows", []):
        if row.get("bld_no"):
            rows.append(row)
            matched += 1
            continue
        query = row.get("oe") or row.get("name") or ""
        fragment_rows = bld_fragment_matches(catalog, query)
        if not fragment_rows:
            rows.append(row)
            unmatched += 1
            continue
        source_key = compact_text(row.get("adjustment_key")) or f"source-row:{row.get('row') or 'unknown'}"
        for candidate_number, fragment_row in enumerate(fragment_rows, start=1):
            fragment_row["row"] = row.get("row")
            fragment_row["adjustment_key"] = fragment_candidate_adjustment_key(source_key, candidate_number)
            fragment_row["adjustment_allowed"] = False
            rows.append(fragment_row)
            matched += 1
    augmented = dict(summary)
    augmented.update(rows=rows, matched=matched, unmatched=unmatched, total=matched + unmatched)
    return augmented


def format_rows(
    summary: dict,
    options: PriceOptions,
    limits: InquiryLimits,
) -> tuple[list[dict], list[str], bool]:
    formatted_rows = []
    unmatched_list = []
    for row in summary.get("rows", []):
        matched = bool(row.get("bld_no"))
        if not matched and len(unmatched_list) < limits.unmatched:
            unmatched_list.append(str(row.get("oe") or row.get("name") or "").strip())
        formatted_rows.append(
            {
                "row": row.get("row"),
                "original_number": row.get("oe"),
                "original_name": row.get("name"),
                "matched": matched,
                "bld_no": row.get("bld_no") or "",
                "match_reason": row.get("reason") or "",
                "match_note": row.get("match_note") or row.get("reason") or "",
                "score": row.get("score", 0),
                "price_cny": float(row["price_cny"]) if isinstance(row.get("price_cny"), Decimal) else row.get("price_cny"),
                "product_status": status_label(row, product_status_language_for_price_mode(options.price_mode)),
                "export_price": export_price(row.get("price_cny"), options),
                "export_price_label": PRICE_LABELS.get(options.price_mode, ""),
                "matched_oe_codes": row.get("matched_oe_codes") or [],
                "unmatched_oe_codes": row.get("unmatched_oe_codes") or [],
                "product": row.get("product") or None,
            }
        )
    truncated = len(formatted_rows) > limits.rows
    return formatted_rows[: limits.rows], unmatched_list, truncated


def pasted_segment_codes(segment: str, catalog: ProductCatalog) -> list[str]:
    segment = segment.strip()
    if not segment or not normalize_code(segment):
        return []
    if re.search(r"\s+", segment) and catalog.match("", segment):
        return [segment]
    whitespace_codes = [part.strip() for part in re.split(r"\s+", segment) if normalize_code(part)]
    if len(whitespace_codes) > 1:
        return whitespace_codes
    return [segment]


def pasted_inquiry_codes(value: str, catalog: ProductCatalog) -> list[str]:
    text = value.strip()
    if not text:
        return []
    codes: list[str] = []
    for line in re.split(r"[\n\r\t]+", text):
        if catalog.known_bld(line):
            codes.append(line.strip())
            continue
        for group in re.split(r"[,，;；、]+", line):
            if "/" in group and catalog.known_bld(group):
                codes.append(group.strip())
            else:
                for segment in group.split("/"):
                    codes.extend(pasted_segment_codes(segment, catalog))
    return codes


def should_render_pasted_result(query: str, codes: list[str]) -> bool:
    if len(codes) > 1:
        return True
    return bool(
        codes
        and re.search(r"\s+", query.strip())
        and normalize_code(codes[0]) == normalize_code(query)
    )


def _quick_match_type(reason: str) -> str:
    if reason.startswith(("BLD NO.", "相似 BLD")):
        return "bld"
    if "品牌号码" in reason:
        return "brand"
    return "oe"


def _candidate_from_match(match: CatalogMatch) -> QuickCandidate:
    match_type = _quick_match_type(match.reason)
    label = {"bld": "BLD号", "brand": "品牌号"}.get(match_type, "OE号")
    hit_code = match.matched_codes[0] if match.matched_codes else match.bld_no
    return QuickCandidate(match, match_type, compact_text(hit_code), label)


def _add_quick_candidate(
    candidates: dict[str, QuickCandidate],
    *,
    query: str,
    row: dict,
    score: int,
    reason: str,
    match_type: str,
    hit_code: str,
    hit_label: str,
) -> None:
    bld_no = compact_text(row.get("BLD NO."))
    bld_key = bld_no.upper()
    if not bld_key:
        return
    existing = candidates.get(bld_key)
    if existing and existing.match.score >= score:
        return
    candidates[bld_key] = QuickCandidate(
        CatalogMatch(bld_no, score, reason, row, matched_codes=(query,)),
        match_type,
        compact_text(hit_code) or compact_text(query),
        hit_label,
    )


def quick_candidate_matches(catalog: ProductCatalog, query: str) -> list[QuickCandidate]:
    key = normalize_code(query)
    if len(key) < QUICK_SEARCH_MIN_LENGTH or catalog.unavailable_reason(query):
        return []
    if catalog.literal_bld(query):
        row = catalog.bld_row(query)
        assert row is not None
        bld = compact_text(row["BLD NO."])
        match = CatalogMatch(bld, 96, "BLD NO. 精准命中", row, matched_codes=(query,))
        return [QuickCandidate(match, "bld", bld, "BLD号")]
    psa_probe = psa_352x_key(query)
    if psa_probe:
        psa_match = catalog.match("", query)
        if psa_match and (psa_probe[1] or "PSA" in psa_match.reason or "3520/3521" in psa_match.reason):
            cards = []
            for row in psa_match.candidate_rows or (psa_match.row,):
                source_numbers = [(field, code) for field in ("OE NO.1", "OE NO.2")
                                  for code in split_codes(row.get(field)) if normalize_code(code) == key]
                field, hit = next(((field, code) for field, code in source_numbers if psa_352x_key(code) == psa_probe),
                                  source_numbers[0] if source_numbers else ("OE NO.1", query))
                match = CatalogMatch(compact_text(row["BLD NO."]), psa_match.score, psa_match.reason, row,
                                     matched_codes=(query,))
                brand = field == "OE NO.2"
                cards.append(QuickCandidate(match, "brand" if brand else "oe", hit, "品牌号" if brand else "OE号"))
            return cards
        if psa_probe[1]:
            return []
    candidates: dict[str, QuickCandidate] = {}
    for row, bld_no, bld_key, quick_codes in catalog.quick_search_rows:
        if key and bld_key:
            if key == bld_key:
                _add_quick_candidate(
                    candidates,
                    query=query,
                    row=row,
                    score=96,
                    reason="BLD NO. 精准命中",
                    match_type="bld",
                    hit_code=bld_no,
                    hit_label="BLD号",
                )
            elif key in bld_key:
                _add_quick_candidate(
                    candidates,
                    query=query,
                    row=row,
                    score=86,
                    reason="BLD NO. 片段命中",
                    match_type="bld",
                    hit_code=bld_no,
                    hit_label="BLD号",
                )
        for field, code, code_key in quick_codes:
            match_type = "brand" if field == "OE NO.2" else "oe"
            hit_label = "品牌号" if field == "OE NO.2" else "OE号"
            exact_reason = "品牌号码精准命中" if field == "OE NO.2" else "OE 精准命中"
            prefix_reason = "品牌号码前缀命中" if field == "OE NO.2" else "OE 前缀命中"
            partial_reason = "品牌号码片段命中" if field == "OE NO.2" else "OE 片段命中"
            if key == code_key:
                _add_quick_candidate(candidates, query=query, row=row, score=95, reason=exact_reason, match_type=match_type, hit_code=code, hit_label=hit_label)
            elif code_key.startswith(key):
                _add_quick_candidate(candidates, query=query, row=row, score=90, reason=prefix_reason, match_type=match_type, hit_code=code, hit_label=hit_label)
            elif key in code_key:
                _add_quick_candidate(candidates, query=query, row=row, score=82, reason=partial_reason, match_type=match_type, hit_code=code, hit_label=hit_label)
    if not candidates:
        match = catalog.match("", query)
        if match and match.candidate_rows:
            return [_candidate_from_match(CatalogMatch(compact_text(row["BLD NO."]), match.score,
                                                       match.reason, row, matched_codes=(query,)))
                    for row in match.candidate_rows]
        if match:
            fallback = _candidate_from_match(match)
            _add_quick_candidate(
                candidates,
                query=query,
                row=match.row,
                score=match.score,
                reason=match.reason,
                match_type=fallback.match_type,
                hit_code=fallback.hit_code,
                hit_label=fallback.hit_label,
            )
    return sorted(
        candidates.values(),
        key=lambda candidate: (-candidate.match.score, candidate.match.bld_no.upper() != query.strip().upper(), normalize_code(candidate.match.bld_no)),
    )[:QUICK_SEARCH_LIMIT]


def quick_search(catalog: ProductCatalog | None, query: str) -> list[dict]:
    if not catalog:
        return []
    codes = [query.strip()] if catalog.known_bld(query) else split_codes(query)
    if not codes and query.strip():
        codes = [query.strip()]
    results = []
    for code in codes[:20]:
        key = normalize_code(code)
        if len(key) < QUICK_SEARCH_MIN_LENGTH:
            results.append({"query": code, "product": None, "reason": "请输入至少 4 位号码", "score": 0})
            continue
        matches = quick_candidate_matches(catalog, code)
        if matches:
            for candidate in matches:
                match = candidate.match
                row = match.row
                results.append(
                    {
                        "query": code,
                        "product": {
                            "bld_no": match.bld_no,
                            "series": row.get("display_series", row.get("SERIES", "")),
                            "item": row.get("display_item", row.get("ITEM", "")),
                            "oe_no_1": row.get("OE NO.1", ""),
                            "oe_no_2": row.get("OE NO.2", ""),
                            "models": row.get("Models", ""),
                            "price_cny": row.get("price_cny"),
                            "image_path": row.get("image_path", ""),
                            "image_path_2": row.get("image_path_2", ""),
                            "image_path_3": row.get("image_path_3", ""),
                            "image_path_4": row.get("image_path_4", ""),
                            "image_path_5": row.get("image_path_5", ""),
                        },
                        "reason": match.reason,
                        "score": match.score,
                        "match_type": candidate.match_type,
                        "hit_code": candidate.hit_code,
                        "hit_label": candidate.hit_label,
                    }
                )
        else:
            results.append({"query": code, "product": None, "reason": catalog.unavailable_reason(code) or "未找到", "score": 0})
        if len(results) >= QUICK_SEARCH_LIMIT:
            break
    return results[:QUICK_SEARCH_LIMIT]
