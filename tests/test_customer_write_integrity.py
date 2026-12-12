from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.test_product_media_rollback import drawing
from tests.web_app_test_base import WebAppTestBase


class CustomerWriteIntegrityTest(WebAppTestBase):
    def setUp(self):
        from app.modules.customer_products.factory import get_customer_product_service
        from app.modules.customers.factory import get_customer_service
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service

        self.login()
        self.products = get_product_service()
        self.customers = get_customer_service()
        self.customer_products = get_customer_product_service()
        self.quotes = get_quote_service()
        self.customer = self.customers.create(self._testMethodName, actor="007")
        self.headers = {"Accept": "application/json"}

    def add_product(self, code):
        self.products.save(
            dict(bld_no=code, item="Arm", active=1, price_cny=80),
            actor="007", drawing_file=drawing(code),
        )
        self.quotes.create(
            {"customer_name": self.customer.name, "bld_no": code, "tax_price": 80}, actor="007",
        )
        return self.customer_products.create(self.customer.id, code, actor="007")

    def drawing_url(self, product, kind="bld"):
        return f"/customers/{self.customer.id}/products/{product.id}/drawings/{kind}"

    def test_price_and_customer_are_atomic_with_audit_and_retry_response(self):
        from app.platform import idempotency

        self.add_product("K7771")
        product = self.products.find_by_bld("K7771")
        token = self.create_internal_api_token(scopes=["products:write", "quotes:write"])
        for url, body, key, status in (
            (f"/api/v1/products/{product.id}/price", {"price_cny": 105, "expected_updated_at": product.updated_at},
             "test-price-atomic", 200),
            ("/api/v1/customers", {"name": "Atomic entry"}, "test-customer-atomic", 201),
        ):
            def send():
                headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
                return self.client.post(url, headers=headers, json=body)

            with (
                patch.object(idempotency, "record_api_mutation", side_effect=RuntimeError("audit unavailable")),
                self.assertLogs("app.platform.api_errors", level="ERROR"),
            ):
                self.assertEqual(send().status_code, 500)
            if status == 200:
                self.assertEqual(self.products.get(product.id), product)
            else:
                self.assertFalse(self.customers.lookup("Atomic entry", limit=10))
            success = send()
            self.assertEqual(success.status_code, status, success.get_json())
            with patch.object(idempotency, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime.now() + timedelta(minutes=6)
                replay = send()
            self.assertEqual(replay.headers["Idempotency-Replayed"], "true")
            self.assertEqual(replay.get_json(), success.get_json())
        self.assertEqual(self.products.get(product.id).price_cny, 105)
        self.assertEqual(len(self.customers.lookup("Atomic entry", limit=10)), 1)

    def test_rename_and_code_reuse_during_catalog_import_cannot_attach_another_pdf(self):
        product = self.add_product("K7474")
        service = self.customer_products
        lookup = service.catalog.drawing_source

        def rename(code):
            self.products.rename_bld_no(code, "K7585", actor="007", backup_path=self.root / "backup" / "old.sqlite3")
            self.products.save(
                dict(bld_no=code, item="Other", active=1), actor="007",
                drawing_file=drawing("different"), expected_revision="",
            )
            return lookup(code)

        url = self.drawing_url(product)
        preview = self.client.get(url + "/versions.json").get_json()
        fields = {name: preview[name] for name in ("version", "catalog_revision")}
        with patch.object(service.catalog, "drawing_source", side_effect=rename):
            response = self.client.post(url + "/import-catalog", data=fields, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        current = service.get(self.customer.id, product.id)
        self.assertEqual(current.bld_no, "K7585")
        self.assertIsNone(current.slot("bld"))
        self.assertEqual(self.client.post(url + "/import-catalog", data=fields, headers=self.headers).status_code, 409)

    def test_catalog_replacement_invalidates_preview_and_reopening_uses_new_pdf(self):
        product = self.add_product("K7621")
        url = self.drawing_url(product)

        def preview():
            state = self.client.get(url + "/versions.json").get_json()
            return {name: state[name] for name in ("version", "catalog_revision")}

        old = preview()
        self.products.save_drawing(self.products.find_by_bld(product.bld_no).id, drawing("new"), actor="007")
        self.assertEqual(self.client.post(url + "/import-catalog", data=old, headers=self.headers).status_code, 409)
        self.assertEqual(self.client.post(url + "/import-catalog", data=preview(), headers=self.headers).status_code, 200)
        slot = self.customer_products.get(self.customer.id, product.id).slot("bld")
        self.assertEqual(slot.current_version, 1)
        self.assertEqual(slot.current_file.original_name, "new.pdf")

    def test_current_version_cannot_be_stale_missing_or_corrupt(self):
        product = self.add_product("K7622")
        url = self.drawing_url(product, "customer")
        service = self.customer_products

        def upload(name):
            return service.upload_version(self.customer.id, product.id, "customer", (drawing(name),), actor="007")

        first = upload("v1").slot("customer").current_file
        upload("v2")
        old = self.client.get(url + "/versions.json").get_json()
        latest = upload("v3")

        def select(version):
            return self.client.post(
                url + "/current", data={"version_no": 1, "file_id": first.id, "version": version}, headers=self.headers,
            )

        self.assertEqual(select(old["version"]).status_code, 409)
        self.assertEqual(select("").status_code, 409)
        path = service.file_payload(self.customer.id, first.id, actor="007").path
        self.assertTrue(path.is_relative_to(self.root.resolve()))
        content = path.read_bytes()
        path.write_bytes(content.replace(b"v1", b"xx"))
        self.assertEqual(select(latest.edit_version).status_code, 400)
        path.unlink()
        self.assertEqual(select(latest.edit_version).status_code, 400)
        self.assertEqual(service.get(self.customer.id, product.id).slot("customer").current_version, 3)
        path.write_bytes(content)
        self.assertEqual(select(latest.edit_version).status_code, 200)

    def test_old_archive_confirmation_cannot_retire_renamed_or_replaced_documents(self):
        from app.modules.customer_documents.factory import get_customer_document_service

        service = get_customer_document_service()
        cid = self.customer.id
        fields = {"title": "旧标贴", "category": service.categories()[0]["value"], "description": "包装"}
        group = service.create(cid, fields, files=(drawing("old"),), actor="007")
        url = f"/customers/{cid}/documents/{group.id}/archive"
        renamed = service.update(
            cid, group.id, {**fields, "title": "新标贴"}, actor="007", expected_version=group.edit_version,
        )
        current = service.add_version(cid, group.id, (drawing("new"),), actor="007")
        for version in ("", group.edit_version, renamed.edit_version):
            self.client.post(url, data={"version": version})
            self.assertFalse(service.get(cid, group.id).archived)
        html = self.client.get(f"/customers/{cid}?view=documents").get_data(as_text=True)
        self.assertIn(f'name="version" value="{current.edit_version}"', html.split('class="customer-document-archive-form"')[1])
        for _ in range(2):
            self.client.post(url, data={"version": current.edit_version})
            archived = service.get(cid, group.id)
            self.assertTrue(archived.archived)
            self.assertEqual(archived.files, current.files)

    def test_drawing_detail_and_list_use_a_bounded_number_of_connections(self):
        product = self.add_product("K7800")
        url = self.drawing_url(product) + "/versions.json?row=1"

        def counts(size):
            with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as opened:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["bld_no"], "K7800")
                detail_count = opened.call_count
                opened.reset_mock()
                records = self.customer_products.list_for_customer(self.customer.id)
                self.assertEqual(len(records), size)
                self.assertTrue(all(row.catalog.item_name == "Arm" for row in records))
                return detail_count, opened.call_count

        baseline = counts(1)
        for index in range(1, 11):
            self.add_product(f"K78{index:02}")
        self.assertEqual(counts(11), baseline)
        self.assertLessEqual(baseline[1], 2)
