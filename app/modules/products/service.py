from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

from app.matcher import ProductCatalog, compact_text, split_codes
from app.platform.record_revision import EditConflict, record_revision

from .catalog_import import (
    CatalogImportFileTransaction,
    CatalogImportChoices,
    CatalogImportPreview,
    CatalogImportPreviewChangedError,
    CatalogImportResult,
    CatalogImportStorage,
    build_catalog_import_preview,
    read_catalog_import,
)

from .brand_normalization import (
    BrandNormalizationPreview,
    BrandNormalizationPreviewChangedError,
    BrandNormalizationResult,
    build_brand_normalization_preview,
)
from .domain import (
    PRODUCT_OPTION_KINDS,
    ProductFilterOptions,
    ProductFilters,
    ProductOptionValue,
    ProductPage,
    ProductRecord,
    ProductStats,
    build_product_filters,
)
from .inquiry_prices import preview_prices, save_prices
from .option_values import normalized_option_values
from .ports import CatalogBootstrapPort, ProductRepository, ProductUnitOfWorkFactory


PRODUCT_OPTION_KIND_LABELS = {
    "brand": "品牌",
    "item": "产品名称",
    "product_status": "产品状态",
}


class ProductNotFoundError(LookupError):
    def __init__(self, product_id: int) -> None:
        super().__init__(f"产品 {product_id} 不存在。")
        self.product_id = product_id


class ProductVersionConflictError(RuntimeError):
    def __init__(self, product_id: int, current_updated_at: str) -> None:
        super().__init__("产品已被其他操作更新，请先重新读取后再更新单价。")
        self.product_id = product_id
        self.current_updated_at = current_updated_at


class ProductCatalogVisibilityConflictError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("产品已被其他操作更新，请刷新目录后重试。")


def _check_product_revision(repo: ProductRepository, product_id: int, revision: str | None) -> None:
    if revision is None:
        return
    repo.begin_media_write()
    current = repo.get(product_id)
    if not current or revision != record_revision(current.web_payload()):
        raise EditConflict("产品已变更或页面已过期，请重新打开产品核对。")


