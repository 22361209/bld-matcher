from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from tests.web_app_test_base import WebAppTestBase


class EditorRevisionTests(WebAppTestBase):
    headers = {"Accept": "application/json"}

    def setUp(self):
        self.login()
        self.model = "QA-EDIT-" + self._testMethodName
        self.form = {"bld_no": self.model, "item": "Original", "active": "1", "price_cny": "95.27"}

    def save(self, **values):
        return self.client.post("/products/save", data={**self.form, **values}, headers=self.headers)

    def current(self):
        from app.modules.products.factory import get_product_service

        return get_product_service().find_by_bld(self.model, active_only=False)

    def test_new_product_conflict_and_two_open_editors(self):
        self.assertEqual(self.save().status_code, 200)
        self.assertEqual(self.save(item="Second create").status_code, 409)
        first = self.product_revision(self.model)
        second = self.product_revision(self.model)
        self.assertEqual(self.save(revision=first, item="Changed", price_cny="0").status_code, 200)
        self.assertEqual(self.save(revision=second, item="Stale", price_cny="12").status_code, 409)
        current = self.current()
        self.assertEqual((current.item, current.price_cny), ("Changed", 0))
        self.assertEqual(self.client.post(f"/products/{current.id}/delete", data={"revision": second},
                                          headers=self.headers).status_code, 409)
        self.assertEqual(self.current(), current)
        self.assertEqual(self.save(revision=self.product_revision(self.model), item="Reviewed").status_code, 200)

    def test_deleted_product_does_not_reappear_after_old_edit(self):
        self.assertEqual(self.save().status_code, 200)
        revision = self.product_revision(self.model)
        self.assertEqual(self.client.post(f"/products/{self.current().id}/delete", data={"revision": revision},
                                          headers=self.headers).status_code, 200)
        self.assertEqual(self.save(revision=revision).status_code, 409)
        self.assertIsNone(self.current())

    def test_product_conflict_preserves_draft_in_full_and_embedded_forms(self):
        self.assertEqual(self.save().status_code, 200)
        revision = self.product_revision(self.model)
        url = f"/products/{self.current().id}/edit"
        self.assertEqual(self.save(revision=revision, item="First writer", price_cny="123.45").status_code, 200)
        saved = self.current()
        for embedded in ("0", "1"):
            with self.subTest(embedded=embedded):
                page = self.client.get(url, query_string={"embedded": embedded})
                self.assertIn("data-versioned-product", page.text)
                self.assertIn("components/versioned_form.js", page.text)
                draft = {
                    **self.form, "revision": revision, "embedded": embedded, "active": "0", "price_cny": "0.00",
                    "series": "TEST", "item": "Draft & copy", "item_zh": "草稿名称", "oe_no_1": "A-01\nA-02",
                    "oe_no_2": "A-03", "models": "Model draft", "models_zh": "中文车型", "product_status": "待核对",
                    "catalog_visible_en": ["0", "1"], "catalog_visible_zh": "0",
                    "drawing": (io.BytesIO(b"%PDF-1.4\nfile\n%%EOF"), "draft.pdf"),
                }
                conflict = self.client.post("/products/save", data=draft)
                self.assertEqual(conflict.status_code, 409)
                body = conflict.text
                for text in ("当前输入已保留", "重新选择", "Draft &amp; copy", "草稿名称", "A-01\nA-02", "A-03",
                             "Model draft", "中文车型", "待核对", 'value="0.00"', f'href="{url}"',
                             f'name="revision" value="{revision}"'):
                    self.assertIn(text, body)
                self.assertIn('name="catalog_visible_en" value="1" checked', body)
                self.assertNotIn('name="catalog_visible_zh" value="1" checked', body)
                self.assertNotIn('name="active" value="1" checked', body)
                self.assertEqual('name="embedded" value="1"' in body, embedded == "1")
                for text in ("保存产品", "删除产品", "First writer", "123.45", "window.parent.postMessage"):
                    self.assertNotIn(text, body)
                self.assertEqual(self.current(), saved)
        conflict = self.save(revision=revision, embedded="1")
        self.assertEqual(conflict.status_code, 409)
        self.assertFalse(conflict.get_json()["ok"])
        self.assertTrue(conflict.get_json()["error"])

    def test_product_conflict_never_exposes_protected_price_or_drawing(self):
        from app.modules.admin.factory import get_admin_service

        self.assertEqual(self.save().status_code, 200)
        revision = self.product_revision(self.model)
        drawing = (io.BytesIO(b"%PDF-1.4\nsecret\n%%EOF"), "confidential.pdf")
        self.assertEqual(self.save(revision=revision, drawing=drawing).status_code, 200)
        credentials = {"username": "draft-editor", "password": "fixture-password"}
        get_admin_service().save_user({
            **credentials, "role": "user", "active": "1", "permission_overrides": {
                "view_products": "allow", "edit_products": "allow",
                "view_catalog_prices": "deny", "view_product_drawings": "deny",
            },
        }, actor="007")
        editor = self.web.app.test_client()
        editor.post("/login", data=credentials)
        payload = {"revision": revision, "bld_no": self.model, "item": "Editor draft", "embedded": "1"}
        response = editor.post("/products/save", data=payload)
        self.assertEqual(response.status_code, 409)
        self.assertIn("Editor draft", response.text)
        for text in ("95.27", "price_cny", "confidential.pdf", 'name="drawing"'):
            self.assertNotIn(text, response.text)
        self.assertEqual(editor.post("/products/save", data={**payload, "price_cny": "7"}).status_code, 403)

    def test_shared_file_name_is_protected_against_stale_delete_and_replacement(self):
        def upload(contents):
            return (io.BytesIO(b"%PDF-1.4\n" + contents + b"\n%%EOF"), "test.pdf")

        self.assertEqual(self.save(drawing=upload(b"one")).status_code, 200)
        first = self.product_revision(self.model)
        self.assertEqual(self.save(drawing=upload(b"two"), revision=first).status_code, 200)
        self.assertEqual(self.save(drawing=upload(b"three"), revision=first).status_code, 409)
        path = f"/products/{self.current().id}/drawing"
        self.assertEqual(self.client.post(path + "/delete", data={"revision": first}, headers=self.headers).status_code, 409)
        with self.client.get(path) as response:
            self.assertIn(b"two", response.data)

    def test_simultaneous_product_edits_only_save_once(self):
        self.assertEqual(self.save().status_code, 200)
        form = {**self.form, "revision": self.product_revision(self.model)}
        gate = Barrier(2)

        def worker(name):
            client = self.web.app.test_client()
            client.post("/login", data={"username": "007", "password": "test-admin-pw"})
            gate.wait(timeout=5)
            result = client.post("/products/save", data={**form, "item": name}, headers=self.headers)
            return result.status_code, name

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(worker, ["Left", "Right"]))
        self.assertEqual([status for status, _ in outcomes], [200, 409])
        self.assertEqual(self.current().item, outcomes[0][1])

    def test_material_identity_does_not_allow_overwriting_newer_fields(self):
        url = "/materials/items/save"
        data = {"model": self.model, "code": "QA00141", "part": "板料", "pieces": "2",
                "spec_text": "3*310*1200", "active": "1", "net_weight": "0.2"}
        self.client.post(url, data=data)
        from app.modules.materials.factory import get_material_service

        service = get_material_service()
        row, = service.list_items(query=self.model, status="active", limit=10, offset=0).records
        item_id = row["id"]
        edit = f"/materials/items/{item_id}/edit"
        form = {**data, "id": item_id, "original_sync_id": row["sync_id"], "revision": self.edit_revision(edit)}
        self.assertEqual(self.client.post(url, data={**form, "net_weight": "0.4"}).status_code, 302)
        conflict = self.client.post(url, data={**form, "part": "未提交名称", "active": "0", "resolve_bom": "1"})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("未提交名称", conflict.text)
        self.assertIn("当前输入已保留", conflict.text)
        self.assertIn(f'href="{edit}?resolve=1"', conflict.text)
        self.assertIn(f'name="revision" value="{form["revision"]}"', conflict.text)
        self.assertIn(f'name="original_sync_id" value="{row["sync_id"]}"', conflict.text)
        self.assertNotIn('name="active" value="1" checked', conflict.text)
        self.assertNotIn("保存材料明细", conflict.text)
        active = self.client.post(url, data={**form, "active": "1", "resolve_bom": "0"})
        self.assertEqual(active.status_code, 409)
        self.assertIn('name="active" value="1" checked', active.text)
        self.assertNotIn('name="resolve_bom"', active.text)
        self.assertEqual(self.client.post(url, data={**form, "revision": ""}, headers=self.headers).status_code, 409)
        self.assertEqual(self.client.post(f"/materials/items/{item_id}/deactivate", data=form, headers=self.headers).status_code, 409)
        saved = service.get_item(item_id)
        self.assertEqual((saved["net_weight"], saved["part"], saved["active"]), ("0.4", "板料", 1))
        form["revision"] = self.edit_revision(edit)
        self.assertEqual(self.client.post(f"/materials/items/{item_id}/deactivate", data=form).status_code, 302)
        self.assertFalse(service.get_item(item_id)["active"])
