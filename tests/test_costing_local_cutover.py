"""Authenticated local replacement against a synthetic restored main database only."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
from html import unescape
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from tests.test_costing_intake import MigrationFixture
from tests.web_app_test_base import PROJECT_ROOT, WebAppTestBase, _isolated_web_imports, load_web_module


class LocalCutoverWebTest(MigrationFixture, WebAppTestBase):
    def setUp(self):
        # Import from the fixture's own module graph so patches affect the web request.
        from app.modules.costing import local_cutover
        from app.modules.costing.transfer_codec import transfer_chunks
        from app.modules.costing.transfer_repository import CostingTransferRepository

        self.repository = CostingTransferRepository
        self.cutover = local_cutover
        self.prepare(self.web.DB_PATH)
        self.assertTrue(self.path.resolve().is_relative_to(self.root.resolve()))
        self.enterContext(patch.dict(os.environ, BLD_LOCAL_LEDGER_PERMIT=""))
        # Each test gets the pristine class fixture, including its original audit log.
        pristine = self.enterContext(closing(sqlite3.connect(":memory:")))
        with closing(sqlite3.connect(self.path)) as db:
            db.backup(pristine)
        self.addCleanup(self.restore_fixture, pristine)
        self.expected = self.install(clean=True, needs_credit=False)
        self.blob = b"".join(transfer_chunks(self.raw))
        first = self.raw["records"][0]
        updated = dict(first, version=2, remark="仅旧版留档", updated_by="tester", updated_at="2025-02-01T00:00:00+00:00")
        revision = dict(id=2, version=2, record_id=self.key, actor="tester", action="update",
                        created_at=updated["updated_at"], before=first, after=updated)
        with self.repository(self.path, write=True) as repo:
            repo.connection.execute("DELETE FROM costing_revisions")
            repo.connection.execute("DELETE FROM costing_records")
            repo.restore({**self.raw, "records": [updated], "revisions": [*self.raw["revisions"], revision]})
            repo.commit()

        self.sandbox = Path(self.enterContext(TemporaryDirectory(prefix="bld-restore-"))).resolve()
        self.restored = self.sandbox / "restored" / "data" / "products.sqlite3"
        self.restored.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as live, closing(sqlite3.connect(self.restored)) as restored:
            live.backup(restored)
        self.backup = self.sandbox / "backup"
        self.backup.mkdir()
        (self.backup / "manifest.json").write_text(json.dumps({"status": "complete"}), encoding="utf-8")
        self.source = self.sandbox / "source.json"
        self.source.write_bytes(self.blob)
        self.sha = hashlib.sha256(self.blob).hexdigest()
        permit = self.cutover.issue(self.restored, self.source, self.sha, "abcdef1", self.backup)
        self.enterContext(patch.dict(os.environ, BLD_LOCAL_LEDGER_PERMIT=permit))
        self.runtime = self.enterContext(patch.object(local_cutover, "_runtime_matches", return_value=True))
        self.assertEqual(self.login().status_code, 302)
        self.enterContext(patch.dict(self.web.app.config, TESTING=False))
        response = self.client.get("/costs/transfer")
        self.assertEqual(response.status_code, 200)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))[1]
        self.headers = {"Accept": "application/json", "X-CSRF-Token": csrf}
        self.original = self.state()

    def restore_fixture(self, pristine):
        with closing(sqlite3.connect(self.path)) as db:
            pristine.backup(db)

    def signed_in_window(self, app):
        client = app.test_client()
        name = app.config["SESSION_COOKIE_NAME"]
        client.set_cookie(name, self.client.get_cookie(name).value)
        return client

    @contextmanager
    def rebuilt_app(self):
        # Reload the application, configuration and service graph as in a later normal
        # release. Preserve only the synthetic main DB and the authenticated browser.
        with patch.dict(os.environ), _isolated_web_imports():
            os.environ.pop("BLD_LOCAL_LEDGER_PERMIT", None)
            web = load_web_module()
            self.assertEqual(web.DB_PATH.resolve(), self.path.resolve())
            yield self.signed_in_window(web.app)

    def state(self):
        from app.modules.costing.cutover_store import protected_state
        from app.modules.costing.transfer_service import snapshot_digest

        with self.repository(self.path) as repo:
            return (snapshot_digest(repo.read_content()), protected_state(repo.connection),
                    repo.connection.execute("SELECT * FROM audit_logs ORDER BY id").fetchall())

    def preview(self, *, replace=True, blob=None):
        fields = {"file": (io.BytesIO(self.blob if blob is None else blob), "source.json")}
        if replace:
            fields["replace_local"] = "1"
        return self.client.post("/costs/transfer/preview", data=fields, headers=self.headers)

    def token(self):
        response = self.preview()
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        preview = data["preview"]
        self.assertTrue(preview["replacing"])
        self.assertEqual((preview["old_records"], preview["old_revisions"]), (1, 2))
        self.assertEqual((preview["records"], preview["items"], preview["revisions"], preview["priced"]), (1, 2, 1, 1))
        self.assertEqual(self.state(), self.original)
        return data["preview_token"]

    def apply(self, token, *, replace=True, csrf=True):
        fields = {"preview_token": token}
        if replace:
            fields["replace_local"] = "1"
        headers = self.headers if csrf else {"Accept": "application/json"}
        return self.client.post("/costs/transfer/apply", data=fields, headers=headers)

    def test_rehearsal_and_runtime_authorization_are_required(self):
        from app.modules.costing.values import CostingConflict

        with self.assertRaises(CostingConflict):
            self.cutover.issue(self.path, self.source, self.sha, "abcdef1", self.backup)
        with self.assertRaises(CostingConflict):
            self.cutover.issue(self.restored, self.source, "0" * 64, "abcdef1", self.backup)
        self.assertEqual(self.preview(replace=False).status_code, 409)
        self.assertIn(self.preview(blob=b"{}").status_code, (409, 422))
        with patch.dict(os.environ, BLD_LOCAL_LEDGER_PERMIT=""):
            self.assertIn(self.preview().status_code, (403, 409, 422))
        self.runtime.return_value = False
        self.assertIn(self.preview().status_code, (403, 409, 422))
        self.assertEqual(self.state(), self.original)

    def test_second_confirmation_and_current_protected_state_required(self):
        token = self.token()
        self.assertIn(self.apply(token, csrf=False).status_code, (400, 403))
        self.assertIn(self.apply(token, replace=False).status_code, (409, 422))
        self.assertEqual(self.state(), self.original)
        token = self.token()
        with self.repository(self.path, write=True) as repo:
            repo.connection.execute("INSERT INTO products(bld_no,created_at,updated_at) VALUES ('cutover','now','now')")
            repo.commit()
        changed = self.state()
        self.assertNotEqual(changed[1], self.original[1])
        self.assertEqual(self.apply(token).status_code, 409)
        self.assertEqual(self.state(), changed)

    def test_expired_grant_or_changed_cost_history_invalidates_an_existing_preview(self):
        token = self.token()
        expiry = time.time() + 3600
        with patch.object(self.cutover, "time") as clock:
            clock.time.return_value = expiry
            self.assertEqual(self.apply(token).status_code, 409)
        self.assertEqual(self.state(), self.original)
        with self.repository(self.path, write=True) as repo:
            from app.modules.costing.repository import SQLiteCostingRepository

            store = SQLiteCostingRepository(repo.connection)
            before = repo.read_content()["records"][0]
            after = dict(before, version=3, updated_at="2025-03-01T00:00:00+00:00", remark="备份后的修改")
            self.assertTrue(store.update(after, expected_version=2))
            store.add_revision(before, after, actor=after["updated_by"], action="update")
            repo.commit()
        changed = self.state()
        self.assertNotEqual(changed[0], self.original[0])
        self.assertEqual(self.apply(token).status_code, 409)
        self.assertEqual(self.state(), changed)

    def test_pending_cutover_blocks_normal_cost_and_business_sync_until_audited(self):
        routes = ("/costs", "/business-data-sync")
        for path in routes:
            self.assertEqual(self.client.get(path).status_code, 503, path)
        self.assertEqual(self.apply(self.token()).status_code, 200)
        for path in routes:
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_restart_and_normal_retention_keep_the_cutover_marker(self):
        from app.platform.retention import RuntimeRetentionService
        from app.platform.runtime_config import RuntimeSettings

        self.assertEqual(self.apply(self.token()).status_code, 200)
        path = "/costs/" + self.key
        restarted = self.signed_in_window(self.web.create_app())
        page = restarted.get(path).get_data(as_text=True)
        schema = re.search(r'data-editor-schema="([^"]+)"', page)[1]
        body = {"id": self.key, "version": 1}
        preview = restarted.post("/costs/preview", headers=self.headers, json=dict(body, editor_schema=schema))
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(restarted.post(path, headers=self.headers, json=body).status_code, 409)
        retention = RuntimeRetentionService(
            self.path, upload_root=self.sandbox / "uploads", output_root=self.sandbox / "outputs",
            backup_roots=(), settings=RuntimeSettings(),
        )
        retention.apply(retention.build_plan(now=datetime.now() + timedelta(days=365)))
        with self.repository(self.path) as repo:
            self.assertTrue(repo.cutover_done())
        with self.rebuilt_app() as client:
            self.assertEqual(client.post(path, headers=self.headers, json=body).status_code, 409)
            self.assertEqual(client.get(path, headers=self.headers).get_json()["record"], self.expected)

    def test_rebuilt_app_rejects_earlier_editor_and_preserves_two_window_version_checks(self):
        self.assertEqual(self.apply(self.token()).status_code, 200)
        path = "/costs/" + self.key
        initial = self.state()
        with self.rebuilt_app() as client:
            page = client.get(path).get_data(as_text=True)
            record = json.loads(unescape(re.search(r'data-record="([^"]+)"', page)[1]))
            schema = re.search(r'data-editor-schema="([^"]+)"', page)[1]
            script = """
