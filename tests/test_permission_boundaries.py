from __future__ import annotations

import io
import unittest
from itertools import product
from unittest.mock import patch

from app.platform.permissions import PERMISSION_BY_KEY, effective_permissions
from tests.web_app_test_base import WebAppTestBase


class PermissionDependencyTests(unittest.TestCase):
    def test_development_view_is_required_and_never_implicitly_granted(self):
        keys = ["view_development", "edit_development", "view_development_files"]
        for cases in product(product((False, True), (None, "allow", "deny")), repeat=len(keys)):
            role = {k for k, (selected, _) in zip(keys, cases) if selected}
            overrides = {k: effect for k, (_, effect) in zip(keys, cases) if effect}
            expected = {k for k, (selected, effect) in zip(keys, cases) if (selected if effect is None else effect == "allow")}
            if "view_development" not in expected:
                expected.clear()
            self.assertEqual(effective_permissions("custom", role, overrides), expected, cases)
            self.assertTrue(set(keys) <= effective_permissions("admin", role, overrides))
        for key in keys[1:]:
            self.assertEqual(PERMISSION_BY_KEY[key].requires, ("view_development",))


class PriceHistoryBoundariesTests(WebAppTestBase):
    def setUp(self):
        from app.modules.admin.factory import get_admin_service
        from app.modules.customers.factory import get_customer_service
        from app.modules.quotes.factory import get_quote_service

        self.register_customer_and_product("权限测试客户", "HISTORY01")
        self.customers = get_customer_service()
        customer = self.customers.find_by_name("权限测试客户")
        self.detail_path = f"/customers/{customer.id}"
        self.business_path = self.detail_path + "?view=business"
        self.quotes = get_quote_service()
        self.record = self.quotes.create({
            "bld_no": "HISTORY01", "customer_name": customer.name, "quote_date": "2025-04-05",
            "tax_price": "728.13", "currency": "CNY",
        }, actor="007")
        self.filters = {"customer_name": customer.name, "bld_no": "HISTORY01"}
        self.admin = get_admin_service()
        self.uid = self.admin.save_user({
            "role": "viewer", "active": "1", "username": self._testMethodName, "password": "test-fixture",
            "permission_overrides": {"view_customers": "allow", "view_customer_prices": "allow"},
        }, actor="007")
        self.client.post("/login", data={"username": self._testMethodName, "password": "test-fixture"})

    def grant(self, *extra):
        revision = self.admin.access_page(editing_user_id=self.uid).editing_user["revision"]
        self.admin.update_user_overrides(
            self.uid, {key: "allow" for key in ("view_customers", *extra)}, actor="007", expected_revision=revision,
        )

    def page(self, path, **kwargs):
        response = self.client.get(path, **kwargs)
        self.assertEqual(response.status_code, 200, path)
        return response.get_data(as_text=True)

    def test_quote_amount_survives_revocation_but_no_summaries_or_shortcuts_are_loaded(self):
        self.grant("view_customer_prices", "view_price_history")
        self.assertIn("报价单数", self.page("/customers"))
        self.assertIn("2025-04-05", self.page(self.detail_path))
        self.assertIn("查看全部报价", self.page(self.business_path))
        self.assertIn("最近一次报价", self.page("/quotes/fragment", query_string=self.filters))
        self.grant("view_customer_prices")
        with (
            patch.object(self.customers.business_reader, "quote_stats") as stats,
            patch.object(self.customers.business_reader, "quote_history") as history,
            patch.object(self.customers.contract_reader, "documents") as contracts,
            patch("app.modules.quotes.service.QuoteService.latest") as latest,
        ):
            for path in ("/customers", self.detail_path, self.business_path):
                html = self.page(path)
                self.assertIn("权限测试客户", html)
                for text in ("报价单数", "报价产品", "最近报价", "2025-04-05", ">查看报价<", "view=business", "查看全部报价"):
                    self.assertNotIn(text, html)
            for path in ("/quotes", "/quotes/fragment"):
                html = self.page(path, query_string=self.filters)
                self.assertIn("728.1300", html)
                self.assertNotIn("最近一次报价", html)
                self.assertNotIn(">历史</a>", html)
            for read in (stats, history, contracts, latest):
                read.assert_not_called()

    def test_summary_does_not_grant_access_to_quote_details_or_contracts(self):
        self.grant("view_price_history")
        with patch.object(self.customers.contract_reader, "documents") as contracts:
            html = self.page(self.business_path)
            self.assertIn(self.record.quote_no, html)
            self.assertNotIn("查看全部报价", html)
            self.assertNotIn("销售合同", html)
            self.assertNotIn("728.13", html)
            contracts.assert_not_called()
        self.assertEqual(self.client.get("/quotes", headers={"Accept": "application/json"}).status_code, 403)

    def test_view_contracts_keeps_its_own_tab_without_quote_summary(self):
        self.grant("view_contracts")
        with (
            patch.object(self.customers.business_reader, "quote_stats") as stats,
            patch.object(self.customers.business_reader, "quote_history") as history,
        ):
            html = self.page(self.business_path)
            self.assertIn("销售合同", html)
            self.assertNotIn("历史报价", html)
            self.assertNotIn(self.record.quote_no, html)
            stats.assert_not_called()
            history.assert_not_called()


