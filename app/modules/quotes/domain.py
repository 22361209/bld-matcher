from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TypedDict

from app.modules.exact_money import exact_real, fraction, quantize


QUOTE_CURRENCIES = frozenset({"CNY", "USD", "EUR"})
QUOTE_SOURCE_TYPES = frozenset({"manual", "api", "excel", "wechat", "pdf", "image"})
QUOTE_MAX_PRICE = 999_999_999_999.9999
QUOTE_COLUMN_FILTER_FIELDS = frozenset(
    {
        "quote_no",
        "quote_date",
        "customer_name",
        "bld_no",
        "customer_product_code",
        "tax_price",
        "net_price",
        "currency",
        "quoted_by",
        "source_type",
        "remark",
    }
)


class QuoteValidationError(ValueError):
    def __init__(self, code: str, message: str, *, field: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


class CustomerQuoteStats(TypedDict):
    quote_count: int
    product_count: int
    latest_quote_date: str


class CustomerQuoteHistoryRow(TypedDict):
    quote_no: str
    quote_date: str
    line_count: int
    product_count: int
    currency: str
    quoted_by: str


@dataclass(frozen=True, slots=True)
class QuoteRecord:
    id: int
    customer_id: int | None
    customer_name: str
    bld_no: str
    customer_product_code: str
    product_model: str
    tax_price: float | None
    net_price: float | None
    currency: str
    moq: int | None
    quote_date: str
    quoted_by: str
    source_type: str
    source_text: str
    attachment_path: str
    remark: str
    quote_no: str
    version: int
    created_at: str
    updated_at: str

    def payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "customer_id": self.customer_id,
            "customer_name": self.customer_name,
            "bld_no": self.bld_no,
            "customer_product_code": self.customer_product_code,
            "product_model": self.product_model,
            "tax_price": self.tax_price,
            "net_price": self.net_price,
            "currency": self.currency,
            "moq": self.moq,
            "quote_date": self.quote_date,
            "quoted_by": self.quoted_by,
            "source_type": self.source_type,
            "source_text": self.source_text,
            "attachment_path": self.attachment_path,
            "remark": self.remark,
            "quote_no": self.quote_no,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def api_payload(self) -> dict[str, object]:
        payload = self.payload()
        payload.pop("attachment_path")
        payload.pop("customer_id")
        return payload


@dataclass(frozen=True, slots=True)
class QuoteDraft:
    customer_id: int | None
    customer_name: str
    bld_no: str
    customer_product_code: str
    product_model: str
    tax_price: float | None
    net_price: float | None
    currency: str
    moq: int | None
    quote_date: str
    quoted_by: str
    source_type: str
    source_text: str
    attachment_path: str
    remark: str
    quote_no: str
    created_at: str
    updated_at: str

    def storage_values(self) -> dict[str, object]:
        return {
            field: getattr(self, field)
            for field in (
                "customer_id",
                "customer_name",
                "bld_no",
                "customer_product_code",
                "product_model",
                "tax_price",
                "net_price",
                "currency",
                "moq",
                "quote_date",
                "quoted_by",
                "source_type",
                "source_text",
                "attachment_path",
                "remark",
                "quote_no",
                "created_at",
                "updated_at",
            )
        }


@dataclass(frozen=True, slots=True)
class QuoteFilters:
    customer_name: str = ""
    bld_no: str = ""
    date_from: str = ""
    date_to: str = ""
    currency: str = ""
    quoted_by: str = ""
    quote_no: str = ""
    column_filters: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, str]:
        return {
            "customer_name": self.customer_name,
            "bld_no": self.bld_no,
            "date_from": self.date_from,
            "date_to": self.date_to,
            "currency": self.currency,
            "quoted_by": self.quoted_by,
            "quote_no": self.quote_no,
        }


@dataclass(frozen=True, slots=True)
class QuoteStats:
    total: int
    customers: int
    models: int

    def as_dict(self) -> dict[str, int]:
        return {"total": self.total, "customers": self.customers, "models": self.models}


