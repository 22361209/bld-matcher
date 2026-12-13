from __future__ import annotations

import hashlib
import logging
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from time import time
from typing import cast

from .domain import (
    QUOTE_CURRENCIES,
    QUOTE_MAX_PRICE,
    CustomerQuoteHistoryRow,
    CustomerQuoteStats,
    DrawingFileReference,
    QuoteDrawingLinkView,
    QuoteFilters,
    QuoteRecord,
    QuoteStats,
    QuoteValidationError,
    build_quote_draft,
    build_quote_filters,
    clean_multiline,
    compact_text,
    drawing_link_version,
    rounded_quote_price,
)
from .ports import (
    CustomerDirectoryPort,
    CustomerDrawingDirectoryPort,
    ContractDocumentDirectoryPort,
    ImportLockBusyError,
    ImportLockPort,
    ProductCatalogPort,
    QuoteImportPort,
    QuoteRepository,
    QuoteUnitOfWorkFactory,
)


logger = logging.getLogger(__name__)
SYSTEM_MANAGED_QUOTE_FIELDS = frozenset({"quoted_by", "source_type", "quote_no"})


def _check_drawing_customer(repository: QuoteRepository, quote_id: int, customer_id: int | None) -> None:
    if repository.has_incompatible_drawing(quote_id, customer_id):
        raise QuoteValidationError(
            "quote.drawing_customer_mismatch",
            "报价行已关联其他客户的图纸，请先解除图纸关联再更换客户。",
            field="customer_name",
        )


def ensure_drawing_customer(transaction: object, quote_id: int, customer_id: int | None) -> None:
    """Check a customer reassignment inside the business import's write transaction."""
    from .factory import get_quote_service

    repository = get_quote_service().unit_of_work_factory().join(transaction)
    _check_drawing_customer(repository, quote_id, customer_id)


class QuoteNotFoundError(LookupError):
    def __init__(self, quote_id: int) -> None:
        super().__init__(f"报价记录 {quote_id} 不存在。")
        self.quote_id = quote_id


class QuoteVersionConflictError(RuntimeError):
    def __init__(self, quote_id: int, *, expected_version: int, current_version: int) -> None:
        super().__init__("报价记录已被其他请求修改，请读取最新版本后重试。")
        self.quote_id = quote_id
        self.expected_version = expected_version
        self.current_version = current_version


class QuoteImportError(ValueError):
    pass


class QuoteImportBusyError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class QuotePage:
    records: list[QuoteRecord]
    total: int
    limit: int
    offset: int


