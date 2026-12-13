from __future__ import annotations

import json
import re
import sqlite3
from html import unescape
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

    def test_manual_drawing_upload_checks_open_dialog_even_after_rename(self):
        product = self.add_product("K5888")
        url = self.drawing_url(product)
        def upload(name, version):
            return self.client.post(url + "/versions", data={"version": version, "files": drawing(name)},
                                    headers=self.headers)

        self.assertEqual(upload("v1", product.edit_version).status_code, 200)
        old = self.client.get(url + "/versions.json").get_json()["version"]
        self.products.rename_bld_no("K5888", "K5999", actor="007", backup_path=self.root / "backup" / "rename.db")
        self.assertEqual(upload("K5888", old).status_code, 409)
        new = self.client.get(url + "/versions.json").get_json()["version"]
        self.assertEqual(upload("K5999", new).status_code, 200)
        for revision in ("", old, new):
            self.assertEqual(upload("stale", revision).status_code, 409)
        state = self.client.get(url + "/versions.json").get_json()
        self.assertEqual(state["bld_no"], "K5999")
        self.assertEqual([v["original_name"] for v in state["versions"]], ["K5999.pdf", "v1.pdf"])

    def test_document_version_uses_original_metadata_and_file_revision(self):
        from app.modules.customer_documents.factory import get_customer_document_service

        service = get_customer_document_service()
        cid = self.customer.id
        fields = {"title": "标贴A", "category": "label"}
        group = service.create(cid, fields, files=(drawing("v1"),), actor="007")
        url = f"/customers/{cid}/documents/{group.id}/versions"
        html = self.client.get(f"/customers/{cid}?view=documents").get_data(as_text=True)
        form = html.split('class="customer-document-version-form"')[1].split("</form>")[0]
        self.assertIn(f'name="version" value="{group.edit_version}"', form)
        changed = service.update(cid, group.id, {**fields, "title": "标贴B"}, actor="007",
                                 expected_version=group.edit_version)
        def upload(version):
            return self.client.post(url, data={"files": drawing("v2"), "version": version}, headers=self.headers)
        for revision in ("", group.edit_version):
            self.assertEqual(upload(revision).status_code, 409)
        self.assertEqual(upload(changed.edit_version).status_code, 200)
        self.assertEqual(upload(changed.edit_version).status_code, 409)
        current = service.get(cid, group.id)
        self.assertEqual((current.title, current.current_version, len(current.files)), ("标贴B", 2, 2))

    def test_add_replace_and_remove_quote_links_invalidate_both_delete_confirmations(self):
        product = self.add_product("K7999")
        cid = self.customer.id
        quote = self.quotes.latest(customer_name=self.customer.name, bld_no="K7999")
        for name in ("v1", "v2"):
            product = self.customer_products.upload_version(cid, product.id, "customer", [drawing(name)], actor="007")
        first, second = product.slot("customer").files
        product_url = f"/customers/{cid}/products/{product.id}/delete"
        quote_url = f"/quotes/{quote.id}/delete"

        def snapshots():
            html = self.client.get(f"/customers/{cid}?view=products").get_data(as_text=True)
            form = html.split(f'action="{product_url}"')[1].split("</form>")[0]
            token = re.search(r'name="version" value="([^"]+)"', form).group(1)
            page = self.client.get("/quotes?bld_no=K7999").get_data(as_text=True)
            payloads = [json.loads(unescape(raw)) for raw in re.findall(r"data-quote-edit-record='([^']*)'", page)]
            record = next(item for item in payloads if item["id"] == quote.id)
            return [(product_url, {"version": token}), (quote_url, {
                "version": record["version"], "drawing_version": record.get("drawing_version", ""),
            })]

        def reject_both(old):
            for url, data in old:
                self.assertEqual(self.client.post(url, data=data, headers=self.headers).status_code, 409, url)
            self.assertEqual(self.customer_products.get(cid, product.id).edit_version, product.edit_version)
            self.assertEqual(self.quotes.get_record(quote.id).version, quote.version)
            self.assertTrue(self.customer_products.file_payload(cid, first.id, actor="007").path.is_file())

        def unlink():
            link = self.quotes.drawing_links_by_quote_no(quote.quote_no)[quote.id][0].link
            self.quotes.unlink_drawing(quote.id, link.id, actor="007")

        original = snapshots()
        self.quotes.link_drawing(quote.id, first.id, actor="007")
        reject_both(original)
        linked = snapshots()
        unlink()
        reject_both(linked)
        self.quotes.link_drawing(quote.id, second.id, actor="007")
        reject_both(linked)
        (_, product_fields), (_, quote_fields) = snapshots()
        self.assertEqual(self.client.post(quote_url, data=quote_fields, headers=self.headers).status_code, 200)
        self.assertEqual(self.client.post(product_url, data=product_fields, headers=self.headers).status_code, 409)
        current = self.customer_products.get(cid, product.id)
        self.assertEqual(self.client.post(product_url, data={"version": current.delete_version},
                                          headers=self.headers).status_code, 200)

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
