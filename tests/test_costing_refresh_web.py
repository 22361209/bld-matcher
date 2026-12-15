"""The browser must choose a scope explicitly and authorize the same plan twice."""
import re
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


class CostRefreshWebTest(WebAppTestBase):
    def test_only_authorized_confirmations_write_and_preview_cannot_change_scope(self):
        from app.modules.admin.factory import get_admin_service

        self.login()
        costs = self.web.app.extensions["costing_service"]
        child = costs.create({"code": "BJ1", "kind": "ball", "items": [
            {"category": "球头组件", "name": "球销", "amount": "10"}]}, actor="007")
        headers = {"Accept": "application/json"}
        lookup = "/costs/references/lookup?q=BJ1"
        candidate, = self.client.get(lookup, headers=headers).get_json()["candidates"]
        row = {**candidate, "category": "球头组件", "mode": "unit", "product_code": "BJ1", "quantity": "2"}
        payload = {"code": "ARM", "items": [row]}
        self.assertEqual(self.client.post("/costs/new", json=payload, headers=headers).status_code, 409)
        self.assertEqual(costs.list(q="ARM")["total"], 0)
        row.update(part_price_mode="selected", picked_price_fraction=candidate.get("unit_price_fraction"))
        response = self.client.post("/costs/new", json=payload, headers=headers)
        self.assertEqual(response.status_code, 201, response.get_json())
        parent = response.get_json()["record"]
        costs.update(child["id"], {"items": [{**child["items"][0], "amount": "12"}]}, actor="007", expected_version=1)
        with self.client.session_transaction() as state:
            admin_id = state["user_id"]
        get_admin_service().save_user({"username": "cost-reader", "display_name": "核对", "password": "verify-password",
                                       "role": "viewer", "active": "1", "permission_overrides": {
                                           "view_costs": "allow", "view_cost_details": "allow"}},
                                      actor="007", actor_user_id=admin_id)
        viewer = self.web.app.test_client()
        viewer.post("/login", data={"username": "cost-reader", "password": "verify-password"})
        preview, confirm = "/costs/refresh/preview", "/costs/refresh/confirm"
        self.assertEqual(viewer.get(lookup, headers=headers).status_code, 403)
        self.assertNotIn("data-cost-refresh=", viewer.get("/costs").get_data(as_text=True))
        for url in (preview, confirm):
            self.assertEqual(viewer.post(url, json={"scope": "all"}, headers=headers).status_code, 403)

        self.web.app.config["TESTING"] = False
        self.addCleanup(self.web.app.config.update, TESTING=True)
        page = self.client.get("/costs?q=ARM").get_data(as_text=True)
        self.assertIn('data-cost-refresh="all"', page)
        self.assertEqual(self.client.post(preview, json={"scope": "all"}, headers=headers).status_code, 400)
        headers["X-CSRF-Token"] = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
        for data in ({}, {"id": ""}, {"scope": "all", "id": parent["id"]}, {"scope": "sheet"}):
            self.assertEqual(self.client.post(preview, json=data, headers=headers).status_code, 422)
        scope = {"scope": "sheet", "id": parent["id"], "version": parent["version"]}
        result = self.client.post(preview, json=scope, headers=headers).get_json()
        self.assertEqual((result["updated_models"], result["details"][0]["new_cost"]), (1, "24"))
        token = result["token"]
        self.assertEqual(self.client.post(confirm, json={"scope": "all", "token": token}, headers=headers).status_code, 409)
        self.assertEqual(costs.get(parent["id"]), parent)
        all_scope = {"scope": "all"}
        all_token = self.client.post(preview, json=all_scope, headers=headers).get_json()["token"]
        with patch("app.modules.costing.local_cutover.local_deployment", return_value=True):
            for target, old_token in ((scope, token), (all_scope, all_token)):
                old = self.client.post(confirm, json={**target, "token": old_token}, headers=headers)
                self.assertEqual(old.status_code, 409)
                self.assertEqual(costs.get(parent["id"]), parent)
            fresh = self.client.post(preview, json=scope, headers=headers).get_json()
            self.assertNotEqual(fresh["token"], token)
            response = self.client.post(confirm, json={**scope, "token": fresh["token"]}, headers=headers)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(costs.get(parent["id"])["net_cost"], "24")
        self.assertEqual(self.client.post(confirm, json={**scope, "token": token}, headers=headers).status_code, 409)
