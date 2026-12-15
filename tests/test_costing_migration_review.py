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
from app.modules.costing import business_sync, migration_review
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import calculate_cost
from app.modules.costing.repository import SQLiteCostingUnitOfWork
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
        self.proof = dict(basis="按原始单据逐行核对", rows={self.line: "按图纸核对编码"}, net="100", scrap_credit="0")
        self.fixed = [dict(self.body, product_code="ABC"), self.freight]

    def install(self, *, missing=False, check_weight=False):
        body = dict(self.body, category="", review_note="核对编码", unit_price=None if missing else "95")
        sheet = calculate_cost(dict(code="M-TEST", kind="arm", items=[body, self.freight],
                                   suggested_tax_price_override="150"), preview=True)
        date = "2025-01-01T00:00:00+00:00"
        sheet.update(id=self.key, version=1, source="migrated", created_at=date, updated_at=date,
                     created_by="qa", updated_by="qa")
        lines = [
            dict(id=self.line, original=body, issues=["类别和编码不清"], codes=["ABC", "DEF"],
                 check_weight=check_weight, missing=["unit_price"] if missing else []),
            dict(id=self.freight["id"], original=self.freight, issues=[], codes=[], check_weight=False, missing=[]),
        ]
        migration_review.attach(sheet, dict(pending=True, original=dict(id=self.key, code="M-TEST", kind="arm"),
                                            lines=lines, check_credit=True, issues=["抵减额待核"]))
        self.identity_path = self.path.with_name("trusted-migration.json")
        self.identity_data = {
            "version": 1, "baseline_seal": hashlib.sha256(migration_review.fingerprint(sheet)).hexdigest(),
            "reserved_id_digests": [hashlib.sha256(bytes.fromhex(self.key)).hexdigest()],
        }
        self.identity_path.write_text(json.dumps(self.identity_data), encoding="utf-8")
        self.identity_path.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {
            "BLD_COST_MIGRATION_MANIFEST": str(self.identity_path), "BLD_COST_MIGRATION_REQUIRED": "1",
        }))
        with SQLiteCostingUnitOfWork(self.path, write=True) as work:
            work.repository.insert(sheet)
            work.repository.add_revision(None, sheet, actor="qa", action="import")
            work.commit()
        return self.costs.get(self.key)


class MigrationReviewWebTest(MigrationFixture, WebAppTestBase):
    def test_confirmation_action_on_detail_and_ordinary_save_keeps_hold(self):
        self.login()
        self.prepare(self.web.DB_PATH)
        self.install()
        path = "/costs/" + self.key
        html = self.client.get(path).get_data(as_text=True)
        for marker in ('type="button" class="linear-button subtle" data-costing-defer', "确认并保存",
                       "data-costing-approve", "data-costing-review-credit", "查看原始明细"):
            self.assertIn(marker, html)
        for marker in ("data-review-basis", "data-review-net", "data-review-scrap", "data-review-line"):
            self.assertNotIn(marker, html)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

        def submit(**fields):
            return self.client.post(path, json=fields, headers={"X-CSRF-Token": token, "Accept": "application/json"})

        confirm = {"confirmed": True}
        self.assertEqual(submit(version=1, items=self.fixed, migration_review=confirm).status_code, 422)
        response = submit(version=1, items=self.fixed, scrap_credit_override="0")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(migration_review.is_pending(self.costs.get(self.key)))
        response = submit(version=2, migration_review=confirm)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["record"]["minimum_tax_price"], "137.5")
        html = self.client.get(path).get_data(as_text=True)
        self.assertIn("查看迁入时的原始明细", html)
        self.assertIn("第 3 版由 007 确认", html)
        self.assertNotIn("data-costing-approve", html)
        self.assertEqual(submit(version=3, migration_review=confirm).status_code, 422)


