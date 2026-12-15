"""The synthetic first edition is independent of the privately prepared business batch."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from app.database import connect
from app.modules.costing import business_sync, intake
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import calculate_cost
from app.modules.costing.repository import SQLiteCostingUnitOfWork
from app.modules.costing.transfer_repository import LEDGER_VERSION
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from app.modules.costing.values import CostingConflict, CostingValidationError
from tests.costing_examples import check_sample
from tests.web_app_test_base import WebAppTestBase


class MigrationFixture:
    def prepare(self, path):
        self.path = path
        self.costs = CostingService(self.path)
        self.transfer = CostingTransferService(self.path)
        self.key, self.line = uuid4().hex, uuid4().hex
        self.body = dict(id=self.line, category="焊接组件", name="主板", mode="unit", quantity="1", unit_price="95")
        self.freight = dict(id=uuid4().hex, category="成品运费", name="送货", mode="freight", weight="2", unit_price="2.5")
        self.fixed = [dict(self.body, material_attribute="自制", product_code="ABC", review_note=""), self.freight]

    def install(self, *, clean=False, actual=None, auxiliary=None, check_weight=False, needs_credit=True, price=None):
        body = dict(self.body, material_attribute="外购", name="外购焊接总成")
        if not clean:
            body.update(category="", unit_price=price, review_note="金额来源不明")
        if check_weight:
            body.update(material_attribute="自制", mode="weight", weight="1", product_code="ABC")
        sheet = calculate_cost(dict(code="M-TEST", kind="arm", items=[body, self.freight],
                                    suggested_tax_price_override="150"), preview=True)
        date = "2025-01-01T00:00:00+00:00"
        sheet.update(id=self.key, version=1, source="migrated", created_at=date, updated_at=date,
                     created_by="qa", updated_by="qa")
        lines = [
            dict(id=self.line, original=body, codes=auxiliary or [], check_weight=check_weight),
            dict(id=self.freight["id"], original=self.freight, codes=[], check_weight=False),
        ]
        original = dict(id=self.key, code=sheet["code"], kind="arm", scrap_credit=actual,
                        theoretical_scrap="2" if needs_credit else None)
        sheet["migration"] = dict(pending=True, original=original, lines=lines, check_credit=True)
        sheet.update(status="draft", minimum_tax_price=None, suggested_tax_price=None,
                     net_cost=None, scrap_credit=None, scrap_complete=False)
        self.identity_path = self.path.with_name("trusted-migration.json")
        self.identity_data = {
            "version": 1, "baseline_seal": hashlib.sha256(intake.fingerprint(sheet)).hexdigest(),
            "reserved_id_digests": [hashlib.sha256(bytes.fromhex(self.key)).hexdigest()],
        }
        self.identity_path.write_text(json.dumps(self.identity_data), encoding="utf-8")
        self.identity_path.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {
            "BLD_COST_MIGRATION_MANIFEST": str(self.identity_path), "BLD_COST_MIGRATION_REQUIRED": "1",
        }))
        revision = dict(id=1, record_id=self.key, version=1, action="import", actor="qa",
                        created_at=date, before=None, after=sheet)
        self.raw = dict(format_version=LEDGER_VERSION, records=[sheet], revisions=[revision], references=None)
        self.raw["digest"] = snapshot_digest(self.raw)
        preview = self.transfer.preview(self.raw)
        self.assertEqual(self.costs.list()["total"], 0)
        self.transfer.apply(self.raw, actor="qa", expected_digest=preview["digest"])
        self.assertTrue(self.transfer.preview(self.raw)["already_imported"])
        return self.costs.get(self.key)


class IntakeWebTest(MigrationFixture, WebAppTestBase):
    def test_ordinary_save_can_add_remove_reorder_and_finish_without_confirmation(self):
        self.login()
        self.prepare(self.web.DB_PATH)
        self.install()
        path = "/costs/" + self.key
        html = self.client.get(path).get_data(as_text=True)
        for marker in ("确认并保存", "暂不确认", "迁入待核", "data-costing-approve", "data-costing-defer"):
            self.assertNotIn(marker, html)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

        def post(version, **data):
            return self.client.post(path, json=dict(version=version, **data),
                                    headers={"X-CSRF-Token": token, "Accept": "application/json"})

        for key in ("migration", "intake", "migration_review"):
            self.assertEqual(post(1, **{key: {"confirmed": True}}).status_code, 422)
        self.assertEqual(post(1, credit_required=False).status_code, 422)
        self.assertEqual(post(1, items=[dict(self.body, category="1234")]).status_code, 422)
        saved = post(1, remark="普通保存", items=[self.freight, dict(self.body, category="", unit_price=None),
                                             dict(name="新增", category="球头组件", amount="1")])
        record = saved.get_json()["record"]
        self.assertEqual((record["status"], record["net_cost"]), ("ready", "6"))
        self.assertIsNone(record["items"][1]["line_total"])
        self.assertEqual(record["items"][1]["review_note"], "金额来源不明")
        self.assertEqual(len(record["items"]), 3)
        self.assertEqual(post(1, items=self.fixed).status_code, 409)
        ready = post(2, items=self.fixed, scrap_credit_override="0").get_json()["record"]
        self.assertEqual(ready, self.costs.get(self.key))
        self.assertEqual((ready["minimum_tax_price"], manufacturing_cost(ready)), ("137.5", "95"))
        self.assertTrue(self.transfer.preview(self.transfer.export_snapshot())["already_imported"])


class IntakeTest(MigrationFixture, TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "test.sqlite3"
        connect(path).close()
        self.prepare(path)

    def save(self, version=1, **data):
        return self.costs.update(self.key, data, expected_version=version, actor="qa")

    def test_available_inputs_price_without_credit_or_approval(self):
        old = self.install()
        self.assertNotIn("migration", old)
        self.assertNotIn("intake", old)
        self.assertIsNone(old["scrap_credit"])
        self.assertIsNone(manufacturing_cost(old))
        draft = self.save(items=self.fixed)
        self.assertEqual((old["minimum_tax_price"], old["suggested_tax_price"]), ("6.88", "150"))
        self.assertIsNone(old["items"][0]["unit_price"])
        self.assertIsNone(old["items"][0]["line_total"])
        self.assertEqual(manufacturing_cost(draft), "95")
        copy, _ = self.costs.copy_draft(self.key, self.costs.category_catalog())
        self.assertTrue(copy["credit_required"])
        self.assertEqual(copy["minimum_tax_price"], "137.5")
        ready = self.save(2, scrap_credit_override="0")
        check_sample(self, "接入保留空值并按可计算行出价",
                     draft["minimum_tax_price"], draft["suggested_tax_price"], draft["suggested_tax_price_override"],
                     ready["net_cost"], ready["minimum_tax_price"], ready["suggested_tax_price"])
        self.assertEqual(self.costs.get(self.key), ready)
        self.assertEqual(self.save(3, scrap_credit_override="")["net_cost"], "100")
        self.assertTrue(self.transfer.preview(self.transfer.export_snapshot())["already_imported"])

    def test_replacing_unresolved_welding_with_purchased_unit_needs_no_deduction(self):
        self.install()
        unit = dict(self.body, material_attribute="外购", name="外购焊接总成", review_note="")
        ready = self.save(items=[unit, self.freight])
        self.assertNotIn("credit_required", ready)
        self.assertIsNone(ready["scrap_credit_override"])
        self.assertEqual(ready["minimum_tax_price"], "137.5")
        self.assertTrue(self.transfer.preview(self.transfer.export_snapshot())["already_imported"])

    def test_sealed_prior_credit_is_used_instead_of_auto_and_never_double_deducted(self):
        first = self.install(clean=True, actual="2")
        self.assertEqual((first["scrap_credit_override"], first["net_cost"], manufacturing_cost(first)),
                         ("2", "98", "93"))
        updated = self.save(remark="保留原价")
        self.assertEqual(updated["net_cost"], "98")
        self.assertNotIn("intake", self.transfer.export_snapshot()["records"][0])

    def test_purchased_complete_assembly_needs_no_scrap_includes_parts_and_labor_once(self):
        first = self.install(clean=True, needs_credit=False, auxiliary=["A"])
        self.assertEqual((first["status"], first["net_cost"], first["minimum_tax_price"]), ("ready", "100", "137.5"))
        self.assertIn("A", first["items"][0]["remark"])
        self.assertFalse(first["items"][0].get("product_code"))
        self.assertIsNone(first["items"][0]["weight_source"])
        updated = self.save(items=[dict(first["items"][0], quantity="2")])
        self.assertEqual((updated["net_cost"], manufacturing_cost(updated)), ("190", "190"))
        self.assertTrue(self.transfer.preview(self.transfer.export_snapshot())["already_imported"])

    def test_notes_do_not_override_manual_credit_or_create_a_weight_source(self):
        first = self.install(clean=True, actual="2", auxiliary=["A", "B"], check_weight=True)
        self.assertIn("A / B", first["items"][0]["review_note"])
        for row in (first, self.save(items=[dict(first["items"][0], review_note="")])):
            expected = ("98", "93", "134.75") if len(row["items"]) == 2 else ("93", "93", "127.88")
            self.assertEqual((row["net_cost"], manufacturing_cost(row), row["minimum_tax_price"]), expected)
            self.assertIsNone(row["items"][0]["weight_source"])
            self.assertTrue(row["items"][0]["scrap_issue"])

        with self.assertRaises(CostingValidationError):
            self.save(2, items=[dict(first["items"][0], review_note="", scrap_expected=False)])

    def test_an_old_live_record_never_silently_enters_the_new_editor_or_price_list(self):
        self.install(clean=True, actual="0")
        with SQLiteCostingUnitOfWork(self.path, write=True) as work:
            work.repository.update(self.raw["records"][0], expected_version=1)
            work.commit()
        for operation in (lambda: self.costs.get(self.key), lambda: self.save(remark="普通保存"),
                          self.costs.list, lambda: self.costs.list(summary_only=True)):
            with self.assertRaisesRegex(CostingConflict, "旧成本账本"):
                operation()

    def test_private_batch_cannot_carry_references_old_history_or_unrelated_fields(self):
        self.install()
        for change in ("reference", "missing_id", "changed", "version", "before"):
            package = deepcopy(self.raw)
            row = package["records"][0]
            if change == "reference":
                package["references"] = {"rates": []}
            elif change == "missing_id":
                row.pop("id")
            elif change == "version":
                package["revisions"][0]["version"] = 2
            elif change == "before":
                package["revisions"][0]["before"] = {}
            else:
                row["migration"]["original"]["scrap_credit"] = "0"
            if change != "missing_id":
                package["digest"] = snapshot_digest(package)
            with self.subTest(change=change), self.assertRaises(CostingValidationError):
                self.transfer.preview(package)
        with self.assertRaises(CostingValidationError):
            business_sync.validate_costing(self.raw)

    def test_first_input_and_recalculation_protected_on_replay_and_sync(self):
        self.install()
        self.save(items=self.fixed, scrap_credit_override="0")
        package = self.transfer.export_snapshot()
        for key in ("original", "price", "id", "flag", "review", "approved"):
            invalid = deepcopy(package)
            first, last = invalid["revisions"]
            for record in [first["after"], last["before"]]:
                if key == "original":
                    record["intake"]["header"]["migration"]["original"]["remark"] = "已替换"
                if key == "price":
                    record["minimum_tax_price"] = "12"
                if key == "id":
                    record["items"][0]["product_code"] = "DEF"
            for record in [last["after"], invalid["records"][0]]:
                if key == "flag":
                    record.pop("credit_required", None)
                if key == "review":
                    record["migration_review"] = {"confirmed": True}
                if key == "approved":
                    record["approved_cost"] = None
            invalid["digest"] = snapshot_digest(invalid)
            with self.subTest(key=key):
                with self.assertRaises(CostingValidationError):
                    self.transfer.preview(invalid)
                with closing(connect(self.path)) as connection, self.assertRaises(CostingValidationError):
                    connection.execute("BEGIN")
                    business_sync.apply_costing(connection, invalid, set())
        self.assertEqual(self.transfer.export_snapshot()["digest"], package["digest"])

    def test_rename_cannot_break_future_exports(self):
        self.install()
        self.save(items=self.fixed, scrap_credit_override="0")
        self.costs.create(dict(code="K001", items=[]), actor="qa")
        with self.assertRaises(CostingConflict):
            self.save(2, code="K001")
        with self.assertRaises(CostingValidationError):
            self.save(2, code="ß" * 121)
        self.assertEqual(len(self.transfer.export_snapshot()["records"]), 2)

    def test_trusted_manifest_required_and_not_taken_from_package(self):
        self.install()
        snapshot = self.transfer.export_snapshot()
        with patch.dict(os.environ, {"BLD_COST_MIGRATION_MANIFEST": "", "BLD_COST_MIGRATION_REQUIRED": ""}):
            with self.assertRaisesRegex(CostingValidationError, "尚未配置"):
                self.transfer.preview(snapshot)
        with patch.dict(os.environ, {"BLD_COST_MIGRATION_MANIFEST": "", "BLD_COST_MIGRATION_REQUIRED": "1"}):
            with self.assertRaisesRegex(CostingValidationError, "缺失或无效"):
                self.transfer.preview(snapshot)
        self.identity_path.chmod(0o644)
        with self.assertRaisesRegex(CostingValidationError, "缺失或无效"):
            self.transfer.preview(snapshot)
        self.identity_path.chmod(0o600)
        self.identity_path.write_text(json.dumps({**self.identity_data, "baseline_seal": "0" * 64}), encoding="utf-8")
        with self.assertRaisesRegex(CostingValidationError, "批次不完整"):
            self.transfer.preview(snapshot)

    def test_ordinary_package_works_in_unconfigured_installation(self):
        with patch.dict(os.environ, {"BLD_COST_MIGRATION_MANIFEST": "", "BLD_COST_MIGRATION_REQUIRED": ""}):
            self.costs.create(dict(code="NORMAL-QA", items=[]), actor="qa")
            snapshot = self.transfer.export_snapshot()
            self.assertEqual(self.transfer.preview(snapshot)["records"], 1)

    def test_same_id_cannot_reappear_as_an_ordinary_first_revision_in_an_empty_workspace(self):
        self.install()
        package = self.transfer.export_snapshot()
        self.assertEqual(self.transfer.preview(package)["incomplete_count"], 0)
        other = self.path.with_name("empty.sqlite3")
        connect(other).close()
        first = package["revisions"][0]
        plain = calculate_cost(dict(code="M-TEST", items=self.fixed, scrap_credit_override="0"))
        for key in ("id", "version", "created_by", "updated_by", "created_at", "updated_at"):
            plain[key] = first["after"][key]
        first["after"] = package["records"][0] = plain
        for source in ("normalized", "manual", "api", "copy"):
            plain["source"] = source
            first["action"] = "import" if source == "normalized" else "create"
            package["digest"] = snapshot_digest(package)
            with self.subTest(source=source):
                with self.assertRaisesRegex(CostingValidationError, "编号与来源"):
                    CostingTransferService(other).preview(package)
                with closing(connect(other)) as connection, self.assertRaisesRegex(CostingValidationError, "编号与来源"):
                    business_sync.preview_costing(connection, package)
