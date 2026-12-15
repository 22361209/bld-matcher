"""Upgrade active v8 totals once, retaining the original ledger as auditable history."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from app.migrations import MIGRATIONS, run_migrations
from app.modules.costing.business_sync import apply_costing, export_costing
from app.modules.costing.component_usage import component_origin
from app.modules.costing.ledger_history import replay_snapshot
from app.modules.costing.repository import SQLiteCostingRepository
from app.modules.costing.schema import install_current_schema
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.costing.trial_app import create_trial_app, initialize_trial
from app.modules.costing.trial_support import CONFIG_NAME, DATABASE_NAME
from app.modules.costing.values import CostingValidationError
from tools import costing_trial as launcher


def old_sheet(connection, code, approved, **inputs):
    date = "2026-12-10T08:00:00+08:00"
    items = inputs.pop("items", [
        {"category": "焊接组件", "name": "本体", "amount": "95"},
        {"category": "成品运费", "name": "运费", "amount": "5"},
    ])
    record = replay_snapshot(dict(
        id=uuid4().hex, version=1, created_at=date, updated_at=date, created_by="原作者", updated_by="原作者",
        source="manual", code=code, approved_cost=approved, items=[dict(row, id=uuid4().hex) for row in items], **inputs,
    ))
    repo = SQLiteCostingRepository(connection)
    repo.insert(record)
    repo.add_revision(None, record, actor="原作者", action="create")
    return record


class CostingDetailMigrationTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "main.sqlite3"
        self.service = CostingService(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("CREATE TABLE schema_migrations (id TEXT PRIMARY KEY)")
        self.db.executemany("INSERT INTO schema_migrations VALUES (?)", [(key,) for key, _ in MIGRATIONS if key < "066"])
        install_current_schema(self.db)
        self.db.commit()

    def test_active_override_is_removed_and_original_revision_is_not_rewritten(self):
        with self.db:
            old = old_sheet(self.db, "M1", "80", suggested_tax_price_override="155")
            zero = old_sheet(self.db, "ZERO", "0", scrap_credit_override="2")
            draft = old_sheet(self.db, "DRAFT", "80", items=[], suggested_tax_price_override="123")
            plain = old_sheet(self.db, "PLAIN", None)
        original = self.db.execute("SELECT * FROM costing_revisions ORDER BY id").fetchall()
        self.assertEqual(old["minimum_tax_price"], "110")
        run_migrations(self.db)
        run_migrations(self.db)
        self.assertEqual(self.db.execute("SELECT * FROM costing_revisions WHERE version=1 ORDER BY id").fetchall(), original)
        saved = self.service.get(old["id"])
        self.assertNotIn("approved_cost", saved)
        self.assertEqual((saved["version"], saved["net_cost"], saved["minimum_tax_price"], saved["suggested_tax_price"]),
                         (2, "100", "137.5", "155"))
        migrated, archived = self.service.revisions(old["id"])
        self.assertEqual((archived["after"], migrated["before"], migrated["after"]), (old, old, saved))
        self.assertEqual(self.service.get(plain["id"]), {k: v for k, v in plain.items() if k != "approved_cost"})
        unchanged, = self.service.revisions(plain["id"])
        self.assertEqual(unchanged["after"], plain)
        saved_zero = self.service.get(zero["id"])
        self.assertEqual((saved_zero["version"], saved_zero["status"], saved_zero["net_cost"]), (2, "ready", "98"))
        saved_draft = self.service.get(draft["id"])
        self.assertEqual((saved_draft["net_cost"], saved_draft["minimum_tax_price"], saved_draft["suggested_tax_price"]),
                         (None, None, "123"))
        self.assertEqual([row["code"] for row in self.service.list(status="draft", summary_only=True)["records"]], ["DRAFT"])
        edited = self.service.update(old["id"], {"remark": "调整备注"}, expected_version=2, actor="维护")
        self.assertEqual((edited["version"], edited["net_cost"]), (3, "100"))
        self.assertEqual(self.service.revisions(old["id"])[-1]["after"], old)
        self.assertEqual(len(CostingTransferService(self.path).export_snapshot()["revisions"]), 8)

    def test_freight_only_current_and_historical_prices_stay_separate_after_transfer(self):
        freight = [{"category": "成品运费", "name": "运费", "amount": "5"}]
        with self.db:
            approved = old_sheet(self.db, "LEGACY", "80", items=freight)
            ordinary = old_sheet(self.db, "OLD", None, items=freight)
        self.assertEqual((approved["minimum_tax_price"], ordinary["minimum_tax_price"]), ("110", "6.88"))
        run_migrations(self.db)
        transfer = CostingTransferService(self.path)
        snapshot = transfer.export_snapshot()
        target = self.root / "target.sqlite3"
        with closing(sqlite3.connect(target)) as db:
            install_current_schema(db)
            db.commit()
        receiving = CostingTransferService(target)
        for row in receiving.preview(snapshot)["totals"]:
            self.assertEqual(row["minimum_tax_price"], "6.88")
        receiving.apply(snapshot, actor="验收", expected_digest=snapshot["digest"])
        self.assertEqual(receiving.export_snapshot(), snapshot)
        for service in (self.service, CostingService(target)):
            self.assertEqual(service.list(status="ready")["total"], 2)
            self.assertEqual(service.list(status="draft", page_size=1)["total"], 0)
            self.assertEqual(service.list(column_filters={"minimum_price": ["6.88"]})["total"], 2)
            self.assertEqual(service.filter_options(status="ready")["minimum_price"][0]["count"], 2)
            for raw in (approved, ordinary):
                self.assertEqual(service.revisions(raw["id"])[-1]["after"], raw)
                for row in (service.get(raw["id"]), service.list(q=raw["code"], summary_only=True)["records"][0]):
                    self.assertEqual((row["status"], row["minimum_tax_price"], row["suggested_tax_price"]),
                                     ("ready", "6.88", "6.88"))

    def test_matching_devices_keep_component_proof_and_exact_price_without_a_live_price_catalog(self):
        with self.db:
            child = old_sheet(self.db, "BALL", "2", kind="ball", items=[
                {"category": "球头组件", "name": "球头", "amount": "80"}])
            origin = component_origin("ball", child["id"])
            parent = old_sheet(self.db, "ARM", "12", items=[
                {"category": "焊接组件", "name": "组件", "mode": "unit", "quantity": "1", "unit_price": "80",
                 "product_code": child["code"], "cost_source": {"kind": "component", "id": child["id"],
                    "code": child["code"], "origin": origin, "supplier_id": ""},
                 "source_info": {"component_price": {"version": 1}, "component_use": {
                     "origin": origin, "category": "焊接组件", "group": "焊接组件"}}},
                {"category": "外包装", "name": "纸箱", "mode": "package", "unit_price": "8",
                 "units_per_box": "11", "strap_rate": "0"},
            ])
        with closing(sqlite3.connect(self.root / "other.sqlite3")) as other:
            other.row_factory = sqlite3.Row
            self.db.backup(other)
            run_migrations(self.db)
            run_migrations(other)
            with other:
                other.execute("BEGIN IMMEDIATE")
                counts = apply_costing(other, export_costing(self.db), set())
            self.assertEqual((counts["unchanged"], counts["conflict"]), (2, 0))
        after = self.service.get(parent["id"])
        self.assertEqual(after["items"], parent["items"])
        self.assertEqual((after["net_cost_fraction"], after["minimum_tax_price"]), ("888/11", "111"))

    def test_mismatch_with_last_revision_rolls_back_the_entire_migration(self):
        with self.db:
            old_sheet(self.db, "OK", "20")
            bad = old_sheet(self.db, "BAD", "80")
            self.db.execute("UPDATE costing_revisions SET after_json=json_set(after_json,'$.remark','changed') "
                            "WHERE record_id=?", (bad["id"],))
        before = list(self.db.iterdump())
        with self.assertRaisesRegex(CostingValidationError, "快照不一致"):
            run_migrations(self.db)
        self.assertEqual(list(self.db.iterdump()), before)

    def test_trial_server_only_checks_and_explicit_initialization_upgrades_once(self):
        trial = self.root / "trial"
        initialize_trial(trial, "test-only-password")
        settings = (trial / CONFIG_NAME).read_bytes()
        with closing(sqlite3.connect(trial / DATABASE_NAME)) as db, db:
            old = old_sheet(db, "TRIAL", "80")
        before = (trial / DATABASE_NAME).read_bytes()
        with self.assertRaisesRegex(ValueError, "init"):
            create_trial_app(trial)
        with patch.object(launcher, "_check_port"), patch.object(launcher.subprocess, "Popen") as spawn:
            for command in (["start"], ["start", "--read-only"], ["init", "--read-only"]):
                with self.subTest(command=command), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(launcher.main([*command, "--data-dir", str(trial)]), 1)
                    self.assertIn("init", errors.getvalue())
                    self.assertEqual((trial / DATABASE_NAME).read_bytes(), before)
            spawn.assert_not_called()
        with redirect_stdout(io.StringIO()):
            for _ in range(2):
                self.assertEqual(launcher.main(["init", "--data-dir", str(trial)]), 0)
        self.assertEqual((trial / CONFIG_NAME).read_bytes(), settings)
        current = create_trial_app(trial).extensions["costing_service"].get(old["id"])
        self.assertEqual((current["version"], current["minimum_tax_price"]), (2, "137.5"))
