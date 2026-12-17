"""Exercise cost-only permissions, optimistic editing and confirmed batch updates."""
from unittest.mock import patch
from uuid import uuid4

from tests.test_tube_weight_web import FormFields
from tests.web_app_test_base import WebAppTestBase


PAGE = "/tubes/costs"
JSON = {"Accept": "application/json"}


class TubeCostWebTest(WebAppTestBase):
    def setUp(self):
        from app.modules.tubes.factory import get_tube_cost_service, get_tube_service

        self.app = self.web.app
        self.client = self.app.test_client()
        self.login()
        self.code = "QC" + uuid4().hex[:12].upper()
        self.tubes = get_tube_service()
        self.costs = get_tube_cost_service()
        self.item_id = self.tubes.save({"code": self.code, "tube_type": "普通管", "spec_text": "18×2×50",
                                        "weight_kg": ".2", "weight_mode": "manual"}, actor="fixture")
        self.path = f"{PAGE}/{self.item_id}?q={self.code}"
        self.data = {"material_attribute": "委外加工", "raw_price": "4.5", "processing_fee": "0.3",
                     "revision": self.edit_revision(self.path)}

    def user(self, *allowed):
        from app.modules.admin.factory import get_admin_service

        username = "qc-" + uuid4().hex[:10]
        with self.client.session_transaction() as session:
            actor = session["user_id"]
        permissions = dict.fromkeys(("view_costs", "view_cost_list_full", "view_cost_details", "manage_costs",
                                     "manage_tube_items"), "deny")
        permissions.update(dict.fromkeys(allowed, "allow"))
        get_admin_service().save_user(
            {"username": username, "display_name": username, "password": "test-password",
             "role": "viewer", "active": "1", "permission_overrides": permissions}, actor="007", actor_user_id=actor)
        client = self.app.test_client()
        self.assertEqual(client.post("/login", data={"username": username, "password": "test-password"}).status_code, 302)
        return client

    def test_catalogue_permission_does_not_grant_prices_and_cost_readers_cannot_edit(self):
        self.costs.save(self.item_id, {**self.data, "processing_fee": "20.12345"}, actor="fixture")
        self.assertIn("/tubes/costs", self.client.get("/tubes").get_data(as_text=True))
        catalogue = self.user("manage_tube_items")
        ordinary = catalogue.get("/tubes")
        self.assertEqual(ordinary.status_code, 200)
        self.assertNotIn("/tubes/costs", ordinary.get_data(as_text=True))
        self.assertNotIn("20.12345", ordinary.get_data(as_text=True))
        self.assertEqual(catalogue.get(PAGE, headers=JSON).status_code, 403)
        viewer = self.user("view_costs", "view_cost_list_full", "view_cost_details")
        listed = viewer.get(PAGE)
        self.assertEqual(listed.status_code, 200)
        self.assertIn("no-store", listed.headers["Cache-Control"])
        self.assertIn("20.12345", listed.get_data(as_text=True))
        self.assertNotIn("批量调整管材单价", listed.get_data(as_text=True))
        self.assertNotIn(f"编辑 {self.code}", listed.get_data(as_text=True))
        self.assertEqual(viewer.get("/tubes", headers=JSON).status_code, 403)
        for client, status in ((self.app.test_client(), 401), (catalogue, 403), (viewer, 403)):
            self.assertEqual(client.get(self.path, headers=JSON).status_code, status)
            for path in (self.path, PAGE + "/preview", PAGE + "/apply"):
                self.assertEqual(client.post(path, data=self.data, headers=JSON).status_code, status)
        self.assertEqual(self.costs.get(self.item_id)["processing_fee"], "20.12345")
        editor = self.user("view_costs", "view_cost_list_full", "view_cost_details", "manage_tube_costs")
        self.assertEqual(editor.get("/tubes", headers=JSON).status_code, 403)
        self.assertEqual(editor.get(self.path).status_code, 200)
        self.assertEqual(editor.post(self.path, data={**self.data, "revision": self.edit_revision(self.path)}).status_code, 303)

    def test_editor_validates_csrf_pricing_version_and_current_tube(self):
        fields = FormFields(self.client.get(self.path).get_data(as_text=True))
        token = fields.field("csrf_token")["value"]
        with patch.dict(self.app.config, TESTING=False):
            self.assertEqual(self.client.post(self.path, data=self.data, headers=JSON).status_code, 400)
            data = {**self.data, "csrf_token": token}
            invalid = self.client.post(self.path, data={**data, "raw_price": "-1"})
            self.assertEqual(invalid.status_code, 422)
            self.assertIn('value="-1"', invalid.get_data(as_text=True))
            self.assertEqual(self.costs.get(self.item_id)["version"], 0)
            saved = self.client.post(self.path, data=data)
            self.assertEqual(saved.status_code, 303)
            self.assertIn(self.code, saved.location)
            self.assertEqual(self.costs.get(self.item_id)["unit_price"], "1.2")
            stale = self.client.post(self.path, data=data)
            self.assertEqual(stale.status_code, 409)
            self.assertIn("重新核对", stale.get_data(as_text=True))
            self.assertNotIn("保存单件成本", stale.get_data(as_text=True))
            self.tubes.save({**self.tubes.get_item(self.item_id), "active": 0}, actor="fixture")
            gone = self.client.post(self.path, data=data)
            self.assertEqual(gone.status_code, 409)
            self.assertIn("停用", gone.get_data(as_text=True))

    def test_batch_preview_limits_scope_and_rechecks_digest_and_csrf(self):
        self.costs.save(self.item_id, self.data, actor="fixture")
        fields = FormFields(self.client.get(PAGE).get_data(as_text=True))
        payload = {"raw_price": "6", "csrf_token": fields.field("csrf_token")["value"]}
        with patch.dict(self.app.config, TESTING=False):
            preview_url = f"{PAGE}/preview?q={self.code}"
            apply_url = f"{PAGE}/apply?q={self.code}"
            preview = self.client.post(preview_url, data=payload)
            self.assertEqual(preview.status_code, 200)
            self.assertIn("1.2 → <strong>1.5", preview.get_data(as_text=True))
            self.assertEqual(self.costs.get(self.item_id)["unit_price"], "1.2")
            digest = FormFields(preview.get_data(as_text=True)).field("digest")["value"]
            self.assertEqual(self.client.post(apply_url, data={**payload, "digest": "fake"}).status_code, 409)
            self.assertEqual(self.client.post(apply_url, data={**payload, "digest": digest, "csrf_token": ""},
                                              headers=JSON).status_code, 400)
            self.assertEqual(self.costs.get(self.item_id)["version"], 1)
            self.assertEqual(self.client.post(apply_url, data={**payload, "digest": digest}).status_code, 303)
            self.assertEqual(self.costs.get(self.item_id)["unit_price"], "1.5")