@dataclass(frozen=True, slots=True)
class DrawingFileReference:
    file_id: int
    customer_id: int
    group_id: int
    direction: str
    direction_label: str
    title: str
    version_no: int
    revision_label: str
    original_name: str
    current_version: int
    previewable: bool

    @property
    def has_newer_version(self) -> bool:
        return self.current_version > self.version_no


@dataclass(frozen=True, slots=True)
class QuoteDrawingLink:
    id: int
    quote_record_id: int
    drawing_file_id: int
    created_by: str
    created_at: str


def drawing_link_version(links: Sequence[QuoteDrawingLink]) -> str:
    if not links:
        return ""
    pairs = sorted((link.id, link.quote_record_id, link.drawing_file_id) for link in links)
    return hashlib.sha256(str(pairs).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class QuoteDrawingLinkView:
    link: QuoteDrawingLink
    file: DrawingFileReference | None


def compact_text(value: object) -> str:
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", "" if value is None else str(value)).strip()


def clean_multiline(value: object) -> str:
    text = "" if value is None else str(value)
    lines = [compact_text(line) for line in text.replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def _value(data: Mapping[str, object], field: str, existing: QuoteRecord | None, default: object = "") -> object:
    if field in data:
        return data.get(field)
    if existing is not None:
        return getattr(existing, field)
    return default


def rounded_quote_price(value: Decimal) -> Decimal:
    return quantize(fraction(value), 4)


def quote_price_text(value: object) -> str:
    """Use the contract's rounding for both display and column grouping."""
    if value is None:
        return ""
    try:
        price = Decimal(str(value))
        if price.is_finite():
            return format(rounded_quote_price(price), "f")
    except (InvalidOperation, ValueError):
        pass
    return "无效单价"


def _optional_price(data: Mapping[str, object], field: str, existing: QuoteRecord | None) -> float | None:
    previous = getattr(existing, field) if existing is not None else None
    if field not in data:
        return previous
    value = data[field]
    text = compact_text(value)
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise QuoteValidationError(f"quote.invalid_{field}", f"{field} 必须是数字。", field=field) from exc
    if not parsed.is_finite():
        raise QuoteValidationError(f"quote.invalid_{field}", f"{field} 必须是有限数字。", field=field)
    if parsed < 0:
        raise QuoteValidationError(f"quote.invalid_{field}", f"{field} 不能为负数。", field=field)
    if parsed > Decimal(str(QUOTE_MAX_PRICE)):
        raise QuoteValidationError(f"quote.invalid_{field}", f"{field} 数值过大。", field=field)
    # The web edit dialog submits all fields, including unchanged legacy prices.
    if previous is not None and parsed == Decimal(str(previous)):
        return previous
    try:
        return exact_real(rounded_quote_price(parsed), "报价单价")
    except ValueError as exc:
        raise QuoteValidationError(f"quote.invalid_{field}", str(exc), field=field) from exc


def _moq(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise QuoteValidationError("quote.invalid_moq", "moq 必须是整数。", field="moq") from exc
    if parsed < 0:
        raise QuoteValidationError("quote.invalid_moq", "moq 不能小于 0。", field="moq")
    return parsed


def _record_date(value: object, *, now: datetime) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    text = compact_text(value)
    if not text:
        return now.strftime("%Y-%m-%d")
    for date_format in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, date_format).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise QuoteValidationError("quote.invalid_date", f"日期格式不正确：{text}", field="quote_date")


def build_quote_draft(
    data: Mapping[str, object],
    *,
    actor: str = "",
    existing: QuoteRecord | None = None,
    now: datetime | None = None,
) -> QuoteDraft:
    timestamp = now or datetime.now()
    timestamp_text = timestamp.strftime("%Y-%m-%d %H:%M:%S")
    customer_name = clean_multiline(_value(data, "customer_name", existing))
    bld_default = _value(data, "product_model", existing)
    bld_no = compact_text(_value(data, "bld_no", existing, bld_default))
    if not customer_name:
        raise QuoteValidationError("quote.customer_required", "customer_name 不能为空。", field="customer_name")
    if not bld_no:
        raise QuoteValidationError("quote.bld_required", "bld_no 不能为空。", field="bld_no")

    tax_price = _optional_price(data, "tax_price", existing)
    net_price = _optional_price(data, "net_price", existing)
    if tax_price is None and net_price is None:
        raise QuoteValidationError(
            "quote.price_required",
            "tax_price 或 net_price 至少填写一个。",
            field="tax_price",
        )

    currency = compact_text(_value(data, "currency", existing, "CNY")).upper()
    if currency not in QUOTE_CURRENCIES:
        raise QuoteValidationError(
            "quote.invalid_currency",
            "currency 只允许 CNY/USD/EUR。",
            field="currency",
        )
    source_type = compact_text(_value(data, "source_type", existing, "manual")).lower()
    if source_type not in QUOTE_SOURCE_TYPES:
        raise QuoteValidationError(
            "quote.invalid_source_type",
            "source_type 只允许 manual/api/excel/wechat/pdf/image。",
            field="source_type",
        )

    return QuoteDraft(
        customer_id=existing.customer_id if existing else None,
        customer_name=customer_name,
        bld_no=bld_no,
        customer_product_code=compact_text(_value(data, "customer_product_code", existing)),
        product_model=bld_no,
        tax_price=tax_price,
        net_price=net_price,
        currency=currency,
        moq=_moq(_value(data, "moq", existing, None)),
        quote_date=_record_date(_value(data, "quote_date", existing, None), now=timestamp),
        quoted_by=compact_text(_value(data, "quoted_by", existing, actor)),
        source_type=source_type,
        source_text=clean_multiline(_value(data, "source_text", existing)),
        # The generated relative path must round-trip byte-for-byte, including repeated spaces.
        attachment_path=str(_value(data, "attachment_path", existing) or ""),
        remark=clean_multiline(_value(data, "remark", existing)),
        quote_no=compact_text(_value(data, "quote_no", existing)),
        created_at=existing.created_at if existing else timestamp_text,
        updated_at=timestamp_text,
    )


def build_quote_filters(data: Mapping[str, object]) -> QuoteFilters:
    currency = compact_text(data.get("currency")).upper()
    if currency and currency not in QUOTE_CURRENCIES:
        raise QuoteValidationError(
            "quote.invalid_currency",
            "currency 只允许 CNY/USD/EUR。",
            field="currency",
        )
    now = datetime.now()
    date_from = _record_date(data.get("date_from"), now=now) if compact_text(data.get("date_from")) else ""
    date_to = _record_date(data.get("date_to"), now=now) if compact_text(data.get("date_to")) else ""
    if date_from and date_to and date_from > date_to:
        raise QuoteValidationError(
            "quote.invalid_date_range",
            "date_from 不能晚于 date_to。",
            field="date_from",
        )
    raw_column_filters = data.get("column_filters", {})
    column_filters: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_column_filters, Mapping):
        for field, raw_values in raw_column_filters.items():
            if field not in QUOTE_COLUMN_FILTER_FIELDS:
                continue
            values = (
                raw_values if isinstance(raw_values, Sequence) and not isinstance(raw_values, str) else (raw_values,)
            )
            normalized = tuple(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
            if normalized:
                column_filters[field] = normalized
    return QuoteFilters(
        customer_name=compact_text(data.get("customer_name")),
        bld_no=compact_text(data.get("bld_no") or data.get("product_model")),
        date_from=date_from,
        date_to=date_to,
        currency=currency,
        quoted_by=compact_text(data.get("quoted_by")),
        quote_no=compact_text(data.get("quote_no")),
        column_filters=column_filters,
    )
