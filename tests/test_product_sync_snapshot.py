from __future__ import annotations

from datetime import date
from unittest.mock import patch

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
