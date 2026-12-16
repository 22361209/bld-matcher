from PIL import Image

from tests.web_app_test_base import WebAppTestBase


class TestInquiryImagePreview(WebAppTestBase):
    def test_result_offers_a_preview_when_original_is_missing_but_thumbnail_exists(self):
        from app.config import PRODUCT_IMAGE_DATA_PREFIX, PRODUCT_IMAGE_THUMB_DIR
        from app.modules.products.persistence import upsert_product

        PRODUCT_IMAGE_THUMB_DIR.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (9, 7), "red").save(PRODUCT_IMAGE_THUMB_DIR / "PREVIEW.webp")
        with self.web.connect(self.web.DB_PATH) as conn:
            upsert_product(conn, {
                "bld_no": "KPREVIEW", "oe_no_1": "PREVIEW01", "active": "1",
                "image_path": f"{PRODUCT_IMAGE_DATA_PREFIX}PREVIEW.webp",
            }, actor="tester")

        Image.new("RGB", (7, 5), "green").save(PRODUCT_IMAGE_THUMB_DIR / "KIMPLICIT.webp")
        with self.web.connect(self.web.DB_PATH) as conn:
            upsert_product(conn, {"bld_no": "KIMPLICIT", "oe_no_1": "PREVIEW02", "active": "1"}, actor="tester")
        self.assertNotEqual(self.client.get("/product-image-thumbs/PREVIEW.webp?preview=1").status_code, 200)
        self.login()
        result = self.client.post("/match", data={"quick_oe": "PREVIEW01 PREVIEW02"})
        self.assertEqual(result.status_code, 200)
        html = result.get_data(as_text=True)
        self.assertIn('data-inquiry-image-modal', html)
        self.assertIn(
            'data-inquiry-product-image data-full="/product-images/PREVIEW.webp" '
            'data-thumb="/product-image-thumbs/PREVIEW.webp?preview=1"',
            html,
        )
        self.assertIn('data-full="" data-thumb="/product-image-thumbs/KIMPLICIT.webp?preview=1"', html)
        self.assertEqual(self.client.get("/product-image-thumbs/MISSING.webp?preview=1").status_code, 404)
        self.assertNotIn('href="/product-images/PREVIEW.webp" target="_blank"', html)
        self.assertNotEqual(self.client.get("/product-images/PREVIEW.webp").status_code, 200)
        with self.client.get("/product-image-thumbs/PREVIEW.webp") as thumbnail:
            self.assertEqual(thumbnail.status_code, 200)
            self.assertEqual(thumbnail.mimetype, "image/webp")
            self.assertEqual(thumbnail.get_data(), (PRODUCT_IMAGE_THUMB_DIR / "PREVIEW.webp").read_bytes())
