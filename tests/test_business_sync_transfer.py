"""Cross-device ownership and revision regressions using isolated SQLite files and media roots."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.products.repository import SQLiteProductUnitOfWork
from app.modules.products.service import ProductService, ProductVersionConflictError
from app.platform.record_revision import EditConflict, record_revision


class BusinessSyncTransferTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.today = date.today().isoformat()
        self.source = self.repo("source")
        self.target = self.repo("target")

    def repo(self, key):
        return BusinessSyncRepository(self.root / (key + ".sqlite3"), drawing_dir=self.root / (key + "-drawings"),
                                      image_dir=self.root / (key + "-images"))

    def export(self, repo, *, selected=("products",), dated=False, **options):
        return repo.export(output_path=self.root / f"{uuid4()}.tar.gz", selected=selected, actor="test",
                           date_range=(self.today, self.today) if dated else None, **options)

    def apply(self, repo, package, preview=None, *, conflicts=None, **options):
        return repo.apply(package, actor="test", expected_token=(preview or repo.preview(package))["token"],
                          selected_conflicts=conflicts or {}, backup_path=self.root / f"{uuid4()}.sqlite3", **options)

    def customer_and_quote(self):
        with connect(self.source.database_path) as db:
            owner = db.execute("""INSERT INTO customers(name,sync_id,created_at,updated_at)
                                VALUES ('东风','customer-a','2020-01-01','2020-01-01')""").lastrowid
            db.execute("DELETE FROM business_date_changes")
            db.execute("""INSERT INTO quote_records(sync_id,customer_name,customer_id,bld_no,product_model,currency,
                        tax_price,quote_date,created_at,updated_at,quote_no)
                        VALUES ('q1','东风',?,'K200','K200','CNY',96,'2026-12-01',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'QN1')""",
                       (owner,))

    def test_out_of_window_customer_still_disambiguates_homonym_and_quote_replay(self):
        self.customer_and_quote()
        for dated in (True, False):
            with self.subTest(dated=dated):
                target = self.repo(f"target-{dated}")
                with connect(target.database_path) as db:
                    db.execute("INSERT INTO customers(name,sync_id) VALUES ('东风','customer-b')")
                    owner = db.execute("INSERT INTO customers(name,sync_id) VALUES ('远航','customer-a')").lastrowid
                package = self.export(self.source, selected=("customers", "quotes"), dated=dated)
                preview = target.preview(package)
                if dated:
                    self.assertEqual(target.read(package)[1]["customers"], [])
                self.assertEqual(preview["disputed_customers"], {"东风": "远航"})
                for mapping in ({}, {"东风": "东风"}, {"东风": None}):
                    with self.assertRaisesRegex(ValueError, "映射"):
                        self.apply(target, package, preview, customer_mappings=mapping)
                self.apply(target, package, preview, customer_mappings={"东风": "远航"})
                with connect(target.database_path) as db:
                    row = db.execute("SELECT customer_id,customer_name,tax_price FROM quote_records").fetchone()
                    self.assertEqual(tuple(row), (owner, "远航", 96))
                again = target.preview(package)
                self.assertEqual(again["summary"]["quotes"]["counts"]["unchanged"], 1)
                self.assertEqual(again["unresolved_customers"], [])

    def test_out_of_window_customer_creation_preserves_identity_and_missing_owner_cannot_replace_homonym(self):
        self.customer_and_quote()
        package = self.export(self.source, selected=("customers", "quotes"), dated=True)
        self.apply(self.target, package, customer_mappings={"东风": None})
        with connect(self.target.database_path) as db:
            self.assertEqual(db.execute("SELECT sync_id FROM customers WHERE name='东风'").fetchone()[0], "customer-a")
            db.execute("UPDATE customers SET sync_id='customer-b'")
        with self.assertRaisesRegex(ValueError, "同名"):
            self.target.preview(package)

    def test_date_customer_context_is_limited_to_selected_quotes_and_validates_the_owner(self):
        self.customer_and_quote()
        with connect(self.source.database_path) as db:
            other = db.execute("INSERT INTO customers(name,sync_id) VALUES ('未引用','other')").lastrowid
        combo = self.export(self.source, selected=("customers", "quotes"), dated=True)
        manifest, data = self.target.read(combo)
        self.assertEqual(manifest["quote_customer_ids"], {"东风": "customer-a"})
        self.assertEqual(data["quotes"][0]["customer_id"], "")
        only = self.export(self.source, selected=("quotes",), dated=True)
        self.assertNotIn("quote_customer_ids", self.target.read(only)[0])
        with connect(self.source.database_path) as db:
            db.execute("UPDATE quote_records SET customer_id=?", (other,))
        with self.assertRaisesRegex(ValueError, "关联客户不符"):
            self.export(self.source, selected=("customers", "quotes"), dated=True)

    def test_date_delete_archives_referenced_root_pdf_but_reusing_code_never_exports_orphan(self):
        drawings = self.root / "target-drawings"
        drawings.mkdir()
        legacy = drawings / "K123.pdf"
        legacy.write_bytes(b"%PDF-old")
        for repo in (self.source, self.target):
            with connect(repo.database_path) as db:
                db.execute("""INSERT INTO products(bld_no,drawing_path,created_at,updated_at)
                              VALUES ('K123','drawings/K123.pdf','2020','2020')""")
                if repo == self.source:
                    db.execute("DELETE FROM products")
        package = self.export(self.source, dated=True)
        preview = self.target.preview(package, permitted_deletions={"products"})
        delete = dict(selected_deletions={"products": {"K123"}}, permitted_deletions={"products"})
        legacy.write_bytes(b"%PDF-current")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(self.target, package, preview, **delete)
        with patch("app.modules.business_sync._database_apply.log_event", side_effect=RuntimeError("audit")):
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.apply(self.target, package, **delete)
        self.assertEqual(legacy.read_bytes(), b"%PDF-current")
        self.apply(self.target, package, **delete)
        self.assertFalse(legacy.exists())
        self.assertTrue(any(p.read_bytes() == b"%PDF-current" for p in self.root.glob("*.media/drawings/K123.pdf")))
        with connect(self.target.database_path) as db:
            db.execute("INSERT INTO products(bld_no,created_at,updated_at) VALUES ('K123','2026','2026')")
        legacy.write_bytes(b"%PDF-orphan")
        full = self.export(self.target, include_drawings=True)
        recipient = self.repo("recipient")
        self.assertEqual(recipient.preview(full)["media"]["files"]["drawings"], 0)
        self.apply(recipient, full, include_drawings=True)
        self.assertFalse((self.root / "recipient-drawings/pdf/K123.pdf").exists())
        with connect(recipient.database_path) as db:
            self.assertFalse(db.execute("SELECT drawing_path FROM products WHERE bld_no='K123'").fetchone()[0])

    def test_same_second_image_imports_reject_stale_price_and_form(self):
        images = self.root / "source-images"
        images.mkdir()
        with connect(self.source.database_path) as db:
            db.execute("""INSERT INTO products(bld_no,price_cny,image_path,created_at,updated_at)
                        VALUES ('K123',100,'data_product_images/K123_1.webp','2020','2020')""")
        products = ProductService(lambda: SQLiteProductUnitOfWork(self.target.database_path), lambda: None, lambda: {})
        now = datetime(2026, 12, 13, 10)
        with (patch("app.platform.record_revision.datetime", wraps=datetime) as revision_clock,
              patch("app.platform.clock.datetime", wraps=datetime) as old_clock):
            revision_clock.now.return_value = old_clock.now.return_value = now
            def transfer(color):
                Image.new("RGB", (16, 16), color).save(images / "K123_1.webp", format="WEBP")
                package = self.export(self.source, include_images=True)
                self.apply(self.target, package, conflicts={"products": {"K123"}}, include_images=True)
                return products.find_by_bld("K123")

            first = transfer("red")
            with connect(self.source.database_path) as db:
                db.execute("UPDATE products SET price_cny=170")
            second = transfer("blue")
            self.assertEqual(second.price_cny, 170)
            with self.assertRaises(ProductVersionConflictError):
                products.update_price(first.id, expected_updated_at=first.updated_at, price_cny=105, actor="first")
            third = transfer("green")
            self.assertNotEqual(second.updated_at, third.updated_at)
            with self.assertRaises(EditConflict):
                products.save(second.web_payload(), actor="second", expected_revision=record_revision(second.web_payload()))
            self.assertEqual(products.get(first.id).price_cny, 170)

    def test_explicit_price_change_with_identical_timestamp_requires_new_local_revision(self):
        for repo, price in ((self.source, 170), (self.target, 100)):
            with connect(repo.database_path) as db:
                db.execute("""INSERT INTO products(bld_no,price_cny,created_at,updated_at)
                            VALUES ('K123',?,'2020','2026-12-01 10:00:00')""", (price,))
        products = ProductService(lambda: SQLiteProductUnitOfWork(self.target.database_path), lambda: None, lambda: {})
        before = products.find_by_bld("K123")
        package = self.export(self.source)
        self.apply(self.target, package, conflicts={"products": {"K123"}})
        with self.assertRaises(ProductVersionConflictError):
            products.update_price(before.id, expected_updated_at=before.updated_at, price_cny=105, actor="first")
        self.assertEqual(products.get(before.id).price_cny, 170)