class CustomerDocumentAccessTests(WebAppTestBase):
    def test_file_and_edit_rights_are_rechecked_on_each_action_including_archived_files(self):
        from app.modules.admin.factory import get_admin_service
        from app.modules.customer_documents.factory import get_customer_document_service
        from app.modules.customers.factory import get_customer_service

        self.register_customer_and_product("资料权限测试客户", "DOCUMENT01")
        customer_id = get_customer_service().find_by_name("资料权限测试客户").id
        documents = get_customer_document_service()
        admin = get_admin_service()
        user_id = admin.save_user({
            "role": "viewer", "active": "1", "username": "document-tester", "password": "test-fixture",
        }, actor="007")
        self.client.post("/login", data={"username": "document-tester", "password": "test-fixture"})

        def grant(*rights):
            revision = admin.access_page(editing_user_id=user_id).editing_user["revision"]
            overrides = {key: "allow" if key in rights else "deny"
                         for key in ("view_customers", "edit_customers", "delete_customers")}
            admin.update_user_overrides(user_id, overrides, actor="007", expected_revision=revision)

        base = f"/customers/{customer_id}/documents"
        page = f"/customers/{customer_id}?view=documents"
        headers = {"Accept": "application/json"}
        pdf = b"%PDF-1.4\ntest label\n%%EOF"
        fields = {"category": "label", "title": "标签", "language": "zh-CN"}
        grant("view_customers", "edit_customers")
        self.assertIn("新增客户资料", self.client.get(page).get_data(as_text=True))
        upload = {**fields, "files": (io.BytesIO(pdf), "label.pdf")}
        self.assertEqual(self.client.post(base, data=upload).status_code, 302)
        group, = documents.list_for_customer(customer_id)
        record = f"{base}/{group.id}"
        file_url = f"{base}/files/{group.current_files[0].id}"
        archive_fields = {"version": group.edit_version}
        self.assertEqual(self.client.post(record + "/archive", data=archive_fields, headers=headers).status_code, 403)
        grant("view_customers")
        html = self.client.get(page).get_data(as_text=True)
        self.assertIn("label.pdf", html)
        for control in ("新增客户资料", "编辑说明", "上传新版本", 'class="customer-document-archive-form"'):
            self.assertNotIn(control, html)
        for url in (base, record + "/update", record + "/versions", record + "/archive"):
            self.assertEqual(self.client.post(url, headers=headers).status_code, 403, url)
        self.assertEqual(documents.get(customer_id, group.id), group)

        grant("view_customers", "delete_customers")
        self.assertEqual(self.client.post(record + "/archive", data=archive_fields).status_code, 302)
        self.assertTrue(documents.get(customer_id, group.id).archived)
        grant("view_customers")
        for action in ("preview", "download"):
            with self.client.get(f"{file_url}/{action}") as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_data(), pdf)
                self.assertIn("no-store", response.headers["Cache-Control"])
        grant()
        with patch.object(documents, "file_payload") as read:
            for url in (page, file_url + "/preview", file_url + "/download"):
                self.assertEqual(self.client.get(url, headers=headers).status_code, 403, url)
            read.assert_not_called()
