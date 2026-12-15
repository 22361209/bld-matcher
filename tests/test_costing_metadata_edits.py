from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from app.modules.costing.domain import CostingConflict, CostingValidationError, calculate_cost
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest


class CostingMetadataEditsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source, destination = (Path(temporary.name) / name for name in ("trial.sqlite3", "formal.sqlite3"))
        for path in (source, destination):
            initialize_costing_database(path)
        CostingService(source).create({"code": "HISTORY", "items": [
            {"name": "", "category": "焊接组件", "amount": "2", "product_code": "A", "spec": "Φ27",
             "material_attribute": "外购", "review_note": "核对规格"},
            {"name": "费用", "category": "焊接组件", "amount": "4"},
        ]}, actor="核算员")
        package = CostingTransferService(source).export_snapshot()
        self.before = package["records"][0]
        self.transfer = CostingTransferService(destination)
        self.transfer.apply(package, expected_digest=package["digest"], actor="交接")
        self.service = CostingService(destination)

    def test_import_cannot_restore_an_inconsistent_total_even_with_a_valid_digest(self):
        package = self.transfer.export_snapshot()
        for record in (package["records"][0], package["revisions"][0]["after"]):
            record["items"][0]["line_total"] = "17"
            record.update(calculated_cost="21", known_subtotal="21", effective_cost="21", net_cost="21")
        package["digest"] = snapshot_digest(package)
        with self.assertRaises(CostingValidationError):
            self.transfer.preview(package)
        self.assertEqual(self.service.get(self.before["id"]), self.before)

    def test_metadata_save_preserves_original_amounts_and_audit_snapshot(self):
        before = self.before
        first, second = deepcopy(before["items"])
        for key in ("product_code", "material_attribute", "spec"):
            del first[key]  # An edit to the name must preserve untouched material fields.
        first.update(name="新名称", review_note="", supplier="供方", amount="2.000", line_total="999",
                     issues=["客户端伪造提示"], source_info={"row": 999})
        changes = {"items": [first, second], "remark": "仅更新资料", "net_cost": "999", "status": "draft",
                   "issues": ["客户端伪造提示"], "suggested_tax_price_override": ""}
        saved = self.service.update(before["id"], changes, expected_version=1, actor="编辑员")
        self.assertEqual(saved, self.service.get(before["id"]))
        audit = self.service.revisions(before["id"])[0]
        self.assertEqual(audit["before"], before)
        self.assertEqual(before["minimum_tax_price"], "8.25")
        self.assertEqual(audit["after"], {
            **before, "remark": "仅更新资料", "version": 2, "updated_by": "编辑员", "updated_at": saved["updated_at"],
            "items": [{**before["items"][0], "name": "新名称", "review_note": "", "supplier": "供方", "issues": []}, second],
            "issues": [], "status": "ready", "minimum_tax_price": "8.25", "suggested_tax_price": "8.25",
        })
        self.assertEqual(self.transfer.export_snapshot()["records"], [audit["after"]])

    def test_actual_inputs_product_code_and_row_structure_recalculate(self):
        before = self.before
        first, second = before["items"]
        for changes, expected in [
            ({"items": [{**first, "amount": "3"}, second]}, "7"),
            ({"items": [{**first, "product_code": ""}, second]}, "6"),
            ({"items": [{**first, "mode": "adjustment"}, second]}, "6"),
            ({"items": [{**first, "id": ""}, second]}, "6"),
            ({"items": [second, first]}, "6"),
            ({"items": [second]}, "4"),
            ({"items": [first, second, {"category": "焊接组件", "name": "新增", "amount": "1"}]}, "7"),
            ({"effective_cost": "21", "net_cost": "21"}, "6"),
            ({"scrap_credit_override": "1"}, "6"),
            ({"scrap_unit_price": "1"}, "6"),
            ({"suggested_tax_price_override": "0"}, "6"),
        ]:
            with self.subTest(changes=changes):
                result = calculate_cost({**before, **changes}, previous=before)
                self.assertEqual(result["calculated_cost"], expected)
                self.assertEqual(result["effective_cost"], expected)

    def test_retired_total_cannot_be_smuggled_into_a_metadata_edit(self):
        before = self.before
        original_revisions = self.service.revisions(before["id"])
        for value in ("21", "0", 0):
            changes = {"remark": "改备注", "approved_cost": value}
            with self.subTest(value=value):
                with self.assertRaises(CostingValidationError):
                    self.service.preview(changes, previous=before)
                with self.assertRaises(CostingValidationError):
                    self.service.update(before["id"], changes, expected_version=1, actor="编辑员")
                self.assertEqual(self.service.get(before["id"]), before)
                self.assertEqual(self.service.revisions(before["id"]), original_revisions)

    def test_supplier_set_copy_omit_and_clear(self):
        first, second = deepcopy(self.before["items"])
        first["supplier"] = "  外协厂  "
        changes = {"items": [first, second]}
        record_id = self.before["id"]
        self.service.update(record_id, changes, expected_version=1, actor="采购")
        saved = self.service.get(record_id)
        self.assertEqual(saved["items"][0]["supplier"], "外协厂")
        draft, _ = self.service.copy_draft(saved["id"], self.service.category_catalog())
        copied = self.service.create({**draft, "code": "COPY"}, source="copy", actor="采购")
        self.assertEqual(self.service.get(copied["id"])["items"][0]["supplier"], "外协厂")

        del first["supplier"]
        first["category"] = "焊接组件"
        kept = self.service.update(record_id, changes, expected_version=2, actor="编辑员")
        self.assertEqual(kept["items"][0]["supplier"], "外协厂")
        first["supplier"] = ""
        self.service.update(record_id, changes, expected_version=3, actor="采购")
        cleared = self.service.get(record_id)
        self.assertEqual(cleared["items"][0]["supplier"], "")
        for record in (saved, kept, cleared):
            self.assertEqual(record["items"][0]["line_total"], "2")
            self.assertEqual(record["calculated_cost"], "6")

    def test_whitespace_is_normalized_but_cleared_amounts_stay_missing(self):
        before = self.before
        first, second = before["items"]
        sent = {**first, "mode": " fixed ", "product_code": " A ", "spec": " Φ27 "}
        result = calculate_cost({**before, "items": [sent, second]}, previous=before)
        self.assertEqual(result["items"][0], first)
        self.assertEqual(result["net_cost"], before["net_cost"])
        for clearing in ({**first, "amount": ""}, {k: v for k, v in first.items() if k != "amount"}):
            with self.subTest(clearing=clearing):
                result = calculate_cost({**before, "items": [clearing, second]}, previous=before)
                self.assertIsNone(result["items"][0]["line_total"])
                self.assertEqual(result["calculated_cost"], "4")

    def test_metadata_is_validated_and_stale_updates_are_rejected(self):
        before = self.before
        first, second = before["items"]
        for invalid in ({"name": 32}, {"remark": "x" * 2001}, {"material_attribute": "采购"},
                        {"quantity": "不是数字"}):
            with self.subTest(invalid=invalid), self.assertRaises(CostingValidationError):
                self.service.update(before["id"], {"items": [{**first, **invalid}, second]}, expected_version=1, actor="工艺")
        self.assertEqual(self.service.get(before["id"])["version"], 1)
        self.service.update(before["id"], {"remark": "在先"}, expected_version=1, actor="先")
        with self.assertRaises(CostingConflict):
            self.service.update(before["id"], {"remark": "在后"}, expected_version=1, actor="后")

    def test_editing_notes_keeps_unrelated_and_identically_worded_numeric_warnings(self):
        raw = {"code": "Q", "items": [{"id": "1", "category": "焊接组件", "name": "", "review_note": "请填写金额"},
                                           {"id": "2", "category": "焊接组件", "name": "加工费", "review_note": "核对工序", "amount": "1"}]}
        before = calculate_cost(raw)
        second = before["items"][1]
        first = {**before["items"][0], "name": "补名称", "review_note": ""}
        after = calculate_cost({**before, "items": [first, second]}, previous=before)
        self.assertEqual(after["items"][0]["issues"], ["请填写金额"])
        self.assertEqual(after["items"][1]["issues"], ["核对工序"])
        self.assertEqual((after["status"], after["minimum_tax_price"]), ("ready", "1.38"))
        first.update(name="", review_note="再次核对", amount=None)
        latest = calculate_cost({**after, "items": [first, second]}, previous=after)
        self.assertEqual(latest["items"][0]["issues"], ["请填写金额", "请填写成本项名称", "再次核对"])
        self.assertEqual(latest["items"][1]["issues"], ["核对工序"])
        self.assertEqual(latest["net_cost"], "1")
