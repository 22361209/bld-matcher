"""Exercise dataset and operation permissions using isolated users and synthetic packages."""
from __future__ import annotations

import io
import re
from datetime import date
from html import unescape
from uuid import uuid4

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from tests.web_app_test_base import WebAppTestBase


class BusinessSyncAuthorizationTests(WebAppTestBase):
    def setUp(self):
        from app.modules.admin.factory import get_admin_service

        self.admin = get_admin_service()
        self.user = "sync-" + uuid4().hex[:8]
        self.source = self.root / f"{self.user}.sqlite3"
        with connect(self.source):
            pass
        self.client = self.web.app.test_client()
        self.uid = self.admin.save_user({
            "username": self.user, "password": "test-sync-pw", "role": "viewer", "active": "1",
            "permission_overrides": {"sync_product_data": "allow"},
        }, actor="007")
        self.client.post("/login", data={"username": self.user, "password": "test-sync-pw"})

    def authorize(self, *grant, deny=()):
        page = self.admin.access_page(editing_user_id=self.uid)
        permissions = {key: "allow" for key in ("sync_product_data", "generate_match", *grant)}
        permissions.update({key: "deny" for key in deny})
        self.admin.update_user_overrides(
            self.uid, permissions, actor="007", expected_revision=page.editing_user["revision"],
        )

    def package(self, *datasets, dated=False, **media):
        today = date.today().isoformat()
        return BusinessSyncRepository(self.source).export(
            output_path=self.root / (uuid4().hex + ".tar.gz"), selected=datasets, actor="source",
            date_range=(today, today) if dated else None, **media,
        ).read_bytes()

    def preview(self, package, status=200):
        response = self.client.post("/business-data-sync/preview", data={"package": (io.BytesIO(package), "sample.tar.gz")})
        self.assertEqual(response.status_code, status, response.get_data(as_text=True)[:300])
        return response.get_data(as_text=True)

    def apply(self, preview, *, status=302, **choices):
        fields = {key: unescape(value) for key, value in re.findall(
            r'name="(package_path|preview_token)" value="([^"]+)"', preview,
        )}
        self.assertEqual(set(fields), {"package_path", "preview_token"})
        response = self.client.post("/business-data-sync/apply", data={**fields, **choices})
        self.assertEqual(response.status_code, status, response.get_data(as_text=True)[:300])

    @staticmethod
    def customer(db, name, identity, code=""):
        db.execute("""INSERT INTO customers (name, sync_id, code, created_at, updated_at)
                      VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""", (name, identity, code))

    @staticmethod
    def quote(db, name, identity, price=10):
        db.execute("""INSERT INTO quote_records
                      (sync_id, customer_name, bld_no, product_model, tax_price, currency,
                       quote_date, quote_no, created_at, updated_at)
                      VALUES (?, ?, 'SYN', 'SYN', ?, 'CNY', '2026-01-01', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                   (identity, name, price, "Q-" + identity))

    def test_combined_package_rechecks_every_category_and_drawing_when_rights_change(self):
        permissions = ("view_customers", "add_customers", "manage_material_items", "manage_tube_items")
        self.authorize(*permissions)
        form = {"dataset": ["customers", "materials", "tubes"], "include_material_drawings": "1"}
        with self.client.post("/business-data-sync/export", data=form) as response:
            self.assertEqual(response.status_code, 200)
            data = response.data
        path = next((self.root / "outputs").rglob(f"business-data-*{self.user}*.tar.gz"))
        download = "/download/" + path.relative_to(self.root / "outputs").as_posix()
        html = self.preview(data)
        for key in ("view_material_drawings", "manage_material_items", "manage_tube_items", "view_customers"):
            with self.subTest(key=key):
                self.authorize(*permissions, deny=(key,))
                self.assertEqual(self.client.post("/business-data-sync/export", data=form).status_code, 403)
                self.assertIn("整包操作已取消", self.preview(data, 403))
                self.apply(html, status=403)
                self.assertEqual(self.client.get(download).status_code, 403)
        self.authorize(*permissions, deny=("view_material_drawings",))
        self.assertNotIn('name="include_material_drawings"', self.client.get("/business-data-sync").get_data(as_text=True))
        self.preview(self.package("materials"))

    def test_catalog_sync_needs_product_and_price_rights_but_not_excel_permissions(self):
        with connect(self.source) as db:
            db.execute("""INSERT INTO products (bld_no, price_cny, created_at, updated_at)
                          VALUES ('SYNC-PRODUCT-ONLY', 12, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""")
        package = self.package("products", dated=True)
        self.authorize("edit_catalog_prices", "edit_products", deny=("view_products",))
        self.preview(package, 403)
        self.authorize("edit_catalog_prices", "edit_products", deny=("import_catalog", "export_catalog"))
        html = self.preview(package)
        self.authorize("edit_catalog_prices")
        self.apply(html, status=403)
        self.authorize("edit_catalog_prices", "edit_products", deny=("import_catalog", "export_catalog"))
        self.apply(html)
        with connect(self.web.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT price_cny FROM products WHERE bld_no='SYNC-PRODUCT-ONLY'").fetchone()[0], 12)

    def test_bilingual_options_require_maintenance_permission_at_confirmation(self):
        self.addCleanup(self.cleanup_option_values, "SYNCBRAND")
        with connect(self.source) as db:
            db.execute("""INSERT INTO product_option_values(kind,value,label_en,label_zh)
                          VALUES ('brand','SYNCBRAND','SYNCBRAND','同步测试品牌')""")
        permissions = ("edit_catalog_prices", "edit_products")
        self.authorize(*permissions, "manage_product_options")
        package = self.package("products")
        html = self.preview(package)
        self.assertIn("同步测试品牌", html)
        self.authorize(*permissions, deny=("manage_product_options",))
        self.assertIn("确认导入需要维护权限（维护基础选项）", self.preview(package))
        self.apply(html, status=403)
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM product_option_values WHERE value='SYNCBRAND'").fetchone())
            db.execute("""INSERT INTO product_option_values(kind,value,label_en,label_zh)
                          VALUES ('brand','SYNCBRAND','SYNCBRAND','本机品牌')""")
        html = self.preview(package)
        self.assertIn("保留本机基础信息", html)
        self.assertNotIn('value="product_options:all"', html)
        self.apply(html, status=403, use_package="product_options:all")
        self.apply(html)
        with connect(self.web.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT label_zh FROM product_option_values WHERE value='SYNCBRAND'").fetchone()[0], "本机品牌")
        self.authorize(*permissions, "manage_product_options")
        html = self.preview(package)
        self.assertIn('value="product_options:all"', html)
        self.apply(html, use_package="product_options:all")
        self.authorize(*permissions, deny=("manage_product_options",))
        self.apply(self.preview(package))
        with connect(self.web.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT label_zh FROM product_option_values WHERE value='SYNCBRAND'").fetchone()[0], "同步测试品牌")

    def test_missing_brand_alias_requires_explicit_option_choice_and_permission(self):
        self.addCleanup(self.cleanup_option_values, "SYNC-ALIAS-%")
        self.addCleanup(self.cleanup_products, "SYNC-ALIAS-TEST")
        with connect(self.source) as db:
            db.execute("""INSERT INTO product_option_values(kind,value,label_en,label_zh,enabled,merged_into)
                          VALUES ('brand','SYNC-ALIAS-NEW','SYNC-ALIAS-NEW','包内品牌',1,''),
                                 ('brand','SYNC-ALIAS-OLD','SYNC-ALIAS-OLD','停用别名',0,'SYNC-ALIAS-NEW')""")
            db.execute("""INSERT INTO products(bld_no,series,created_at,updated_at)
                          VALUES ('SYNC-ALIAS-TEST','SYNC-ALIAS-OLD',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        with connect(self.web.DB_PATH) as db:
            db.execute("""INSERT INTO product_option_values(kind,value,label_en,label_zh)
                          VALUES ('brand','SYNC-ALIAS-NEW','SYNC-ALIAS-NEW','本机品牌')""")
        package = self.package("products")
        permissions = ("edit_catalog_prices", "edit_products")
        self.authorize(*permissions, "manage_product_options")
        html = self.preview(package)
        self.assertIn("本机缺少产品 SYNC-ALIAS-TEST 引用的品牌「SYNC-ALIAS-OLD」", html)
        self.assertRegex(html, 'value="product_options:all"[^>]*required')
        self.authorize(*permissions, deny=("manage_product_options",))
        denied = self.preview(package)
        self.assertIn("确认导入需要维护权限（维护基础选项）", denied)
        self.assertNotIn('name="preview_token"', denied)
        self.apply(html, status=403)
        self.authorize(*permissions, "manage_product_options")
        self.apply(html)
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM product_option_values WHERE value='SYNC-ALIAS-OLD'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM products WHERE bld_no='SYNC-ALIAS-TEST'").fetchone())
        self.apply(html, use_package="product_options:all")
        with connect(self.web.DB_PATH) as db:
            row = db.execute("SELECT enabled,merged_into FROM product_option_values WHERE value='SYNC-ALIAS-OLD'").fetchone()
            self.assertEqual(tuple(row), (0, "SYNC-ALIAS-NEW"))
            self.assertIsNotNone(db.execute("SELECT 1 FROM products WHERE bld_no='SYNC-ALIAS-TEST'").fetchone())

    def test_new_and_changed_customers_use_separate_permissions_and_identity_changes_are_rechecked(self):
        with connect(self.source) as db:
            self.customer(db, "Client One", "identity-one")
        self.authorize("view_customers", "add_customers")
        html = self.preview(self.package("customers"))
        self.authorize("view_customers", "edit_customers")
        self.apply(html, status=403)
        self.authorize("view_customers", "add_customers")
        self.apply(html)
        with connect(self.source) as db:
            db.execute("""UPDATE customers SET code='ABC', updated_at=datetime(updated_at,'+1 second')
                          WHERE sync_id='identity-one'""")
        package = self.package("customers", dated=True)
        self.authorize("view_customers", "edit_customers")
        self.assertIn("变更客户名称与编号", self.preview(package))
        self.authorize("view_customers", "edit_customers", "change_customer_identity")
        html = self.preview(package)
        self.authorize("view_customers", "edit_customers")
        self.apply(html, status=403)
        with connect(self.web.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT code FROM customers WHERE sync_id='identity-one'").fetchone()[0], "")
        self.authorize("view_customers", "edit_customers", "change_customer_identity")
        self.apply(html)
        with connect(self.web.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT code FROM customers WHERE sync_id='identity-one'").fetchone()[0], "ABC")

    def test_quote_add_and_edit_are_distinct_and_mixed_package_rolls_back_after_downgrade(self):
        with connect(self.source) as db:
            self.customer(db, "New Client", "new-client")
            self.quote(db, "New Client", "new-client-quote")
        package = self.package("customers", "quotes", dated=True)
        rights = ("view_customers", "add_customers", "view_customer_prices")
        self.authorize(*rights, "add_customer_prices", deny=("view_price_history",))
        html = self.preview(package)
        self.authorize(*rights, "edit_customer_prices")
        self.apply(html, status=403)
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT id FROM customers WHERE sync_id='new-client'").fetchone())
        self.authorize(*rights, "add_customer_prices")
        self.apply(html)
        with connect(self.source) as db:
            db.execute("UPDATE quote_records SET tax_price=99 WHERE sync_id='new-client-quote'")
        package = self.package("quotes")
        self.authorize("view_customer_prices", "edit_customer_prices")
        html = self.preview(package)
        self.authorize("view_customer_prices", "add_customer_prices")
        self.apply(html, use_package="quotes:new-client-quote", status=403)
        self.authorize("view_customer_prices", "edit_customer_prices")
        self.apply(html, use_package="quotes:new-client-quote")
        with connect(self.web.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT tax_price FROM quote_records WHERE sync_id='new-client-quote'").fetchone()[0], 99)

    def test_mapping_options_and_creating_a_missing_customer_use_customer_permissions(self):
        with connect(self.web.DB_PATH) as db:
            self.customer(db, "Private Option", "private-option")
        with connect(self.source) as db:
            self.quote(db, "Unmapped Client", "unmapped-quote")
        package = self.package("quotes")
        self.authorize("view_customer_prices", "add_customer_prices", "add_customers")
        html = self.preview(package)
        self.assertNotIn("Private Option", html)
        self.authorize("view_customer_prices", "add_customer_prices", "view_customers")
        self.apply(html, status=403, customer_mapping_name="Unmapped Client", customer_mapping_target="")
        html = self.preview(package)
        self.assertIn("Private Option", html)
        self.authorize("view_customer_prices", "add_customer_prices", "add_customers")
        self.apply(html, status=403, customer_mapping_name="Unmapped Client", customer_mapping_target="Private Option")
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT id FROM customers WHERE name='Unmapped Client'").fetchone())
            self.assertIsNone(db.execute("SELECT id FROM quote_records WHERE sync_id='unmapped-quote'").fetchone())

    def test_kept_quote_conflict_does_not_create_customer_or_repair_unrelated_history(self):
        with connect(self.web.DB_PATH) as db:
            self.customer(db, "Unrelated Local", "unrelated-client")
            self.quote(db, "Unrelated Local", "unchanged-legacy")
            self.quote(db, "Unrelated Local", "kept-quote")
        with connect(self.source) as db:
            self.quote(db, "Remote Name", "kept-quote", 45)
        self.authorize("view_customer_prices", "edit_customer_prices", "add_customers")
        self.apply(self.preview(self.package("quotes")), customer_mapping_name="Remote Name", customer_mapping_target="")
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT id FROM customers WHERE name='Remote Name'").fetchone())
            rows = db.execute("""SELECT customer_name, customer_id, version FROM quote_records
                                 WHERE sync_id IN ('unchanged-legacy', 'kept-quote')""").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("Unrelated Local", None, 1)] * 2)

    def test_date_package_deletion_needs_delete_right_even_after_preview(self):
        for path in (self.source, self.web.DB_PATH):
            with connect(path) as db:
                self.quote(db, "Delete Sample", "removed-quote")
        with connect(self.source) as db:
            db.execute("DELETE FROM quote_records WHERE sync_id='removed-quote'")
        self.authorize("view_customer_prices", "delete_customer_prices")
        data = self.package("quotes", dated=True)
        html = self.preview(data)
        self.assertIn('name="use_deletion" value="quotes:removed-quote"', html)
        self.authorize("view_customer_prices", "edit_customer_prices")
        self.assertNotIn('name="use_deletion" value="quotes:removed-quote"', self.preview(data))
        self.apply(html, status=403, use_deletion="quotes:removed-quote")
        with connect(self.web.DB_PATH) as db:
            self.assertIsNotNone(db.execute("SELECT id FROM quote_records WHERE sync_id='removed-quote'").fetchone())
        self.authorize("view_customer_prices", "delete_customer_prices")
        self.apply(html, use_deletion="quotes:removed-quote")
        with connect(self.web.DB_PATH) as db:
            self.assertIsNone(db.execute("SELECT id FROM quote_records WHERE sync_id='removed-quote'").fetchone())

    def test_unchanged_customer_does_not_rewrite_history_and_rename_only_cascades_to_its_quotes(self):
        with connect(self.source) as db:
            self.customer(db, "Old Name", "rename-one")
        self.authorize("view_customers", "add_customers")
        package = self.package("customers")
        self.apply(self.preview(package))
        with connect(self.web.DB_PATH) as db:
            self.customer(db, "Other", "other-name")
            self.quote(db, "Old Name", "rename-quote")
            self.quote(db, "Other", "other-quote")
        self.apply(self.preview(package))
        with connect(self.web.DB_PATH) as db:
            row = db.execute("SELECT customer_id, version FROM quote_records WHERE sync_id='rename-quote'").fetchone()
            self.assertEqual(tuple(row), (None, 1))
        with connect(self.source) as db:
            db.execute("""UPDATE customers SET name='New Name', updated_at=datetime(updated_at,'+1 second')
                          WHERE sync_id='rename-one'""")
        self.authorize("view_customers", "edit_customers", "change_customer_identity")
        self.apply(self.preview(self.package("customers")))
        with connect(self.web.DB_PATH) as db:
            cid = db.execute("SELECT id FROM customers WHERE sync_id='rename-one'").fetchone()[0]
            rows = db.execute("""SELECT customer_name, customer_id, version FROM quote_records
                                 WHERE sync_id IN ('rename-quote', 'other-quote') ORDER BY id""").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("New Name", cid, 2), ("Other", None, 1)])

    def test_read_only_unchanged_customer_allows_new_quote_and_unselected_conflict_needs_no_mapping(self):
        with connect(self.source) as db:
            self.customer(db, "Existing", "combo-existing")
        self.authorize("view_customers", "add_customers")
        self.apply(self.preview(self.package("customers")))
        with connect(self.web.DB_PATH) as db:
            self.quote(db, "Existing", "combo-conflict")
        with connect(self.source) as db:
            self.quote(db, "Unknown Optional", "combo-conflict", 70)
            self.quote(db, "Existing", "combo-added")
        data = self.package("customers", "quotes")
        self.authorize("view_customers", "view_customer_prices", "add_customer_prices", "edit_customer_prices")
        html = self.preview(data)
        self.assertNotIn('name="customer_mapping_target" required', html)
        self.assertIn("仅采用冲突报价时需处理", html)
        self.authorize("view_customers", "view_customer_prices", "add_customer_prices")
        html = self.preview(data)
        self.assertNotIn('name="customer_mapping_target"', html)
        self.apply(html)
        with connect(self.web.DB_PATH) as db:
            rows = db.execute("""SELECT customer_name, tax_price FROM quote_records
                                 WHERE sync_id IN ('combo-conflict', 'combo-added') ORDER BY id""").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("Existing", 10), ("Existing", 10)])
            self.assertIsNone(db.execute("SELECT id FROM customers WHERE name='Unknown Optional'").fetchone())

    def test_read_only_quote_conflict_does_not_block_customer_addition(self):
        with connect(self.web.DB_PATH) as db:
            self.quote(db, "Kept Name", "readonly-conflict")
        with connect(self.source) as db:
            self.customer(db, "Independent", "separate-client")
            self.quote(db, "Missing Remote", "readonly-conflict", 35)
        self.authorize("view_customers", "add_customers", "view_customer_prices")
        html = self.preview(self.package("customers", "quotes"))
        self.assertNotIn('name="customer_mapping_target"', html)
        self.assertNotIn('value="quotes:readonly-conflict"', html)
        self.apply(html)
        with connect(self.web.DB_PATH) as db:
            self.assertIsNotNone(db.execute("SELECT id FROM customers WHERE sync_id='separate-client'").fetchone())
            row = db.execute("SELECT customer_name, tax_price FROM quote_records WHERE sync_id='readonly-conflict'").fetchone()
            self.assertEqual(tuple(row), ("Kept Name", 10))

    def test_quote_can_map_to_local_customer_when_package_rename_is_not_selected(self):
        with connect(self.web.DB_PATH) as db:
            self.customer(db, "Local Identity", "same-sync-id")
            self.customer(db, "Unrelated Identity", "unrelated-identity")
        with connect(self.source) as db:
            self.customer(db, "Other Identity", "same-sync-id")
            db.execute("UPDATE customers SET updated_at='2000-01-01' WHERE sync_id='same-sync-id'")
            self.quote(db, "Other Identity", "for-conflicting-customer")
        package = self.package("customers", "quotes")
        rights = ("view_customers", "view_customer_prices", "add_customer_prices")
        self.authorize(*rights, "add_customers", deny=("change_customer_identity",))
        html = self.preview(package)
        self.assertIn('name="customer_mapping_target" required', html)
        self.assertNotIn("新建客户「Other Identity」", html)
        for extra in (("add_customers",), ()):
            self.authorize(*rights, "edit_customers", "change_customer_identity", *extra)
            html = self.preview(package)
            self.assertIn("保留本机名称时，请映射到原客户「Local Identity」", html)
            self.assertIn("映射到：Local Identity", html)
            self.assertNotIn("新建客户「Other Identity」", html)
            self.assertNotIn("映射到：Unrelated Identity", html)
            self.assertNotIn('name="customer_mapping_target" required', html)
        self.apply(html, customer_mapping_name="Other Identity", customer_mapping_target="Local Identity")
        with connect(self.web.DB_PATH) as db:
            row = db.execute("""SELECT c.name, q.customer_name FROM customers c
                                JOIN quote_records q ON c.id=q.customer_id
                                WHERE q.sync_id='for-conflicting-customer'""").fetchone()
            self.assertEqual(tuple(row), ("Local Identity", "Local Identity"))

    def test_homonym_mapping_is_explicit_and_rechecks_quote_permissions(self):
        with connect(self.web.DB_PATH) as db:
            self.customer(db, "Known Owner", "owner-one")
            self.customer(db, "Other Owner", "owner-two")
        with connect(self.source) as db:
            self.customer(db, "Other Owner", "owner-one")
            self.quote(db, "Other Owner", "for-homonym")
        package = self.package("customers", "quotes")
        rights = ("view_customers", "view_customer_prices", "add_customer_prices")
        self.authorize(*rights)
        html = self.preview(package)
        self.assertIn("同名客户的同步标识不同", html)
        self.assertIn('name="customer_mapping_target" required', html)
        self.assertIn("映射到：Known Owner", html)
        self.assertNotIn("映射到：Other Owner", html)
        mapping = dict(customer_mapping_name="Other Owner", customer_mapping_target="Known Owner")
        for denied in rights:
            self.authorize(*[right for right in rights if right != denied], deny=(denied,))
            self.apply(html, status=403, **mapping)
        self.authorize(*rights)
        self.apply(html, **mapping)
        with connect(self.web.DB_PATH) as db:
            row = db.execute("""SELECT c.sync_id, q.customer_name FROM quote_records q
                                JOIN customers c ON c.id=q.customer_id WHERE q.sync_id='for-homonym'""").fetchone()
            self.assertEqual(tuple(row), ("owner-one", "Known Owner"))
