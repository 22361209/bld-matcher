from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.business_sync.service import BusinessSyncService
from app.modules.products.packaging import PACKAGING_FIELDS
from app.modules.products.repository import SQLiteProductUnitOfWork
from app.modules.products.service import ProductService
from app.modules.products.sync_repository import SQLiteProductSyncRepository


class ProductPackagingTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "products.sqlite3"
        self.service = ProductService(lambda: SQLiteProductUnitOfWork(self.database), lambda: None)
        self.base = {"bld_no": "TEST-PACK", "series": "FORD", "item": "ARM"}
        self.values = dict(zip(PACKAGING_FIELDS, ("1.230", "4.1", "04", "60×40×30", "20×40", "0.00805"), strict=True))

    def test_manual_values_reopen_and_omitted_fields_survive(self) -> None:
        product = self.service.save({**self.base, **self.values}, actor="test")
        payload = self.service.get(product.id).web_payload()
        self.assertEqual({key: payload[key] for key in PACKAGING_FIELDS}, self.values)
        self.assertTrue(set(PACKAGING_FIELDS).isdisjoint(product.api_payload()))
        updated = self.service.save({**self.base, "piece_volume": "", "carton_quantity": "不定"}, actor="test")
        self.assertEqual(updated.piece_volume, "")
        self.assertEqual(updated.carton_quantity, "不定")
        self.assertEqual(updated.carton_gross_weight, "4.1")
        copied = self.service.copy_as_new(product.id, {**self.base, "bld_no": "TEST-PACK-COPY"}, actor="test")
        self.assertEqual([copied.web_payload()[field] for field in PACKAGING_FIELDS], [""] * len(PACKAGING_FIELDS))

    def test_package_without_new_columns_preserves_local_values(self) -> None:
        self.service.save({**self.base, **self.values}, actor="test")
        repository = SQLiteProductSyncRepository(self.database)
        archive = self.root / "old-package.sqlite3"
        repository.export_products_database(archive)
        with sqlite3.connect(archive) as db:
            for field in PACKAGING_FIELDS:
                db.execute(f"ALTER TABLE products DROP COLUMN {field}")
            db.execute("UPDATE products SET models='Alternate', updated_at='2099-01-01 00:00:00'")
        self.assertEqual(repository.diff(archive).updated_count, 1)
        repository.apply(archive, deactivate_local_only=False, actor="test")
        with connect(self.database) as db:
            row = db.execute("SELECT * FROM products WHERE bld_no='TEST-PACK'").fetchone()
        self.assertEqual(row["models"], "Alternate")
        self.assertEqual({key: row[key] for key in PACKAGING_FIELDS}, self.values)

    def test_business_package_round_trip_and_old_schema_preservation(self) -> None:
        source = BusinessSyncService(BusinessSyncRepository(self.database))
        target_db = self.root / "receiver.sqlite3"
        target = BusinessSyncService(BusinessSyncRepository(target_db))
        self.service.save({**self.base, **self.values}, actor="test")
        package = self.root / "new-package.tar.gz"
        source.export(output_path=package, selected=("products",), actor="test")
        target.apply(package, backup_path=self.root / "first-backup.sqlite3", actor="test",
                     expected_token=str(target.preview(package)["token"]))
        with connect(target_db) as db:
            product = db.execute("SELECT * FROM products WHERE bld_no='TEST-PACK'").fetchone()
        self.assertEqual({key: product[key] for key in PACKAGING_FIELDS}, self.values)
        # The legacy sender exports only columns present in its original schema.
        with sqlite3.connect(self.database) as db:
            for field in PACKAGING_FIELDS:
                db.execute(f"ALTER TABLE products DROP COLUMN {field}")
            db.execute("UPDATE products SET models='Updated old sender', updated_at='2099-01-01 00:00:00'")
        old_package = self.root / "older-package.tar.gz"
        source.export(output_path=old_package, selected=("products",), actor="test")
        target.apply(old_package, backup_path=self.root / "next-backup.sqlite3", actor="test",
                     expected_token=str(target.preview(old_package)["token"]))
        with connect(target_db) as db:
            product = db.execute("SELECT * FROM products WHERE bld_no='TEST-PACK'").fetchone()
        self.assertEqual(product["models"], "Updated old sender")
        self.assertEqual({key: product[key] for key in PACKAGING_FIELDS}, self.values)
