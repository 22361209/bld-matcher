from __future__ import annotations

import re
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


class AdminEditRevisionsTest(WebAppTestBase):
    def setUp(self):
        from app.modules.admin.factory import get_admin_service

        self.login()
        self.admin = get_admin_service()
        self.role = self.admin.save_role(
            {"name": self._testMethodName[-30:]}, ["view_products", "view_logs"], actor="007"
        )
        self.role_edit = f"/roles/{self.role}/edit"
        self.role_matrix = f"/users?view=roles&role_key={self.role}"
        self.role_save = f"/roles/{self.role}/permissions"

    def create_user(self):
        self.identity = {"role": self.role, "username": self._testMethodName, "active": "1"}
        self.user_id = self.admin.save_user(
            {**self.identity, "password": "admin-test-fixture", "permission_overrides": {"view_logs": "deny"}},
            actor="007",
        )
        self.identity["id"] = str(self.user_id)
        self.user_edit = f"/users/{self.user_id}/edit"
        self.user_matrix = f"/users?view=accounts&user_id={self.user_id}"
        self.user_save = f"/users/{self.user_id}/permissions"

    def assert_conflict(self, path, **data):
        response = self.client.post(path, data=data, headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("未保存", response.get_json()["error"])

    def test_rename_keeps_owner_and_old_outputs_isolated_by_user_id(self):
        from app.modules.customers.factory import get_customer_service

        customers = get_customer_service()
        role = self.admin.save_role({"name": "合同及询价"}, ["view_contracts", "generate_contract", "generate_match"], actor="007")
        data = {"username": "sales01", "role": role, "active": "1", "password": "temporary-pw"}
        uid = self.admin.save_user(data, actor="007")
        customer = customers.create("示例客户", actor="007")
        customers.update_owner(customer.id, "sales01", actor="007")

        def login(name):
            client = self.web.app.test_client()
            client.post("/login", data={"username": name, "password": "temporary-pw"})
            return client

        with login("sales01").post("/purchase-contracts/generate", data={
            "contract_no": "CG-OWNER", "supplier_name": "Fixture",
            "product_code[]": "K1111", "quantity[]": "1", "unit_price[]": "3.50",
        }) as pdf:
            self.assertEqual(pdf.content_type, "application/pdf")
        self.admin.save_user({**data, "id": uid, "username": "sales02", "password": "",
                              "revision": self.admin.access_page(editing_user_id=uid).editing_user["revision"]}, actor="007")
        self.admin.save_user(data, actor="007")
        self.assertEqual(customers.get(customer.id).owner_username, "sales02")
        old, new = login("sales01"), login("sales02")
        self.assertIn("CG-OWNERFixture", new.get("/contracts?contract_q=CG-OWNER").text)
        self.assertNotIn("CG-OWNERFixture", old.get("/contracts?contract_q=CG-OWNER").text)
        path = f"/download/u{uid}-sales01/采购合同/Fixture/CG-OWNERFixture.pdf"
        with new.get(path) as reply:
            self.assertEqual(reply.content_type, "application/pdf")
        self.assertNotEqual(old.get(path).status_code, 200)

    def test_disabled_account_is_not_reactivated_by_an_old_identity_form(self):
        self.create_user()
        stale = self.edit_revision(self.user_edit)
        current = self.edit_revision(self.user_edit)
        response = self.client.post("/users/save", data={**self.identity, "active": "0", "revision": current})
        self.assertEqual(response.status_code, 302)
        self.assert_conflict("/users/save", **self.identity, revision=stale, display_name="过期")
        self.assert_conflict("/users/save", **self.identity)
        user = self.admin.user(self.user_id)
        self.assertFalse(user["active"])
        self.assertNotEqual(user["display_name"], "过期")

    def test_same_timestamp_password_reset_invalidates_loaded_account_form(self):
        self.create_user()
        stale = self.edit_revision(self.user_edit)
        initial = self.admin.user(self.user_id)
        with patch("app.modules.admin.persistence.revision_time", return_value=initial["updated_at"]):
            self.client.post("/users/save", data={
                **self.identity, "revision": stale, "password": "reset-fixture-password",
            })
        current = self.admin.user(self.user_id)
        self.assertEqual(current["updated_at"], initial["updated_at"])
        self.assertEqual(current["session_version"], initial["session_version"] + 1)
        self.assert_conflict("/users/save", **self.identity, revision=stale, password="old-form-fixture")
        for user in self.admin.access_page(editing_user_id=self.user_id).users:
            self.assertNotIn("password_hash", user)
            self.assertNotIn("session_version", user)

    def test_account_identity_and_permission_editors_share_one_revision(self):
        self.create_user()
        stale_identity = self.edit_revision(self.user_edit)
        stale_permissions = self.edit_revision(self.user_matrix)
        response = self.client.post(self.user_save, data={
            "revision": stale_permissions, "permission_selection_present": "1", "permission_view_products": "deny",
        })
        self.assertEqual(response.status_code, 302)
        self.assert_conflict("/users/save", **self.identity, revision=stale_identity)
        self.assert_conflict(self.user_save, revision=stale_permissions, permission_selection_present="1")
        self.assert_conflict(self.user_save, permission_selection_present="1")
        self.assertEqual(self.admin.user(self.user_id)["permission_overrides"], {"view_products": "deny"})
        current = self.edit_revision(self.user_edit)
        self.client.post("/users/save", data={**self.identity, "role": "admin", "revision": current})
        self.assertIn("已保留 1 项个人设置", self.client.get(self.user_matrix).text)
        self.assert_conflict(self.user_save, revision=current, permission_selection_present="1")
        self.client.post("/users/save", data={**self.identity, "revision": self.edit_revision(self.user_edit)})
        user = self.admin.user(self.user_id)
        self.assertEqual(user["role"], self.role)
        self.assertNotIn("view_products", user["permissions"])

    def test_role_changes_invalidate_personal_permissions_shown_against_old_role(self):
        self.create_user()
        personal = self.edit_revision(self.user_matrix)
        identity = self.edit_revision(self.user_edit)
        self.client.post(self.role_save, data={
            "revision": self.edit_revision(self.role_matrix), "permission_selection_present": "1",
            "permissions": ["view_products"],
        })
        self.assert_conflict(self.user_save, revision=personal, permission_selection_present="1")
        self.assert_conflict("/users/save", **self.identity, revision=identity)
        self.assertEqual(self.admin.user(self.user_id)["permission_overrides"], {"view_logs": "deny"})

    def test_role_name_permissions_and_delete_all_require_the_latest_revision(self):
        stale = self.edit_revision(self.role_edit)
        save = {"role_key": self.role, "name": "已核对"}
        previous = {"permission_selection_present": "1", "permissions": ["view_products", "view_logs"]}
        delete_path = f"/roles/{self.role}/delete"
        self.client.post(self.role_save, data={
            "revision": self.edit_revision(self.role_matrix), "permission_selection_present": "1",
            "permissions": ["view_products"],
        })
        for version in (stale, ""):
            self.assert_conflict("/roles/save", **save, revision=version)
            self.assert_conflict(self.role_save, **previous, revision=version)
            self.assert_conflict(delete_path, revision=version)
        refreshed = self.edit_revision(self.role_edit)
        self.client.post("/roles/save", data={**save, "revision": refreshed})
        self.assert_conflict(self.role_save, **previous, revision=refreshed)
        role = self.admin.access_page(editing_role_key=self.role).editing_role
        self.assertEqual(role["permissions"], ["view_products"])
        self.assertEqual(role["name"], save["name"])
        html = self.client.get("/users?view=role-list").text
        form = re.search(rf'action="{delete_path}"[^>]*>(.*?)</form>', html, re.DOTALL)
        current = re.search(r'name="revision" value="([^"]+)"', form[1])
        self.client.post(delete_path, data={"revision": current[1]})
        self.assertIsNone(self.admin.access_page(editing_role_key=self.role).editing_role)
