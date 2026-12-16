"""Business package merges across independently edited databases."""
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.customers.service import CustomerService, customer_sync_id
from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.bom_store import update_bom
from app.modules.quotes.repository import SQLiteQuoteRepository


class SyncMergeIntegrityTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "sender.sqlite3"
        self.target = self.root / "receiver.sqlite3"
        self.sender = BusinessSyncRepository(self.source)
        self.receiver = BusinessSyncRepository(self.target)
        self.today = date.today().isoformat()

    def export(self, *datasets, dated=False):
        return self.sender.export(output_path=self.root / f"{uuid4()}.tar.gz", selected=datasets,
                                  actor="tester", date_range=(self.today, self.today) if dated else None)

    def apply(self, package, preview, selected=None, **options):
        return self.receiver.apply(package, backup_path=self.root / f"{uuid4()}.sqlite3",
                                   actor="tester", expected_token=preview["token"],
                                   selected_conflicts=selected or {}, **options)

    def test_case_only_bom_collision_cannot_replace_a_newer_assembled_part(self):
        with connect(self.source) as db:
            update_bom(db, dict(action="create", kind="冲压件", code="s", name="外来旧板", spec="5×200×200", pieces=1))
        with connect(self.target) as db:
            update_bom(db, dict(action="assembly_save", code="W", name="本机母件"))
            update_bom(db, dict(action="create", kind="冲压件", code="S", name="本机新板",
                                spec="2×100×100", pieces=1, parent="W", qty=2))
        package = self.export("materials")
        for removed in (False, True):
            with self.subTest(removed=removed):
                if removed:
                    with connect(self.target) as db:
                        update_bom(db, dict(action="remove", parent="W", code="S"))
                with self.assertRaisesRegex(ValueError, "大小写"):
                    self.receiver.preview(package)
                # Confirm the write path independently, even if the preview is bypassed.
                with patch("app.modules.business_sync._database_apply.state_token", return_value="same"):
                    with self.assertRaisesRegex(ValueError, "大小写"):
                        self.apply(package, {"token": "same"})
                with connect(self.target) as db:
                    if removed:
                        update_bom(db, dict(action="restore", parent="W", code="S"))
                    row, = MaterialBOM(db).production({"W": 100})["W"]
                    self.assertEqual((row["code"], row["blank_spec"], row["assembly_qty"]), ("S", "2×100×100", 2))

    def test_owner_change_cannot_reactivate_another_devices_customer(self):
        source = CustomerService(lambda: connect(self.source))
        target = CustomerService(lambda: connect(self.target))
        with patch("app.modules.customers.repository.now_text", return_value="2026-01-01 12:00:00"):
            a = source.create("客户甲", actor="qa")
            b = target.create("客户甲", actor="qb")
        with patch("app.modules.customers.repository.now_text", return_value="2026-01-02 12:00:00"):
            target.set_status(b.id, "inactive", actor="qb")
        with patch("app.modules.customers.repository.now_text", return_value="2026-01-03 12:00:00"):
            source.update_owner(a.id, "local-sales", actor="qa")
        for dated in (False, True):
            package = self.export("customers", dated=dated)
            preview = self.receiver.preview(package)
            conflict, = preview["summary"]["customers"]["conflicts"]
            self.assertEqual([f["label"] for f in conflict["fields"]], ["客户状态"])
            self.apply(package, preview)
            self.assertEqual(target.list()[0].status, "inactive")
        self.apply(package, preview, {"customers": {a.sync_id}})
        self.assertEqual((target.list()[0].status, target.list()[0].owner_username), ("active", ""))
        self.assertEqual(self.receiver.preview(package)["summary"]["customers"]["counts"]["unchanged"], 1)

    def test_same_quantity_restoration_still_supersedes_an_older_removal(self):
        with connect(self.source) as db:
            update_bom(db, dict(action="assembly_save", code="W", name="母件"))
            update_bom(db, dict(action="create", kind="冲压件", code="S", name="新板",
                                spec="2×100×100", pieces=1, parent="W", qty=2))
        initial = self.export("materials")
        self.apply(initial, self.receiver.preview(initial))
        with connect(self.source) as db:
            update_bom(db, dict(action="remove", parent="W", code="S"))
        removed = self.export("materials")
        with connect(self.source) as db:
            update_bom(db, dict(action="restore", parent="W", code="S"))
        restored = self.export("materials")
        self.apply(restored, self.receiver.preview(restored))
        self.assertEqual(self.receiver.preview(restored)["summary"]["bom_links"]["counts"]["unchanged"], 1)
        with self.assertRaisesRegex(ValueError, "移除后又有修改"):
            self.apply(removed, self.receiver.preview(removed))
        with connect(self.target) as db:
            self.assertEqual(MaterialBOM(db).production({"W": 100})["W"][0]["assembly_qty"], 2)

    def test_same_time_different_weight_requires_an_explicit_choice(self):
        for path, weight in ((self.source, 0.1), (self.target, 0.4)):
            with connect(path) as db:
                db.execute("""INSERT INTO tube_items(code,weight_kg,created_at,updated_at)
                              VALUES ('KE1001',?,'2026-01-01','2026-07-17 10:00:00')""", (weight,))
        package = self.export("tubes")
        preview = self.receiver.preview(package)
        conflict, = preview["summary"]["tubes"]["conflicts"]
        self.assertEqual(conflict["key"], "KE1001")
        self.apply(package, preview)
        with connect(self.target) as db:
            self.assertEqual(db.execute("SELECT weight_kg FROM tube_items").fetchone()[0], 0.4)
        self.apply(package, preview, {"tubes": {"KE1001"}})
        with connect(self.target) as db:
            self.assertEqual(db.execute("SELECT weight_kg FROM tube_items").fetchone()[0], 0.1)
            db.execute("UPDATE tube_items SET created_at='2025-12-30',updated_at='2026-12-31'")
        self.assertEqual(self.receiver.preview(package)["summary"]["tubes"]["counts"]["unchanged"], 1)

    @staticmethod
    def quote(db, owner, name, price=96):
        return db.execute("""INSERT INTO quote_records(sync_id,customer_id,customer_name,product_model,bld_no,
                             quote_no,tax_price,currency,quote_date,created_at,updated_at)
                             VALUES ('q1',?,?,'K1234','K1234','Q261111001',?,'CNY','2026-11-11',
                                     CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner, name, price)).lastrowid

    @staticmethod
    def drawing(db, owner, quote):
        db.execute("""INSERT INTO customer_products(id,customer_id,sync_id,bld_no,created_at,updated_at)
                      VALUES (1,?,'part','K1234',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner,))
        db.execute("""INSERT INTO customer_drawing_groups(id,customer_product_id,customer_id,sync_id,kind,
                      current_version,created_at,updated_at) VALUES (1,1,?,'group','customer',1,
                      CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner,))
        db.execute("""INSERT INTO customer_drawing_files(id,group_id,sync_id,version_no,original_name,
                      storage_path,content_type,created_at)
                      VALUES (1,1,'file',1,'a.pdf','a/a.pdf','application/pdf',CURRENT_TIMESTAMP)""")
        SQLiteQuoteRepository(db).link_drawing(quote, 1, actor="tester")

    def test_combined_package_kept_rename_cannot_split_one_customer(self):
        identity = customer_sync_id("远航")
        with connect(self.source) as db:
            owner = db.execute("""INSERT INTO customers(name,sync_id,updated_at)
                                VALUES ('东风',?,'2026-11-11')""", (identity,)).lastrowid
            self.quote(db, owner, "东风")
        with connect(self.target) as db:
            db.executemany("INSERT INTO customers(name,sync_id,updated_at) VALUES (?,?,?)",
                           [("远航", identity, "2026-11-12"), ("无关客户", "other", "2026-11-13")])
        package = self.export("customers", "quotes")
        preview = self.receiver.preview(package)
        for mapping in ({"东风": None}, {"东风": "无关客户"}, {}):
            with self.subTest(mapping=mapping), self.assertRaisesRegex(ValueError, "远航"):
                self.apply(package, preview, customer_mappings=mapping)
            with connect(self.target) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM customers").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM quote_records").fetchone()[0], 0)
        self.assertEqual(preview["disputed_customers"], {"东风": "远航"})
        self.assertIn("东风", preview["conditional_customer_mappings"])
        self.assertNotIn("东风", preview["required_customer_mappings"])
        self.apply(package, preview, customer_mappings={"东风": "远航"})
        with connect(self.target) as db:
            row, = db.execute("""SELECT q.customer_name, c.sync_id FROM quote_records q
                                 JOIN customers c ON c.id=q.customer_id""")
            self.assertEqual(tuple(row), ("远航", identity))
        again = self.receiver.preview(package)
        self.assertEqual(again["summary"]["quotes"]["counts"]["unchanged"], 1)
        self.assertEqual(again["unresolved_customers"], [])

    def test_combined_package_accepted_rename_needs_no_customer_mapping(self):
        with connect(self.source) as db:
            owner = db.execute("""INSERT INTO customers(name,sync_id,updated_at)
                                VALUES ('东风','same','2026-11-11')""").lastrowid
            self.quote(db, owner, "东风")
        with connect(self.target) as db:
            original = db.execute("""INSERT INTO customers(name,sync_id,updated_at)
                                    VALUES ('远航','same','2026-11-12')""").lastrowid
        package = self.export("customers", "quotes")
        preview = self.receiver.preview(package)
        result = self.apply(package, preview, {"customers": {"same"}}, customer_mappings={"东风": None})
        self.assertEqual(result["customers"]["updated"], 1)
        with connect(self.target) as db:
            row, = db.execute("SELECT customer_id,customer_name FROM quote_records")
            self.assertEqual(tuple(row), (original, "东风"))
            self.assertEqual(db.execute("SELECT count(*) FROM customers").fetchone()[0], 1)

    def test_kept_rename_and_unrelated_homonym_must_resolve_to_expected_identity(self):
        identity, other = customer_sync_id("远航"), customer_sync_id("东风")
        with connect(self.source) as db:
            owner = db.execute("""INSERT INTO customers(name,sync_id,updated_at)
                                VALUES ('东风',?,'2026-11-11 15:40:00')""", (identity,)).lastrowid
            self.quote(db, owner, "东风")
        with connect(self.target) as db:
            db.executemany("INSERT INTO customers(name,sync_id,updated_at) VALUES (?,?,?)",
                           [("远航", identity, "2026-11-12"), ("东风", other, "2026-11-13")])
        package = self.export("customers", "quotes")
        preview = self.receiver.preview(package)
        self.assertIn("东风", preview["required_customer_mappings"])
        with self.assertRaisesRegex(ValueError, "同名"):
            self.apply(package, preview)
        with self.assertRaisesRegex(ValueError, "同名"):
            self.apply(package, preview, customer_mappings={"东风": "东风"})
        with self.assertRaisesRegex(ValueError, "同名"):
            self.apply(package, preview, {"customers": {identity}})
        self.apply(package, preview, customer_mappings={"东风": "远航"})
        self.assertEqual(self.receiver.preview(package)["summary"]["quotes"]["counts"]["unchanged"], 1)
        with connect(self.target) as db:
            row, = db.execute("""SELECT q.customer_name,c.sync_id,q.tax_price FROM quote_records q
                                 JOIN customers c ON q.customer_id=c.id""")
            self.assertEqual(tuple(row), ("远航", identity, 96))
            db.execute("UPDATE quote_records SET tax_price=99")
            owner = db.execute("SELECT id FROM customers WHERE sync_id=?", (identity,)).fetchone()[0]
            self.drawing(db, owner, db.execute("SELECT id FROM quote_records").fetchone()[0])
        preview = self.receiver.preview(package)
        self.apply(package, preview)  # keeping a quote conflict needs no mapping
        self.apply(package, preview, {"quotes": {"q1"}}, customer_mappings={"东风": "远航"})
        with connect(self.target) as db:
            self.assertEqual(tuple(db.execute("""SELECT customer_name,tax_price,drawing_file_id FROM quote_records q
                                  JOIN quote_record_drawings d ON d.quote_record_id=q.id""").fetchone()), ("远航", 96, 1))

    def test_date_deletions_track_only_affected_links(self):
        for path in (self.source, self.target):
            with connect(path) as db:
                owner = db.execute("INSERT INTO customers(name,sync_id) VALUES ('客户','owner')").lastrowid
                quote = self.quote(db, owner, "客户")
                db.execute("""INSERT INTO products(bld_no,created_at,updated_at)
                              VALUES ('K1234',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        with connect(self.source) as db:
            db.execute("DELETE FROM quote_records")
            db.execute("DELETE FROM products")
        package = self.export("products", "quotes", dated=True)
        selected = {"products": {"K1234"}, "quotes": {"q1"}}
        options = dict(permitted_deletions=set(selected), selected_deletions=selected)
        preview = self.receiver.preview(package, permitted_deletions=set(selected))
        with connect(self.target) as db:
            db.execute("""INSERT INTO products(bld_no,created_at,updated_at)
                          VALUES ('OTHER',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
            db.execute("""INSERT INTO aliases(source_code,bld_no,active,created_at,updated_at)
                          VALUES ('X','OTHER',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        self.assertEqual(preview["token"], self.receiver.preview(package)["token"])
        with connect(self.target) as db:
            self.drawing(db, owner, quote)
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview, **options)
        preview = self.receiver.preview(package)
        with connect(self.target) as db:
            db.execute("""INSERT INTO aliases(source_code,bld_no,active,created_at,updated_at)
                          VALUES ('Y','K1234',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        current = self.receiver.preview(package, permitted_deletions=set(selected))
        self.assertEqual(preview["token"], current["token"])
        self.assertEqual([r["impact_count"] for r in current["deletions"]], [0, 1])
        self.apply(package, preview, **options)
        with connect(self.target) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM quote_record_drawings").fetchone()[0], 0)
            self.assertEqual([row[0] for row in db.execute("SELECT bld_no FROM aliases WHERE active=1 ORDER BY bld_no")],
                             ["K1234", "OTHER"])
