from io import BytesIO
import re
from unittest.mock import patch

from openpyxl import load_workbook

from tests.web_app_test_base import WebAppTestBase


class CatalogPriceIntegrityTest(WebAppTestBase):
    def setUp(self):
        from app.modules.products.factory import get_product_service

        self.login()
        self.products = get_product_service()

    def product(self, code, price):
        return self.products.save({"bld_no": code, "price_cny": price, "models": "Fiesta"}, actor="007")

    def save_form(self, code, **fields):
        return self.client.post("/products/save", headers={"Accept": "application/json"}, data={
            "bld_no": code, "revision": self.product_revision(code), "models": "Fiesta 2015", "active": "1", **fields,
        })

    def test_unchanged_legacy_price_survives_form_and_explicit_blank_clears_it(self):
        item = self.product("K7432L", 2)
        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute("UPDATE products SET price_cny = ? WHERE id = ?", (2.675, item.id))
        html = self.client.get(f"/products/{item.id}/edit").text
        field = re.search(r'<input name="price_cny"[^>]+>', html).group()
        self.assertIn('value="2.675"', field)
        self.assertIn('step="any"', field)
        listing = self.client.get("/products", query_string={"bld": item.bld_no}).text
        self.assertGreaterEqual(listing.count("¥2.68"), 2)  # desktop row and mobile card
        self.assertNotIn("¥2.67", listing)
        page = self.client.post("/match", data={"quick_oe": item.bld_no + "\nUNKNOWN"})
        self.assertIn('data-default-price="2.675"', page.text)
        self.assertIn('value="2.68" data-inquiry-tax-price', page.text)
        with self.client.post("/products/export", data={"bld": item.bld_no, "export_language": "en"}) as result:
            workbook = load_workbook(BytesIO(result.data), data_only=True)
            self.assertEqual(workbook.active["H2"].value, 2.68)
            workbook.close()
        for fields in ({"price_cny": "2.675"}, {}):
            with self.subTest(fields=fields):
                self.assertEqual(self.save_form(item.bld_no, **fields).status_code, 200)
                current = self.products.get(item.id)
                self.assertEqual((current.models, current.price_cny), ("Fiesta 2015", 2.675))
        self.assertEqual(self.save_form(item.bld_no, price_cny="").status_code, 200)
        self.assertIsNone(self.products.get(item.id).price_cny)

    def test_price_viewer_sees_the_rounded_amount_on_the_read_only_form(self):
        from app.modules.admin.factory import get_admin_service

        item = self.product("K7435L", 2)
        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute("UPDATE products SET price_cny = ? WHERE id = ?", (2.675, item.id))
        credentials = {"username": "catalog-price-viewer", "password": "fixture-price-password"}
        get_admin_service().save_user({
            **credentials, "role": "user", "active": "1",
            "permission_overrides": {"edit_products": "allow", "view_catalog_prices": "allow",
                                     "edit_catalog_prices": "deny"},
        }, actor="007")
        viewer = self.web.app.test_client()
        viewer.post("/login", data=credentials)
        html = viewer.get(f"/products/{item.id}/edit").text
        self.assertIn("<output>2.68</output>", html)
        self.assertNotIn('name="price_cny"', html)

    def test_new_catalog_prices_are_rounded_to_cents_and_checked_before_writing(self):
        item = self.product("K7433L", "2.675")
        self.assertEqual(item.price_cny, 2.68)
        self.assertEqual(self.save_form(item.bld_no, price_cny="1.005").status_code, 200)
        current = self.products.get(item.id)
        self.assertEqual(current.price_cny, 1.01)
        token = self.create_internal_api_token(scopes=["products:write"])
        url = f"/api/v1/products/{current.id}/price"
        for index, invalid in enumerate(("NaN", "Infinity", "1e300", "-0.001", "10000000.01", "abc")):
            with self.subTest(price=invalid):
                bad = self.save_form(item.bld_no, price_cny=invalid)
                self.assertEqual(bad.status_code, 400)
                self.assertIn("含税单价", bad.json["error"])
                bad_api = self.client.post(url, json={"expected_updated_at": current.updated_at, "price_cny": invalid},
                                           headers={"Authorization": f"Bearer {token}", "Idempotency-Key": f"bad-price-{index}"})
                self.assertEqual(bad_api.status_code, 422)
                self.assertEqual(self.products.get(item.id), current)
        result = self.client.post(url, json={"expected_updated_at": current.updated_at, "price_cny": 2.675},
                                  headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "test-half-up-price"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json["data"]["product"]["price_cny"], 2.68)
        self.assertEqual(self.products.get(item.id).price_cny, 2.68)
        self.assertEqual(self.product("K7433R", 0).price_cny, 0)
        with self.assertRaisesRegex(ValueError, "含税单价"):
            self.products.preview_inquiry_prices(item.bld_no, "10000000.01")
        preview = self.products.preview_inquiry_prices(item.bld_no, "2.69")
        self.products.confirm_inquiry_prices(preview, paired=True, actor="007")
        for code in ("K7433L", "K7433R"):
            self.assertEqual(self.products.find_by_bld(code).price_cny, 2.69)

    def test_simultaneous_catalog_downloads_keep_their_own_products_and_prices(self):
        self.product("K9898L", 10)
        self.product("K9898R", 80)
        other = self.web.app.test_client()
        other.post("/login", data={"username": "007", "password": "test-admin-pw"})
        export = self.products.export_catalog
        pending = []
        files = []

        def download(client, code):
            with client.post("/products/export", data={"bld": code, "export_language": "en"}) as result:
                self.assertEqual(result.status_code, 200)
                workbook = load_workbook(BytesIO(result.data), data_only=True)
                files.append((workbook.active["A2"].value, workbook.active["H2"].value))
                workbook.close()

        def interleave(path, **options):
            # Both requests have chosen their names before either writes. Read the first file last.
            if not pending:
                pending.append((path, options))
                download(other, "K9898R")
                return pending[1]
            first_path, first_options = pending[0]
            pending.append(export(first_path, **first_options))
            return export(path, **options)

        with patch.object(self.products, "export_catalog", side_effect=interleave):
            download(self.client, "K9898L")
        self.assertEqual(files, [("K9898R", 80), ("K9898L", 10)])

    def test_failed_export_does_not_replace_or_remove_an_existing_workbook(self):
        from app.modules.products import repository

        self.product("K9897L", 10)
        path = self.root / "existing.xlsx"
        path.write_bytes(b"other completed request")
        with patch.object(repository, "log_event", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                self.products.export_catalog(path, filters={"bld": "K9897L"}, export_format="bld", actor="007")
        self.assertEqual(path.read_bytes(), b"other completed request")
        with self.assertRaises(FileExistsError):
            self.products.export_catalog(path, filters={"bld": "K9897L"}, export_format="bld", actor="007")
        self.assertEqual(path.read_bytes(), b"other completed request")
        target = self.root / "new-export.xlsx"
        with patch.object(repository.SQLiteProductUnitOfWork, "commit", side_effect=RuntimeError("commit failed")):
            with self.assertRaisesRegex(RuntimeError, "commit failed"):
                self.products.export_catalog(target, filters={"bld": "K9897L"}, export_format="bld", actor="007")
        self.assertFalse(target.exists())
