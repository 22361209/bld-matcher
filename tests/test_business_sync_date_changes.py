from __future__ import annotations

import io
import re
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from tests.web_app_test_base import WebAppTestBase


class BusinessSyncDateChangesTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.source = self.root / "source.sqlite3"
        self.target = self.root / "target.sqlite3"
        self.today = date.today().isoformat()
        with connect(self.source) as connection:
            connection.executemany(
                "INSERT INTO products (bld_no, created_at, updated_at) VALUES (?, '2020-01-01', '2020-01-01')",
                [("CHANGED",), ("DELETED",), ("OUTSIDE",)],
            )
            connection.execute("DELETE FROM business_date_changes")
            connection.execute("UPDATE products SET series='FORD', active=0 WHERE bld_no='CHANGED'")
            connection.execute("DELETE FROM products WHERE bld_no='DELETED'")
            connection.execute("INSERT INTO products (bld_no, created_at, updated_at) VALUES ('ADDED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")
        with connect(self.target) as connection:
            connection.executemany("INSERT INTO products (bld_no, created_at, updated_at) VALUES (?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)", [("DELETED",), ("LOCAL",)])
        self.repo = BusinessSyncRepository(self.target)

    def package(self, selected=("products",)):
        return BusinessSyncRepository(self.source).export(
            output_path=self.root / "changes.tar.gz", actor="test", selected=selected,
            date_range=(self.today, self.today),
        )

    def apply(self, package, preview, **options):
        return self.repo.apply(
            package, backup_path=self.root / "backup.sqlite3", actor="test",
            expected_token=preview["token"], selected_conflicts={}, **options,
        )

    def test_exports_latest_changes_and_deletes_only_after_separate_confirmation(self):
        package = self.package()
        manifest, payload = self.repo.read(package)
        self.assertEqual(manifest["version"], 20)
        self.assertEqual(
            [(row["bld_no"], row["change_kind"]) for row in payload["products"]],
            [("ADDED", "added"), ("CHANGED", "modified")],
        )
        preview = self.repo.preview(package, permitted_deletions={"products"})
        self.assertEqual([row["identity"] for row in preview["deletions"]], ["DELETED"])
        self.assertTrue(preview["deletions"][0]["selectable"])
        self.assertNotIn("local_only", preview["summary"]["products"]["counts"])
        self.apply(package, preview, permitted_deletions={"products"})
        with connect(self.target) as connection:
            self.assertEqual([r[0] for r in connection.execute("SELECT bld_no FROM products ORDER BY bld_no")],
                             ["ADDED", "CHANGED", "DELETED", "LOCAL"])
            self.assertEqual(connection.execute("SELECT active FROM products WHERE bld_no='CHANGED'").fetchone()[0], 0)

        preview = self.repo.preview(package, permitted_deletions={"products"})
        result = self.apply(package, preview, selected_deletions={"products": {"DELETED"}},
                            permitted_deletions={"products"})
        self.assertEqual(result["products"]["deleted"], 1)
        repeated = self.repo.preview(package, permitted_deletions={"products"})
        self.assertFalse(repeated["deletions"][0]["selectable"])
        self.assertEqual(repeated["summary"]["products"]["counts"]["unchanged"], 2)
        with connect(self.target) as connection:
            self.assertEqual([r[0] for r in connection.execute("SELECT bld_no FROM products ORDER BY bld_no")],
                             ["ADDED", "CHANGED", "LOCAL"])

    def test_delete_permissions_and_scope_are_checked_on_apply(self):
        package = self.package()
        preview = self.repo.preview(package)
        self.assertFalse(preview["deletions"][0]["selectable"])
        with self.assertRaisesRegex(ValueError, "无删除权限"):
            self.apply(package, preview, selected_deletions={"products": {"DELETED"}})
        with self.assertRaisesRegex(ValueError, "删除选择无效"):
            self.apply(package, preview, selected_deletions={"products": {"LOCAL"}},
                       permitted_deletions={"products"})
        with self.assertRaisesRegex(ValueError, "不能停用包外产品"):
            self.apply(package, preview, deactivate_local_only=True)
        with connect(self.target) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM products").fetchone()[0], 2)
            connection.execute("UPDATE products SET series='FORD' WHERE bld_no='DELETED'")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview, selected_deletions={"products": {"DELETED"}},
                       permitted_deletions={"products"})

    def test_confirmed_quote_removal_reuses_quote_cleanup(self):
        for path in (self.source, self.target):
            with connect(path) as connection:
                quote_id = connection.execute("""
                    INSERT INTO quote_records (sync_id, customer_name, product_model, currency, quote_date, created_at, updated_at)
                    VALUES ('quote-sync-key', 'CLIENT', 'MODEL', 'CNY', '2020-01-01', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """).lastrowid
                connection.execute("""
                    INSERT INTO quote_record_revisions (quote_id, before_json, after_json, created_at)
                    VALUES (?, '{}', '{}', CURRENT_TIMESTAMP)
                """, (quote_id,))
                if path == self.source:
                    connection.execute("DELETE FROM quote_records WHERE id=?", (quote_id,))
        package = self.package(("quotes",))
        preview = self.repo.preview(package, permitted_deletions={"quotes"})
        result = self.apply(package, preview, selected_deletions={"quotes": {"quote-sync-key"}},
                            permitted_deletions={"quotes"})
        self.assertEqual(result["quotes"]["deleted"], 1)
        with connect(self.target) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM quote_records").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM quote_record_revisions").fetchone()[0], 0)

    def test_replaying_an_older_package_requires_explicit_restore_of_local_deletions(self):
        with connect(self.source) as source:
            source.execute("""
                INSERT INTO quote_records(sync_id, customer_name, product_model, currency, quote_date, created_at, updated_at)
                VALUES ('quote-key','CLIENT','ADDED','CNY','2020-01-01',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
            """)
        package = self.package(("products", "quotes"))
        self.apply(package, self.repo.preview(package), customer_mappings={"CLIENT": None})
        with connect(self.target) as target:
            target.execute("DELETE FROM products WHERE bld_no='ADDED'")
            target.execute("DELETE FROM quote_records WHERE sync_id='quote-key'")
        preview = self.repo.preview(package)
        for key in ("products", "quotes"):
            conflict, = preview["summary"][key]["conflicts"]
            self.assertIn("删除", conflict["fields"][0]["before"])
        self.apply(package, preview)
        with connect(self.target) as target:
            self.assertEqual(target.execute("SELECT count(*) FROM business_date_changes WHERE deleted=1").fetchone()[0], 2)
            target.execute("UPDATE business_date_changes SET changed_at='2099-01-01 00:00:00' WHERE deleted=1")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview)
        preview = self.repo.preview(package)
        self.repo.apply(package, backup_path=self.root / "restore.sqlite3", actor="test",
                        expected_token=preview["token"], selected_conflicts={"products": {"ADDED"}, "quotes": {"quote-key"}})
        with connect(self.target) as target:
            self.assertIsNotNone(target.execute("SELECT id FROM products WHERE bld_no='ADDED'").fetchone())
            self.assertIsNotNone(target.execute("SELECT id FROM quote_records WHERE sync_id='quote-key'").fetchone())

    def test_relayed_and_recreated_products_still_require_explicit_restoration(self):
        package = self.package()
        self.apply(package, self.repo.preview(package))
        with connect(self.target) as target:
            target.execute("DELETE FROM products WHERE bld_no='ADDED'")
            target.execute("UPDATE business_date_changes SET changed_at='2000-01-01 00:00:00' WHERE identity='ADDED'")
        relay = BusinessSyncRepository(self.root / "relay.sqlite3")
        relay.apply(package, backup_path=self.root / "relay-backup.sqlite3", actor="test",
                    expected_token=relay.preview(package)["token"], selected_conflicts={})
        forwarded = relay.export(output_path=self.root / "forwarded.tar.gz", selected=("products",),
                                 actor="test", date_range=(self.today, self.today))
        preview = self.repo.preview(forwarded)
        conflict, = preview["summary"]["products"]["conflicts"]
        self.assertEqual(conflict["key"], "ADDED")
        self.apply(forwarded, preview)
        with connect(self.target) as target:
            self.assertIsNone(target.execute("SELECT * FROM products WHERE bld_no='ADDED'").fetchone())
        with connect(self.source) as source:
            source.execute("DELETE FROM products WHERE bld_no='ADDED'")
            source.execute("""INSERT INTO products(bld_no,item,created_at,updated_at)
                              VALUES ('ADDED','new',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        recreated = self.package()
        preview = self.repo.preview(recreated)
        self.assertEqual(preview["summary"]["products"]["conflicts"][0]["key"], "ADDED")
        self.repo.apply(recreated, backup_path=self.root / "restore.sqlite3", actor="test",
                        expected_token=preview["token"], selected_conflicts={"products": {"ADDED"}})
        with connect(self.target) as target:
            self.assertEqual(target.execute("SELECT item FROM products WHERE bld_no='ADDED'").fetchone()[0], "new")

    def test_date_deletion_backs_up_the_local_pdf_and_compensates_before_rollback(self):
        drawings = self.root / "local-drawings"
        pdf = drawings / "pdf" / "DELETED.pdf"
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(b"original")
        self.repo = BusinessSyncRepository(self.target, drawing_dir=drawings)
        package = self.package()
        options = {"selected_deletions": {"products": {"DELETED"}}, "permitted_deletions": {"products"}}
        preview = self.repo.preview(package, permitted_deletions={"products"})
        pdf.write_bytes(b"newer")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview, **options)
        preview = self.repo.preview(package, permitted_deletions={"products"})
        with patch("app.modules.business_sync._database_apply.log_event", side_effect=RuntimeError("fail")):
            with self.assertRaisesRegex(RuntimeError, "fail"):
                self.apply(package, preview, **options)
        self.assertEqual(pdf.read_bytes(), b"newer")
        self.assertEqual(self.apply(package, preview, **options)["products"]["deleted"], 1)
        self.assertFalse(pdf.exists())
        backup = self.root / "backup.sqlite3.media" / "drawings" / "pdf" / "DELETED.pdf"
        self.assertEqual(backup.read_bytes(), b"newer")

    def test_date_deletion_keeps_a_pdf_still_used_by_another_product(self):
        drawings = self.root / "local-drawings"
        pdf = drawings / "pdf" / "DELETED.pdf"
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(b"shared")
        self.repo = BusinessSyncRepository(self.target, drawing_dir=drawings)
        with connect(self.target) as target:
            target.execute("UPDATE products SET drawing_path='drawings/pdf/DELETED.pdf' WHERE bld_no='LOCAL'")
        package = self.package()
        preview = self.repo.preview(package, permitted_deletions={"products"})
        self.apply(package, preview, selected_deletions={"products": {"DELETED"}}, permitted_deletions={"products"})
        self.assertEqual(pdf.read_bytes(), b"shared")

    def test_date_product_deletion_backs_up_images_and_thumbnails_and_rechecks_local_files(self):
        images = self.root / "local-images"
        (images / "thumbs").mkdir(parents=True)
        files = ("OLD.webp", "DELETED_2.webp", "thumbs/OLD.webp", "thumbs/DELETED_2.webp")
        for name in files:
            (images / name).write_bytes(name.encode())
        unrelated = images / "DELETED_EXTRA_1.webp"
        unrelated.write_bytes(b"other")
        self.repo = BusinessSyncRepository(self.target, image_dir=images)
        with connect(self.target) as target:
            target.execute("UPDATE products SET image_path='data_product_images/OLD.webp' WHERE bld_no='DELETED'")
        package = self.package()
        options = {"selected_deletions": {"products": {"DELETED"}}, "permitted_deletions": {"products"}}
        preview = self.repo.preview(package, permitted_deletions={"products"})
        (images / "thumbs/OLD.webp").write_bytes(b"newer")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview, **options)
        preview = self.repo.preview(package, permitted_deletions={"products"})
        expected = {name: (images / name).read_bytes() for name in files}
        with patch("app.modules.business_sync._database_apply.log_event", side_effect=RuntimeError("fail")):
            with self.assertRaisesRegex(RuntimeError, "fail"):
                self.apply(package, preview, **options)
        self.assertEqual({name: (images / name).read_bytes() for name in files}, expected)
        self.assertEqual(self.apply(package, preview, **options)["products"]["deleted"], 1)
        backup = self.root / "backup.sqlite3.media" / "product_images"
        self.assertEqual({name: (backup / name).read_bytes() for name in files}, expected)
        self.assertFalse(any((images / name).exists() for name in files))
        self.assertEqual(unrelated.read_bytes(), b"other")

    def test_date_product_deletion_preserves_shared_images_and_thumbnails(self):
        images = self.root / "local-images"
        (images / "thumbs").mkdir(parents=True)
        for name in ("SHARED.webp", "thumbs/SHARED.webp"):
            (images / name).write_bytes(b"shared")
        with connect(self.target) as target:
            target.execute("UPDATE products SET image_path='data_product_images/SHARED.webp'")
        self.repo = BusinessSyncRepository(self.target, image_dir=images)
        package = self.package()
        preview = self.repo.preview(package, permitted_deletions={"products"})
        self.apply(package, preview, selected_deletions={"products": {"DELETED"}}, permitted_deletions={"products"})
        self.assertEqual((images / "SHARED.webp").read_bytes(), b"shared")
        self.assertEqual((images / "thumbs/SHARED.webp").read_bytes(), b"shared")

    def test_existing_rows_use_stored_dates_without_fabricating_deletions(self):
        path = self.root / "legacy-date.tar.gz"
        BusinessSyncRepository(self.source).export(
            output_path=path, actor="test", selected=("products",), date_range=("2020-01-01", "2020-01-01"),
        )
        manifest, payload = self.repo.read(path)
        self.assertEqual([(r["bld_no"], r["change_kind"]) for r in payload["products"]], [("OUTSIDE", "added")])
        self.assertEqual(manifest["date_changes"]["deletions"], [])

    def test_can_export_an_empty_day_and_rejects_reversed_range(self):
        repository = BusinessSyncRepository(self.source)
        path = self.root / "past.tar.gz"
        package = repository.export(
            output_path=path, actor="test", selected=("customers", "products", "quotes", "tubes"),
            date_range=("2021-01-01", "2021-01-01"),
        )
        manifest, payload = repository.read(package)
        self.assertEqual(manifest["date_changes"]["deletions"], [])
        self.assertTrue(all(not rows for rows in payload.values()))
        with self.assertRaisesRegex(ValueError, "起始日期不能晚于"):
            repository.export(output_path=path, actor="test", selected=("products",),
                              date_range=("2021-01-02", "2021-01-01"))


class BusinessSyncDateChangesWebTest(WebAppTestBase):
    def test_date_catalog_and_full_drawings_are_checked_again_on_the_import_snapshot(self):
        from app.modules.admin.factory import get_admin_service

        self.login()
        source = self.root / "remote.sqlite3"
        with connect(source) as db:
            db.execute("""
                INSERT INTO products (bld_no, price_cny, created_at, updated_at)
                VALUES ('SNAPSHOT-PRIVATE', 9966.33, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """)
        today = date.today().isoformat()
        for drawings, permission, error in (
            (False, "deny", "没有产品目录的"),
            (True, "allow", "查看产品图纸"),
        ):
            path = BusinessSyncRepository(source).export(
                output_path=self.root / "restricted.tar.gz", selected=("products",), actor="source",
                date_range=None if drawings else (today, today), include_drawings=drawings,
            )
            token = BusinessSyncRepository(self.web.DB_PATH).preview(path)["token"]
            user_id = get_admin_service().save_user({
                "username": f"qa-snapshot-{permission}", "password": "fixture-password", "display_name": "同步测试",
                "role": "viewer", "active": "1", "permission_overrides": {
                    "sync_product_data": "allow", "view_catalog_prices": permission,
                    "edit_catalog_prices": permission, "view_product_drawings": "deny",
                },
            }, actor="007")
            with self.client.session_transaction() as session:
                session["user_id"] = user_id
            # Simulate the preliminary route check having read a different file.
            with patch("app.modules.business_sync.web._authorize_package", return_value=None):
                filename = f"package-{permission}.tar.gz"
                preview = self.client.post("/business-data-sync/preview",
                                           data={"package": (io.BytesIO(path.read_bytes()), filename)},
                                           follow_redirects=True).get_data(as_text=True)
                self.assertIn(error, preview)
                self.assertNotIn("SNAPSHOT-PRIVATE", preview)
                uploaded = next((self.root / "uploads").rglob(f"*{filename}"))
                applied = self.client.post("/business-data-sync/apply", data={
                    "package_path": str(uploaded), "preview_token": token,
                }, follow_redirects=True).get_data(as_text=True)
                self.assertIn(error, applied)
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM products WHERE bld_no='SNAPSHOT-PRIVATE'").fetchone())

    def test_date_export_and_delete_preview_use_the_normal_sync_routes(self):
        self.login()
        with connect(self.root / "other.sqlite3") as connection:
            connection.execute("INSERT INTO products (bld_no, created_at, updated_at) VALUES ('REMOVE-ME', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")
            connection.execute("DELETE FROM products WHERE bld_no='REMOVE-ME'")
        with connect(self.web.DB_PATH) as connection:
            connection.execute("INSERT INTO products (bld_no, created_at, updated_at) VALUES ('REMOVE-ME', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")
            connection.execute("""INSERT INTO aliases(source_code,bld_no,active,created_at,updated_at)
                                  VALUES ('REMOVE-A','REMOVE-ME',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        today = date.today().isoformat()
        exported = BusinessSyncRepository(self.root / "other.sqlite3").export(
            output_path=self.root / "date.tar.gz", selected=("products",), actor="test",
            date_range=(today, today),
        )
        page = self.client.get("/business-data-sync").get_data(as_text=True)
        self.assertIn("按日期导出变更", page)
        self.assertIn('name="date_start"', page)
        download = self.client.post("/business-data-sync/export", data={
            "export_mode": "date", "date_start": today, "date_end": today, "dataset": "products",
        })
        self.assertEqual(download.status_code, 200)
        download.close()
        response = self.client.post("/business-data-sync/preview", data={
            "package": (io.BytesIO(exported.read_bytes()), "date.tar.gz"),
        })
        html = response.get_data(as_text=True)
        self.assertIn("待确认删除（1）", html)
        self.assertIn("将停用 1 条人工映射", html)
        self.assertIn('name="use_deletion" value="products:REMOVE-ME"', html)
        self.assertNotIn('name="deactivate_local_only"', html)
        fields = dict(re.findall(r'name="(package_path|preview_token)" value="([^"]+)"', html))
        result = self.client.post("/business-data-sync/apply", data={**fields, "use_deletion": "products:REMOVE-ME"},
                                  follow_redirects=True)
        self.assertIn("删除 1", result.get_data(as_text=True))
        with connect(self.web.DB_PATH) as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM products WHERE bld_no='REMOVE-ME'").fetchone())
