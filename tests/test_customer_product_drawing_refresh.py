from __future__ import annotations

import io
import re

from tests.web_app_test_base import WebAppTestBase


class CustomerDrawingRefreshTest(WebAppTestBase):
    def test_selection_checks_file_identity_and_refreshes_product_edit_version(self):
        from app.modules.customer_products.factory import get_customer_product_service
        from app.modules.quotes.factory import get_quote_service

        self.login()
        name = "图纸刷新客户"
        headers = {"Accept": "application/json"}
        self.register_customer_and_product(name, "K001")
        self.register_customer_and_product(name, "K002")
        with self.web.connect(self.web.DB_PATH) as connection:
            customer = connection.execute("SELECT id FROM customers WHERE name = ?", (name,)).fetchone()[0]
        get_quote_service().create_many([
            {"customer_name": name, "bld_no": bld, "currency": "CNY", "tax_price": "10", "quote_date": "2026-01-01"}
            for bld in ("K001", "K002")
        ], actor="007")
        products = get_customer_product_service()
        first, second = [products.create(customer, bld, actor="007") for bld in ("K001", "K002")]

        def product_url(product):
            return f"/customers/{customer}/products/{product.id}"

        def drawings(product):
            return product_url(product) + "/drawings/customer"

        def versions(product):
            return self.client.get(drawings(product) + "/versions.json?row=1", headers=headers).get_json()

        for product in (first, second):
            for index in (1, 2):
                response = self.client.post(
                    drawings(product) + "/versions",
                    data={"version": versions(product)["version"], "files": (io.BytesIO(b"%PDF-1.4\nx"), f"file{index}.pdf")}, headers=headers,
                )
                self.assertEqual(response.status_code, 200)
        one = versions(first)
        two = versions(second)
        for file_id in ("", one["versions"][1]["file_id"], two["versions"][0]["file_id"]):
            rejected = self.client.post(
                drawings(second) + "/current",
                data={"version_no": "1", "file_id": file_id, "version": two["version"]}, headers=headers,
            )
            self.assertEqual(rejected.status_code, 409)
            self.assertEqual(versions(second)["current_version"], 2)
        accepted = self.client.post(
            drawings(second) + "/current",
            data={"version_no": "1", "file_id": two["versions"][1]["file_id"], "version": two["version"]},
            headers=headers,
        )
        self.assertEqual(accepted.status_code, 200)
        latest = versions(second)
        self.assertEqual(latest["current_version"], 1)
        self.assertEqual(versions(first)["current_version"], 2)
        self.assertNotIn(second.edit_version, two["row_html"])
        self.assertIn("K002", latest["row_html"])
        self.assertNotIn("K001", latest["row_html"])
        revision = re.search(r'data-version="([^"]+)"', latest["row_html"]).group(1)
        self.assertNotIn(revision, two["row_html"])
        edited = self.client.post(
            product_url(second) + "/update",
            data={"version": revision, "customer_product_code": "updated"}, headers=headers,
        )
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(products.get(customer, second.id).customer_product_code, "updated")
