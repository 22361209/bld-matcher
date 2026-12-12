from __future__ import annotations

import io
import re
import sqlite3
import unittest

from openpyxl import Workbook, load_workbook

from tests.web_app_test_base import WebAppTestBase


class CatalogPriceMigrationTests(unittest.TestCase):
    def test_legacy_roles_and_user_exceptions_are_evaluated_before_granting(self):
        from app.platform.catalog_price_permissions import migrate_catalog_price_permissions
        from app.platform.permissions import effective_permissions

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE role_permissions(role_key, permission, created_at, UNIQUE(role_key, permission));
            CREATE TABLE users(id, role);
            CREATE TABLE user_permission_overrides(user_id, permission, effect, updated_at, UNIQUE(user_id, permission));
            INSERT INTO role_permissions VALUES ('sales', 'add_customer_prices', ''),
                ('sales', 'edit_customer_prices', ''), ('editor', 'edit_products', ''),
                ('manager', 'edit_products', ''), ('manager', 'delete_customer_prices', '');
            INSERT INTO users VALUES (1, 'sales'),(2, 'manager'),(3, 'editor'),(4, 'sales'),(5, 'manager'),(6,'editor');
            INSERT INTO user_permission_overrides VALUES (1,'add_customer_prices','deny',''),
                (2,'edit_products','deny',''),(3,'edit_customer_prices','allow',''),
                (4,'edit_products','allow',''),(5,'delete_customer_prices','deny','');
        """)
        migrate_catalog_price_permissions(db)
        migrate_catalog_price_permissions(db)
        keys = {"view_catalog_prices", "edit_catalog_prices"}
        for user_id, role in db.execute("SELECT * FROM users"):
            permissions = {key for key, in db.execute("SELECT permission FROM role_permissions WHERE role_key=?", (role,))}
            overrides = dict(db.execute("SELECT permission, effect FROM user_permission_overrides WHERE user_id=?", (user_id,)))
            granted = effective_permissions(role, permissions, overrides)
            expected = {"view_catalog_prices"} if user_id <= 2 else keys if user_id <= 4 else set()
            self.assertEqual(granted & keys, expected, user_id)
        self.assertEqual(effective_permissions("user", {"edit_catalog_prices"}), keys)
        self.assertFalse(effective_permissions("user", keys, {"view_catalog_prices": "deny"}))
        self.assertFalse(effective_permissions("user", {"edit_customer_prices", "edit_products"}) & keys)


class CatalogPriceWebTests(WebAppTestBase):
    headers = {"Accept": "application/json"}

    def setUp(self):
        from app.modules.admin.factory import get_admin_service
        from app.modules.products.factory import get_product_service

        self.admin = get_admin_service()
        self.products = get_product_service()
        self.code = "K9845LA"
        self.product = self.products.save({
            "bld_no": self.code, "series": "TOYOTA", "item": "Arm", "oe_no_1": "CAT-X-99", "models": "CAMRY",
            "product_status": "1 个球头", "price_cny": "673.41", "active": "1",
        }, actor="007")
        self.products.save({
            "bld_no": "K9845LB", "series": "TOYOTA", "item": "Arm", "oe_no_1": "CAT-X-99",
            "product_status": "2 个球头", "price_cny": "539.72", "active": "1",
        }, actor="007")
        self.baseline = {
            "view_product_drawings": "deny", "add_customer_prices": "allow", "edit_customer_prices": "allow",
            "edit_products": "allow", "import_catalog": "allow", "generate_contract": "allow",
            "edit_customers": "allow", "sync_product_data": "allow", "view_logs": "allow",
        }
        username = "price-user-" + self._testMethodName[-10:]
        self.user_id = self.admin.save_user({
            "username": username, "role": "user", "active": "1", "permission_overrides": self.baseline,
            "password": "fixture-price-password",
        }, actor="007")
        self.client = self.web.app.test_client()
        self.client.post("/login", data={"username": username, "password": "fixture-price-password"})

    def change(self, **overrides):
        user = self.admin.access_page(editing_user_id=self.user_id).editing_user
        self.admin.update_user_overrides(
            self.user_id, {**self.baseline, **overrides}, actor="007", expected_revision=user["revision"]
        )

    def posted_result(self):
        response = self.client.post("/match", data={"quick_oe": "CAT-X-99\nK9845LA"})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_no_price_in_web_candidates_or_exports(self):
        html = self.posted_result()
        self.assertNotIn("下载图纸包", html)
        self.assertNotIn('value="tax"', html)
        self.assertNotIn('data-quotes-url=', html)
        self.assertIn("data-variant-options", html)
        pages = [
            html, self.client.get("/products").get_data(as_text=True),
            self.client.get(f"/products/{self.product.id}/edit").get_data(as_text=True),
            self.client.get(f"/products/lookup?details=1&q={self.code}").get_data(as_text=True),
            self.client.get(f"/purchase-contracts/product-lookup?bld={self.code}").get_data(as_text=True),
            self.client.get("/inquiry/quick-search?quick_oe=CAT-X-99").get_data(as_text=True),
            self.client.post("/match/row", data={"key": "sheet:1:row:2", "row": 2, "query": "CAT-X-99"}).get_json()["html"],
        ]
        for page in pages:
            self.assertIn(self.code, page)
            self.assertNotIn("673.41", page)
            self.assertNotIn("539.72", page)
            self.assertNotIn('name="price_cny"', page)
        for path in ("/match/drawings/download", "/match/catalog-price", "/match/write-quotes",
                     "/customers/1/products/1/drawings/bld/import-catalog"):
            self.assertEqual(self.client.post(path, headers=self.headers).status_code, 403, path)
        self.assertEqual(self.client.get(f"/products/{self.product.id}/drawing", headers=self.headers).status_code, 403)
        source = re.search(r'name="upload_path" value="([^"]+)"', html)[1]
        response = self.client.post("/match/download", data={"upload_path": source, "price_mode": "tax"}, headers=self.headers)
        self.assertEqual(response.status_code, 403)
        self.change(view_catalog_prices="allow")
        shown = self.posted_result()
        self.assertIn("673.41", shown)
        self.assertIn("539.72", shown)
        self.assertIn("data-quotes-url=", shown)
        self.assertNotIn("data-set-catalog-price", shown)

    def test_read_only_form_preserves_price_and_brand_permission_does_not_enable_import(self):
        self.change(view_catalog_prices="allow")
        html = self.client.get(f"/products/{self.product.id}/edit").get_data(as_text=True)
        self.assertIn("673.41", html)
        self.assertNotIn('name="price_cny"', html)
        form = {"bld_no": self.code, "active": "1", "item": "Arm", "series": "TOYOTA", "oe_no_1": "CAT-X-99"}
        for fields in ({"price_cny": "0"}, {"drawing": (io.BytesIO(b"%PDF-1.4"), "new.pdf")}):
            response = self.client.post("/products/save", data={**form, **fields}, headers=self.headers)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.post("/products/save", data={**form, "price_cny": "", "revision": self.product_revision(self.code)}, headers=self.headers).status_code, 200)
        self.assertEqual(self.products.get(self.product.id).price_cny, 673.41)
        self.change()
        book = Workbook()
        book.active.append(["BLD NO.", "SERIES", "ITEM", "OE NO.1", "Models", "产品状态", "导入单价"])
        for code in [self.code, "K9845NC"]:
            book.active.append([code, "TOYOTA", "Arm", "OE-NEW", "CAMRY", "2 个球头", 343.76])
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        stream.seek(0)
        self.assertIn("检查品牌规范", self.client.get("/products").text)
        self.assertEqual(self.client.get("/catalog/template").status_code, 404)
        preview = self.client.post("/catalog", data={"catalog": (stream, "catalog.xlsx")})
        self.assertEqual(preview.status_code, 404)
        self.assertNotIn("673.41", preview.text)
        self.assertNotIn("343.76", preview.text)
        self.assertEqual(self.client.post("/catalog/confirm", data={"update_bld": self.code}).status_code, 404)
        self.assertEqual(self.products.get(self.product.id).price_cny, 673.41)
        self.assertEqual(self.products.get(self.product.id).oe_no_1, "CAT-X-99")
        self.assertIsNone(self.products.find_by_bld("K9845NC", active_only=False))
        self.change(edit_catalog_prices="allow")
        self.assertEqual(self.client.post("/products/save", data={**form, "price_cny": "99.02", "revision": self.product_revision(self.code)}, headers=self.headers).status_code, 200)
        self.assertEqual(self.products.get(self.product.id).price_cny, 99.02)
        self.change()
        self.assertNotIn("99.02", self.client.get("/logs").get_data(as_text=True))
        self.assertNotIn(self.code, self.client.get("/logs?q=99.02").get_data(as_text=True))

    def test_downgrade_blocks_saved_downloads_and_preserves_unpriced_results(self):
        self.change(view_product_drawings="allow", view_catalog_prices="allow")
        html = self.posted_result()
        self.assertIn("下载图纸包", html)
        form = {"upload_path": re.search(r'name="upload_path" value="([^"]+)"', html)[1]}
        def export(mode):
            result = self.client.post("/match/download", data={**form, "price_mode": mode}, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()["download_url"]

        priced = export("tax")
        request = {"dataset": "products", "include_drawings": "1"}
        with self.client.post("/business-data-sync/export", data=request) as package:
            self.assertEqual(package.status_code, 200)
            package_content = package.data
        path = next((self.root / "outputs").rglob("business-data-*.tar.gz"))
        url = "/download/" + path.relative_to(self.root / "outputs").as_posix()
        self.change(view_catalog_prices="allow")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post("/business-data-sync/export", data=request).status_code, 403)
        self.assertEqual(self.client.post("/business-data-sync/preview", data={
            "package": (io.BytesIO(package_content), "test.tar.gz"),
        }).status_code, 403)
        with self.client.post("/business-data-sync/export", data={"dataset": "products"}) as plain:
            self.assertEqual(plain.status_code, 200)
            preview = self.client.post("/business-data-sync/preview", data={
                "package": (io.BytesIO(plain.data), "product.tar.gz"),
            })
            self.assertEqual(preview.status_code, 200)
            uploaded = next((self.root / "uploads").rglob("*product.tar.gz"))
            self.assertEqual(self.client.post("/business-data-sync/apply", data={"package_path": str(uploaded)}).status_code, 403)
        self.change()
        self.assertEqual(self.client.get(priced).status_code, 403)
        self.assertEqual(self.client.post("/business-data-sync/export", data={"dataset": "products"}).status_code, 403)
        unpriced = export("none")
        with self.client.get(unpriced) as saved:
            self.assertEqual(saved.status_code, 200)
            book = load_workbook(io.BytesIO(saved.data))
            self.assertNotIn(673.41, [value for row in book.active.values for value in row])
            book.close()
        links = [row["download_url"] for row in self.client.get("/history-files").get_json()["rows"]]
        self.assertIn(unpriced, links)
        self.assertNotIn(priced, links)
