from __future__ import annotations

import sqlite3
import tarfile
from collections.abc import Collection
from pathlib import Path
from typing import IO

from ._date_changes import DateRange, Selection
from ._authorization import SyncAccess

from ._comparison import media_summary, normalized_incoming
from ._database_apply import resolve_quote_customers
from ._database_apply import apply_package
from ._media_transaction import (
    atomic_copy,
    atomic_copy_stream,
    copy_requested_media,
    restore_media,
)
from ._package_archive import add_media_directory, export_package, package_datasets, read_package
from ._preview import preview_package
from ._product_image_transfer import apply_product_images
from ._schema import DATASETS, PACKAGE_SUFFIX
from app.helpers import clear_product_image_caches


__all__ = ("DATASETS", "PACKAGE_SUFFIX", "BusinessSyncRepository")


class BusinessSyncRepository:
    """Compatibility facade for the decomposed business-sync infrastructure."""

    def __init__(
        self,
        database_path: Path,
        *,
        drawing_dir: Path | None = None,
        image_dir: Path | None = None,
        material_drawing_dir: Path | None = None,
        development_file_dir: Path | None = None,
        allow_development: bool = True,
        allow_costing: bool = False,
        allow_catalog_prices: bool = True,
        allow_drawings: bool = True,
        access: SyncAccess | None = None,
    ) -> None:
        self.database_path = database_path
        self.access = access
        self.development_file_dir = development_file_dir
        self.allow_development = allow_development
        self.allow_costing = allow_costing
        self.allow_catalog_prices = allow_catalog_prices
        self.allow_drawings = allow_drawings
        self.media_dirs = {
            "drawings": drawing_dir,
            "product_images": image_dir,
            "material_drawings": material_drawing_dir,
        }

    def export(
        self,
        *,
        output_path: Path,
        selected: tuple[str, ...],
        actor: str,
        include_drawings: bool = False,
        include_images: bool = False,
        include_material_drawings: bool = False,
        date_range: DateRange | None = None,
    ) -> Path:
        if self.access is not None:
            self.access.check(selected, self._requested_drawings(include_drawings, include_material_drawings))
        self._check_catalog_access("products" in selected, include_drawings)
        if "development" in selected and not self.allow_development:
            raise ValueError("没有开发资料及文件访问权限。")
        if "costing" in selected and not self.allow_costing:
            raise ValueError("没有成本核算查看权限。")
        return export_package(
            self.database_path,
            output_path=output_path,
            selected=selected,
            date_range=date_range,
            actor=actor,
            include_drawings=include_drawings,
            include_images=include_images,
            include_material_drawings=include_material_drawings,
            product_image_dir=self.media_dirs["product_images"],
            product_drawing_dir=self.media_dirs["drawings"],
            development_file_dir=self.development_file_dir,
            add_media_directory_fn=self._add_media_directory,
            read_package_fn=self.read,
        )

    def _add_media_directory(self, archive: tarfile.TarFile, key: str) -> int:
        return add_media_directory(archive, key, self.media_dirs)

    @staticmethod
    def read(package_path: Path) -> tuple[dict[str, object], dict[str, list[dict[str, object]]]]:
        return read_package(package_path)

    package_datasets = staticmethod(package_datasets)

    def _check_catalog_access(self, products: bool, drawings: bool) -> None:
        if products and not self.allow_catalog_prices:
            raise ValueError("没有同步产品目录价格的权限。")
        if drawings and not self.allow_drawings:
            raise ValueError("没有产品图纸查看权限。")

    @staticmethod
    def _requested_drawings(products: bool, materials: bool) -> set[str]:
        return {key for key, selected in (("drawings", products), ("material_drawings", materials)) if selected}

    def _read_for_import(self, snapshot: Path, *, write: bool = False) -> tuple[dict[str, object], dict[str, list[dict[str, object]]]]:
        # The uploaded path may have changed since the preliminary route check.
        # Enforce the request's rights on the private, validated import snapshot.
        manifest, payload = self.read(snapshot)
        media = manifest.get("media")
        if self.access is not None:
            included = {key for key, selected in media.items() if selected is True} if isinstance(media, dict) else set()
            self.access.check(payload, included, write=write)
        self._check_catalog_access("products" in payload, isinstance(media, dict) and media.get("drawings") is True)
        return manifest, payload

    def preview(self, package_path: Path, *, permitted_deletions: Collection[str] = ()) -> dict[str, object]:
        return preview_package(
            self.database_path,
            package_path,
            read_package_fn=self._read_for_import,
            media_dirs=self.media_dirs,
            normalized_incoming_fn=self._normalized_incoming,
            permitted_deletions=permitted_deletions,
            media_summary_fn=self._media_summary,
            development_file_dir=self.development_file_dir,
            allow_development=self.allow_development,
            allow_costing=self.allow_costing,
            access=self.access,
        )

    @staticmethod
    def _normalized_incoming(key: str, incoming: object) -> dict[str, object]:
        return normalized_incoming(key, incoming)

    @staticmethod
    def _media_summary(manifest: dict[str, object]) -> dict[str, object]:
        return media_summary(manifest)

    @staticmethod
    def _resolve_quote_customers(
        connection: sqlite3.Connection,
        payload: dict[str, list[dict[str, object]]],
        mappings: dict[str, str | None],
        customer_ids: dict[str, str],
    ) -> None:
        resolve_quote_customers(connection, payload, mappings, customer_ids)

    def apply(
        self,
        package_path: Path,
        *,
        backup_path: Path,
        actor: str,
        expected_token: str,
        selected_conflicts: dict[str, set[str]],
        customer_mappings: dict[str, str | None] | None = None,
        include_drawings: bool = False,
        include_images: bool = False,
        include_material_drawings: bool = False,
        deactivate_local_only: bool = False,
        selected_deletions: Selection | None = None,
        permitted_deletions: Collection[str] = (),
    ) -> dict[str, dict[str, int]]:
        if self.access is not None:
            self.access.check((), self._requested_drawings(include_drawings, include_material_drawings), write=True)
            permitted_deletions = set(permitted_deletions).intersection(self.access.deletions())
        return apply_package(
            self.database_path,
            package_path,
            backup_path=backup_path,
            actor=actor,
            expected_token=expected_token,
            selected_conflicts=selected_conflicts,
            customer_mappings=customer_mappings or {},
            include_drawings=include_drawings,
            include_images=include_images,
            include_material_drawings=include_material_drawings,
            deactivate_local_only=deactivate_local_only,
            selected_deletions=selected_deletions or {},
            permitted_deletions=permitted_deletions,
            read_package_fn=lambda snapshot: self._read_for_import(snapshot, write=True),
            media_dirs=self.media_dirs,
            normalized_incoming_fn=self._normalized_incoming,
            media_copy_fn=self._copy_requested_media,
            media_restore_fn=self._restore_media,
            product_image_apply_fn=self._apply_product_images,
            resolve_quote_customers_fn=self._resolve_quote_customers,
            development_file_dir=self.development_file_dir,
            allow_development=self.allow_development,
            allow_costing=self.allow_costing,
            access=self.access,
        )

    def _copy_requested_media(
        self,
        package_path: Path,
        manifest: dict[str, object],
        requests: dict[str, bool],
        backup_root: Path,
        changes: list[tuple[Path, Path | None]],
    ) -> None:
        copy_requested_media(
            package_path,
            manifest,
            requests,
            backup_root,
            changes,
            media_dirs=self.media_dirs,
            media_summary=self._media_summary,
            atomic_copy_fn=self._atomic_copy,
            atomic_copy_stream_fn=self._atomic_copy_stream,
        )
        if requests.get("product_images"):
            clear_product_image_caches()

    def _apply_product_images(
        self,
        connection: sqlite3.Connection,
        package_path: Path,
        manifest: dict[str, object],
        backup_root: Path,
        changes: list[tuple[Path, Path | None]],
        previous_revisions: dict[str, str],
    ) -> int:
        image_dir = self.media_dirs["product_images"]
        if image_dir is None:
            raise ValueError("当前系统未配置产品图片目录。")
        count = apply_product_images(connection, package_path, manifest, image_dir, backup_root, changes, previous_revisions)
        clear_product_image_caches()
        return count

    @staticmethod
    def _atomic_copy(source: Path, target: Path) -> None:
        atomic_copy(source, target)

    @staticmethod
    def _atomic_copy_stream(source: IO[bytes], target: Path) -> None:
        atomic_copy_stream(source, target)

    def _restore_media(self, changes: list[tuple[Path, Path | None]]) -> None:
        restore_media(changes, atomic_copy_fn=self._atomic_copy)
        clear_product_image_caches()