class ProductService:
    def __init__(
        self,
        unit_of_work_factory: ProductUnitOfWorkFactory,
        bootstrap_port: CatalogBootstrapPort,
        catalog_import_storage: CatalogImportStorage | None = None,
    ) -> None:
        self.unit_of_work_factory = unit_of_work_factory
        self.bootstrap_port = bootstrap_port
        self.catalog_import_storage = catalog_import_storage
        self._catalog_lock = Lock()
        self._catalog_version: tuple[object, ...] | None = None
        self._catalog: ProductCatalog | None = None

    def search(
        self,
        filters: Mapping[str, object] | ProductFilters,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> ProductPage:
        self.bootstrap_port()
        normalized = build_product_filters(filters)
        safe_limit = max(1, min(500, int(limit)))
        safe_offset = max(0, int(offset))
        with self.unit_of_work_factory() as unit_of_work:
            total = unit_of_work.repository.count(normalized)
            records = unit_of_work.repository.list(normalized, limit=safe_limit, offset=safe_offset)
        return ProductPage(records=records, total=total, limit=safe_limit, offset=safe_offset)

    def get(self, product_id: int) -> ProductRecord:
        with self.unit_of_work_factory() as unit_of_work:
            product = unit_of_work.repository.get(product_id)
        if product is None:
            raise ProductNotFoundError(product_id)
        return product

    def filter_options(
        self,
        filters: Mapping[str, object] | ProductFilters,
    ) -> ProductFilterOptions:
        self.bootstrap_port()
        normalized = build_product_filters(filters)
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.filter_options(normalized)

    def find_in_transaction(self, code: str, transaction: object) -> ProductRecord | None:
        product = self.unit_of_work_factory().join(transaction).get_by_bld(code)
        return product if product and product.active else None

    def find_by_bld(self, bld_no: str, *, active_only: bool = True) -> ProductRecord | None:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            product = unit_of_work.repository.get_by_bld(str(bld_no or "").strip())
        if product is None or (active_only and not product.active):
            return None
        return product

    def find_many_by_bld(self, codes: list[str], *, active_only: bool = True) -> dict[str, ProductRecord]:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            records = unit_of_work.repository.get_by_blds(list(dict.fromkeys(codes)))
        return {key: record for key, record in records.items() if not active_only or record.active}

    def stats(self) -> ProductStats:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.stats()

    def packaging(self, product_id: int, *, transaction=None, revision="", changes=None, actor="") -> dict:
        from .packaging import PACKAGING_FIELDS, packaging_values

        if changes is None:
            product = self.get(product_id)
        else:
            if not changes or transaction is None:
                raise ValueError("请提供要修改的包装字段。")
            repo = self.unit_of_work_factory().join(transaction)
            previous = repo.get(product_id)
            if not previous or record_revision(previous.web_payload()) != revision:
                raise EditConflict("产品版本已变化，请重新读取。")
            repo.update_packaging(previous, packaging_values(changes, previous.web_payload()), actor=actor)
            product = repo.get(product_id)
            assert product is not None
        return dict(bld_no=product.bld_no, revision=record_revision(product.web_payload()),
                    fields={key: getattr(product, key) for key in PACKAGING_FIELDS})

    def append_catalog_code(self, bld_no: str, code: str, kind: str, revision: str, *, actor: str,
                            transaction: object | None = None) -> bool:
        bld_no = compact_text(bld_no)
        value = code.strip()
        # This action appends exactly one number. Reject list separators rather
        # than allowing one click to register several unintended numbers.
        if not bld_no or split_codes(value) != [value] or not value:
            raise ValueError("请选择产品，并输入一个有效的客户号码。")
        if kind not in {"oe", "brand_code"}:
            raise ValueError("请选择加入 OE 号或品牌号。")
        with self._write_repository(transaction) as repository:
            if transaction is None:
                repository.begin_media_write()
            product = repository.get_by_bld(bld_no)
            if (not product or not product.active or product.bld_no != bld_no
                    or not revision or record_revision(product.web_payload()) != revision):
                raise EditConflict("所选产品已变更、停用或页面已过期，请重新选择产品。")
            appended = repository.append_catalog_code(product, value, kind, actor=actor)
        if appended and transaction is None:
            self.invalidate_catalog()
        return appended

    def _load_catalog(self) -> ProductCatalog | None:
        with self.unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.repository
            version = repository.catalog_version()
            with self._catalog_lock:
                if version == self._catalog_version:
                    return self._catalog
            # Never publish an index if another worker changed its inputs while it was being built.
            catalog: ProductCatalog | None = None
            for _ in range(3):
                snapshot, rows, inactive = repository.catalog_snapshot()
                catalog = ProductCatalog(rows, inactive_blds=inactive) if rows else None
                with self._catalog_lock:
                    if repository.catalog_version() == snapshot:
                        self._catalog = catalog
                        self._catalog_version = snapshot
                        return catalog
            # Under sustained writes, serve the last consistent snapshot for this request only.
            return catalog

    def catalog(self) -> ProductCatalog | None:
        self.bootstrap_port()
        return self._load_catalog()

    def warm_catalog(self) -> ProductCatalog | None:
        """Build the read-only in-memory index after single-process initialization."""
        return self._load_catalog()

    def invalidate_catalog(self) -> None:
        with self._catalog_lock:
            self._catalog_version = None
            self._catalog = None

    def save(
        self,
        data: Mapping[str, object],
        *,
        actor: str,
        image_files: list[tuple[int, object]] | None = None,
        drawing_file: object | None = None,
        preserve_blank_price: bool = False,
        expected_revision: str | None = None,
    ) -> ProductRecord:
        with self.unit_of_work_factory() as unit_of_work:
            if expected_revision is not None:
                repo = unit_of_work.repository
                repo.begin_media_write()
                code = compact_text(data.get("bld_no"))
                current = repo.get_by_bld(code)
                if expected_revision:
                    if not current or current.bld_no != code or expected_revision != record_revision(current.web_payload()):
                        raise EditConflict("产品已变更、改名或删除，请重新打开核对，其他人的修改已保留。")
                elif current:
                    raise EditConflict("该 BLD NO. 已存在。如需修改，请重新打开该产品的编辑页面。")
            product = unit_of_work.repository.upsert(
                data,
                actor=actor,
                preserve_blank_price=preserve_blank_price,
            )
            for slot, file in image_files or []:
                product = unit_of_work.repository.save_image(product.id, file, slot=slot, actor=actor)
            if drawing_file is not None:
                product = unit_of_work.repository.save_drawing(product.id, drawing_file, actor=actor)
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def copy_as_new(
        self,
        source_product_id: int,
        data: Mapping[str, object],
        *,
        actor: str,
        image_files: list[tuple[int, object]] | None = None,
        drawing_file: object | None = None,
        copy_drawing: bool = True,
        expected_source_revision: str | None = None,
    ) -> ProductRecord:
        target_bld_no = str(data.get("bld_no") or "").strip()
        if not target_bld_no:
            raise ValueError("BLD NO. 不能为空。")
        with self.unit_of_work_factory() as unit_of_work:
            # Reserve the writer before checking that the copy target is still unused.
            unit_of_work.repository.begin_media_write()
            source = unit_of_work.repository.get(source_product_id)
            if expected_source_revision is not None and (
                source is None or expected_source_revision != record_revision(source.web_payload())
            ):
                raise EditConflict("复制来源已变更或删除，请在新窗口核对最新资料，重新选择产品后再复制。")
            if source is None:
                raise ProductNotFoundError(source_product_id)
            if unit_of_work.repository.get_by_bld(target_bld_no) is not None:
                raise ValueError("BLD NO. 已存在，请填写新的产品型号。")
            product = unit_of_work.repository.upsert(data, actor=actor, copy_source=source)
            product = unit_of_work.repository.copy_media_from(
                source.id,
                product.id,
                actor=actor,
                image_files=image_files,
                drawing_file=drawing_file,
                copy_drawing=copy_drawing,
            )
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def rename_in_transaction(
        self, old_bld_no: str, new_bld_no: str, *, transaction: object, on_rollback: ExitStack,
        on_commit: ExitStack, actor: str, backup_path: Path,
    ) -> dict[str, int]:
        """Join the API writer and keep the original files recoverable until its commit."""
        repository = self.unit_of_work_factory().join(transaction)
        on_rollback.callback(repository.rollback_rename_media)
        on_commit.callback(self.invalidate_catalog)
        on_commit.callback(repository.finalize_rename_media)
        return repository.rename_bld_no(old_bld_no, new_bld_no, actor=actor, backup_path=backup_path)

    def rename_bld_no(
        self,
        old_bld_no: str,
        new_bld_no: str,
        *,
        actor: str,
        backup_path: Path,
        expected_revision: str | None = None,
    ) -> dict[str, int]:
        old = str(old_bld_no or "").strip()
        new = str(new_bld_no or "").strip()
        if not old or not new:
            raise ValueError("BLD NO. 不能为空。")
        with self.unit_of_work_factory() as unit_of_work:
            if expected_revision is not None:
                repository = unit_of_work.repository
                repository.begin_media_write()
                current = repository.get_by_bld(old)
                if not current or expected_revision != record_revision(current.web_payload()):
                    raise EditConflict("产品已变更或删除，请重新打开核对后再迁移型号。")
                old = current.bld_no
            try:
                counts = unit_of_work.repository.rename_bld_no(
                    old,
                    new,
                    actor=actor,
                    backup_path=backup_path,
                )
                unit_of_work.commit()
            except Exception:
                unit_of_work.repository.rollback_rename_media()
                raise
            else:
                unit_of_work.repository.finalize_rename_media()
        self.invalidate_catalog()
        return counts

    def save_drawing(self, product_id: int, file: object, *, actor: str, expected_revision: str | None = None) -> ProductRecord:
        with self.unit_of_work_factory() as unit_of_work:
            _check_product_revision(unit_of_work.repository, product_id, expected_revision)
            product = unit_of_work.repository.save_drawing(product_id, file, actor=actor)
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def delete_image(self, product_id: int, slot: int, *, actor: str, expected_revision: str | None = None) -> ProductRecord:
        with self.unit_of_work_factory() as unit_of_work:
            _check_product_revision(unit_of_work.repository, product_id, expected_revision)
            product = unit_of_work.repository.delete_image(product_id, slot, actor=actor)
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def delete_drawing(self, product_id: int, *, actor: str, expected_revision: str | None = None) -> ProductRecord:
        with self.unit_of_work_factory() as unit_of_work:
            _check_product_revision(unit_of_work.repository, product_id, expected_revision)
            product = unit_of_work.repository.delete_drawing(product_id, actor=actor)
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def deactivate(self, product_id: int, *, actor: str, expected_revision: str | None = None) -> ProductRecord:
        with self.unit_of_work_factory() as unit_of_work:
            _check_product_revision(unit_of_work.repository, product_id, expected_revision)
            product = unit_of_work.repository.deactivate(product_id, actor=actor)
            if product is None:
                raise ProductNotFoundError(product_id)
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def delete(self, product_id: int, *, actor: str, expected_revision: str | None = None) -> ProductRecord | None:
        with self.unit_of_work_factory() as unit_of_work:
            _check_product_revision(unit_of_work.repository, product_id, expected_revision)
            product = unit_of_work.repository.delete(product_id, actor=actor)
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def import_catalog(self, path: Path, *, actor: str) -> int:
        with self.unit_of_work_factory() as unit_of_work:
            imported = unit_of_work.repository.import_catalog(path, actor=actor)
            unit_of_work.commit()
        self.invalidate_catalog()
        return imported

    def catalog_import_choices(self) -> CatalogImportChoices:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            values = unit_of_work.repository.option_values()
        return CatalogImportChoices(
            series=tuple(option.value for option in values if option.kind == "brand"),
            items=tuple(option.value for option in values if option.kind == "item"),
        )

    def option_values(self) -> list[ProductOptionValue]:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.option_values()

    def option_data(self, *, managing: bool = False) -> dict:
        self.bootstrap_port()
        with self.unit_of_work_factory() as uow:
            return uow.repository.option_data(managing=managing)

    def save_bilingual_options(
        self, kind: str, revision: str, rows: list[dict], deleted_ids: list[int], *, actor: str, transaction=None,
    ) -> dict:
        with self._write_repository(transaction) as repo:
            data = repo.save_bilingual_options(kind, revision, rows, deleted_ids, actor=actor)
        if transaction is None:
            self.invalidate_catalog()
        return data

    def quick_option(self, kind: str, revision: str, en: str, zh: str, *, actor: str) -> tuple[dict, int]:
        with self.unit_of_work_factory() as uow:
            data = uow.repository.quick_option(kind, revision, en, zh, actor=actor)
            uow.commit()
        self.invalidate_catalog()
        return data

    def save_option_value(self, kind: str, value: object, *, option_id: int | None = None, actor: str) -> None:
        label = PRODUCT_OPTION_KIND_LABELS.get(kind)
        if kind not in PRODUCT_OPTION_KINDS or label is None:
            raise ValueError("未知的候选值类型。")
        normalized = normalized_option_values(kind, value, preserve_status_text=True)
        if not normalized:
            raise ValueError(f"{label}候选值不能为空。")
        with self.unit_of_work_factory() as unit_of_work:
            unit_of_work.repository.begin_option_value_write()
            if option_id is None:
                created = False
                for candidate in normalized:
                    created = unit_of_work.repository.add_option_value(kind, candidate, actor=actor) or created
                if not created:
                    raise ValueError(f"{label}“{normalized[0]}”已存在。")
            else:
                if len(normalized) != 1:
                    raise ValueError(f"{label}改名后必须恰好是一个值，请拆分为多条新增。")
                current = unit_of_work.repository.get_option_value(option_id)
                if current is None or current.kind != kind:
                    raise ValueError("候选值不存在，请刷新后重试。")
                new_value = normalized[0]
                if new_value != current.value:
                    if unit_of_work.repository.option_value_exists(kind, new_value, exclude_id=option_id):
                        raise ValueError(f"{label}“{new_value}”已存在。")
                    unit_of_work.repository.rename_option_value(option_id, new_value, actor=actor)
            unit_of_work.commit()

    def delete_option_value(self, option_id: int, *, actor: str) -> None:
        with self.unit_of_work_factory() as unit_of_work:
            removed = unit_of_work.repository.delete_option_value(option_id, actor=actor)
            if removed is None:
                raise ValueError("候选值不存在，请刷新后重试。")
            unit_of_work.commit()

    def move_option_value(self, option_id: int, direction: str, *, actor: str) -> str:
        if direction not in ("up", "down"):
            raise ValueError("未知的排序方向。")
        with self.unit_of_work_factory() as unit_of_work:
            moved = unit_of_work.repository.move_option_value(option_id, direction, actor=actor)
            if moved is None:
                raise ValueError("候选值不存在，请刷新后重试。")
            unit_of_work.commit()
            return moved.kind

    def preview_catalog_import(self, path: Path, *, include_price: bool = True) -> CatalogImportPreview:
        rows = read_catalog_import(path, choices=self.catalog_import_choices(), include_price=include_price)
        with self.unit_of_work_factory() as unit_of_work:
            products = {
                row.bld_no: product
                for row in rows
                if (product := unit_of_work.repository.get_by_bld(row.bld_no)) is not None
            }
        return build_catalog_import_preview(rows, products)

    def apply_catalog_import(
        self,
        path: Path,
        *,
        expected_digest: str,
        update_bld_nos: set[str],
        actor: str,
        include_price: bool = True,
    ) -> CatalogImportResult:
        if self.catalog_import_storage is None:
            raise RuntimeError("产品目录导入存储尚未配置。")
        preview = self.preview_catalog_import(path, include_price=include_price)
        if preview.digest != expected_digest:
            raise CatalogImportPreviewChangedError()
        update_candidates = {conflict.row.bld_no for conflict in preview.conflicts}
        unknown_updates = update_bld_nos - update_candidates
        if unknown_updates:
            raise ValueError("导入确认包含无效的冲突条目，请重新预览。")
        selected_rows = [*preview.new_rows]
        selected_rows.extend(conflict.row for conflict in preview.conflicts if conflict.row.bld_no in update_bld_nos)
        existing_bld_nos = {conflict.row.bld_no: conflict.product.bld_no for conflict in preview.conflicts}
        existing_image_references = {
            conflict.row.bld_no: conflict.product.image_path
            for conflict in preview.conflicts
            if conflict.row.bld_no in update_bld_nos
        }
        storage = self.catalog_import_storage
        transaction = CatalogImportFileTransaction(
            catalog_path=storage.catalog_path,
            image_dir=storage.image_dir,
            thumb_dir=storage.thumb_dir,
        )
        source_path = storage.catalog_path.parent / f".catalog-import-{uuid4().hex}.xlsx"
        try:
            with self.unit_of_work_factory() as unit_of_work:
                repo = unit_of_work.repository
                repo.begin_media_write()
                current = {row.bld_no: product for row in preview.rows if (product := repo.get_by_bld(row.bld_no))}
                if build_catalog_import_preview(preview.rows, current).digest != expected_digest:
                    raise CatalogImportPreviewChangedError()
                image_paths = transaction.apply_images(
                    selected_rows,
                    existing_references=existing_image_references,
                )
                for row in selected_rows:
                    data = row.values()
                    data["bld_no"] = existing_bld_nos.get(row.bld_no, row.bld_no)
                    if row.bld_no in image_paths:
                        data["image_path"] = image_paths[row.bld_no]
                    unit_of_work.repository.upsert(data, actor=actor, preserve_blank_price=not include_price)
                unit_of_work.repository.export_catalog_source(source_path)
                transaction.apply_catalog(source_path)
                unit_of_work.commit()
        except Exception:
            transaction.rollback()
            raise
        finally:
            source_path.unlink(missing_ok=True)
        transaction.finalize()
        self.invalidate_catalog()
        return CatalogImportResult(
            created_count=len(preview.new_rows),
            updated_count=len(update_bld_nos),
            kept_count=len(preview.conflicts) - len(update_bld_nos) + len(preview.unchanged_rows),
        )

    def export_catalog(
        self,
        path: Path,
        *,
        filters: Mapping[str, object] | ProductFilters,
        export_format: str,
        actor: str,
        language: str | None = None,
        include_price: bool = True,
    ) -> int:
        self.bootstrap_port()
        normalized = build_product_filters(filters)
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent, prefix=".catalog-") as directory:
            staged = Path(directory) / path.name
            with self.unit_of_work_factory() as unit_of_work:
                exported = unit_of_work.repository.export_catalog(
                    staged,
                    filters=normalized,
                    export_format=export_format,
                    language=language,
                    actor=actor,
                    include_price=include_price,
                )
                if exported:
                    # A completed workbook is published exactly once, never over another request.
                    path.hardlink_to(staged)
                    try:
                        unit_of_work.commit()
                    except BaseException:
                        if path.exists() and path.samefile(staged):
                            path.unlink()
                        raise
        return exported

    def preview_inquiry_prices(self, model: str, price: str) -> dict:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit:
            return preview_prices(unit.repository, model, price)

    def confirm_inquiry_prices(self, preview: dict, *, paired: bool, actor: str) -> list[str]:
        with self.unit_of_work_factory() as unit:
            models = save_prices(unit.repository, preview, paired, actor)
            unit.commit()
        self.invalidate_catalog()
        return models

    @contextmanager
    def _write_repository(self, transaction: object | None) -> Iterator[ProductRepository]:
        if transaction is not None:
            # API writes already have a writer lock. Bootstrapping here could need another one.
            yield self.unit_of_work_factory().join(transaction)
            return
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            yield unit_of_work.repository
            unit_of_work.commit()

    def update_price(
        self,
        product_id: int,
        *,
        price_cny: Decimal | float,
        expected_updated_at: str,
        actor: str,
        transaction: object | None = None,
    ) -> ProductRecord:
        with self._write_repository(transaction) as repository:
            product = repository.update_price(
                product_id,
                price_cny=price_cny,
                expected_updated_at=expected_updated_at,
                actor=actor,
            )
            if product is None:
                latest = repository.get(product_id)
                if latest is None:
                    raise ProductNotFoundError(product_id)
                raise ProductVersionConflictError(product_id, latest.updated_at)
        self.invalidate_catalog()
        return product

    def update_catalog_visibility(
        self, product_id: int, *, language: str, visible: bool,
        expected_visible: bool, expected_updated_at: str, actor: str,
    ) -> ProductRecord:
        if language not in {"en", "zh"} or not isinstance(visible, bool) or not isinstance(expected_visible, bool):
            raise ValueError("目录可见设置无效。")
        if not expected_updated_at or len(expected_updated_at) > 64:
            raise ValueError("缺少产品版本，请刷新目录后重试。")
        with self.unit_of_work_factory() as unit_of_work:
            if unit_of_work.repository.get(product_id) is None:
                raise ProductNotFoundError(product_id)
            product = unit_of_work.repository.update_catalog_visibility(
                product_id, language=language, visible=visible, expected_visible=expected_visible,
                expected_updated_at=expected_updated_at, actor=actor,
            )
            if product is None:
                raise ProductCatalogVisibilityConflictError()
            unit_of_work.commit()
        self.invalidate_catalog()
        return product

    def preview_brand_normalization(self) -> BrandNormalizationPreview:
        self.bootstrap_port()
        with self.unit_of_work_factory() as unit_of_work:
            changes = unit_of_work.repository.preview_brand_normalization()
        return build_brand_normalization_preview(changes)

    def normalize_brands(
        self,
        *,
        backup_path: Path,
        expected_digest: str,
        actor: str,
    ) -> BrandNormalizationResult:
        if len(expected_digest) != 64:
            raise ValueError("品牌清洗预览标记无效，请重新预览。")
        if backup_path.exists():
            raise ValueError("品牌清洗备份文件已存在，请重新预览后再试。")
        with self.unit_of_work_factory() as unit_of_work:
            initial_preview = build_brand_normalization_preview(
                unit_of_work.repository.preview_brand_normalization()
            )
            if initial_preview.digest != expected_digest:
                raise BrandNormalizationPreviewChangedError(expected_digest, initial_preview.digest)
            unit_of_work.repository.lock_brand_normalization()
            locked_preview = build_brand_normalization_preview(
                unit_of_work.repository.preview_brand_normalization()
            )
            if locked_preview.digest != expected_digest:
                raise BrandNormalizationPreviewChangedError(expected_digest, locked_preview.digest)
            unit_of_work.repository.backup_database(backup_path)
            changed_count = unit_of_work.repository.apply_brand_normalization(
                list(locked_preview.changes),
                actor=actor,
            )
            unit_of_work.commit()
        self.invalidate_catalog()
        return BrandNormalizationResult(changed_count=changed_count, backup_path=backup_path)