class QuoteService:
    def __init__(
        self,
        unit_of_work_factory: QuoteUnitOfWorkFactory,
        import_port: QuoteImportPort,
        import_lock_port: ImportLockPort,
        product_catalog: ProductCatalogPort,
        customer_directory: CustomerDirectoryPort,
        contract_document_directory: ContractDocumentDirectoryPort | None = None,
        customer_drawing_directory: CustomerDrawingDirectoryPort | None = None,
    ) -> None:
        self.unit_of_work_factory = unit_of_work_factory
        self.import_port = import_port
        self.import_lock_port = import_lock_port
        self.product_catalog = product_catalog
        self.customer_directory = customer_directory
        self.contract_document_directory = contract_document_directory
        self.customer_drawing_directory = customer_drawing_directory

    def _validate_product(self, bld_no: str) -> None:
        if not self.product_catalog.exists(bld_no):
            raise QuoteValidationError(
                "quote.bld_unknown",
                f"产品目录中不存在 BLD 号 {bld_no}，请先在产品目录中新增。",
                field="bld_no",
            )

    def _validate_customer(self, customer_name: str) -> int | None:
        if not self.customer_directory.exists(customer_name):
            raise QuoteValidationError(
                "quote.customer_unknown",
                f"客户 {customer_name} 未登记，请先在客户列表中新增。",
                field="customer_name",
            )
        return self.customer_directory.find_id(customer_name) if hasattr(self.customer_directory, "find_id") else None

    def _validate_targets(self, *, bld_no: str, customer_name: str) -> int | None:
        self._validate_product(bld_no)
        return self._validate_customer(customer_name)

    def list_records(
        self,
        filters: Mapping[str, object] | QuoteFilters,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> QuotePage:
        normalized = filters if isinstance(filters, QuoteFilters) else build_quote_filters(filters)
        safe_limit = max(1, min(500, int(limit)))
        safe_offset = max(0, int(offset))
        with self.unit_of_work_factory() as unit_of_work:
            total = unit_of_work.repository.count(normalized)
            records = unit_of_work.repository.list(normalized, limit=safe_limit, offset=safe_offset)
        return QuotePage(records=records, total=total, limit=safe_limit, offset=safe_offset)

    def filter_options(self, filters: Mapping[str, object] | QuoteFilters) -> dict[str, list[dict[str, object]]]:
        normalized = filters if isinstance(filters, QuoteFilters) else build_quote_filters(filters)
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.filter_options(normalized)

    def get_record(self, quote_id: int) -> QuoteRecord:
        with self.unit_of_work_factory() as unit_of_work:
            record = unit_of_work.repository.get(quote_id)
        if record is None:
            raise QuoteNotFoundError(quote_id)
        return record

    def latest(self, *, customer_name: object, bld_no: object) -> QuoteRecord | None:
        customer = clean_multiline(customer_name)
        product = compact_text(bld_no)
        if not customer or not product:
            raise QuoteValidationError(
                "quote.latest_filters_required",
                "customer_name 和 bld_no 不能为空。",
            )
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.latest(customer_name=customer, bld_no=product)

    def stats(self) -> QuoteStats:
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.stats()

    def _next_quote_no(self, repository: QuoteRepository) -> str:
        day = datetime.now().strftime("%y%m%d")
        number = repository.next_quote_no(day)
        # A deleted quote can still have a contract under its number.
        while self.contract_documents_by_quote_no(number):
            number = repository.next_quote_no(day)
        return number

    @contextmanager
    def _write_repository(self, transaction: object | None) -> Iterator[QuoteRepository]:
        if transaction is not None:
            yield self.unit_of_work_factory().join(transaction)
            return
        with self.unit_of_work_factory() as unit_of_work:
            yield unit_of_work.repository
            unit_of_work.commit()

    def create(self, data: Mapping[str, object], *, actor: str, transaction: object | None = None) -> QuoteRecord:
        with self._write_repository(transaction) as repository:
            quote_no = self._next_quote_no(repository)
            draft = build_quote_draft({**data, "quote_no": quote_no}, actor=actor)
            customer_id = self._validate_targets(bld_no=draft.bld_no, customer_name=draft.customer_name)
            draft = replace(draft, customer_id=customer_id)
            record = repository.add(draft)
            repository.audit("新增报价记录", record, actor=actor)
        return record

    def create_many(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        actor: str,
        strict: bool = False,
    ) -> tuple[list[QuoteRecord], int, str]:
        written: list[QuoteRecord] = []
        skipped = 0
        quote_no = ""
        with self.unit_of_work_factory() as unit_of_work:
            quote_no = self._next_quote_no(unit_of_work.repository)
            for data in rows:
                try:
                    draft = build_quote_draft({**data, "quote_no": quote_no}, actor=actor)
                    customer_id = self._validate_targets(bld_no=draft.bld_no, customer_name=draft.customer_name)
                    draft = replace(draft, customer_id=customer_id)
                except QuoteValidationError:
                    if strict:
                        raise
                    skipped += 1
                    continue
                record = unit_of_work.repository.add(draft)
                unit_of_work.repository.audit("新增报价记录", record, actor=actor)
                written.append(record)
            if written:
                unit_of_work.commit()
        return written, skipped, quote_no

    def records_by_quote_no(self, quote_no: object) -> list[QuoteRecord]:
        number = compact_text(quote_no)
        if not number:
            return []
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.list_by_quote_no(number)

    def sales_contract_draft(
        self,
        quote_no: object,
        quote_ids: Sequence[object],
        language: object,
    ) -> dict[str, object]:
        number = compact_text(quote_no)
        language_code = compact_text(language)
        if not language_code:
            raise QuoteValidationError(
                "quote.contract_language_required",
                "请选择销售合同语言版本。",
                field="language",
            )
        if language_code == "en-US":
            raise QuoteValidationError(
                "quote.contract_language_unavailable",
                "英文版销售合同暂未开放。",
                field="language",
            )
        if language_code != "zh-CN":
            raise QuoteValidationError(
                "quote.contract_language_invalid",
                "销售合同语言版本无效。",
                field="language",
            )
        if not number:
            raise QuoteValidationError("quote.contract_quote_required", "报价单号不能为空。", field="source_quote_no")

        selected_ids: list[int] = []
        for value in quote_ids:
            text = compact_text(value)
            if not text.isdigit():
                raise QuoteValidationError("quote.contract_selection_invalid", "报价明细选择无效。", field="quote_id")
            quote_id = int(text)
            if quote_id not in selected_ids:
                selected_ids.append(quote_id)
        if not selected_ids:
            raise QuoteValidationError(
                "quote.contract_selection_required",
                "请至少选择一条报价明细。",
                field="quote_id",
            )

        with self.unit_of_work_factory() as unit_of_work:
            records = unit_of_work.repository.list_by_quote_no(number)
            selected = [record for record in records if record.id in selected_ids]
            if len(selected) != len(selected_ids):
                raise QuoteValidationError(
                    "quote.contract_selection_mismatch",
                    "所选报价明细不属于当前报价单，请刷新后重试。",
                    field="quote_id",
                )
            customer_ids = {record.customer_id for record in selected if record.customer_id is not None}
            customer_names = {record.customer_name.strip().casefold() for record in selected}
            currencies = {record.currency.strip().upper() for record in selected}
            if len(customer_names) != 1 or len(customer_ids) > 1:
                raise QuoteValidationError(
                    "quote.contract_customer_mismatch",
                    "所选报价明细必须属于同一个客户。",
                    field="quote_id",
                )
            if len(currencies) != 1:
                raise QuoteValidationError(
                    "quote.contract_currency_mismatch",
                    "所选报价明细必须使用同一种币种。",
                    field="quote_id",
                )
            customer_id = next(iter(customer_ids), None)

        customer_id = self.customer_directory.find_active_id(customer_id, selected[0].customer_name)
        if customer_id is None:
            raise QuoteValidationError(
                "quote.contract_customer_inactive",
                f"客户 {selected[0].customer_name} 已停用或不存在，不能生成新销售合同。",
                field="quote_id",
            )

        items: list[dict[str, object]] = []
        price_kinds: set[str] = set()
        for record in selected:
            if record.tax_price is not None and record.net_price is not None:
                raise QuoteValidationError(
                    "quote.contract_price_ambiguous",
                    f"报价明细 {record.bld_no} 同时存在含税价和不含税价，无法判断合同应采用的原报价口径。",
                    field="quote_id",
                )
            if record.tax_price is not None:
                price = record.tax_price
                price_kind = "tax"
            elif record.net_price is not None:
                price = record.net_price
                price_kind = "net"
            else:
                raise QuoteValidationError(
                    "quote.contract_price_required",
                    f"报价明细 {record.bld_no} 缺少有效价格。",
                    field="quote_id",
                )
            if not math.isfinite(price):
                raise QuoteValidationError(
                    "quote.contract_price_invalid",
                    f"报价明细 {record.bld_no} 的价格必须是有限数字。",
                    field="quote_id",
                )
            if price < 0:
                raise QuoteValidationError(
                    "quote.contract_price_invalid",
                    f"报价明细 {record.bld_no} 的价格不能为负数。",
                    field="quote_id",
                )
            if price > QUOTE_MAX_PRICE:
                raise QuoteValidationError(
                    "quote.contract_price_invalid",
                    f"报价明细 {record.bld_no} 的价格数值过大。",
                    field="quote_id",
                )
            price_kinds.add(price_kind)
            original_price = Decimal(str(price))
            contract_price = rounded_quote_price(original_price)
            items.append(
                {
                    "quote_id": record.id,
                    "quote_version": record.version,
                    "product_code": record.bld_no or record.product_model,
                    "customer_code": record.customer_product_code,
                    "oe_no": "",
                    "product_name": "",
                    "models": "",
                    "quantity": "",
                    "unit_price": str(contract_price),
                    **({"original_unit_price": str(original_price)} if original_price != contract_price else {}),
                    "price_kind": price_kind,
                    "delivery_date": "",
                    "note": record.remark,
                }
            )
        price_basis = next(iter(price_kinds)) if len(price_kinds) == 1 else "mixed"
        return {
            "source_quote_no": number,
            "quote_ids": selected_ids,
            "language": language_code,
            "currency": next(iter(currencies)),
            "customer_id": customer_id,
            "customer_name": selected[0].customer_name,
            "price_basis": price_basis,
            "items": items,
        }

    def contract_documents_by_quote_no(self, quote_no: object) -> list[dict[str, object]]:
        number = compact_text(quote_no)
        if not number or self.contract_document_directory is None:
            return []
        return self.contract_document_directory.list_by_quote_no(number)

    def _drawing_directory(self) -> CustomerDrawingDirectoryPort:
        if self.customer_drawing_directory is None:
            raise QuoteValidationError(
                "quote.drawing_directory_unavailable",
                "客户图纸功能暂不可用，请稍后重试。",
            )
        return self.customer_drawing_directory

    def _resolve_record_customer_id(self, record: QuoteRecord) -> int | None:
        if record.customer_id is not None:
            return record.customer_id
        resolver = cast("Callable[[str], int | None] | None", getattr(self.customer_directory, "find_id", None))
        return resolver(record.customer_name) if callable(resolver) else None

    def _drawing_reference(self, drawing_file_id: object) -> DrawingFileReference:
        file_id_text = compact_text(drawing_file_id)
        file_id = int(file_id_text) if file_id_text.isdigit() else 0
        reference = self._drawing_directory().file_references([file_id]).get(file_id) if file_id else None
        if reference is None:
            raise QuoteValidationError(
                "quote.drawing_file_unknown",
                "图纸文件不存在，请刷新后重试。",
                field="drawing_file_id",
            )
        return reference

    def link_drawing(self, quote_id: int, drawing_file_id: object, *, actor: str) -> QuoteRecord:
        with self.unit_of_work_factory() as unit_of_work:
            record = unit_of_work.repository.lock_for_edit(quote_id)
            if record is None:
                raise QuoteNotFoundError(quote_id)
            reference = self._drawing_reference(drawing_file_id)
            customer_id = self._resolve_record_customer_id(record)
            if customer_id is None or reference.customer_id != customer_id:
                raise QuoteValidationError(
                    "quote.drawing_customer_mismatch",
                    "所选图纸不属于该报价行的客户，不能关联。",
                    field="drawing_file_id",
                )
            if not unit_of_work.repository.link_drawing(quote_id, reference.file_id, actor=actor):
                if unit_of_work.repository.get(quote_id) is None:
                    raise QuoteNotFoundError(quote_id)
                raise QuoteValidationError(
                    "quote.drawing_file_unknown",
                    "图纸文件不存在，请刷新后重试。",
                    field="drawing_file_id",
                )
            unit_of_work.repository.audit("关联报价图纸", record, actor=actor)
            unit_of_work.commit()
        return record

    def unlink_drawing(self, quote_id: int, link_id: int, *, actor: str) -> QuoteRecord:
        with self.unit_of_work_factory() as unit_of_work:
            record = unit_of_work.repository.get(quote_id)
            if record is None:
                raise QuoteNotFoundError(quote_id)
            if not unit_of_work.repository.unlink_drawing(quote_id, int(link_id)):
                raise QuoteValidationError(
                    "quote.drawing_link_unknown",
                    "图纸关联不存在或已解除，请刷新后重试。",
                )
            unit_of_work.repository.audit("解除报价图纸关联", record, actor=actor)
            unit_of_work.commit()
        return record

    def drawing_links_by_quote_no(self, quote_no: object) -> dict[int, list[QuoteDrawingLinkView]]:
        return self.records_with_drawings(quote_no)[1]

    def records_with_drawings(
        self, quote_no: object,
    ) -> tuple[list[QuoteRecord], dict[int, list[QuoteDrawingLinkView]]]:
        number = compact_text(quote_no)
        if not number:
            return [], {}
        if self.customer_drawing_directory is None:
            return self.records_by_quote_no(number), {}
        with self.unit_of_work_factory() as unit_of_work:
            records, links = unit_of_work.repository.detail_snapshot(number)
        file_ids = [link.drawing_file_id for record_links in links.values() for link in record_links]
        references = self.customer_drawing_directory.file_references(file_ids)
        result: dict[int, list[QuoteDrawingLinkView]] = {}
        for record in records:
            views: list[QuoteDrawingLinkView] = []
            result[record.id] = views
            if not links.get(record.id):
                continue
            customer_id = self._resolve_record_customer_id(record)
            for link in links[record.id]:
                reference = references.get(link.drawing_file_id)
                # Keep a way to unlink historical mismatches without showing the wrong document.
                if reference is None or reference.customer_id != customer_id:
                    reference = None
                views.append(QuoteDrawingLinkView(link=link, file=reference))
        return records, result

    def drawing_link_options_by_quote_no(self, quote_no: object) -> dict[int, list[dict[str, object]]]:
        return self.drawing_link_options_for_records(self.records_by_quote_no(quote_no))

    def drawing_link_options_for_records(self, records: Sequence[QuoteRecord]) -> dict[int, list[dict[str, object]]]:
        if self.customer_drawing_directory is None:
            return {}
        options_by_customer: dict[int, list[dict[str, object]]] = {}
        options: dict[int, list[dict[str, object]]] = {}
        for record in records:
            customer_id = self._resolve_record_customer_id(record)
            if customer_id is None:
                options[record.id] = []
                continue
            if customer_id not in options_by_customer:
                options_by_customer[customer_id] = self.customer_drawing_directory.linkable_versions(customer_id)
            options[record.id] = options_by_customer[customer_id]
        return options

    def customer_summaries(self, customers: Sequence[tuple[int, str]]) -> dict[int, CustomerQuoteStats]:
        if not customers:
            return {}
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.customer_summaries(customers)

    def customer_quote_history(
        self,
        customer_id: int,
        customer_name: str,
        *,
        limit: int = 50,
    ) -> list[CustomerQuoteHistoryRow]:
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.customer_history(
                int(customer_id),
                str(customer_name),
                limit=max(1, min(200, int(limit))),
            )

    def customer_product_options(self, customer_id: int, customer_name: str) -> list[dict[str, str]]:
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.customer_product_options(int(customer_id), str(customer_name))

    def rename_customer_references(
        self, customer_id: int, old_name: object, new_name: object, *, transaction: object | None = None
    ) -> int:
        previous = clean_multiline(old_name)
        replacement = clean_multiline(new_name)
        if not previous or not replacement:
            raise QuoteValidationError(
                "quote.customer_rename_invalid",
                "客户改名前后的名称不能为空。",
                field="customer_name",
            )
        with self._write_repository(transaction) as repository:
            return repository.rename_customer_references(int(customer_id), previous, replacement)

    def update(
        self,
        quote_id: int,
        data: Mapping[str, object],
        *,
        actor: str,
        expected_version: int,
        transaction: object | None = None,
    ) -> QuoteRecord:
        with self._write_repository(transaction) as repository:
            before = repository.lock_for_edit(quote_id)
            if before is None:
                raise QuoteNotFoundError(quote_id)
            if expected_version != before.version:
                raise QuoteVersionConflictError(
                    quote_id,
                    expected_version=expected_version,
                    current_version=before.version,
                )
            immutable_fields = SYSTEM_MANAGED_QUOTE_FIELDS.intersection(data)
            if immutable_fields:
                raise QuoteValidationError(
                    "quote.system_fields_immutable",
                    "quoted_by、source_type 和 quote_no 由系统维护，不能修改。",
                    field=sorted(immutable_fields)[0],
                )
            draft = build_quote_draft(data, actor=actor, existing=before)
            self._validate_product(draft.bld_no)
            same_customer = clean_multiline(draft.customer_name).casefold() == clean_multiline(
                before.customer_name
            ).casefold()
            if same_customer:
                draft = replace(
                    draft,
                    customer_id=before.customer_id,
                    customer_name=before.customer_name,
                )
            else:
                draft = replace(
                    draft,
                    customer_id=self._validate_customer(draft.customer_name),
                )
                _check_drawing_customer(repository, quote_id, draft.customer_id)
            after = repository.update(
                quote_id,
                draft,
                expected_version=before.version,
            )
            if after is None:
                current = repository.get(quote_id)
                raise QuoteVersionConflictError(
                    quote_id,
                    expected_version=before.version,
                    current_version=current.version if current else before.version + 1,
                )
            if before.payload() != after.payload():
                repository.add_revision(before, after, actor=actor)
                repository.audit("修正报价记录", after, actor=actor)
        return after

    def deletion_links(self, records: Sequence[QuoteRecord]) -> dict[int, tuple[int, str]]:
        with self.unit_of_work_factory() as unit_of_work:
            links = unit_of_work.repository.drawing_links([record.id for record in records])
        return {key: (len(items), drawing_link_version(items)) for key, items in links.items() if items}

    def delete(
        self, quote_id: int, *, actor: str, expected_version: int | None = None, expected_drawings: str = "",
    ) -> QuoteRecord:
        with self.unit_of_work_factory() as unit_of_work:
            before = unit_of_work.repository.lock_for_edit(quote_id)
            if before is None:
                raise QuoteNotFoundError(quote_id)
            if expected_version is not None and expected_version != before.version:
                raise QuoteVersionConflictError(
                    quote_id, expected_version=expected_version, current_version=before.version
                )
            if expected_version is not None:
                links = unit_of_work.repository.drawing_links([quote_id]).get(quote_id, [])
                if expected_drawings != drawing_link_version(links):
                    raise QuoteVersionConflictError(
                        quote_id, expected_version=expected_version, current_version=before.version
                    )
            record = unit_of_work.repository.delete(quote_id)
            if record is None:
                raise QuoteNotFoundError(quote_id)
            unit_of_work.repository.audit("删除报价记录", record, actor=actor)
            unit_of_work.commit()
        return record

    def preview_import(self, path: Path, *, customer_name: object, currency: object) -> dict:
        customer = clean_multiline(customer_name)
        currency_code = compact_text(currency).upper()
        if not customer:
            raise QuoteValidationError("quote.customer_required", "请填写客户名称。", field="customer_name")
        if currency_code not in QUOTE_CURRENCIES:
            raise QuoteValidationError("quote.invalid_currency", "请选择币种。", field="currency")
        if not self.customer_directory.exists(customer):
            raise QuoteValidationError(
                "quote.customer_unknown",
                f"客户 {customer} 未登记，请先在客户列表中新增。",
                field="customer_name",
            )
        try:
            preview = self.import_port.parse(path, customer_name=customer, currency=currency_code)
        except QuoteValidationError:
            raise
        except Exception as exc:
            logger.exception("Quote import preview parsing failed")
            raise QuoteImportError("无法解析报价文件，请检查文件内容和格式。") from exc
        rows = preview["rows"]
        if not rows:
            return preview
        requested = {row["bld_no"] for row in rows if row.get("status") == "valid"}
        with self.unit_of_work_factory() as unit:
            client, products = unit.repository.import_targets(customer, requested)
        rows[0].update(_issued=time(), _customer=client)
        for row in rows:
            if row.get("status") != "valid":
                continue
            bld_no = str(row.get("bld_no") or "").strip()
            try:
                identity = products.get(bld_no.upper())
                if not identity:
                    raise QuoteValidationError(
                        "quote.bld_unknown", f"产品目录中不存在 BLD 号 {bld_no} 或编号不唯一，请核对。", field="bld_no",
                    )
                if not client:
                    raise QuoteValidationError("quote.customer_unknown", "客户已变更，请重新预览。")
                draft = build_quote_draft(row, actor="preview")
                row.update(_product=identity, tax_price=draft.tax_price, net_price=draft.net_price, quote_date=draft.quote_date)
            except QuoteValidationError as exc:
                row["status"] = "invalid"
                row["error"] = str(exc)
                preview["counts"]["valid"] -= 1
                preview["counts"]["invalid"] += 1
        return preview

    def encode_import_rows(self, rows: list[dict]) -> str:
        return self.import_port.encode(rows)

    def apply_import_payload(self, payload: str, *, actor: str) -> tuple[int, int]:
        _, imported, skipped, _ = self.confirm_import(payload, actor=actor)
        return imported, skipped

    def confirm_import(self, payload: str, *, actor: str) -> tuple[str, int, int, bool]:
        key = hashlib.sha256(payload.encode()).hexdigest()
        try:
            with self.unit_of_work_factory() as unit:
                previous = unit.repository.begin_import(key)
                try:
                    rows = self.import_port.decode(payload)
                except (ValueError, KeyError, OSError, TypeError) as exc:
                    raise QuoteImportError("预览已过期或源文件已变化，请重新预览。") from exc
                if previous is not None:
                    return *previous, True
                with self.import_lock_port(actor, "报价记录批量导入"):
                    result = self._apply_import_rows(unit.repository, rows, actor=actor)
                    unit.repository.finish_import(key, *result)
                    unit.commit()
                    return *result, False
        except ImportLockBusyError as exc:
            raise QuoteImportBusyError(str(exc)) from exc

    def _apply_import_rows(self, repository: QuoteRepository, rows: list[dict], *, actor: str) -> tuple[str, int, int]:
        eligible = [row for row in rows if row.get("status") == "valid"]
        customer_id = None
        if eligible and "_customer" in rows[0]:
            client, products = repository.import_targets(eligible[0]["customer_name"], {r["bld_no"] for r in eligible})
            if not client or client != rows[0]["_customer"]:
                raise QuoteImportError("客户已变更，请重新预览。")
            customer_id = client[0]
            for row in eligible:
                if not row.get("_product") or products.get(row["bld_no"].upper()) != row["_product"]:
                    raise QuoteImportError(f"第 {row['row']} 行产品已变更，请重新预览。")
        quote_no = ""
        imported = 0
        for row in eligible:
            values = dict(row, quoted_by=actor, source_type="excel", source_text="", attachment_path="")
            try:
                draft = build_quote_draft(values, actor=actor)
                target = customer_id or self._validate_targets(bld_no=draft.bld_no, customer_name=draft.customer_name)
            except QuoteValidationError:
                if customer_id:
                    raise
                continue
            if not quote_no:
                quote_no = self._next_quote_no(repository)
            record = repository.add(replace(draft, customer_id=target, quote_no=quote_no))
            repository.audit("新增报价记录", record, actor=actor)
            imported += 1
        return quote_no, imported, len(rows) - imported
