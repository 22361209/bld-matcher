from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from app import migrations
from app.migrations import MIGRATIONS, run_migrations
from app.modules.costing.domain import CostingNotFound
from app.modules.costing.parts_service import PartsService
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.schema import COSTING_TABLES, install_schema
from app.modules.costing.service import CostingService
from app.platform.permissions import LEGACY_ROLE_PERMISSIONS, effective_permissions, permission_groups
from app.security import landing_page_options, permission_landing_url


class CostingMigrationTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "historical-main.sqlite3"

    def tearDown(self):
        self.temporary.cleanup()

    def historical_main(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE schema_migrations (id TEXT PRIMARY KEY, applied_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE products (id INTEGER PRIMARY KEY, code TEXT, price TEXT);
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT, role TEXT);
            CREATE TABLE role_permissions (role_key TEXT, permission_key TEXT, PRIMARY KEY(role_key, permission_key));
            CREATE TABLE material_items (id INTEGER PRIMARY KEY, code TEXT);
            CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, action TEXT, actor TEXT);
            INSERT INTO products VALUES (42, 'KEEP-PRODUCT', '31.25');
            INSERT INTO users VALUES (7, 'keep-user', 'synthetic-hash', 'editor');
            INSERT INTO role_permissions VALUES ('editor', 'edit_products');
            INSERT INTO material_items VALUES (1, 'P-8057');
            INSERT INTO audit_logs VALUES (9, 'existing event', 'keep-user');
        """)
        connection.executemany("INSERT INTO schema_migrations(id) VALUES (?)", [
            (identifier,) for identifier, _migration in MIGRATIONS if identifier < "044_costing"
        ])
        connection.commit()
        return connection

    @staticmethod
    def prior_contents(connection):
        original_columns = {"products": "id, code, price", "users": "id, username, password_hash, role",
                            "role_permissions": "*", "audit_logs": "*"}
        return {table: [tuple(row) for row in connection.execute(f"SELECT {columns} FROM {table}")]
                for table, columns in original_columns.items()}

    def test_main_upgrade_is_additive_idempotent_and_usable_by_cost_service(self):
        connection = self.historical_main()
        try:
            before = self.prior_contents(connection)
            run_migrations(connection)
            run_migrations(connection)
            self.assertEqual(connection.execute("SELECT session_version FROM users WHERE id=7").fetchone()[0], 0)
            self.assertEqual(self.prior_contents(connection), before)
            self.assertEqual(dict(connection.execute("SELECT * FROM material_items").fetchone()),
                             {"id": 1, "code": "P-8057", "net_weight": None, "material_grade": "SPHC"})
            names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue(set(COSTING_TABLES).issubset(names))
            self.assertNotIn("costing_schema", names)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM schema_migrations WHERE id='044_costing'",
            ).fetchone()[0], 1)
            service = CostingService(self.path)
            record = service.create({"code": "KEEP-PRODUCT", "kind": "arm", "items": [
                {"category": "焊接组件", "name": "材料", "amount": "100"},
            ]}, actor="keep-user")
            self.assertEqual(service.get(record["id"])["minimum_tax_price"], "137.5")
            self.assertEqual(service.revisions(record["id"])[0]["actor"], "keep-user")
            self.assertEqual(self.prior_contents(connection), before)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            connection.close()

    def test_schema_install_respects_callers_rollback(self):
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            install_schema(connection)
            self.assertTrue(connection.in_transaction)
            connection.rollback()
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        finally:
            connection.close()

    def legacy_ledger(self, *, trial=False):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        dict(MIGRATIONS)["044_costing"](db)
        if trial:
            db.execute("CREATE TABLE costing_schema(version INTEGER PRIMARY KEY CHECK(version=1))")
            db.execute("INSERT INTO costing_schema VALUES(1)")
        else:
            db.execute("CREATE TABLE schema_migrations(id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO schema_migrations VALUES (?)", [(k,) for k, _ in MIGRATIONS if k < "063"])
        db.execute("""INSERT INTO costing_records VALUES
            ('a','OLD','arm','历史','甲','乙','ready',2,'2020','2021','{"category": "旧分类", "amount": "2.0000"}')""")
        db.execute("""INSERT INTO costing_revisions VALUES
            (9,'a',1,'create','甲','2020',NULL,'{"amount": "1.0"}'),
            (17,'a',2,'edit','乙','2021','{"amount": "1.0"}','{"category": "旧分类", "amount": "2.0000"}')""")
        db.execute("INSERT INTO costing_reference_data VALUES ('workbook', '{}')")
        db.commit()
        return db

    @staticmethod
    def migrate_until(db, last):
        steps = tuple(step for step in MIGRATIONS if step[0][:3] <= last)
        with patch.object(migrations, "MIGRATIONS", steps):
            run_migrations(db)

    def test_063_preserves_ledger_indexes_and_foreign_keys_and_allows_bushing(self):
        db = self.legacy_ledger()
        tables = ("costing_records", "costing_revisions", "costing_reference_data")
        before = {name: db.execute(f"SELECT * FROM {name} ORDER BY 1").fetchall() for name in tables}
        self.migrate_until(db, "063")
        for table in tables:
            self.assertEqual(db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall(), before[table])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM costing_line_categories").fetchone()[0], 0)
        self.assertEqual(db.execute("PRAGMA foreign_key_list(costing_revisions)").fetchone()["table"], "costing_records")
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertIn("costing_records_status", {r["name"] for r in db.execute("PRAGMA index_list(costing_records)")})
        for sql in ("UPDATE costing_records SET kind='unsupported'", "DELETE FROM costing_records",
                    "INSERT INTO costing_line_categories VALUES('x','测试','成品总装','[]',2,1)",
                    "INSERT INTO costing_line_categories VALUES('x','测试','成品总装','[]',1,0)"):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql)
        db.rollback()
        db.execute("UPDATE costing_records SET kind='bushing'")
        db.execute("INSERT INTO costing_revisions(record_id, version, action, actor, created_at, after_json) "
                   "VALUES ('a',3,'edit','乙','2022','{}')")
        self.assertGreater(db.execute("SELECT MAX(id) FROM costing_revisions").fetchone()[0], 17)
        db.commit()
        changes = db.total_changes
        self.migrate_until(db, "063")
        self.assertEqual(db.total_changes, changes)

    def test_064_preserves_ledger_and_does_not_seed_prices_or_change_instance_identity(self):
        db = self.legacy_ledger()
        dict(MIGRATIONS)["063_costing_line_categories_and_bushing"](db)
        db.execute("INSERT INTO schema_migrations VALUES ('063_costing_line_categories_and_bushing')")
        db.commit()
        before = list(db.iterdump())
        db.set_authorizer(lambda action, name, *rest: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_CREATE_TABLE and name == "costing_source_identity" else sqlite3.SQLITE_OK)
        with self.assertRaises(sqlite3.DatabaseError):
            run_migrations(db)
        db.set_authorizer(None)
        self.assertEqual(list(db.iterdump()), before)
        self.migrate_until(db, "064")
        after = set(db.iterdump())
        self.assertTrue(set(before) <= after)
        for name in ("tube_item_costs", "costing_grade_rates"):
            self.assertEqual(db.execute(f"SELECT count(*) FROM {name}").fetchone()[0], 0)
        identity, = db.execute("SELECT id FROM costing_source_identity").fetchall()
        self.assertRegex(identity[0], r"^[0-9a-f]{32}$")
        self.migrate_until(db, "064")
        self.assertEqual(set(db.iterdump()), after)

    def test_065_archives_ledger_verbatim_without_mixing_same_code_or_touching_related_data(self):
        db = self.legacy_ledger()
        self.migrate_until(db, "064")
        db.execute("INSERT INTO costing_line_categories VALUES (?, '定制', '衬套组件', '[]', 1, 2)", ("b" * 32,))
        db.execute("INSERT INTO costing_grade_rates VALUES (3, 'SPHC', '3.7000', '采购', '2025')")
        db.execute("INSERT INTO tube_items(id,code,created_at,updated_at) VALUES (7,'KG-01','2025','2025')")
        db.execute("INSERT INTO tube_item_costs VALUES (7, '外购', '1.02', NULL, NULL, 2, '2025', '采购')")
        db.commit()
        tables = ("costing_records", "costing_revisions", "costing_reference_data")
        retained = ("costing_line_categories", "costing_source_identity", "costing_grade_rates", "tube_items", "tube_item_costs")

        def rows(table):
            return [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")]

        before = {name: rows(name) for name in (*tables, *retained)}
        run_migrations(db)
        for name in tables:
            self.assertEqual(rows(name), [])
        for prefix, suffix in (("archive_", "_064"), ("", "")):
            parent = db.execute(f"PRAGMA foreign_key_list({prefix}costing_revisions{suffix})").fetchone()
            self.assertEqual(parent["table"], f"{prefix}costing_records{suffix}")
        self.assertIn("costing_records_status", {r["name"] for r in db.execute("PRAGMA index_list(costing_records)")})
        costs = CostingService(self.path)
        self.assertEqual(costs.list()["total"], 0)
        for read in (costs.get, costs.revisions):
            with self.assertRaises(CostingNotFound):
                read("a")
        new = costs.create({"kind": "bushing", "code": "OLD", "items": [
            {"name": "内套", "category": "衬套组件", "amount": "8"},
        ]}, actor="tester")
        self.assertEqual(costs.list(kind="bushing")["records"], [new])
        self.assertEqual(costs.filter_options(kind="bushing")["kind"], [{"value": "bushing", "label": "衬套", "count": 1}])
        self.assertEqual([r["actor"] for r in costs.revisions(new["id"])], ["tester"])
        self.assertEqual(db.execute("SELECT ledger_format FROM costing_records").fetchone()[0], 8)
        for sql in ("UPDATE costing_records SET ledger_format=7", "DELETE FROM costing_records",
                    "DELETE FROM archive_costing_records_064"):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql)
        db.rollback()
        changes = db.total_changes
        run_migrations(db)
        self.assertEqual(db.total_changes, changes)
        for name in retained:
            self.assertEqual(rows(name), before[name], name)
        for name in tables:
            self.assertEqual(rows(f"archive_{name}_064"), before[name], name)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_065_interrupted_after_archive_rolls_back_renames_index_and_version(self):
        db = self.legacy_ledger()
        self.migrate_until(db, "064")
        original = list(db.iterdump())
        db.set_authorizer(lambda action, name, *rest: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_CREATE_TABLE and name == "costing_revisions" else sqlite3.SQLITE_OK)
        with self.assertRaises(sqlite3.DatabaseError):
            run_migrations(db)
        db.set_authorizer(None)
        self.assertEqual(list(db.iterdump()), original)
        run_migrations(db)
        self.assertEqual(db.execute("SELECT count(*) FROM archive_costing_revisions_064").fetchone()[0], 2)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_063_interrupted_rebuild_rolls_back_both_tables_and_version(self):
        db = self.legacy_ledger()
        original = list(db.iterdump())
        db.set_authorizer(lambda action, name, *rest: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_DROP_TABLE and name == "costing_records_062" else sqlite3.SQLITE_OK)
        with self.assertRaises(sqlite3.DatabaseError):
            run_migrations(db)
        db.set_authorizer(None)
        self.assertEqual(list(db.iterdump()), original)
        run_migrations(db)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_trial_rejects_legacy_data_without_mutating_history_or_creating_an_archive(self):
        db = self.legacy_ledger(trial=True)
        original = list(db.iterdump())
        with self.assertRaisesRegex(ValueError, "备份"):
            initialize_costing_database(self.path)
        self.assertEqual(list(db.iterdump()), original)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_part_library_upgrade_keeps_existing_cost_snapshots_and_starts_empty(self):
        db = self.legacy_ledger()
        db.execute("DELETE FROM schema_migrations WHERE id >= '059_costing_parts'")
        db.commit()
        before = db.execute("SELECT * FROM costing_records").fetchall()
        revisions = db.execute("SELECT * FROM costing_revisions ORDER BY id").fetchall()
        run_migrations(db)
        run_migrations(db)
        self.assertEqual(db.execute("SELECT * FROM archive_costing_records_064").fetchall(), before)
        self.assertEqual(db.execute("SELECT * FROM archive_costing_revisions_064 ORDER BY id").fetchall(), revisions)
        for table in ("costing_parts", "costing_part_prices", "costing_part_suppliers"):
            self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_upgrade_from_059_backfills_categories_and_supplier_links_once_without_repricing(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE schema_migrations(id TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO schema_migrations VALUES (?)",
                       [(key,) for key, _ in MIGRATIONS if key < "060_costing_part_categories"])
        dict(MIGRATIONS)["059_costing_parts"](db)
        db.execute("""
            INSERT INTO costing_parts(id,code,name,spec,material,finish,weight_g,supplier,version)
            VALUES (1,'001','六角螺栓','M8×25','8.8级','镀白锌','12.5000','甲厂',4),
                   (2,'002','防尘罩','','','','','',2),
                   (3,'003','试制样件','','','','','',7)
        """)
        db.execute("""
            INSERT INTO costing_part_prices(part_id,supplier,unit_price,weight_g,effective_date,created_at,actor)
            VALUES (1,'甲厂','0.2000','12.0000','2025-01-01','2025-01-01 09:00:00','采购'),
                   (1,'甲厂','0.2500','12.5000','2025-05-01','2025-05-01 09:00:00','采购'),
                   (1,'乙厂','0.2300','12.5000','2025-05-02','2025-05-02 09:00:00','采购'),
                   (1,'甲 厂','0.9000','12.5000','2025-05-03','2025-05-03 09:00:00','采购')
        """)
        db.commit()
        original_prices = """
            SELECT id, part_id, supplier, unit_price, weight_g, effective_date, created_at, actor
            FROM costing_part_prices ORDER BY id
        """
        prices = db.execute(original_prices).fetchall()
        run_migrations(db)
        changes = db.total_changes
        run_migrations(db)
        self.assertEqual(db.total_changes, changes)
        categories = dict(db.execute("SELECT name, normalized FROM costing_part_categories"))
        self.assertTrue({"紧固件", "橡胶件", "球销", "球壳", "塑料件"}.issubset(categories))
        self.assertTrue(all(categories.values()))
        rows = db.execute("SELECT code, category, version FROM costing_parts ORDER BY id")
        self.assertEqual([tuple(row) for row in rows], [("001", "紧固件", 5), ("002", "橡胶件", 3), ("003", None, 7)])
        self.assertEqual(db.execute(original_prices).fetchall(), prices)
        suppliers = dict(db.execute("SELECT name, id FROM costing_part_suppliers"))
        self.assertEqual(set(suppliers), {"甲厂", "甲 厂", "乙厂"})
        self.assertEqual(len(set(suppliers.values())), 3)
        linked = db.execute("SELECT supplier_id FROM costing_parts ORDER BY id")
        self.assertEqual([row[0] for row in linked], [suppliers["甲厂"], None, None])
        history = db.execute("SELECT supplier_id FROM costing_part_prices ORDER BY id")
        self.assertEqual([row[0] for row in history], [suppliers[row["supplier"]] for row in prices])
        # Equal normalized names may represent separate historical sources.
        # Preserve each quote series and the original preferred price.
        part = PartsService(self.path).detail(1)
        self.assertEqual((part["supplier"], part["unit_price"]), ("甲厂", "0.2500"))
        self.assertEqual([row["current"] for row in part["prices"]], [True, True, True, False])
        self.assertEqual([row["quoted_supplier"] for row in part["prices"]], ["甲 厂", "乙厂", "甲厂", "甲厂"])
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_directory_maintenance_upgrade_from_061_keeps_custom_categories_and_supplier_ids(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE schema_migrations(id TEXT PRIMARY KEY)")
        for key, migration in MIGRATIONS:
            if key >= "062_costing_part_directory_maintenance":
                break
            if key >= "059_costing_parts":
                migration(db)
            db.execute("INSERT INTO schema_migrations VALUES (?)", (key,))
        db.execute("INSERT INTO costing_part_categories(name,normalized) VALUES ('特制件','特制')")
        db.execute("""
            INSERT INTO costing_part_suppliers(id,name,normalized,contact,phone,email,version)
            VALUES (17,'专用五金厂','专用五金厂','陈工','0576-12345678','c@example.com',7)
        """)
        db.execute("""
            INSERT INTO costing_parts(id,code,name,spec,material,finish,weight_g,supplier,version,category,supplier_id)
            VALUES (11,'C001','球座','','','','12.5000','专用五金厂',4,'特制件',17)
        """)
        db.execute("""
            INSERT INTO costing_part_prices(part_id,supplier,unit_price,weight_g,effective_date,created_at,actor,supplier_id)
            VALUES (11,'专用五金厂','0.2500','12.5000','2025-03-01','2025-03-02 12:00:00','采购',17)
        """)
        db.commit()
        run_migrations(db)
        changes = db.total_changes
        run_migrations(db)
        self.assertEqual(db.total_changes, changes)
        service = PartsService(self.path)
        result = service.listing("", "code", "1", {}, options=False)
        category, = [entry for entry in result["category_records"] if entry["name"] == "特制件"]
        self.assertIsInstance(category["id"], int)
        self.assertEqual((category["version"], category["part_count"]), (1, 1))
        supplier, = service.suppliers()
        self.assertEqual((supplier["id"], supplier["name"], supplier["contact"], supplier["phone"], supplier["email"]),
                         (17, "专用五金厂", "陈工", "0576-12345678", "c@example.com"))
        self.assertEqual((supplier["version"], supplier["part_count"], supplier["price_count"]), (7, 1, 1))
        part = service.detail(11)
        self.assertEqual((part["category"], part["supplier_id"], part["unit_price"]), ("特制件", 17, "0.2500"))
        self.assertEqual(part["prices"][0]["quoted_supplier"], "专用五金厂")
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_grade_migration_classifies_all_parts_without_touching_other_data_and_enforces_future_writes(self):
        connection = self.historical_main()
        self.addCleanup(connection.close)
        for name in ("model", "active", "material_grade", "net_weight", "sync_id", "updated_at"):
            connection.execute(f"ALTER TABLE material_items ADD COLUMN {name} TEXT")
        rows = [
            (2, "440-A", "MODEL", "1", None), (3, "A-440-B", "MODEL", "0", "SPHC"),
            (4, "A440", "MODEL", "1", "SAPH440"), (5, "A４４０", "MODEL440", "0", "SAPH440"),
            (6, None, "MODEL440", "1", ""), (7, "", "MODEL", "0", None),
        ]
        connection.executemany("INSERT INTO material_items(id, code, model, active, material_grade) VALUES(?,?,?,?,?)", rows)
        connection.execute("UPDATE material_items SET net_weight='0.15', updated_at='2024-05-03', sync_id='part-' || id")
        connection.commit()
        def material_details():
            return [tuple(row) for row in connection.execute(
                "SELECT id, code, model, active, net_weight, updated_at, sync_id FROM material_items ORDER BY id")]

        other_tables = self.prior_contents(connection)
        details = material_details()
        run_migrations(connection)
        self.assertEqual(self.prior_contents(connection), other_tables)
        self.assertEqual(material_details(), details)
        self.assertEqual([row[0] for row in connection.execute("SELECT material_grade FROM material_items ORDER BY id")],
                         ["SPHC", "SAPH440", "SAPH440", "SAPH440", "SPHC", "SPHC", "SPHC"])
        changes = connection.total_changes
        dict(MIGRATIONS)["049_derive_stamping_material_grades"](connection)
        self.assertEqual(connection.total_changes, changes)

        connection.execute("PRAGMA recursive_triggers=ON")
        connection.execute("INSERT INTO material_items(id, code, material_grade) VALUES(8, 'P-440', 'SPHC')")
        self.assertEqual(connection.execute("SELECT material_grade FROM material_items WHERE id=8").fetchone()[0], "SAPH440")
        connection.execute("UPDATE material_items SET code='NORMAL' WHERE id=8")
        connection.execute("UPDATE material_items SET material_grade='SAPH440' WHERE id=8")
        self.assertEqual(connection.execute("SELECT material_grade FROM material_items WHERE id=8").fetchone()[0], "SPHC")

    def test_trial_initializer_still_rejects_main_database_without_mutation(self):
        connection = self.historical_main()
        try:
            run_migrations(connection)
            before = list(connection.iterdump())
            with self.assertRaisesRegex(ValueError, "必须独立"):
                initialize_costing_database(self.path)
            self.assertEqual(list(connection.iterdump()), before)
        finally:
            connection.close()

    def test_trial_initializer_remains_idempotent_and_keeps_version_marker(self):
        initialize_costing_database(self.path)
        service = CostingService(self.path)
        record = service.create({"code": "TRIAL", "kind": "ball", "items": []}, actor="trial")
        with sqlite3.connect(self.path) as connection:
            connection.execute("INSERT INTO costing_line_categories VALUES(?, '定制', '衬套组件', '[]', 1, 2)", ("a" * 32,))
        initialize_costing_database(self.path)
        self.assertEqual(service.get(record["id"]), record)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT version FROM costing_schema").fetchall(), [(8,)])
            self.assertEqual(connection.execute("SELECT ledger_format FROM costing_records").fetchall(), [(8,)])
            self.assertEqual(connection.execute("SELECT version FROM costing_line_categories").fetchall(), [(2,)])

    def test_cost_permissions_are_explicit_for_non_admin_and_support_cost_only_landing(self):
        levels = ("view_costs", "view_cost_list_full", "view_cost_details", "manage_costs")
        independent = ("manage_cost_parts", "manage_cost_suppliers", "manage_tube_costs")
        self.assertEqual(tuple(item.key for item in dict(permission_groups())["成本核算"]), levels + independent)
        for key in independent:
            grants = {*levels[:3], key}
            self.assertEqual(effective_permissions("custom", grants), grants)
            self.assertNotIn(key, effective_permissions("custom", grants, {"view_cost_details": "deny"}))
        keys = set(levels)
        self.assertTrue(keys.issubset(effective_permissions("admin", set())))
        for role in ("editor", "user", "viewer"):
            self.assertFalse(keys & effective_permissions(role, LEGACY_ROLE_PERMISSIONS[role]))
        self.assertEqual(effective_permissions("cost-viewer", {"view_costs"}), frozenset({"view_costs"}))
        for index, permission in enumerate(levels):
            expected = set(levels[:index])
            with self.subTest(permission=permission):
                self.assertEqual(effective_permissions("custom", keys - {permission}), expected)
                self.assertEqual(effective_permissions("custom", keys, {permission: "deny"}), expected)
                self.assertEqual(effective_permissions("custom", keys - {permission}, {permission: "allow"}), keys)
        app = Flask(__name__)
        app.add_url_rule("/costs", endpoint="costing.index", view_func=lambda: "costs")
        with app.test_request_context("/"):
            self.assertEqual(landing_page_options({"view_costs"}), [
                {"key": "costs", "label": "成本核算", "endpoint": "costing.index"},
            ])
            self.assertEqual(permission_landing_url({"view_costs"}), "/costs")


if __name__ == "__main__":
    unittest.main()
