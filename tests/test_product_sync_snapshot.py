from __future__ import annotations

from datetime import date
import io
import json
import tarfile
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from tests.test_product_media_rollback import drawing, image
from tests.web_app_test_base import WebAppTestBase


class ProductMediaSnapshotTest(WebAppTestBase):
    def setUp(self):
        from app.modules.business_sync.infrastructure import BusinessSyncRepository
        from app.modules.products.factory import get_product_service

        self.service = get_product_service()
        self.source = BusinessSyncRepository(self.web.DB_PATH, image_dir=self.root / "data/product_images",
                                             drawing_dir=self.root / "data/drawings")
        self.save("red", 100)

    def save(self, color, price):
        self.service.save({"bld_no": "K123", "item": color, "price_cny": price}, actor="test",
                          image_files=[(1, image(color))], drawing_file=drawing(color))

    def apply(self, target, package, preview, selected=None, **options):
        return target.apply(package, expected_token=preview["token"], actor="sync", selected_conflicts=selected or {},
                            backup_path=self.root / f"backup-{uuid4()}.sqlite3", **options)

    def test_media_only_edit_cannot_overwrite_another_devices_new_price(self):
        from app.modules.business_sync.infrastructure import BusinessSyncRepository
        from app.modules.products.repository import SQLiteProductUnitOfWork
        from app.modules.products.service import ProductService

        target = BusinessSyncRepository(self.root / "price.sqlite3")
        other = ProductService(lambda: SQLiteProductUnitOfWork(target.database_path), lambda: None, lambda: {})
        first = self.source.export(output_path=self.root / "first.tar.gz", actor="test", selected=("products",))
        self.apply(target, first, target.preview(first))
        before = other.find_by_bld("K123")
        other.update_price(before.id, price_cny=170, actor="sales", expected_updated_at=before.updated_at)
        self.service.save_drawing(self.service.find_by_bld("K123").id, drawing("blue"), actor="test")
        today = date.today().isoformat()
        for period in (None, (today, today)):
            package = self.source.export(output_path=self.root / "second.tar.gz", actor="test",
                                         selected=("products",), date_range=period)
            preview = target.preview(package)
            conflict, = preview["summary"]["products"]["conflicts"]
            self.assertEqual([field["label"] for field in conflict["fields"]], ["价格"])
            self.apply(target, package, preview)
            self.assertEqual(other.find_by_bld("K123").price_cny, 170)
        self.apply(target, package, preview, {"products": {"K123"}})
        self.assertEqual(other.find_by_bld("K123").price_cny, 100)

    def pdf_package(self, *, legacy=False):
        from app.modules.business_sync.infrastructure import BusinessSyncRepository

        remote = BusinessSyncRepository(self.root / f"pdf-{uuid4()}.sqlite3", drawing_dir=self.root / "send")
        first = self.source.export(output_path=self.root / "initial.tar.gz", actor="test", selected=("products",))
        self.apply(remote, first, remote.preview(first))
        with self.web.connect(remote.database_path) as db:
            db.execute("""UPDATE products SET drawing_path='drawings/pdf/K123.pdf',drawing_original_name='blue.pdf',
                          drawing_updated_at='2026-12-13 12:00:00' WHERE bld_no='K123'""")
        root = self.root / "send" / "pdf"
        root.mkdir(parents=True, exist_ok=True)
        (root / "K123.pdf").write_bytes(drawing("blue").read())
        package = remote.export(output_path=self.root / "blue.tar.gz", actor="test", selected=("products",),
                                include_drawings=True)
        if not legacy:
            return package
        old = self.root / "old.tar.gz"
        with tarfile.open(package) as source, tarfile.open(old, "w:gz") as target:
            for entry in source.getmembers():
                body = source.extractfile(entry).read()
                if entry.name == "manifest.json":
                    manifest = json.loads(body)
                    manifest.pop("product_drawing_owners", None)
                    manifest.pop("product_drawing_names", None)
                    body = json.dumps(manifest).encode()
                    entry.size = len(body)
                entry.name = entry.name.replace("drawings/pdf/", "drawings/")
                target.addfile(entry, io.BytesIO(body))
        return old

    def test_drawing_only_import_refreshes_the_edit_revision_exactly_once(self):
        from app.drawings import product_drawing_path
        from app.platform.record_revision import EditConflict, record_revision

        package = self.pdf_package()
        before = self.service.find_by_bld("K123")
        old = record_revision(before.web_payload())
        preview = self.source.preview(package)
        self.assertEqual(preview["summary"]["products"]["counts"]["unchanged"], 1)
        self.apply(self.source, package, preview, include_drawings=True)
        after = self.service.find_by_bld("K123")
        self.assertEqual(product_drawing_path(after.web_payload()).read_bytes(), drawing("blue").read())
        self.assertEqual(after.drawing_original_name, "blue.pdf")
        self.assertNotEqual(before.drawing_updated_at, after.drawing_updated_at)
        self.assertEqual(before.updated_at, after.updated_at)
        with self.assertRaises(EditConflict):
            self.service.delete_drawing(after.id, expected_revision=old, actor="stale")
        self.apply(self.source, package, self.source.preview(package), include_drawings=True)
        self.assertEqual(self.service.find_by_bld("K123"), after)

    def test_legacy_root_pdf_supersedes_an_explicit_old_path_and_rolls_back(self):
        from app.drawings import product_drawing_path

        package = self.pdf_package(legacy=True)
        active = self.root / "data/drawings/pdf/K123.pdf"
        old = active.with_name("legacy.pdf")
        active.rename(old)
        with self.web.connect(self.web.DB_PATH) as db:
            db.execute("UPDATE products SET drawing_path='drawings/pdf/legacy.pdf' WHERE bld_no='K123'")
        before = self.service.find_by_bld("K123")
        preview = self.source.preview(package)
        self.assertIn("pdf/legacy.pdf", preview["existing_drawings"]["drawings"])
        with patch("app.modules.business_sync._database_apply.log_event", side_effect=RuntimeError("fail")):
            with self.assertRaisesRegex(RuntimeError, "fail"):
                self.apply(self.source, package, preview, include_drawings=True)
        self.assertEqual(self.service.find_by_bld("K123"), before)
        self.assertFalse(active.exists())
        self.assertEqual(old.read_bytes(), drawing("red").read())
        old.write_bytes(drawing("yellow").read())
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(self.source, package, preview, include_drawings=True)
        self.apply(self.source, package, self.source.preview(package), include_drawings=True)
        current = self.service.find_by_bld("K123")
        self.assertEqual(current.drawing_original_name, "K123.pdf")
        self.assertEqual(product_drawing_path(current.web_payload()).read_bytes(), drawing("blue").read())
        self.assertFalse(old.exists())

    def test_change_after_sql_before_staging_rejects_full_and_date_exports(self):
        from app.modules.business_sync import _package_archive

        stage = _package_archive.stage_product_media
        today = date.today().isoformat()
        for period, color, price in ((None, "blue", 200), ((today, today), "green", 300)):
            def edit_before_staging(*args, **kwargs):
                self.save(color, price)
                return stage(*args, **kwargs)

            output = self.root / "race.tar.gz"
            output.write_bytes(b"existing")
            with patch.object(_package_archive, "stage_product_media", side_effect=edit_before_staging):
                with self.assertRaisesRegex(ValueError, "发生变化.*重新导出"):
                    self.source.export(output_path=output, actor="test", selected=("products",),
                                       date_range=period, include_images=True, include_drawings=period is None)
            self.assertEqual(output.read_bytes(), b"existing")

    def test_save_during_compression_preserves_one_version_at_receiver(self):
        from app.modules.business_sync import _package_archive
        from app.modules.business_sync.infrastructure import BusinessSyncRepository

        collect = _package_archive.collect_product_image_exports

        def edit_after_staging(*args, **kwargs):
            self.save("blue", 200)
            return collect(*args, **kwargs)

        with patch.object(_package_archive, "collect_product_image_exports", side_effect=edit_after_staging):
            package = self.source.export(output_path=self.root / "frozen.tar.gz", actor="test",
                                         selected=("products",), include_images=True, include_drawings=True)
        self.assertEqual(self.service.find_by_bld("K123").price_cny, 200)
        target = BusinessSyncRepository(self.root / "target.sqlite3", image_dir=self.root / "images",
                                        drawing_dir=self.root / "drawings")
        preview = target.preview(package)
        target.apply(package, expected_token=preview["token"], actor="test", selected_conflicts={},
                     backup_path=self.root / "backup.sqlite3", include_images=True, include_drawings=True)
        with self.web.connect(self.root / "target.sqlite3") as connection:
            record = connection.execute("SELECT item, price_cny FROM products WHERE bld_no='K123'").fetchone()
            self.assertEqual(tuple(record), ("red", 100))
        with Image.open(self.root / "images/K123_1.webp") as photo:
            red, green, blue = photo.convert("RGB").getpixel((2, 2))
            self.assertGreater(red, 240)
            self.assertLess(max(green, blue), 15)
        self.assertEqual((self.root / "drawings/pdf/K123.pdf").read_bytes(), drawing("red").read())
