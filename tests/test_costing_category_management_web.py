from __future__ import annotations

import re
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


PAGE = "/costs/categories"
JSON = {"Accept": "application/json"}


class CategoryManagementWebTest(WebAppTestBase):
    def setUp(self):
        assert self.web is not None
        self.app = self.web.app
        self.client = self.app.test_client()
        self.login()

    def test_management_requires_admin_even_for_cost_editors(self):
        from app.modules.admin.factory import get_admin_service

        editor = self.app.test_client()
        self.assertEqual(editor.get(PAGE, headers=JSON).status_code, 401)
        with self.client.session_transaction() as session:
            admin_id = session["user_id"]
        allowed = ("view_costs", "view_cost_list_full", "view_cost_details", "manage_costs")
        get_admin_service().save_user(
            {"username": "cost-editor", "display_name": "核算员", "password": "test-editor-password",
             "role": "viewer", "active": "1", "permission_overrides": dict.fromkeys(allowed, "allow")},
            actor="007", actor_user_id=admin_id,
        )
        editor.post("/login", data={"username": "cost-editor", "password": "test-editor-password"})
        rules = editor.get("/costs/rules").get_data(as_text=True)
        self.assertIn("成本类别与组合报价", rules)
        self.assertNotIn("成本类别管理", rules)
        self.assertEqual(editor.get(PAGE, headers=JSON).status_code, 403)
        self.assertEqual(editor.post(PAGE, data={"action": "disable"}, headers=JSON).status_code, 403)
        admin_rules = self.client.get("/costs/rules").get_data(as_text=True)
        self.assertIn('href="/costs/categories"', admin_rules)
        self.assertNotIn("/costs/transfer/line-codes", admin_rules)

    def test_form_retains_validation_errors_and_requires_csrf_and_server_identity(self):
        from app.modules.costing.category_repository import log_event

        page = self.client.get(PAGE).get_data(as_text=True)
        self.assertIn('data-page="costing.categories"', page)
        self.assertEqual(page.count('name="group_key"'), 9)
        token = re.findall(r'name="csrf_token" value="([^"]+)"', page)[0]
        data = {"action": "create", "actor": "forged", "name": "衬套支架", "group_key": "衬套组件", "keywords": "球座"}
        with patch.dict(self.app.config, TESTING=False):
            self.assertEqual(self.client.post(PAGE, data=data, headers=JSON).status_code, 400)
            data["csrf_token"] = token
            invalid = self.client.post(PAGE, data=data)
            self.assertEqual(invalid.status_code, 422)
            body = invalid.get_data(as_text=True)
            self.assertIn('value="衬套支架"', body)
            self.assertIn('value="衬套组件" required checked', body)
            self.assertIn('aria-invalid="true">球座</textarea>', body)
            data["keywords"] = "支架板、衬板"
            with patch("app.modules.costing.category_repository.log_event", wraps=log_event) as audit:
                saved = self.client.post(PAGE, data=data)
            self.assertEqual(saved.status_code, 303)
            self.assertEqual(audit.call_args.kwargs["actor"], "007")
        self.assertIn("支架板、衬板", self.client.get(saved.location).get_data(as_text=True))
        self.assertIn("支架板、衬板", self.client.get("/costs/rules").get_data(as_text=True))

    def test_rename_toggle_and_delete_use_the_displayed_version_and_confirm_name(self):
        from app.modules.costing.category_service import CategoryService

        directory = CategoryService(self.app.extensions["costing_service"].db_path)
        row = directory.change("create", {"name": "端盖组", "group_key": "球头组件"}, actor="fixture")
        key = row["id"]
        edit = self.client.get(PAGE, query_string={"edit": key}).get_data(as_text=True)
        self.assertIn('name="confirm_name"', edit)
        self.assertIn('data-confirm="永久删除「端盖组」', edit)
        self.assertNotIn('name="group_key"', edit)
        version = re.findall(r'name="version" value="(\d+)"', edit)[0]
        data = {"id": key, "version": version, "action": "update", "name": "端盖总成", "keywords": "球头端盖"}
        self.assertEqual(self.client.post(PAGE, data=data).status_code, 303)
        conflict = self.client.post(PAGE, data={**data, "name": "过时编辑"})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn('value="过时编辑"', conflict.get_data(as_text=True))
        self.assertIn("重新读取", conflict.get_data(as_text=True))
        for action, active in (("disable", False), ("enable", True)):
            current = next(item for item in directory.list() if item["id"] == key)
            response = self.client.post(PAGE, data={"id": key, "version": current["version"], "action": action})
            self.assertEqual(response.status_code, 303)
            row = next(item for item in directory.list() if item["id"] == key)
            self.assertEqual((row["active"], row["name"], row["group_key"]), (active, "端盖总成", "球头组件"))
            self.assertEqual("端盖总成" in self.client.get("/costs/rules").get_data(as_text=True), active)
        delete = {"id": key, "version": row["version"], "action": "delete"}
        self.assertEqual(self.client.post(PAGE, data={**delete, "confirm_name": "端盖组"}).status_code, 422)
        self.assertEqual(self.client.post(PAGE, data={**delete, "confirm_name": "端盖总成"}).status_code, 303)
        self.assertFalse(any(item["id"] == key for item in directory.list()))
        builtin = next(item for item in directory.list() if item["builtin"])
        self.assertNotIn('name="confirm_name"', self.client.get(
            PAGE, query_string={"edit": builtin["id"]}).get_data(as_text=True))
