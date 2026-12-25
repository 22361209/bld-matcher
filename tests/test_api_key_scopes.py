import json
import re
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


class ApiKeyScopeTests(WebAppTestBase):
    def setUp(self):
        self.client = self.web.app.test_client()
        self.login()
        self.token = self.create_internal_api_token(name=self._testMethodName, scopes=["products:read"])
        with self.web.connect(self.web.DB_PATH) as conn:
            self.key_id = conn.execute(
                "SELECT id FROM internal_api_keys WHERE name = ?", (self._testMethodName,)
            ).fetchone()[0]
            self.log_start = conn.execute("SELECT MAX(id) FROM audit_logs").fetchone()[0]
        self.edit_url = f"/internal-api-key?edit_id={self.key_id}"
        self.save_url = f"/internal-api-key/{self.key_id}/scopes"
        self.revision = self.edit_revision(self.edit_url)

    def update(self, scopes, *, revision=None):
        return self.client.post(
            self.save_url,
            data={"revision": self.revision if revision is None else revision, "scopes": scopes},
            headers={"Accept": "application/json"},
        )

    def changes(self):
        with self.web.connect(self.web.DB_PATH) as conn:
            rows = conn.execute(
                "SELECT actor, detail FROM audit_logs WHERE id > ? AND action = ? ORDER BY id",
                (self.log_start, "Update internal API key scopes"),
            ).fetchall()
        for row in rows:
            self.assertFalse(self.token in row["detail"])
            self.assertEqual(row["actor"], "007")
        return [json.loads(row["detail"]) for row in rows]

    def cost_status(self):
        return self.client.get("/api/v1/costs", headers={"Authorization": f"Bearer {self.token}"}).status_code

    def test_edit_preserves_key_and_applies_grants_and_revocations_immediately(self):
        from app.modules.costing.factory import get_costing_service

        get_costing_service().create(
            dict(code="SCOPE-01", kind="ball", items=[dict(category="球头组件", name="球销", amount="10")]),
            actor="tester",
        )
        headers = {"Authorization": f"Bearer {self.token}"}
        html = self.client.get(self.edit_url).get_data(as_text=True)
        self.assertFalse(self.token in html)
        form = re.search(rf'<form[^>]*action="{self.save_url}".*?</form>', html, re.S)
        self.assertIsNotNone(form)
        self.assertIn('name="csrf_token"', form[0])
        self.assertEqual(re.findall(r'name="scopes" value="([^"]+)"\s+checked', form[0]), ["products:read"])
        self.assertEqual(self.cost_status(), 403)
        self.assertEqual(self.update(["products:read", "costs:read"]).status_code, 302)
        found = self.client.get("/api/v1/costs?q=SCOPE-01", headers=headers).get_json()["data"]["records"]
        self.assertEqual([record["code"] for record in found], ["SCOPE-01"])
        detail_url = "/api/v1/costs/" + found[0]["id"]
        detail = self.client.get(detail_url, headers=headers).get_json()["data"]
        self.assertEqual(detail["items"][0]["name"], "球销")
        self.assertEqual(self.client.post("/api/v1/costs/preview", headers=headers, json={}).status_code, 403)
        self.assertEqual(self.update(["api:read"]).status_code, 409)
        self.assertEqual(self.cost_status(), 200)
        revision = self.edit_revision(self.edit_url)
        self.assertEqual(self.update(["products:read"], revision=revision).status_code, 302)
        self.assertEqual(self.cost_status(), 403)
        self.assertEqual(self.client.get(detail_url, headers=headers).status_code, 403)
        self.assertEqual(
            [(change["added"], change["removed"]) for change in self.changes()],
            [(["costs:read"], []), ([], ["costs:read"])],
        )

    def test_invalid_selection_and_unchanged_scopes_do_not_replace_permissions(self):
        for scopes in ([], ["costs:read", "unknown:read"]):
            with self.subTest(scopes=scopes):
                self.assertEqual(self.update(scopes).status_code, 422)
        self.assertEqual(self.update(["products:read"]).status_code, 302)
        self.assertEqual(self.edit_revision(self.edit_url), self.revision)
        self.assertEqual(self.changes(), [])

    def test_missing_csrf_or_failed_audit_leaves_key_unchanged(self):
        with patch.dict(self.web.app.config, TESTING=False):
            self.assertEqual(self.update(["costs:read"]).status_code, 400)
        with patch("app.platform.api_keys.log_event", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                self.update(["costs:read"])
        self.assertEqual(self.edit_revision(self.edit_url), self.revision)
        self.assertEqual(self.cost_status(), 403)
        self.assertEqual(self.changes(), [])

    def test_expired_and_deleted_keys_cannot_be_updated(self):
        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute("UPDATE internal_api_keys SET expires_at = '2000-01-01' WHERE id = ?", (self.key_id,))
            conn.commit()
        self.assertEqual(self.update(["costs:read"]).status_code, 409)
        with self.web.connect(self.web.DB_PATH) as conn:
            scopes = conn.execute("SELECT scopes FROM internal_api_keys WHERE id = ?", (self.key_id,)).fetchone()[0]
        self.assertEqual(json.loads(scopes), ["products:read"])
        self.client.post("/internal-api-key/delete", data={"key_id": self.key_id})
        self.assertEqual(self.update(["costs:read"]).status_code, 409)
        self.assertEqual(self.cost_status(), 401)
        self.assertEqual(self.changes(), [])

    def test_viewer_cannot_edit_even_with_current_revision(self):
        from app.modules.admin.factory import get_admin_service

        viewer = {"username": "scope-viewer", "password": "viewer-password"}
        get_admin_service().save_user(dict(viewer, display_name="Viewer", role="viewer", active="1"), actor="007")
        self.client = self.web.app.test_client()
        self.assertEqual(self.client.post("/login", data=viewer).status_code, 302)
        self.assertEqual(self.client.get(self.edit_url, headers={"Accept": "application/json"}).status_code, 403)
        self.assertEqual(self.update(["costs:read"]).status_code, 403)
        self.assertEqual(self.cost_status(), 403)
        self.assertEqual(self.changes(), [])
