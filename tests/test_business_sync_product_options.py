from __future__ import annotations

import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from app.database import connect
from app.modules.business_sync._authorization import SyncAccess, SyncPermissionError
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.products.option_labels import load_option_labels
from app.modules.products.option_transfer import apply_option_rows, export_option_rows


def option(kind, value, en, zh, *, active=True, rank=1, target=""):
    return dict(kind=kind, value=value, en=en, zh=zh, active=active, sort_order=rank, merged_into=target, confirmed=True)


class ProductOptionsSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = BusinessSyncRepository(self.root / "source.sqlite3", allow_costing=True)
        self.target = BusinessSyncRepository(self.root / "target.sqlite3", allow_costing=True)
        with connect(self.source.database_path), connect(self.target.database_path):
            pass
        self.rows = [
            option("brand", "HONDA", "HONDA", "本田"),
            option("brand", "HND", "HND", "本田旧名", active=False, rank=2, target="HONDA"),
            option("item", "Arm", "Upper Arm", "上控制臂"),
            option("product_status", "2衬套1球头", "2 Bushings 1 Ball Joint", "2个衬套 1个球头"),
            option("product_status", "1球头", "1 Ball Joint", "1个球头", active=False, rank=2),
        ]

    def seed(self):
        with connect(self.source.database_path) as db:
            apply_option_rows(db, self.rows)
            db.execute("""INSERT INTO products(bld_no,series,item,product_status,created_at,updated_at)
                          VALUES ('SAMPLE','HND','Arm','2 衬套 1 球头',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")

    def export(self, *, dated=False, mixed=False):
        return self.source.export(
            output_path=self.root / "test.tar.gz", actor="source",
            selected=("products", "costing", "materials", "bom_parts") if mixed else ("products",),
            date_range=("2001-01-01", "2001-01-01") if dated else None,
        )

    def apply(self, path, preview, *, use_package=False, **kwargs):
        return self.target.apply(
            path, backup_path=self.root / "backup.sqlite3", actor="target", expected_token=preview["token"],
            selected_conflicts=kwargs.pop("selected_conflicts", {"product_options": {"all"}} if use_package else {}), **kwargs,
        )

    def restrict_options(self):
        self.target.access = SyncAccess(frozenset({
            "sync_product_data", "view_products", "view_catalog_prices", "edit_products", "edit_catalog_prices",
        }))

    def test_keeping_conflicting_dictionary_never_registers_referenced_alias_or_names(self):
        self.seed()
        local = [option("brand", "HONDA", "HONDA", "原有本田")]
        with connect(self.target.database_path) as db:
            apply_option_rows(db, local)
        path = self.export()
        self.restrict_options()
        preview = self.target.preview(path)
        self.assertEqual(preview["required_actions"], ["维护基础选项"])
        detail = preview["summary"]["product_options"]["required_for_products"]
        for label in ("SAMPLE", "品牌「HND」", "产品名称「Arm」", "产品状态「2衬套1球头」"):
            self.assertIn(label, detail)
        with self.assertRaises(SyncPermissionError):
            self.apply(path, preview)
        self.target.access = None
        preview = self.target.preview(path)
        with self.assertRaisesRegex(ValueError, "勾选采用包内整套"):
            self.apply(path, preview)
        with connect(self.target.database_path) as db:
            self.assertEqual(export_option_rows(db), local)
            self.assertIsNone(db.execute("SELECT 1 FROM products").fetchone())
        self.apply(path, preview, use_package=True)
        with connect(self.target.database_path) as db:
            self.assertCountEqual(export_option_rows(db), self.rows)
            self.assertEqual(load_option_labels(db).brand("HND", "zh"), "本田")

    def test_only_selected_product_conflict_requires_its_missing_keys(self):
        self.seed()
        with connect(self.target.database_path) as db:
            apply_option_rows(db, [option("brand", "HONDA", "HONDA", "原有本田")])
            db.execute("""INSERT INTO products(bld_no,series,price_cny,created_at,updated_at)
                          VALUES ('SAMPLE','HONDA',12,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        with connect(self.source.database_path) as db:
            db.execute("""INSERT INTO products(bld_no,series,created_at,updated_at)
                          VALUES ('INDEPENDENT','HONDA',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        path = self.export()
        self.restrict_options()
        preview = self.target.preview(path)
        self.assertFalse(preview["required_actions"])
        conflict, = preview["summary"]["products"]["conflicts"]
        self.assertFalse(conflict["selectable"])
        self.assertIn("缺少品牌「HND」", conflict["reason"])
        with self.assertRaises(SyncPermissionError):
            self.apply(path, preview, selected_conflicts={"products": {"SAMPLE"}})
        self.apply(path, preview)
        with connect(self.target.database_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM products WHERE series='HONDA'").fetchone()[0], 2)
            self.assertEqual(len(export_option_rows(db)), 1)
        self.target.access = None
        preview = self.target.preview(path)
        conflict, = preview["summary"]["products"]["conflicts"]
        self.assertIn("同时勾选", conflict["option_requirement"])
        with self.assertRaisesRegex(ValueError, "勾选采用包内整套"):
            self.apply(path, preview, selected_conflicts={"products": {"SAMPLE"}})
        self.apply(path, preview, selected_conflicts={"products": {"SAMPLE"}, "product_options": {"all"}})
        with connect(self.target.database_path) as db:
            self.assertEqual(db.execute("SELECT series FROM products WHERE bld_no='SAMPLE'").fetchone()[0], "HND")
            self.assertCountEqual(export_option_rows(db), self.rows)

    def test_source_key_colliding_with_local_label_blocks_dependent_product_import(self):
        self.seed()
        local = [option("item", "Independent", "Arm", "本机其他产品")]
        with connect(self.target.database_path) as db:
            apply_option_rows(db, local)
        path = self.export()
        preview = self.target.preview(path)
        self.assertIn("重复", preview["summary"]["product_options"]["blocked"])
        with self.assertRaisesRegex(ValueError, "本机缺少"):
            self.apply(path, preview)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.apply(path, preview, use_package=True)
        with connect(self.target.database_path) as db:
            self.assertEqual(export_option_rows(db), local)
            self.assertIsNone(db.execute("SELECT 1 FROM products").fetchone())

    def test_mixed_package_roundtrips_both_labels_order_disable_and_merge_without_local_ids(self):
        self.seed()
        with connect(self.target.database_path) as db:
            apply_option_rows(db, [option("brand", "LOCAL", "LOCAL", "本机品牌", rank=3)])
        path = self.export(mixed=True)
        manifest, data = self.source.read(path)
        self.assertEqual(manifest["version"], 25)
        self.assertIn("product_options", manifest["datasets"])
        self.assertCountEqual(data["product_options"], self.rows)
        self.assertIn("costing", data)
        self.assertIn("bom_links", data)
        preview = self.target.preview(path)
        self.assertEqual(preview["summary"]["product_options"]["counts"]["new"], 1)
        self.apply(path, preview)
        with connect(self.target.database_path) as db:
            labels = load_option_labels(db)
            record = db.execute("SELECT series,item,product_status FROM products WHERE bld_no='SAMPLE'").fetchone()
            self.assertEqual(labels.brands(record["series"], "zh"), "本田")
            self.assertEqual(labels.item(record["item"], "", "zh"), "上控制臂")
            self.assertEqual(labels.status(record["product_status"], "en", multiline=False), "2 Bushings 1 Ball Joint")
            self.assertEqual(labels.brand("LOCAL", "zh"), "本机品牌")
            self.assertCountEqual([r for r in export_option_rows(db) if r["value"] != "LOCAL"], self.rows)
        self.assertEqual(self.target.preview(path)["summary"]["product_options"]["counts"]["unchanged"], 1)

    def test_date_package_with_no_changed_products_syncs_dictionary_as_one_conflict(self):
        self.seed()
        with connect(self.target.database_path) as db:
            apply_option_rows(db, [option("brand", "HONDA", "HONDA", "原有本田")])
        path = self.export(dated=True)
        manifest, data = self.source.read(path)
        self.assertEqual(manifest["version"], 26)
        self.assertEqual(data["products"], [])
        preview = self.target.preview(path)
        self.assertNotIn("local_only", preview["summary"]["products"]["counts"])
        conflict, = preview["summary"]["product_options"]["conflicts"]
        self.assertEqual(conflict["key"], "all")
        self.assertIn("原有本田", str(conflict["fields"]))
        with self.assertRaisesRegex(ValueError, "日期业务包"):
            self.apply(path, preview, deactivate_local_only=True)
        self.apply(path, preview)
        with connect(self.target.database_path) as db:
            self.assertEqual(load_option_labels(db).brand("HONDA", "zh"), "原有本田")
            self.assertEqual(len(export_option_rows(db)), 1)
        self.apply(path, self.target.preview(path), use_package=True)
        with connect(self.target.database_path) as db:
            self.assertCountEqual(export_option_rows(db), self.rows)

    def test_date_package_keeps_product_changes_and_quote_metadata_separate_from_options(self):
        self.seed()
        path = self.source.export(
            output_path=self.root / "dated.tar.gz", actor="source",
            selected=("products", "customers", "quotes"), date_range=("2001-01-01", "2099-12-31"),
        )
        manifest, data = self.source.read(path)
        self.assertEqual(manifest["version"], 26)
        self.assertEqual(manifest["quote_customer_ids"], {})
        self.assertEqual(manifest["quote_batch_peers"], {})
        self.assertEqual(data["products"][0]["change_kind"], "added")
        self.assertCountEqual(data["product_options"], self.rows)
        self.apply(path, self.target.preview(path))
        with connect(self.target.database_path) as db:
            status = db.execute("SELECT product_status FROM products WHERE bld_no='SAMPLE'").fetchone()[0]
            self.assertEqual(load_option_labels(db).status(status, "zh", multiline=False), "2个衬套 1个球头")

    def test_preview_binds_dictionary_and_failed_product_write_rolls_back_translation(self):
        self.seed()
        package = self.export()
        preview = self.target.preview(package)
        with connect(self.target.database_path) as db:
            apply_option_rows(db, [option("item", "Arm", "Arm", "本机手工改名")])
        with self.assertRaisesRegex(ValueError, "预览后"):
            self.apply(package, preview)
        preview = self.target.preview(package)
        with patch("app.modules.business_sync._database_apply.check_imported_drawings", side_effect=ValueError("失败")):
            with self.assertRaisesRegex(ValueError, "失败"):
                self.apply(package, preview, use_package=True)
        with connect(self.target.database_path) as db:
            self.assertEqual(load_option_labels(db).item("Arm", "", "zh"), "本机手工改名")
            self.assertEqual(len(export_option_rows(db)), 1)
            self.assertIsNone(db.execute("SELECT 1 FROM products").fetchone())

    def test_downgraded_version_duplicate_keys_and_broken_merges_are_rejected(self):
        self.seed()
        path = self.export()
        for case in ("version", "undeclared", "missing_products", "missing_key", "duplicate", "target", "invalid", "local_id"):
            with self.subTest(case=case):
                manifest, data = self.source.read(path)
                rows = data["product_options"]
                if case == "version":
                    manifest["version"] = 5
                elif case == "undeclared":
                    manifest.update(version=1, datasets=["products"])
                elif case == "missing_products":
                    manifest["datasets"] = ["product_options"]
                    del data["products"]
                elif case == "missing_key":
                    data["products"][0]["series"] = "HND/UNKNOWN"
                elif case == "duplicate":
                    rows.append(dict(rows[0]))
                elif case == "target":
                    next(r for r in rows if r["merged_into"])["merged_into"] = "MISSING"
                elif case == "invalid":
                    rows[0] = "bad"
                else:
                    rows[0]["id"] = 1
                modified = self.root / "edited.tar.gz"
                with tarfile.open(modified, "w:gz") as archive:
                    for name, obj in (("manifest.json", manifest), ("data.json", data)):
                        blob = json.dumps(obj).encode()
                        info = tarfile.TarInfo(name)
                        info.size = len(blob)
                        archive.addfile(info, io.BytesIO(blob))
                with self.assertRaises(ValueError):
                    self.target.preview(modified)

    def test_legacy_product_package_preserves_target_dictionary(self):
        with connect(self.source.database_path) as db:
            db.execute("""INSERT INTO products(bld_no,item,series,created_at,updated_at)
                          VALUES ('LEGACY','Arm','OLDBRAND',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        with connect(self.target.database_path) as db:
            apply_option_rows(db, [option("item", "Arm", "Arm", "本机名称")])
        path = self.export()
        manifest, data = self.source.read(path)
        self.assertEqual(manifest["version"], 5)
        self.assertNotIn("product_options", data)
        self.restrict_options()
        self.apply(path, self.target.preview(path))
        with connect(self.target.database_path) as db:
            self.assertEqual(load_option_labels(db).item("Arm", "", "zh"), "本机名称")
            self.assertTrue(load_option_labels(db).find("brand", "OLDBRAND").active)

    def test_incompatible_local_label_cannot_be_accepted_by_forging_the_form(self):
        self.seed()
        with connect(self.target.database_path) as db:
            apply_option_rows(db, [option("item", "Independent", "Upper Arm", "本机其他产品")])
        path = self.export(dated=True)
        preview = self.target.preview(path)
        conflict, = preview["summary"]["product_options"]["conflicts"]
        self.assertFalse(conflict["selectable"])
        self.assertIn("重复", conflict["reason"])
        with self.assertRaisesRegex(ValueError, "重复"):
            self.apply(path, preview, use_package=True)
        with connect(self.target.database_path) as db:
            self.assertEqual(len(export_option_rows(db)), 1)
