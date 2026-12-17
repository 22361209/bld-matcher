from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

from app.drawings import check_drawing_ownership, drawing_storage_name, product_drawing_path
from app.helpers import clear_product_image_caches
from app.matcher import compact_text, normalize_code, split_codes
from app.modules.products.persistence import rename_bld_no as rename_persisted_bld_no
from app.modules.products.persistence import upsert_product, validate_bld_rename
from app.platform.record_revision import revision_time
from app.product_media import (
    PRODUCT_IMAGE_DATA_PREFIX, PRODUCT_IMAGE_DIR, archive_product_images, check_discovered_image_ownership,
    check_image_ownership, image_slot_field, unique_product_image_path,
)
from app.product_media_transaction import ProductMediaTransaction

from .domain import ProductRecord, validated_price_value
from .option_selection import resolve_selection
from .repository_context import ProductRepositoryContext
from .repository_media_transactions import ProductRenameMediaTransaction


class ProductWriteRepositoryMixin(ProductRepositoryContext):
    _rename_media_transaction: ProductRenameMediaTransaction | None
    media_transaction: ProductMediaTransaction

    def rename_bld_no(
        self,
        old_bld_no: str,
        new_bld_no: str,
        *,
        actor: str,
        backup_path: Path,
    ) -> dict[str, int]:
        # Competing uploads may still need the original files and archive paths to
        # roll back. Take the writer lock before reading their references or moving files.
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN IMMEDIATE")
        old_row, new = validate_bld_rename(self.connection, old_bld_no, new_bld_no)
        old = old_row["bld_no"]

        source = product_drawing_path(old_row)
        check_drawing_ownership(self.connection, old, drawing_storage_name(new), source.name if source else drawing_storage_name(old))
        discovered = {}
        for slot in range(1, 6):
            field = image_slot_field(slot)
            reference = str(old_row[field] or "")
            if reference and not reference.startswith(PRODUCT_IMAGE_DATA_PREFIX):
                continue
            path = unique_product_image_path(self.connection, old_row, slot, renamed_to=new)
            if path is None:
                continue
            if not reference:
                discovered[field] = f"{PRODUCT_IMAGE_DATA_PREFIX}{path.name}"
        self.backup_database(backup_path)
        if discovered:
            # Keep the backup untouched. Both the file move plan and the SQL
            # rename now see the same references inside this write transaction.
            assignments = ", ".join(f"{field}=?" for field in discovered)
            old_row = self.connection.execute(
                f"UPDATE products SET {assignments} WHERE id=? RETURNING *",
                (*discovered.values(), old_row["id"]),
            ).fetchone()
        transaction = ProductRenameMediaTransaction(old, new, old_row)
        self._rename_media_transaction = transaction
        try:
            transaction.begin()
            counts = rename_persisted_bld_no(
                self.connection,
                old,
                new,
                actor,
                commit=False,
            )
            check_discovered_image_ownership(self.connection, {new}, PRODUCT_IMAGE_DIR)
            clear_product_image_caches()
        except Exception:
            transaction.rollback()
            self._rename_media_transaction = None
            raise
        return counts

    def finalize_rename_media(self) -> None:
        if self._rename_media_transaction is None:
            return
        self._rename_media_transaction.finalize()
        self._rename_media_transaction = None

    def rollback_rename_media(self) -> None:
        if self._rename_media_transaction is None:
            return
        try:
            self._rename_media_transaction.rollback()
        finally:
            self._rename_media_transaction = None

    def upsert(
        self,
        data: Mapping[str, object],
        *,
        actor: str,
        preserve_blank_price: bool = False,
        copy_source: ProductRecord | None = None,
    ) -> ProductRecord:
        self.begin_media_write()
        code = compact_text(data.get("bld_no"))
        current = self.get_by_bld(code) if code else None
        creating = bool(code) and current is None
        if creating:
            check_drawing_ownership(self.connection, code, drawing_storage_name(code))
        reference = compact_text(data.get("image_path"))
        if reference.startswith(PRODUCT_IMAGE_DATA_PREFIX) and (not current or reference != current.image_path):
            name = reference.removeprefix(PRODUCT_IMAGE_DATA_PREFIX)
            if not name or Path(name).name != name or "\\" in name:
                raise ValueError("产品图片引用路径无效，请重新上传图片。")
            check_image_ownership(self.connection, code, 1, Path(name))
        upsert_product(
            self.connection,
            resolve_selection(self.connection, dict(data), current, copy_source),
            source="web",
            actor=actor,
            commit=False,
            preserve_blank_price=preserve_blank_price,
        )
        product = self.get_by_bld(str(data.get("bld_no") or ""))
        if product is None:
            raise RuntimeError("Saved product could not be reloaded.")
        if creating:
            check_discovered_image_ownership(self.connection, {product.bld_no}, PRODUCT_IMAGE_DIR)
        return product

    def deactivate(self, product_id: int, *, actor: str) -> ProductRecord | None:
        product = self.get(product_id)
        if product is None:
            return None
        self.connection.execute(
            "UPDATE products SET active = 0, updated_at = ? WHERE id = ?",
            (revision_time(product.updated_at), product_id),
        )
        self._log_event(
            self.connection,
            "停用产品",
            "product",
            product.bld_no,
            "状态: 启用 -> 停用",
            actor=actor,
        )
        return self.get(product_id)

    def delete(self, product_id: int, *, actor: str, archive_drawing: bool = True) -> ProductRecord | None:
        self.begin_media_write()
        product = self.get(product_id)
        if product is None:
            return None
        # Date-package imports compensate files with their own explicitly supplied media roots.
        if archive_drawing:
            archive_product_images(self.connection, product.bld_no, self.media_transaction)
            clear_product_image_caches()
            if product_drawing_path(product.web_payload()):
                self.delete_drawing(product_id, actor=actor)
        self.connection.execute("DELETE FROM products WHERE id = ?", (product_id,))
        detail = f"品牌: {product.series or '(空)'}；产品名称: {product.item or '(空)'}"
        self._log_event(self.connection, "删除产品", "product", product.bld_no, detail, actor=actor)
        return product

    def update_packaging(self, product: ProductRecord, values: dict[str, str], *, actor: str) -> None:
        from .packaging import PACKAGING_FIELDS, PACKAGING_LABELS

        changed = [key for key in PACKAGING_FIELDS if values[key] != getattr(product, key)]
        if not changed:
            return
        self.connection.execute(
            "UPDATE products SET " + ", ".join(f"{key}=?" for key in changed) + ", updated_at=? WHERE id=?",
            (*[values[key] for key in changed], revision_time(product.updated_at), product.id),
        )
        self._log_event(self.connection, "修改包装资料", "product", product.bld_no,
                        "、".join(PACKAGING_LABELS[key] for key in changed), actor=actor)

    def append_catalog_code(self, product: ProductRecord, code: str, kind: str, *, actor: str) -> bool:
        field, existing, label = (
            ("oe_no_1", product.oe_no_1, "OE 号") if kind == "oe"
            else ("oe_no_2", product.oe_no_2, "品牌号码")
        )
        if normalize_code(code) in {normalize_code(item) for item in split_codes(existing)}:
            return False
        separator = "\n" if existing and not existing.endswith(("\n", "\r")) else ""
        self.connection.execute(
            f"UPDATE products SET {field} = ?, updated_at = ? WHERE id = ?",
            (existing + separator + code, revision_time(product.updated_at), product.id),
        )
        self._log_event(self.connection, f"追加{label}", "product", product.bld_no, f"{label}新增: {code}", actor=actor)
        return True

    def update_price(
        self,
        product_id: int,
        *,
        price_cny: Decimal | float,
        expected_updated_at: str,
        actor: str,
        inquiry_product: ProductRecord | None = None,
    ) -> ProductRecord | None:
        product = inquiry_product or self.get(product_id)
        if product is None:
            return None
        from_inquiry = inquiry_product is not None
        price_cny = validated_price_value(price_cny)
        timestamp = revision_time(product.updated_at)
        cursor = self.connection.execute(
            """
            UPDATE products
               SET price_cny = ?, updated_at = ?
             WHERE id = ? AND updated_at = ? AND (? = 0 OR (active = 1 AND bld_no = ? AND price_cny IS ?))
            """,
            (price_cny, timestamp, product_id, expected_updated_at, from_inquiry, product.bld_no, product.price_cny),
        )
        if cursor.rowcount != 1:
            return None
        updated = self.get(product_id)
        if updated is None:
            raise RuntimeError("Product price update could not be reloaded.")
        self._log_event(
            self.connection,
            "询价更新目录单价" if from_inquiry else "API 更新产品单价",
            "product",
            updated.bld_no,
            f"含税单价：{product.price_cny if product.price_cny is not None else '(空)'} -> {price_cny}",
            actor=actor,
        )
        return updated

    def update_catalog_visibility(
        self, product_id: int, *, language: str, visible: bool,
        expected_visible: bool, expected_updated_at: str, actor: str,
    ) -> ProductRecord | None:
        field = {"en": "catalog_visible_en", "zh": "catalog_visible_zh"}[language]
        product = self.get(product_id)
        if product is None:
            return None
        # Keep the existing timestamp revision contract, with sufficient precision
        # to reject stale toggles even when two writes happen within one second.
        timestamp = revision_time(product.updated_at)
        cursor = self.connection.execute(
            f"UPDATE products SET {field} = ?, updated_at = ? "
            f"WHERE id = ? AND updated_at = ? AND {field} = ?",
            (int(visible), timestamp, product_id, expected_updated_at, int(expected_visible)),
        )
        if cursor.rowcount != 1:
            return None
        self._log_event(self.connection, "修改目录可见性", "product", product.bld_no,
                        f"{'英文' if language == 'en' else '中文'}目录可见: {int(expected_visible)} -> {int(visible)}", actor=actor)
        return self.get(product_id)
