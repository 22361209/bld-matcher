from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Protocol, Self

from app.matcher import ProductCatalog

from .brand_normalization import BrandNormalizationChange
from .domain import ProductFilterOptions, ProductFilters, ProductOptionValue, ProductRecord, ProductStats


class ProductRepository(Protocol):
    def list(self, filters: ProductFilters, *, limit: int, offset: int) -> list[ProductRecord]: ...

    def count(self, filters: ProductFilters) -> int: ...

    def filter_options(self, filters: ProductFilters) -> ProductFilterOptions: ...

    def get(self, product_id: int) -> ProductRecord | None: ...

    def get_by_bld(self, bld_no: str) -> ProductRecord | None: ...

    def get_by_blds(self, codes: list[str]) -> dict[str, ProductRecord]: ...

    def export_catalog_source(self, path: Path) -> None: ...

    def stats(self) -> ProductStats: ...

    def catalog_version(self) -> tuple[object, ...]: ...

    def catalog_snapshot(self) -> tuple[tuple[object, ...], list[dict], set[str]]: ...

    def upsert(
        self,
        data: Mapping[str, object],
        *,
        actor: str,
        preserve_blank_price: bool = False,
        copy_source: ProductRecord | None = None,
    ) -> ProductRecord: ...

    def update_packaging(self, product: ProductRecord, values: dict[str, str], *, actor: str) -> None: ...

    def append_catalog_code(self, product: ProductRecord, code: str, kind: str, *, actor: str) -> bool: ...

    def begin_media_write(self) -> None: ...

    def copy_media_from(
        self,
        source_product_id: int,
        target_product_id: int,
        *,
        actor: str,
        image_files: list[tuple[int, object]] | None = None,
        drawing_file: object | None = None,
        copy_drawing: bool = True,
    ) -> ProductRecord: ...

    def save_image(self, product_id: int, file: object, *, slot: int, actor: str) -> ProductRecord: ...

    def save_drawing(self, product_id: int, file: object, *, actor: str) -> ProductRecord: ...

    def delete_image(self, product_id: int, slot: int, *, actor: str) -> ProductRecord: ...

    def delete_drawing(self, product_id: int, *, actor: str) -> ProductRecord: ...

    def deactivate(self, product_id: int, *, actor: str) -> ProductRecord | None: ...

    def delete(self, product_id: int, *, actor: str) -> ProductRecord | None: ...

    def update_price(
        self,
        product_id: int,
        *,
        price_cny: Decimal | float,
        expected_updated_at: str,
        actor: str,
        inquiry_product: ProductRecord | None = None,
    ) -> ProductRecord | None: ...

    def import_catalog(self, path: Path, *, actor: str) -> int: ...

    def update_catalog_visibility(
        self, product_id: int, *, language: str, visible: bool,
        expected_visible: bool, expected_updated_at: str, actor: str,
    ) -> ProductRecord | None: ...

    def export_catalog(
        self,
        path: Path,
        *,
        filters: ProductFilters,
        export_format: str,
        actor: str,
        language: str | None = None,
        include_price: bool = True,
    ) -> int: ...

    def preview_brand_normalization(self) -> list[BrandNormalizationChange]: ...

    def apply_brand_normalization(
        self,
        changes: list[BrandNormalizationChange],
        *,
        actor: str,
    ) -> int: ...

    def backup_database(self, target_path: Path) -> None: ...

    def lock_brand_normalization(self) -> None: ...

    def rename_bld_no(
        self,
        old_bld_no: str,
        new_bld_no: str,
        *,
        actor: str,
        backup_path: Path,
    ) -> dict[str, int]: ...

    def finalize_rename_media(self) -> None: ...

    def rollback_rename_media(self) -> None: ...

    def begin_option_value_write(self) -> None: ...

    def option_data(self, *, managing: bool) -> dict: ...

    def save_bilingual_options(
        self, kind: str, revision: str, rows: list[dict], deleted_ids: list[int], *, actor: str,
    ) -> dict: ...

    def quick_option(self, kind: str, revision: str, en: str, zh: str, *, actor: str) -> tuple[dict, int]: ...

    def option_values(self) -> list[ProductOptionValue]: ...

    def get_option_value(self, option_id: int) -> ProductOptionValue | None: ...

    def option_value_exists(self, kind: str, value: str, *, exclude_id: int | None = None) -> bool: ...

    def add_option_value(self, kind: str, value: str, *, actor: str) -> bool: ...

    def rename_option_value(self, option_id: int, value: str, *, actor: str) -> ProductOptionValue | None: ...

    def delete_option_value(self, option_id: int, *, actor: str) -> ProductOptionValue | None: ...

    def move_option_value(self, option_id: int, direction: str, *, actor: str) -> ProductOptionValue | None: ...


class ProductUnitOfWork(Protocol):
    repository: ProductRepository

    def join(self, transaction: object) -> ProductRepository: ...

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type, exc, traceback) -> None: ...

    def commit(self) -> None: ...


ProductUnitOfWorkFactory = Callable[[], ProductUnitOfWork]


class CatalogBootstrapPort(Protocol):
    def __call__(self) -> None: ...


class ProductCatalogPort(Protocol):
    def catalog(self) -> ProductCatalog | None: ...
