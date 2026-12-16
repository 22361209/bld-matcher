from __future__ import annotations

from html import unescape
import io
import json
import re
import time
from unittest.mock import patch
from uuid import uuid4

from app.modules.costing.transfer_codec import read_transfer, transfer_chunks
from tests.web_app_test_base import WebAppTestBase


class CostingTransferWebTest(WebAppTestBase):
    def setUp(self):
        from app.modules.costing.repository import initialize_costing_database
        from app.modules.costing.service import CostingService
        from app.modules.costing.transfer_service import CostingTransferService

        self.web.app.config["TESTING"] = True
        self.client = self.web.app.test_client()
        self.login()
        with self.web.connect(self.web.DB_PATH) as connection:
            connection.execute("DELETE FROM costing_revisions")
            connection.execute("DELETE FROM costing_records")
            connection.execute("DELETE FROM costing_reference_data")
            connection.commit()
        source_path = self.root / uuid4().hex / "source.sqlite3"
        initialize_costing_database(source_path)
        source = CostingService(source_path)
        created = source.create({"code": "TRANSFER-" + uuid4().hex[:8], "kind": "arm",
                                 "items": [{"category": "焊接组件", "name": "材料", "amount": "100"}]}, actor="original-user")
        self.record = source.update(created["id"], {"suggested_tax_price_override": "145"},
                                    expected_version=1, actor="original-editor")
        self.snapshot = CostingTransferService(source_path).export_snapshot()
        self.target = self.web.app.extensions["costing_service"]

    def tearDown(self):
        self.web.app.config["TESTING"] = True

    def csrf(self, client=None):
        response = (client or self.client).get("/costs/transfer")
        self.assertEqual(response.status_code, 200)
        return re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True)).group(1)

    def preview(self, *, client=None, csrf=None, json_response=True):
        headers = {"X-CSRF-Token": csrf or self.csrf(client)}
        if json_response:
            headers["Accept"] = "application/json"
        return (client or self.client).post("/costs/transfer/preview", headers=headers,
            data={"file": (io.BytesIO(b"".join(transfer_chunks(self.snapshot))), "costing-transfer.json")})

    def apply(self, token, *, client=None, csrf=None):
        return (client or self.client).post("/costs/transfer/apply", json={"preview_token": token}, headers={
            "Accept": "application/json", "X-CSRF-Token": csrf or self.csrf(client),
        })

    def test_authenticated_admin_multipart_preserves_ids_versions_history_and_prices(self):
        csrf = self.csrf()
        self.web.app.config["TESTING"] = False
        preview = self.preview(csrf=csrf)
        self.assertEqual(preview.status_code, 200, preview.get_data(as_text=True))
        payload = preview.get_json()
        self.assertEqual((payload["preview"]["records"], payload["preview"]["revisions"]), (1, 2))
        self.assertEqual(self.target.list()["total"], 0)
        result = self.apply(payload["preview_token"], csrf=csrf)
        self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
        self.assertEqual(self.target.get(self.record["id"]), self.record)
        history = self.target.revisions(self.record["id"])
        self.assertEqual([row["version"] for row in history], [2, 1])
        self.assertEqual(history[0]["actor"], "original-editor")
        export = self.client.get("/costs/transfer/export")
        self.assertEqual(export.get_json()["digest"], self.snapshot["digest"])
        self.assertIn("no-store", export.headers["Cache-Control"])
        self.assertEqual(read_transfer(io.BytesIO(export.data)), self.snapshot)
        self.assertTrue(self.preview(csrf=csrf).get_json()["preview"]["already_imported"])
        self.assertEqual(self.apply(payload["preview_token"], csrf=csrf).status_code, 409)

    def test_csrf_is_required_for_preview_and_apply(self):
        self.web.app.config["TESTING"] = False
        preview = self.client.post("/costs/transfer/preview", headers={"Accept": "application/json"},
            data={"file": (io.BytesIO(b"".join(transfer_chunks(self.snapshot))), "costing-transfer.json")})
        self.assertEqual(preview.status_code, 400)
        token = self.preview().get_json()["preview_token"]
        self.assertEqual(self.client.post("/costs/transfer/apply", json={"preview_token": token},
                                         headers={"Accept": "application/json"}).status_code, 400)
        self.assertEqual(self.target.list()["total"], 0)

    def test_references_offer_one_unambiguous_price_per_unit_without_changing_the_package(self):
        from app.modules.costing.transfer_service import snapshot_digest

        options = [
            {"name": "单价", "unit_price": "10"}, {"name": "金额", "amount": "10.00"},
            {"name": "相同", "unit_price": "10.0", "amount": 10}, {"name": "零", "unit_price": "", "amount": 0},
            {"name": "高精度", "amount": "1.000000000000000001"},
            {"name": "冲突", "unit_price": "10", "amount": "2"},
            {"name": "精度不同", "unit_price": "1", "amount": "1.000000000000000001"},
            {"name": "缺价"}, {"name": "异常", "unit_price": "10", "amount": "?"}, {"amount": "-1"},
        ]
        self.snapshot["references"] = {"rates": options, "cartons": options}
        self.snapshot["digest"] = snapshot_digest(self.snapshot)
        preview = self.preview()
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(self.apply(preview.get_json()["preview_token"]).status_code, 200)
        page = self.client.get("/costs/new").get_data(as_text=True)
        choices = json.loads(unescape(re.search(r'data-references="([^"]+)"', page)[1]))
        for group, field, unit in (("rates", "amount", "元/行"), ("cartons", "unit_price", "元/箱")):
            visible = choices[group]
            self.assertEqual([r["name"] for r in visible], ["单价", "金额", "相同", "零", "高精度"])
            self.assertEqual([r[field] for r in visible], ["10", "10", "10", "0", "1.000000000000000001"])
            for r in visible:
                self.assertEqual(set(r) & {"amount", "unit_price"}, {field})
                self.assertEqual(r["price_unit"], unit)
        exported = read_transfer(io.BytesIO(self.client.get("/costs/transfer/export").data))
        self.assertEqual(exported, self.snapshot)

    def test_transfer_requires_admin_even_for_cost_maintainers(self):
        from app.modules.admin.factory import get_admin_service

        anonymous = self.web.app.test_client()
        self.assertEqual(anonymous.get("/costs/transfer", headers={"Accept": "application/json"}).status_code, 401)
        with self.client.session_transaction() as state:
            admin_id = state["user_id"]
        username = "cost-maintainer-" + uuid4().hex[:8]
        get_admin_service().save_user({"username": username, "display_name": username,
            "password": "maintainer-password", "role": "viewer", "active": "1",
            "permission_overrides": {"view_costs": "allow", "view_cost_list_full": "allow", "view_cost_details": "allow", "manage_costs": "allow"}},
            actor="007", actor_user_id=admin_id)
        client = self.web.app.test_client()
        client.post("/login", data={"username": username, "password": "maintainer-password"})
        self.assertEqual(client.get("/costs", headers={"Accept": "application/json"}).status_code, 200)
        menu = client.get("/costs").get_data(as_text=True)
        self.assertNotIn('href="/costs/categories"', menu)
        self.assertNotIn('href="/costs/transfer"', menu)
        for path in ("/costs/transfer", "/costs/transfer/export"):
            self.assertEqual(client.get(path, headers={"Accept": "application/json"}).status_code, 403)
        for path in ("/costs/transfer/preview", "/costs/transfer/apply"):
            self.assertEqual(client.post(path, json={}, headers={"Accept": "application/json"}).status_code, 403)

    def test_admin_cost_menu_links_to_category_management_and_transfer(self):
        body = self.client.get("/costs").get_data(as_text=True)
        menu = body.split("data-nav-link-menu>", 1)[1].split("</div>", 1)[0]
        for path, label in (("/costs/categories", "成本类别管理"), ("/costs/transfer", "成本资料接入")):
            with self.subTest(path=path):
                link = f'href="{path}">{label}</a>'
                self.assertIn(link, menu)
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn(f'aria-current="page" {link}', page.get_data(as_text=True))

    def test_old_maintenance_routes_cannot_modify_or_preview_current_ledger(self):
        page = self.client.get("/costs/transfer").get_data(as_text=True)
        self.assertIn("/costs/transfer/preview", page)
        for suffix in ("line-codes", "historical-scrap", "historical-scrap/preview"):
            path = "/costs/transfer/" + suffix
            self.assertNotIn(path, page)
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.post(path, json={"digest": "old"}).status_code, 404)
        self.assertEqual(self.target.list()["total"], 0)

    def test_two_workers_cannot_consume_the_same_transfer_confirmation(self):
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from threading import Barrier

        from app.modules.costing.domain import CostingConflict
        from app.modules.costing.transfer_preview_service import CostingTransferPreviewService

        token = self.preview().get_json()["preview_token"]
        with self.client.session_transaction() as session:
            state = session["costing_import_owner"]
            owner = f"{state['user']}:{state['nonce']}"
        first = self.web.app.extensions["costing_transfer_previews"]
        self.assertTrue(first.directory.resolve().is_relative_to((self.root / "uploads").resolve()))
        worker = CostingTransferPreviewService(first.service, first.directory.parent, str(self.web.app.secret_key))
        preview_path = first.directory / (first.signer.loads(token)["id"] + ".json")
        rename = Path.replace
        barrier = Barrier(2)

        def concurrent_rename(source, target):
            if source == preview_path:
                barrier.wait(timeout=5)
            return rename(source, target)

        def apply(previews):
            try:
                return previews.apply(token, owner=owner, actor="007")["records"]
            except CostingConflict:
                return "conflict"

        with patch.object(Path, "replace", concurrent_rename), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(apply, [first, worker]))
        self.assertCountEqual(results, [1, "conflict"])
        self.assertEqual(self.target.list()["total"], 1)
        self.assertEqual(self.target.get(self.record["id"]), self.record)

    def test_preview_belongs_to_exact_login_session_and_expires(self):
        token = self.preview().get_json()["preview_token"]
        other = self.web.app.test_client()
        other.post("/login", data={"username": "007", "password": "test-admin-pw"})
        self.assertEqual(self.apply(token, client=other).status_code, 422)
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=int(time.time()) + 7200):
            expired = self.apply(token)
        self.assertEqual(expired.status_code, 422)
        self.assertIn("过期", expired.get_json()["error"])
        self.assertEqual(self.target.list()["total"], 0)

    def test_transfer_html_confirmation_and_private_errors(self):
        from app.modules.costing.transfer_service import CostingTransferService

        upload = self.client.get("/costs/transfer").get_data(as_text=True)
        self.assertIn('enctype="multipart/form-data"', upload)
        self.assertIn('class="file-picker-input" type="file" name="file" accept=".json" required', upload)
        self.assertIn('class="file-picker-name"', upload)
        self.assertIn('action="/costs/transfer/preview"', upload)
        self.assertNotIn('action="/costs/transfer/apply"', upload)
        preview = self.preview(json_response=False)
        self.assertEqual(preview.status_code, 200)
        self.assertIn("本次核对：1 个型号 · 1 项明细 · 2 条修改记录", preview.get_data(as_text=True))
        self.assertNotIn("built-in method", preview.get_data(as_text=True))
        self.assertIn("确认接入成本资料", preview.get_data(as_text=True))
        body = preview.get_data(as_text=True)
        self.assertNotIn('type="file"', body)
        self.assertIn('href="/costs/transfer">重新选择文件</a>', body)
        self.assertIn('name="preview_token"', body)
        self.assertEqual(self.target.list()["total"], 0)
        for expected in ('action="/costs/transfer/apply"', self.record["code"], "制造成本", "137.5", self.snapshot["digest"]):
            self.assertIn(expected, body)
        invalid = self.client.post("/costs/transfer/preview", data={"file": (io.BytesIO(b"bad"), "bad.json")})
        self.assertEqual(invalid.status_code, 422)
        self.assertIn('data-page="costing.transfer"', invalid.get_data(as_text=True))
        self.assertIn('type="file"', invalid.get_data(as_text=True))
        self.assertNotIn('action="/costs/transfer/apply"', invalid.get_data(as_text=True))
        with patch.object(CostingTransferService, "preview", side_effect=RuntimeError("/private/secret.sqlite3")):
            result = self.preview()
        self.assertEqual(result.status_code, 500)
        self.assertNotIn("secret.sqlite3", result.get_data(as_text=True))
        self.assertNotIn("Traceback", result.get_data(as_text=True))

    def test_trial_export_is_authenticated_and_available_in_read_only_mode(self):
        from app.modules.costing.trial_app import create_trial_app, initialize_trial

        directory = self.root / uuid4().hex / "trial"
        password = "transfer-test-password"
        initialize_trial(directory, password)
        app = create_trial_app(directory, read_only=True)
        record = app.extensions["costing_service"].create({"code": "READ-ONLY-EXPORT", "kind": "arm",
                    "items": [{"category": "焊接组件", "name": "材料", "amount": "20"}]}, actor="original")
        client = app.test_client()
        self.assertEqual(client.get("/costs/transfer/export", headers={"Accept": "application/json"}).status_code, 401)
        login_page = client.get("/login").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_page).group(1)
        self.assertEqual(client.post("/login", data={"password": password, "csrf_token": csrf}).status_code, 302)
        costs = client.get("/")
        self.assertEqual(costs.status_code, 200)
        self.assertNotIn('href="/costs/categories"', costs.get_data(as_text=True))
        self.assertNotIn('href="/costs/transfer"', costs.get_data(as_text=True))
        result = client.get("/costs/transfer/export", headers={"Accept": "application/json"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(client.get("/costs/transfer/line-codes").status_code, 404)
        self.assertEqual(read_transfer(io.BytesIO(result.data))["records"], [record])
        self.assertEqual(result.get_json()["revisions"][0]["actor"], "original")
