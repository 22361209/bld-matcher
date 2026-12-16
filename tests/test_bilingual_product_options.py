from __future__ import annotations

import io
import json
from html import unescape
import re
import sqlite3
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from tests.web_app_test_base import WebAppTestBase


class BilingualOptionMigrationTest(unittest.TestCase):
    def test_standalone_ledger_is_untouched_but_missing_catalog_tables_are_reported(self):
        from app.modules.products.option_migration import install_bilingual_options

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE products(code TEXT, price TEXT)")
        install_bilingual_options(db)
        self.assertEqual(db.execute("PRAGMA table_info(product_option_values)").fetchall(), [])
        db.execute("ALTER TABLE products ADD COLUMN item TEXT")
        with self.assertRaisesRegex(RuntimeError, "缺少基础选项表"):
            install_bilingual_options(db)

    def test_upgrade_keeps_product_keys_and_conflicting_names(self):
        from app.modules.products.option_editor import OptionSnapshot
        from app.modules.products.option_migration import install_bilingual_options
        from app.modules.products.option_transfer import export_option_rows, validate_option_rows

        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE products(series TEXT,item TEXT,item_zh TEXT,product_status TEXT,active INTEGER)")
            db.execute("""CREATE TABLE product_option_values(
                id INTEGER PRIMARY KEY, kind TEXT, value TEXT, sort_order INTEGER DEFAULT 0, UNIQUE(kind, value))""")
            original = [
                ("TOYOTA\nLEXUS", "Arm", "控制臂", "2衬套 1球头", 1),
                ("TOYOTA", "Arm", "摆臂", "2个衬套1个球头", 0),
                ("GMC", "Link", "连杆", "不带球头", 1),
                ("GMC", "Lower Arm", "前下\n控制臂", "Without Ball Joint", 1),
                ("GMC", "Old Item", "=" + "长" * 520, "", 1),
            ]
            db.executemany("INSERT INTO products VALUES(?,?,?,?,?)", original)
            db.execute("INSERT INTO product_option_values(kind,value,sort_order) VALUES('brand','TOYOTA',5)")
            db.execute("INSERT INTO product_option_values(kind,value) VALUES('product_status','WithoutBallJoint')")
            install_bilingual_options(db)
            install_bilingual_options(db)
            snapshot = OptionSnapshot(db, managing=True)
            opts = snapshot.labels
            assert opts.brands(original[0][0], "zh") == "丰田\n雷克萨斯"
            assert opts.find("brand", "TOYOTA").sort_order == 5
            assert opts.brand("GMC", "zh") == "GMC"
            assert opts.find("item", "Link").zh == "连杆"
            assert opts.item("Link", "", "zh") == "连杆"
            assert opts.item("Arm", "摆臂", "zh") == "摆臂"
            assert opts.status("2衬套1球头", "zh") == "2个衬套\n1个球头"
            assert opts.status("2 个衬套 1 个球头", "en") == "2 bushings\n1 ball joint"
            assert opts.find("product_status", "不带球头").en == ""
            assert opts.status("WithoutBallJoint", "en") == "Without Ball Joint"
            assert opts.find("item", "Lower Arm").zh == "前下 控制臂"
            assert opts.find("item", "Old Item").zh == ""
            assert snapshot.conflict(opts.find("item", "Old Item"))
            validate_option_rows(export_option_rows(db))
            assert len(opts.entries) == 10
            assert db.execute("SELECT * FROM products").fetchall() == original
        finally:
            db.close()


