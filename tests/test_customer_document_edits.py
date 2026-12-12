from __future__ import annotations

from tests.web_app_test_base import WebAppTestBase


class CustomerDocumentEditsTest(WebAppTestBase):
    def test_old_label_form_cannot_overwrite_a_new_description(self):
        from app.modules.customer_documents.factory import get_customer_document_service
        from app.modules.customers.factory import get_customer_service

        self.login()
        service = get_customer_document_service()
        customer = get_customer_service().create("客户标签并发", actor="007")
        fields = {"category": "label", "title": "外箱标签", "description": "白底黑字"}
        group = service.create(customer.id, fields, actor="007")
        url = f"/customers/{customer.id}/documents/{group.id}/update"
        page = self.client.get(f"/customers/{customer.id}?view=documents").get_data(as_text=True)
        self.assertIn(f'name="version" value="{group.edit_version}" data-versioned-edit', page)
        headers = {"Accept": "application/json"}
        saved = self.client.post(
            url, data={**fields, "description": "黄底红字", "version": group.edit_version}, headers=headers,
        )
        self.assertEqual(saved.status_code, 200)
        for version in ("", group.edit_version):
            stale = self.client.post(
                url, data={**fields, "title": "国内标签要求", "version": version}, headers=headers,
            )
            self.assertEqual(stale.status_code, 409)
            self.assertFalse(stale.get_json()["ok"])
        latest = service.get(customer.id, group.id)
        self.assertEqual(latest.title, "外箱标签")
        self.assertEqual(latest.description, "黄底红字")
        self.assertNotEqual(latest.edit_version, group.edit_version)