class MigrationReviewTest(MigrationFixture, TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "test.sqlite3"
        connect(path).close()
        self.prepare(path)

    def save(self, version=1, **data):
        return self.costs.update(self.key, data, expected_version=version, actor="qa")

    def test_explicit_confirmation_records_recalculation_and_replays_after_later_edits(self):
        original = self.install()
        self.assertIsNone(original["net_cost"])
        self.assertIsNone(original["scrap_credit"])
        self.assertIsNone(self.transfer.export_snapshot()["records"][0]["minimum_tax_price"])
        preview = self.costs.preview(dict(items=self.fixed, scrap_credit_override="0"), previous=original)
        draft = self.save(items=self.fixed, scrap_credit_override="0")
        for record in [preview, draft, self.costs.get(self.key)]:
            self.assertEqual(record["migration"], original["migration"])
            self.assertEqual(record["status"], "draft")
            self.assertIsNone(manufacturing_cost(record))
            self.assertIsNone(record["minimum_tax_price"])
            self.assertIsNone(record["suggested_tax_price"])
        with self.assertRaises(CostingConflict):
            self.save(migration_review={"confirmed": True})
        for request in (True, False, {}, {"confirmed": 1}, {"confirmed": False}, {"confirmed": "true"},
                        {"confirmed": True, "net": "100"}, {"confirmed": True, "rows": []}, self.proof):
            with self.subTest(request=request), self.assertRaises(CostingValidationError):
                self.save(2, migration_review=request)
        self.assertEqual(self.costs.get(self.key), draft)
        released = self.save(2, migration_review={"confirmed": True})
        check_sample(self, "迁入待核保留输入且核准后按明细出价", draft["minimum_tax_price"], draft["suggested_tax_price"],
                     draft["suggested_tax_price_override"], released["net_cost"], released["minimum_tax_price"],
                     released["suggested_tax_price"])
        self.assertEqual(manufacturing_cost(released), "95")
        self.assertNotIn("migration", released)
        proof = released["migration_review"]
        self.assertIs(proof["confirmed"], True)
        self.assertEqual(proof["rows"], [self.line])
        self.assertEqual((proof["net"], proof["scrap_credit"]), ("100", "0"))
        self.assertRegex(proof["inputs"], "^[0-9a-f]{64}$")
        self.assertNotIn("basis", proof)
        edited = self.save(3, remark="正常维护")
        self.assertNotIn("migration_review", edited)
        package = self.transfer.export_snapshot()
        other = self.path.with_name("other.sqlite3")
        connect(other).close()
        new = CostingTransferService(other)
        new.apply(package, actor="qa", expected_digest=package["digest"])
        self.assertTrue(new.preview(package)["already_imported"])
        self.assertEqual(CostingService(other).get(self.key), edited)
        self.assertEqual(new.export_snapshot()["revisions"][2]["after"]["migration_review"], proof)

    def test_ordinary_edit_or_copy_cannot_remove_hold(self):
        held = self.install()
        for request in (dict(migration={}), dict(code="NEW"), dict(kind="ball"), dict(suggested_tax_price_override=""),
                        dict(items=self.fixed[1:]), dict(items=self.fixed[::-1]), dict(migration_review=True),
                        dict(items=self.fixed, migration_review={"confirmed": True}),
                        dict(items=[self.body, self.freight], scrap_credit_override="0", migration_review={"confirmed": True})):
            with self.subTest(keys=list(request)), self.assertRaises((CostingValidationError, CostingConflict)):
                self.save(**request)
        with self.assertRaises(CostingConflict):
            self.costs.copy_draft(self.key, self.costs.category_catalog())
        with self.assertRaises(CostingValidationError):
            self.costs.preview(dict(migration_review={"confirmed": True}), previous=held)
        with self.assertRaises(CostingValidationError):
            self.costs.create(dict(code="NEW", items=[], migration_review={"confirmed": True}), actor="qa")
        self.assertEqual(self.costs.get(self.key), held)
        self.assertTrue(migration_review.is_pending(self.save(remark="普通备注")))

    def test_estimate_does_not_replace_missing_original_inputs(self):
        original = self.install(missing=True)
        self.assertIsNone(original["items"][0]["line_total"])
        estimate = dict(self.fixed[0], mode="estimate", amount="95")
        with self.assertRaisesRegex(CostingValidationError, "原计价方式"):
            self.save(items=[estimate, self.freight], scrap_credit_override="0", migration_review={"confirmed": True})
        approved = self.save(items=self.fixed, scrap_credit_override="0", migration_review={"confirmed": True})
        self.assertEqual(approved["status"], "ready")

    def test_weight_issue_cannot_be_waived_by_manual_credit(self):
        self.install(check_weight=True)
        with self.assertRaisesRegex(CostingValidationError, "重新取重"):
            self.save(items=self.fixed, scrap_credit_override="0", migration_review={"confirmed": True})

    def test_review_checks_exact_net_including_digits_beyond_input_precision(self):
        self.install()
        items = [dict(self.fixed[0], unit_price="0.000000000000000001", quantity="0.1"), self.freight]
        approved = self.save(items=items, scrap_credit_override="0", migration_review={"confirmed": True})
        self.assertEqual(approved["net_cost"], "5.0000000000000000001")
        proof = self.transfer.export_snapshot()["records"][0]["migration_review"]
        self.assertEqual(proof["net"], approved["net_cost"])

    def test_confirmation_keeps_fraction_without_user_transcription(self):
        self.install()
        box = dict(id=self.freight["id"], name="外箱", category="外包装", mode="package",
                   unit_price="1", units_per_box="3", strap_rate="0")
        self.save(items=[self.fixed[0], box], scrap_credit_override="0", migration_review={"confirmed": True})
        proof = self.transfer.export_snapshot()["records"][0]["migration_review"]
        self.assertEqual(proof["net"], "286/3")

    def test_archived_written_approval_is_replay_only_and_still_checked(self):
        self.install()
        self.save(items=self.fixed, scrap_credit_override="0", migration_review={"confirmed": True})
        package = self.transfer.export_snapshot()
        other = self.path.with_name("archived.sqlite3")
        connect(other).close()
        target = CostingTransferService(other)
        for change in (dict(rows={}), dict(net="80"), dict(scrap_credit="1"), dict(basis=""), {}):
            for record in (package["records"][0], package["revisions"][-1]["after"]):
                record["migration_review"] = {**self.proof, **change}
            package["digest"] = snapshot_digest(package)
            if change:
                with self.subTest(change=change), self.assertRaises(CostingValidationError):
                    target.preview(package)
        target.apply(package, actor="qa", expected_digest=package["digest"])
        CostingService(other).update(self.key, {"remark": "后续编辑"}, expected_version=2, actor="qa")
        self.assertEqual(target.export_snapshot()["revisions"][1]["after"]["migration_review"], self.proof)

    def test_two_original_codes_require_an_explicit_business_code(self):
        self.install()
        items = [dict(self.body, spec="ABC"), self.freight]
        with self.assertRaisesRegex(CostingValidationError, "两个原编码"):
            self.save(items=items, scrap_credit_override="0", migration_review={"confirmed": True})

    def test_post_review_rename_cannot_break_future_exports(self):
        self.install()
        self.save(items=self.fixed, scrap_credit_override="0", migration_review={"confirmed": True})
        self.costs.create(dict(code="K001", items=[]), actor="qa")
        with self.assertRaises(CostingConflict):
            self.save(2, code="K001")
        with self.assertRaises(CostingValidationError):
            self.save(2, code="ß" * 121)
        self.assertEqual(len(self.transfer.export_snapshot()["records"]), 2)

    def test_resealed_first_revision_and_forged_release_rejected_before_sync(self):
        self.install()
        self.save(items=self.fixed, scrap_credit_override="0", migration_review={"confirmed": True})
        package = self.transfer.export_snapshot()
        for key in ("original", "net", "rows", "inputs", "bare", "integer", "same_price", "missing", "approved_cost"):
            invalid = deepcopy(package)
            first, last = invalid["revisions"]
            for record in [first["after"], last["before"]]:
                if key == "original":
                    record["migration"]["original"]["remark"] = "已替换"
            for record in [last["after"], invalid["records"][0]]:
                if key in {"net", "rows"}:
                    record["migration_review"][key] = "80" if key == "net" else {}
                if key == "inputs":
                    record["migration_review"]["inputs"] = "0" * 64
                if key == "bare":
                    record["migration_review"] = {"confirmed": True}
                if key == "integer":
                    record["migration_review"]["confirmed"] = 1
                if key == "same_price":
                    record["items"][0]["product_code"] = "DEF"
                if key == "missing":
                    record.pop("migration_review", None)
                if key == "approved_cost":
                    record["approved_cost"] = None
            invalid["digest"] = snapshot_digest(invalid)
            with self.subTest(key=key):
                with self.assertRaises(CostingValidationError):
                    self.transfer.preview(invalid)
                with closing(connect(self.path)) as connection, self.assertRaises(CostingValidationError):
                    connection.execute("BEGIN")
                    business_sync.apply_costing(connection, invalid, set())
        self.assertEqual(self.transfer.export_snapshot()["digest"], package["digest"])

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
        self.assertEqual(self.transfer.preview(package)["migration_pending"], 1)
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
