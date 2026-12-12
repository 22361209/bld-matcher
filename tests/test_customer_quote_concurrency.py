from __future__ import annotations

import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


class CustomerQuoteConcurrencyTests(WebAppTestBase):
    def setUp(self):
        from app.modules.customers.factory import get_customer_service
        from app.modules.quotes.factory import get_quote_service

        self.login()
        self.customers = get_customer_service()
        self.quotes = get_quote_service()
        name = self._testMethodName
        self.register_customer_and_product(name, "K-CONCURRENT")
        self.customer = self.customers.find_by_name(name)
        self.customer_url = f"/customers/{self.customer.id}"
        self.quote = self.quotes.create(
            {
                "customer_name": name,
                "bld_no": "K-CONCURRENT",
                "tax_price": "1.2",
                "currency": "CNY",
                "quote_date": "2026-12-12",
            },
            actor="creator",
        )

    def post(self, url, **data):
        return self.client.post(url, data=data, headers={"Accept": "application/json"})

    def test_customer_rename_invalidates_existing_quote_forms_and_cannot_be_replayed(self):
        original = self.customer.edit_version
        html = self.client.get(self.customer_url).get_data(as_text=True)
        self.assertIn(f'name="version" value="{original}"', html)
        renamed = self.post(
            self.customer_url + "/identity/name", version=original, name="改名后客户", reason="核对名称"
        )
        self.assertEqual(renamed.status_code, 200)
        for suffix, values in (
            ("/identity/name", {"name": "旧表单覆盖", "reason": "改名"}),
            ("/identity/code", {"code": "STALE", "reason": "改编号"}),
            ("/owner", {"owner_username": ""}),
            ("/status", {"status": "inactive"}),
        ):
            for token in (original, ""):
                with self.subTest(suffix=suffix, token=token):
                    response = self.post(self.customer_url + suffix, version=token, **values)
                    self.assertEqual(response.status_code, 409)
                    self.assertIn("刷新", response.get_json()["error"])
        for action in ("edit", "delete"):
            for token in (None, "", "abc", "0", "9" * 5000, str(self.quote.version)):
                with self.subTest(action=action, token=str(token)[:10]):
                    response = self.post(
                        f"/quotes/{self.quote.id}/{action}", version=token, remark="旧表单", tax_price="888"
                    )
                    self.assertEqual(response.status_code, 409)
        current = self.quotes.get_record(self.quote.id)
        self.assertEqual(current.customer_name, "改名后客户")
        self.assertEqual(current.version, self.quote.version + 1)
        self.assertEqual(current.tax_price, self.quote.tax_price)
        self.assertEqual(self.customers.get(self.customer.id).status, "active")

    def test_simultaneous_customer_edits_admit_only_one_writer_even_in_the_same_second(self):
        from app.modules.customers.domain import CustomerValidationError

        barrier = Barrier(2)

        def write(name):
            barrier.wait(timeout=5)
            try:
                return self.customers.rename(
                    self.customer.id, name, reason="并发校验", actor=name, expected_version=self.customer.edit_version
                )
            except CustomerValidationError as exc:
                self.assertEqual(exc.code, "customer.version_conflict")
                return None

        with patch("app.modules.customers.repository.now_text", return_value=self.customer.updated_at):
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(write, ("并发改名 A", "并发改名 B")))
        self.assertEqual(results.count(None), 1)
        winner = next(item for item in results if item)
        self.assertNotEqual(winner.edit_version, self.customer.edit_version)
        self.assertEqual(self.customers.get(self.customer.id).name, winner.name)
        current = self.quotes.get_record(self.quote.id)
        self.assertEqual((current.customer_name, current.version), (winner.name, self.quote.version + 1))

    def test_customer_rename_and_quote_update_roll_back_together_on_audit_failure(self):
        with patch("app.modules.customers.service.log_event", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                self.customers.rename(
                    self.customer.id,
                    "不应保存",
                    reason="测试事务",
                    actor="tester",
                    expected_version=self.customer.edit_version,
                )
        self.assertEqual(self.customers.get(self.customer.id), self.customer)
        self.assertEqual(self.quotes.get_record(self.quote.id), self.quote)

    def test_reassigning_quote_while_the_destination_customer_is_renamed_cannot_leave_a_stale_name(self):
        from app.modules.quotes.domain import QuoteValidationError

        target = self.customers.create("变更前目标", actor="owner")
        barrier = Barrier(2)

        def reassign():
            barrier.wait(timeout=5)
            try:
                self.quotes.update(
                    self.quote.id, {"customer_name": target.name}, expected_version=self.quote.version, actor="editor"
                )
            except QuoteValidationError as exc:
                self.assertEqual(exc.code, "quote.customer_unknown")

        with ThreadPoolExecutor(max_workers=1) as workers:
            future = workers.submit(reassign)
            barrier.wait(timeout=5)
            renamed = self.customers.rename(
                target.id, "变更后目标", reason="重命名", actor="owner", expected_version=target.edit_version
            )
            future.result(timeout=10)
        current = self.quotes.get_record(self.quote.id)
        self.assertIn(current.customer_id, (self.customer.id, renamed.id))
        self.assertEqual(current.customer_name, self.customers.get(current.customer_id).name)

    def test_contacts_are_checked_as_a_group_before_changing_the_primary_contact_or_deleting(self):
        first = self.customers.save_contact(self.customer.id, {"name": "第一人"}, actor="creator")
        html = self.client.get(self.customer_url + "?view=contacts").get_data(as_text=True)
        version = re.search(r'name="version" value="(\w+)" data-versioned-edit', html).group(1)
        save = self.customer_url + "/contacts/save"
        self.assertEqual(self.post(save, name="第二人", is_primary="1", version=version).status_code, 200)
        self.assertEqual(self.post(save, contact_id=first.id, name="覆盖", version=version).status_code, 409)
        self.assertEqual(self.post(save, contact_id=first.id, name="覆盖").status_code, 409)
        self.assertEqual(self.post(f"{self.customer_url}/contacts/{first.id}/delete", version=version).status_code, 409)
        contacts = self.customers.detail(self.customer.id)["contacts"]
        self.assertEqual([(row.name, row.is_primary) for row in contacts], [("第二人", True), ("第一人", False)])

    def test_product_update_and_delete_require_an_unchanged_snapshot(self):
        from app.modules.customer_products.factory import get_customer_product_service

        products = get_customer_product_service()
        product = products.create(self.customer.id, "K-CONCURRENT", actor="creator")
        html = self.client.get(self.customer_url + "?view=products").get_data(as_text=True)
        self.assertIn(f'data-version="{product.edit_version}"', html)
        url = f"{self.customer_url}/products/{product.id}"
        response = self.post(url + "/update", customer_product_code="CHECKED", version=product.edit_version)
        self.assertEqual(response.status_code, 200)
        for action in ("update", "delete"):
            for token in ("", product.edit_version):
                stale = self.post(f"{url}/{action}", version=token, customer_product_code="STALE")
                self.assertEqual(stale.status_code, 409)
        self.assertEqual(products.get(self.customer.id, product.id).customer_product_code, "CHECKED")


if __name__ == "__main__":
    unittest.main()