import fs from "node:fs";
import {editableCostPayload} from "./static/pages/costing_edit.js";
const [old, current, schema] = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify([editableCostPayload(old), editableCostPayload(current, {}, undefined, schema)]));
"""
            response = subprocess.run(
                ["node", "--input-type=module", "-e", script], cwd=PROJECT_ROOT, capture_output=True,
                input=json.dumps([self.raw["records"][0], record, schema]), text=True, timeout=15, check=True,
            )
            old, current = json.loads(response.stdout)
            self.assertEqual((old["id"], old["version"]), (current["id"], current["version"]))
            for route in ("/costs/preview", path):
                stale = client.post(route, headers=self.headers, json=dict(old, remark="旧页"))
                self.assertEqual(stale.status_code, 409)
                self.assertIn("刷新", stale.get_json()["error"])
            self.assertEqual(self.state(), initial)
            other = self.signed_in_window(client.application)
            self.assertEqual(other.get(path, headers=self.headers).get_json()["record"]["version"], current["version"])
            first = dict(current, remark="第一窗口")
            second = dict(current, remark="第二窗口")
            for window, draft in ((client, first), (other, second)):
                self.assertEqual(window.post("/costs/preview", headers=self.headers, json=draft).status_code, 200)
            saved = client.post(path, headers=self.headers, json=first)
            self.assertEqual(saved.status_code, 200, saved.get_json())
            self.assertEqual(saved.get_json()["record"]["version"], 2)
            for route in ("/costs/preview", path):
                self.assertEqual(other.post(route, headers=self.headers, json=second).status_code, 409)
            reopened = other.get(path, headers=self.headers).get_json()["record"]
            self.assertEqual((reopened["version"], reopened["remark"]), (2, "第一窗口"))

    def test_rebuilt_app_keeps_refresh_previews_separate_from_identical_uncut_ledger(self):
        self.assertEqual(self.apply(self.token()).status_code, 200)
        child = self.costs.create({"code": "BALL", "kind": "ball", "items": [
            {"category": "球头组件", "name": "球销", "amount": "12"}]}, actor="qa")
        choice, = self.costs.lookup_prices("BALL")
        item = dict(product_code="BALL", category="球头组件", mode="unit", quantity="1", part_price_mode="selected",
                    name=choice["name"], unit_price=choice["unit_price"], cost_source=choice["cost_source"],
                    picked_price_fraction=choice.get("unit_price_fraction"))
        parent = self.costs.create({"code": "ARM", "items": [item]}, actor="qa")
        self.costs.update(child["id"], {"items": [dict(child["items"][0], amount="14")]},
                          actor="qa", expected_version=1)
        preview, confirm = "/costs/refresh/preview", "/costs/refresh/confirm"
        scopes = ({"scope": "sheet", "id": parent["id"], "version": 1}, {"scope": "all"})
        issued = [self.client.post(preview, json=s, headers=self.headers).get_json() for s in scopes]
        snapshot = self.transfer.export_snapshot()
        with self.rebuilt_app() as client:
            from app.database import connect
            from app.modules.costing.cost_refresh import CostRefreshService
            from app.modules.costing.service import CostingService
            from app.modules.costing.transfer_service import CostingTransferService

            # An ordinary transfer of the same records has no local replacement event.
            other = self.sandbox / "ordinary.sqlite3"
            connect(other).close()
            CostingTransferService(other).apply(snapshot, actor="qa", expected_digest=snapshot["digest"])
            ordinary = CostRefreshService(CostingService(other))
            initial = self.state()
            for scope, current in zip(scopes, issued, strict=True):
                args = {"record_id": parent["id"], "version": 1} if scope["scope"] == "sheet" else {}
                previous = ordinary.preview(**args)
                self.assertEqual(current["details"], previous["details"])
                self.assertEqual(current["updated_models"], 1)
                fresh = client.post(preview, headers=self.headers, json=scope).get_json()
                rejected = client.post(confirm, headers=self.headers, json=dict(scope, token=previous["token"]))
                self.assertEqual(rejected.status_code, 409)
                self.assertEqual(fresh["token"], current["token"])
            self.assertEqual(self.state(), initial)
            accepted = client.post(confirm, headers=self.headers, json=dict(scopes[0], token=issued[0]["token"]))
            self.assertEqual(accepted.status_code, 200)
            updated = client.get("/costs/" + parent["id"], headers=self.headers).get_json()["record"]
            self.assertEqual((updated["version"], updated["net_cost"]), (2, "14"))

    def test_browser_form_then_ordinary_edit_cannot_be_overwritten_by_a_second_preview(self):
        from app.modules.costing.web_handlers import EDITOR_SCHEMA

        other_token = self.token()
        page = self.client.get("/costs/transfer").get_data(as_text=True)
        self.assertIn('type="checkbox" name="replace_local" value="1"', page)
        csrf = self.headers["X-CSRF-Token"]
        fields = {"csrf_token": csrf, "replace_local": "1", "file": (io.BytesIO(self.blob), "source.json")}
        preview = self.client.post("/costs/transfer/preview", data=fields)
        self.assertEqual(preview.status_code, 200)
        html = preview.get_data(as_text=True)
        self.assertIn("替换 1 单和 2 条旧修订", html)
        self.assertIn('type="hidden" name="replace_local" value="1"', html)
        self.assertIn("确认替换本机成本账本及修订", html)
        token = re.search(r'name="preview_token" value="([^"]+)"', html)[1]
        result = self.client.post("/costs/transfer/apply", data={
            "csrf_token": csrf, "replace_local": "1", "preview_token": token,
        }, follow_redirects=True)
        self.assertEqual(result.status_code, 200)
        report = result.get_data(as_text=True)
        self.assertIn("本机复核通过", report)
        self.assertIn("其他业务资料与备份一致", report)
        self.assertNotIn('name="replace_local"', report)
        path = "/costs/" + self.key
        body = {"version": 1, "remark": "普通保存"}
        self.assertEqual(self.client.post(path, headers=self.headers, json=body).status_code, 409)
        response = self.client.post(path, headers=self.headers, json=dict(body, editor_schema=EDITOR_SCHEMA))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["record"]["version"], 2)
        edited = self.state()
        self.assertEqual(self.apply(other_token).status_code, 409)
        self.assertEqual(self.preview().status_code, 409)
        self.assertEqual(self.preview(replace=False).status_code, 409)
        self.assertEqual(self.state(), edited)

    def test_audit_failure_rolls_back_and_success_is_not_repeatable(self):
        from app.modules.costing.values import CostingConflict

        token = self.token()
        with patch.object(self.repository, "audit_cutover", side_effect=CostingConflict("模拟审计失败")) as audit:
            self.assertEqual(self.apply(token).status_code, 409)
            audit.assert_called_once()
        self.assertEqual(self.state(), self.original)
        response = self.apply(token)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(response.get_json()["ok"])
        detail = self.client.get("/costs/" + self.key, headers=self.headers).get_json()["record"]
        self.assertEqual(detail, self.expected)
        self.assertNotIn("migration", detail)
        self.assertNotIn("intake", detail)
        self.assertEqual(len(self.transfer.export_snapshot()["revisions"]), 1)
        final = self.state()
        self.assertNotEqual(final[0], self.original[0])
        self.assertEqual(final[1], self.original[1])
        self.assertEqual(final[2][:-1], self.original[2])
        self.assertEqual(final[2][-1][4], "007")
        for private in (self.sha, self.key, self.raw["digest"], detail["code"]):
            self.assertNotIn(private, str(final[2][-1]))
        self.assertEqual(self.apply(token).status_code, 409)
        self.assertTrue(self.preview(replace=False).get_json()["preview"]["already_imported"])
        self.assertEqual(self.state(), final)
