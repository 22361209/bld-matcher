"""Exercise the actual main migrations with disposable, synthetic ledgers."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.database import connect
from app.modules.costing.cutover_store import check_layout, protected_state, replace_rows
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.transfer_repository import CostingTransferRepository
from app.modules.costing.values import CostingConflict, CostingValidationError
from app.platform.audit_store import log_event
from scripts.prepare_costing_baseline import build_baseline


def _sample(code):
    sheet = {"code": code, "kind": "arm", "name": "样件", "expected_net": "3", "expected_manufacturing": "3",
             "items": [{"category": "焊接组件", "name": "样件", "amount": "3"}]}
    return build_baseline(dict(batch="test", actor="test", date="2026-12-01T08:00:00+08:00", sheets=[sheet]))


class CutoverStoreTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.sqlite3"
        with connect(self.path) as db:
            db.execute("INSERT INTO products(bld_no,created_at,updated_at) VALUES ('test','now','now')")
            log_event(db, "test", "test", "before")
            check_layout(db)
            self.original = protected_state(db)
        self.old = _sample("TEST-A")
        self.new = _sample("TEST-B")
        with CostingTransferRepository(self.path, write=True) as repo:
            repo.restore(self.old)
            repo.commit()

    def test_whitelist_and_caller_owns_commit(self):
        with CostingTransferRepository(self.path, write=True) as repo:
            replace_rows(repo, self.new)
            self.assertTrue(repo.connection.in_transaction)
            self.assertEqual(list(repo.read_content()["records"]), self.new["records"])
            self.assertEqual(protected_state(repo.connection), self.original)
            log_event(repo.connection, "test", "test", "after")
            self.assertEqual(protected_state(repo.connection), self.original)
            repo.commit()
        with CostingTransferRepository(self.path) as reader:
            self.assertEqual(list(reader.read_content()["revisions"]), self.new["revisions"])
            self.assertEqual(reader.connection.execute("SELECT target_key FROM audit_logs ORDER BY id").fetchall(),
                             [("before",), ("after",)])
            with self.assertRaises(CostingValidationError):
                replace_rows(reader, self.old)

    def test_attempted_unrelated_writes_and_early_commit_roll_back(self):
        for sql in ("UPDATE products SET bld_no='changed'", "DELETE FROM audit_logs", "COMMIT"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                with CostingTransferRepository(self.path, write=True) as repo:
                    restore = repo.restore

                    def unexpected_write(snapshot):
                        restore(snapshot)
                        repo.connection.execute(sql)

                    with patch.object(repo, "restore", unexpected_write):
                        replace_rows(repo, self.new)
            with CostingTransferRepository(self.path) as reader:
                self.assertEqual(reader.read_content()["records"], self.old["records"])
                self.assertEqual(reader.read_content()["revisions"], self.old["revisions"])
                self.assertEqual(protected_state(reader.connection), self.original)
                self.assertEqual(reader.connection.execute("SELECT count(*) FROM audit_logs").fetchone()[0], 1)

    def test_failed_revision_insert_or_failed_final_check_restores_original(self):
        with self.assertRaises(CostingConflict), CostingTransferRepository(self.path, write=True) as repo:
            invalid = dict(self.new["revisions"][0], record_id="missing")
            replace_rows(repo, {**self.new, "revisions": [invalid]})
        with connect(self.path) as db:
            db.execute("CREATE TABLE legacy (product INTEGER REFERENCES products(id))")
            db.execute("INSERT INTO legacy VALUES (-1)")
        with self.assertRaisesRegex(CostingValidationError, "外键引用"):
            with CostingTransferRepository(self.path, write=True) as repo:
                replace_rows(repo, self.new)
        with CostingTransferRepository(self.path) as repo:
            self.assertEqual(repo.read_content()["records"], self.old["records"])
            self.assertEqual(repo.read_content()["revisions"], self.old["revisions"])

    def test_backup_and_authenticated_source_match_until_a_protected_row_changes(self):
        path = self.path.with_name("backup.sqlite3")
        with connect(self.path) as source, closing(sqlite3.connect(path)) as backup:
            source.backup(backup)
            log_event(source, "login", "user", "test")
        with CostingTransferRepository(path) as backup, CostingTransferRepository(self.path, write=True) as live:
            check_layout(backup.connection)
            protected = protected_state(backup.connection)
            self.assertEqual(protected_state(live.connection), protected)
            for sql in (
                "UPDATE products SET bld_no='other'",
                "INSERT INTO archive_costing_reference_data_064 VALUES ('workbook','{}')",
                "INSERT INTO costing_line_categories VALUES ('test','test','test','[]',1,1)",
            ):
                with self.subTest(table=sql.split()[1]):
                    live.connection.execute("SAVEPOINT test")
                    live.connection.execute(sql)
                    self.assertNotEqual(protected_state(live.connection), protected)
                    live.connection.execute("ROLLBACK TO test")
                    live.connection.execute("RELEASE test")
                    self.assertEqual(protected_state(live.connection), protected)

    def test_rejects_non_main_and_unexpected_dependencies(self):
        trial = self.path.with_name("trial.sqlite3")
        initialize_costing_database(trial)
        with closing(sqlite3.connect(trial)) as db, self.assertRaises(CostingValidationError):
            check_layout(db)
        for sql in (
            "DROP TABLE audit_logs",
            "DELETE FROM schema_migrations WHERE id='065_costing_structured_ledger'",
            "INSERT INTO costing_reference_data VALUES ('workbook','{}')",
            "CREATE TABLE extra (id REFERENCES costing_records(id) ON DELETE CASCADE)",
            "CREATE TRIGGER surprise AFTER DELETE ON costing_revisions BEGIN DELETE FROM products; END",
            "CREATE TRIGGER audit_side_effect AFTER INSERT ON audit_logs BEGIN DELETE FROM products; END",
            "CREATE TEMP TABLE costing_records (id TEXT)",
        ):
            with self.subTest(sql=sql), CostingTransferRepository(self.path, write=True) as repo:
                repo.connection.execute(sql)
                with self.assertRaises(CostingValidationError):
                    replace_rows(repo, self.new)

    def test_audit_actor_appended_by_first_migration(self):
        with CostingTransferRepository(self.path, write=True) as repo:
            db = repo.connection
            db.execute("ALTER TABLE audit_logs DROP COLUMN actor")
            db.execute("ALTER TABLE audit_logs ADD COLUMN actor TEXT DEFAULT ''")
            check_layout(db)
            replace_rows(repo, self.new)
            log_event(db, "test", "test", "after", actor="owner")
            self.assertEqual(db.execute("SELECT actor FROM audit_logs WHERE target_key='after'").fetchone(), ("owner",))

    def test_protected_state_tracks_all_tables_and_is_order_independent(self):
        with connect(self.path) as db:
            db.execute("CREATE TABLE additional (x)")
            values = [(None,), ("a",), (b"a",), (1,), (1.0,), (1,)]
            db.executemany("INSERT INTO additional VALUES (?)", values)
            initial = protected_state(db)
            self.assertNotEqual(initial, self.original)
            db.execute("DELETE FROM additional")
            db.executemany("INSERT INTO additional VALUES (?)", reversed(values))
            self.assertEqual(protected_state(db), initial)
            db.execute("DELETE FROM additional WHERE rowid=1")
            self.assertNotEqual(protected_state(db), initial)
            db.execute("DROP TABLE additional")
            self.assertEqual(protected_state(db), self.original)
            db.execute("UPDATE costing_source_identity SET id='different'")
            self.assertNotEqual(protected_state(db), self.original)