class BilingualOptionEditorTest(WebAppTestBase):
    def setUp(self):
        self.login()

    def picker(self):
        return self.client.get("/products/options?bilingual=1").get_json()["option_data"]

    def management(self, kind):
        response = self.client.get("/product-options", query_string={"view": kind})
        self.assertEqual(response.status_code, 200)
        data = json.loads(unescape(re.search(r"data-options='(.*?)'", response.text).group(1)))
        return data["revision"], [r for r in data["rows"] if r["kind"] == kind and r["merged_into"] is None]

    def add(self, kind, en, zh, *, expected=200):
        response = self.client.post("/product-options/quick", data={
            "kind": kind, "en": en, "zh": zh, "revision": self.picker()["revision"],
        })
        self.assertEqual(response.status_code, expected, response.text[:180])
        if expected == 200:
            data = response.get_json()
            return next(r for r in data["option_data"]["rows"] if r["id"] == data["created_id"])

    def batch(self, kind, revision, rows, *, deleted=None, expected=200):
        response = self.client.post("/product-options/batch", data={
            "view": kind, "rows": json.dumps(rows), "deleted_ids": json.dumps(deleted or []), "revision": revision,
        })
        self.assertEqual(response.status_code, expected, response.text[:180])
        return response.get_json()

    def submit_product(self, code, **values):
        return self.client.post("/products/save", data={
            "bld_no": code, "active": "1", "option_revision": self.picker()["revision"], **values,
        }, headers={"Accept": "application/json"})

    def test_selection_rename_reorder_and_both_catalog_languages(self):
        brand = self.add("brand", "Test Brand", "测试品牌")
        self.assertEqual((brand["value"], brand["en"]), ("TEST BRAND", "Test Brand"))
        other = self.add("brand", "SECOND BRAND", "第二品牌")
        item = self.add("item", "Test Arm", "测试臂")
        status = self.add("product_status", "Two bushes and a joint", "2个衬套 1个球头")
        code = "BILINGUAL-EDIT-01"
        saved = self.submit_product(
            code, series=brand["value"] + "\n" + other["value"], item=item["value"],
            item_zh="不能覆盖词表", product_status=status["value"], models_zh="独立车型",
        )
        self.assertEqual(saved.status_code, 200, saved.text[:250])
        from app.modules.products.factory import get_product_service

        service = get_product_service()
        initial = service.find_by_bld(code)
        self.assertEqual(initial.item_zh, "测试臂")
        self.assertEqual(initial.product_status, "2衬套1球头")
        service.catalog()
        for option, en, zh in (
            (brand, "First Brand", "第一品牌"), (item, "Test Lower Arm", "测试下臂"),
            (status, "With joint", "带球头总成"),
        ):
            kind = option["kind"]
            rev, rows = self.management(kind)
            row = next(r for r in rows if r["id"] == option["id"])
            self.assertEqual(row["usage_count"], 1)
            row.update(en=en, zh=zh)
            rows.remove(row)
            self.batch(kind, rev, [row, *rows])
            self.assertEqual(self.management(kind)[1][0]["en"], en)
        self.assertEqual(service.find_by_bld(code).web_payload(), initial.web_payload())
        self.assertEqual(service.catalog().bld_row(code)["display_status_en"], "With joint")
        for lang, expected in (
            ("zh", ("第一品牌\n第二品牌", "测试下臂", "带球头总成", "独立车型")),
            ("en", ("First Brand\nSECOND BRAND", "Test Lower Arm", "With joint")),
        ):
            result = self.client.post("/products/export", data={"bld": code, "export_language": lang, "export_format": "bld"})
            self.addCleanup(result.close)
            book = load_workbook(io.BytesIO(result.data))
            self.addCleanup(book.close)
            exported = list(book.active.values)[1]
            for value in expected:
                self.assertIn(value, exported)

    def test_stale_editor_duplicate_and_atomic_rollback(self):
        item = self.add("item", "Bound Rod", "拉杆")
        rev, rows = self.management("item")
        old_picker = self.picker()
        self.add("item", "Bound Link", "连接杆")
        self.batch("item", rev, rows, expected=409)
        self.assertEqual(self.submit_product(
            "BILINGUAL-STALE-01", option_revision=old_picker["revision"], item=item["value"],
        ).status_code, 409)
        rev, rows = self.management("item")
        row = next(r for r in rows if r["id"] == item["id"])
        row["en"] = "Bound Link"
        self.batch("item", rev, rows, expected=400)
        row["en"] = "=1+1"
        self.batch("item", rev, rows, expected=400)
        row["en"] = "Changed Rod"
        with patch("app.modules.products.repository.log_event", side_effect=RuntimeError("audit unavailable")):
            self.batch("item", rev, rows, expected=500)
        self.assertEqual(self.management("item")[0], rev)
        self.add("product_status", "Ten bushes", "10 个衬套")
        self.add("product_status", "Other spelling", "010衬套", expected=400)

    def test_conflicting_old_translations_need_explicit_confirmation(self):
        from app.modules.products.factory import get_product_service
        from app.modules.products.option_labels import load_option_labels

        for index, text in enumerate(["摆臂", "控制臂"]):
            get_product_service().save({
                "bld_no": f"BILINGUAL-TRANSLATE-{index}", "item": "Mixed Arm", "item_zh": text, "active": str(index),
            }, actor="test")
        rev, rows = self.management("item")
        item = next(r for r in rows if r["value"] == "Mixed Arm")
        self.assertEqual(item["usage_count"], 2)
        self.assertEqual({r["zh"] for r in item["conflicts"]}, {"摆臂", "控制臂"})
        item["zh"] = "下控制臂"
        self.batch("item", rev, rows, expected=400)
        item["confirm_translation"] = True
        self.batch("item", rev, rows)
        with self.web.connect(self.web.DB_PATH) as db:
            self.assertEqual(load_option_labels(db).item("Mixed Arm", "摆臂", "zh"), "下控制臂")
        self.assertEqual(get_product_service().find_by_bld("BILINGUAL-TRANSLATE-1").item_zh, "控制臂")

    def test_copy_keeps_unresolved_name_and_follows_merge_only_for_new_association(self):
        from app.modules.products.factory import get_product_service

        service = get_product_service()
        for index, zh in enumerate(("拉杆", "拉杆总成")):
            service.save({
                "bld_no": f"BILINGUAL-COPY-{index}", "item": "Unreviewed Rod", "item_zh": zh, "active": "1",
            }, actor="test")
        source = service.find_by_bld("BILINGUAL-COPY-0")
        copy = dict(copy_source_product_id=source.id, copy_source_revision=self.product_revision(source.bld_no))
        result = self.submit_product("BILINGUAL-COPY-2", item=source.item, item_zh="不信任表单", **copy)
        self.assertEqual(result.status_code, 200, result.text[:200])
        self.assertEqual(service.find_by_bld("BILINGUAL-COPY-2").item_zh, "拉杆")
        target = self.add("item", "Reviewed Rod", "")
        rev, rows = self.management("item")
        row = next(r for r in rows if r["value"] == source.item)
        row.update(merged_into=target["id"], confirm_translation=True)
        self.batch("item", rev, rows, expected=400)
        next(r for r in rows if r["id"] == target["id"])["zh"] = "统一拉杆"
        self.batch("item", rev, rows)
        self.assertEqual(self.submit_product("BILINGUAL-COPY-3", item=source.item, **copy).status_code, 200)
        saved = service.find_by_bld("BILINGUAL-COPY-3")
        self.assertEqual((saved.item, saved.item_zh), ("Reviewed Rod", "统一拉杆"))
        self.assertEqual(service.find_by_bld(source.bld_no).item, source.item)
        new_name = self.add("item", "Replacement Link", "新连杆")
        self.assertEqual(self.submit_product(
            saved.bld_no, revision=self.product_revision(saved.bld_no), item=new_name["value"], item_zh="拉杆",
        ).status_code, 200)
        self.assertEqual(service.find_by_bld(saved.bld_no).item_zh, "新连杆")

    def test_product_editor_cannot_create_options_by_omitting_revision(self):
        from app.modules.admin.factory import get_admin_service

        item = self.add("item", "Registered Link", "已登记连杆")
        get_admin_service().save_user({
            "username": "editor-options", "role": "user", "active": "1", "password": "fixture-options-password",
            "permission_overrides": {"edit_products": "allow", "view_products": "allow", "manage_product_options": "deny"},
        }, actor="007")
        self.client = self.web.app.test_client()
        self.client.post("/login", data={"username": "editor-options", "password": "fixture-options-password"})
        for path in ("/product-options/batch", "/product-options/quick"):
            self.assertIn(self.client.post(path).status_code, (302, 403))
        for extra in ({}, {"option_revision": self.picker()["revision"]}):
            result = self.client.post("/products/save", data={
                "bld_no": "BILINGUAL-NEW-KEY", "item": "Unregistered Link", **extra,
            }, headers={"Accept": "application/json"})
            self.assertEqual(result.status_code, 400)
        self.assertEqual(self.submit_product("BILINGUAL-VALID-KEY", item=item["value"]).status_code, 200)

    def test_merge_in_use_and_disabled_options(self):
        first = self.add("brand", "FIRST-MERGE", "旧名")
        second = self.add("brand", "SECOND-MERGE", "新名")
        self.assertEqual(self.submit_product("BILINGUAL-MERGE", series=first["value"]).status_code, 200)
        rev, rows = self.management("brand")
        row = next(r for r in rows if r["id"] == first["id"])
        kept = [r for r in rows if r != row]
        self.batch("brand", rev, kept, expected=400)
        self.batch("brand", rev, kept, deleted=[row["id"]], expected=400)
        self.client.post("/product-options/delete", data={"id": row["id"]})
        self.assertEqual(self.management("brand")[0], rev)
        row["merged_into"] = second["id"]
        self.batch("brand", rev, rows)
        rev, rows = self.management("brand")
        target = next(r for r in rows if r["id"] == second["id"])
        self.assertEqual(target["usage_count"], 1)
        self.assertNotIn(first["id"], {r["id"] for r in rows})
        self.assertEqual(self.submit_product("BILINGUAL-REMOVED", series=first["value"]).status_code, 400)
        target["active"] = False
        self.batch("brand", rev, rows)
        self.assertEqual(self.submit_product("BILINGUAL-DISABLED", series=second["value"]).status_code, 400)
        self.assertIn("新名", self.client.get("/products/fragment?lang=zh&bld=BILINGUAL-MERGE").text)
