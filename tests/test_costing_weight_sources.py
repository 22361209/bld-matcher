from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from app.modules.costing.business_sync import validate_costing
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import CostingValidationError, calculate_cost
from app.modules.costing.grid import EMPTY_FILTER_VALUE
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest


def stamp(**fields):
    return {"kind": "stamping", "product_code": "A1000", "source_id": "material-q1", "name": "主板",
            "model": "测试", "spec": "测试规格", "gross_weight": "2.19", "net_weight": "1.19",
            "scrap_weight": "1", "pieces": "3", **fields}


def sheet(**fields):
    return {"code": "QA1000LA", "scrap_mode": "auto", "items": [
        {"category": "焊接组件", "name": "主板", "product_code": "A1000", "mode": "weight", "unit_price": "10", "quantity": "2",
         "weight_source": stamp()},
    ], **fields}


class CostingWeightSourceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "costs.sqlite3"
        initialize_costing_database(self.path)
        self.service = CostingService(self.path)

    def update(self, r, **changes):
        return self.service.update(r["id"], changes,
                                   expected_version=r["version"], actor="qa")

    def test_matching_part_codes_preserve_each_sheets_weight_and_manual_scrap(self):
        left = self.service.create(sheet(scrap_credit_override="1"), actor="qa")
        right = self.service.create(sheet(code="QA1000RA", scrap_credit_override="2"), actor="qa")
        original = self.service.revisions(right["id"])
        edited = self.update(left, items=[dict(left["items"][0], quantity="4")])
        self.assertEqual((edited["scrap_credit"], edited["net_cost"]), ("1", "86.6"))
        self.assertEqual(self.service.get(right["id"]), right)
        self.assertEqual(self.service.revisions(right["id"]), original)
        self.assertEqual((right["scrap_credit"], right["net_cost"]), ("2", "41.8"))

    def test_stamping_quantity_rate_floor_and_precedence(self):
        r = self.service.create(sheet(), actor="qa")
        self.assertEqual((r["items"][0]["weight"], r["items"][0]["scrap_weight"], r["scrap_known_weight"],
                          r["scrap_unit_price"], r["theoretical_scrap"], r["scrap_credit"], r["net_cost"]),
                         ("2.19", "1", "2", "2", "4", "3", "40.8"))
        r = self.update(r, scrap_credit_override="0")
        self.assertEqual((r["scrap_credit"], r["net_cost"]), ("0", "43.8"))
        r = self.update(r, scrap_credit_override="", scrap_unit_price="0.2")
        self.assertEqual((r["scrap_credit_override"], r["theoretical_scrap"], r["scrap_credit"]), (None, "0.4", "0"))
        r = self.update(r, scrap_unit_price="3")
        self.assertEqual((r["scrap_credit"], r["net_cost"]), ("5", "38.8"))
        self.assertEqual(r, self.service.get(r["id"]))

    def test_missing_net_deducts_only_explicit_actual_credit_and_preserves_the_source(self):
        source = stamp(gross_weight="2", net_weight=None, scrap_weight=None)
        row = dict(sheet()["items"][0], material_attribute="自制", weight_source=source)
        freight = {"name": "运费", "category": "成品运费", "mode": "fixed", "amount": "5"}
        record = self.service.create(sheet(kind="bushing", items=[row, freight]), actor="qa")
        self.assertEqual((record["scrap_credit"], record["minimum_tax_price"], manufacturing_cost(record)),
                         (None, "61.88", "40"))
        for override, net, minimum, manufacturing in (("2", "43", "59.13", "38"), ("0", "45", "61.88", "40"),
                                                       ("", "45", "61.88", "40")):
            patch = {"scrap_credit_override": override}
            preview = self.service.preview(patch, previous=record)
            record = self.update(record, **patch)
            for result in (preview, record, self.service.get(record["id"])):
                self.assertEqual((result["net_cost"], result["minimum_tax_price"], manufacturing_cost(result)),
                                 (net, minimum, manufacturing))
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["scrap_credit"], override or None)
                self.assertFalse(result["scrap_complete"])
                self.assertIsNone(result["theoretical_scrap"])
                self.assertEqual(result["items"][0]["weight_source"], source)
                self.assertIn("缺净重", result["items"][0]["scrap_issue"])
                self.assertIsNone(result["items"][0]["scrap_total_weight"])
        validate_costing(CostingTransferService(self.path).export_snapshot())

    def test_manual_credit_cannot_replace_stamping_inputs_or_allow_negative_amounts(self):
        source = stamp(gross_weight="2", net_weight=None, scrap_weight=None)
        row = dict(sheet()["items"][0], material_attribute="自制", weight_source=source)
        for invalid in (dict(source, gross_weight=None), dict(source, source_id=""),
                        dict(source, product_code="OTHER"), dict(source, net_weight="-1")):
            with self.subTest(source=invalid), self.assertRaises(CostingValidationError):
                calculate_cost(sheet(items=[dict(row, weight_source=invalid)], scrap_credit_override="2"))
        with self.assertRaises(CostingValidationError):
            calculate_cost(sheet(items=[row], scrap_credit_override="-1"))
        unpriced = calculate_cost(sheet(items=[dict(row, unit_price=None)], scrap_credit_override="2"))
        self.assertIsNone(unpriced["minimum_tax_price"])
        self.assertIsNone(manufacturing_cost(unpriced))
        for entered in (dict(row, material_attribute="外购"),
                        dict(row, weight_source=None, scrap_expected=True, weight="2"),
                        dict(row, weight_source=None, scrap_expected=True, product_code="", weight="2")):
            result = calculate_cost(sheet(items=[entered], scrap_credit_override="2"))
            self.assertEqual((result["net_cost"], result["minimum_tax_price"], manufacturing_cost(result)),
                             ("38", "52.25", "38"))
        excess = calculate_cost(sheet(items=[row], scrap_credit_override="41"))
        self.assertIsNone(excess["minimum_tax_price"])
        self.assertIsNone(manufacturing_cost(excess))

    def test_purchased_weld_assembly_uses_piece_price_without_material_weights(self):
        item = {"category": "焊接组件", "name": "焊接总成", "material_attribute": "外购",
                "mode": "unit", "unit_price": "12.50", "quantity": "2"}
        record = self.service.create(sheet(items=[item]), actor="qa")
        result = self.service.get(record["id"])
        self.assertEqual((result["net_cost"], result["minimum_tax_price"], manufacturing_cost(result)), ("25", "34.38", "25"))
        self.assertEqual(result["status"], "ready")
        line, = result["items"]
        self.assertFalse(line["scrap_expected"])
        self.assertIsNone(line["weight"])
        self.assertIsNone(line["weight_source"])
        weighted = calculate_cost(sheet(items=[dict(item, mode="weight", weight="3")]))
        self.assertEqual(weighted["net_cost"], "75")

    def test_names_neither_trigger_pending_scrap_nor_revoke_a_confirmed_source(self):
        saved = self.service.create(sheet(), actor="qa")
        source = saved["items"][0]
        for name in ("内管", "焊接工费", "主板", "电泳", "冲压件"):
            with self.subTest(name=name):
                manual = {"category": "焊接组件", "name": name, "mode": "weight", "weight": "2", "unit_price": "5"}
                result = calculate_cost(sheet(items=[manual]))
                self.assertEqual((result["scrap_complete"], result["scrap_credit"], result["net_cost"]), (True, "0", "10"))
                pending = calculate_cost(sheet(items=[dict(manual, scrap_expected=True)]))
                self.assertFalse(pending["scrap_complete"])
                saved = self.update(saved, items=[dict(saved["items"][0], name=name)])
                self.assertEqual(saved["items"][0]["weight_source"], source["weight_source"])
                self.assertEqual((saved["scrap_credit"], saved["net_cost"]), ("3", "40.8"))

    def test_missing_stamp_identity_cannot_be_cleared_by_flag_but_purchased_unit_needs_no_stamp(self):
        manual = {"category": "焊接组件", "name": "主板", "mode": "weight", "product_code": "A1000",
                  "weight": "2", "unit_price": "5", "scrap_expected": True}
        original = self.service.create(sheet(items=[manual]), actor="qa")
        line = dict(original["items"][0])
        del line["scrap_expected"]
        edited = self.update(original, items=[dict(line, name="加工费")])
        self.assertFalse(edited["scrap_complete"])
        for actual in (None, "0", "2"):
            with self.assertRaisesRegex(CostingValidationError, "冲压件取重依据"):
                self.update(edited, items=[dict(edited["items"][0], scrap_expected=False)], scrap_credit_override=actual)
        purchased = dict(edited["items"][0], material_attribute="外购", mode="unit", quantity="2", scrap_expected=False)
        cleared = self.update(edited, items=[purchased])
        self.assertTrue(cleared["scrap_complete"])
        self.assertFalse(cleared["items"][0]["scrap_expected"])
        self.assertEqual((original["net_cost"], edited["net_cost"], cleared["net_cost"]), ("10", "10", "10"))
        self.assertEqual((original["scrap_credit"], edited["scrap_credit"], cleared["scrap_credit"]), (None, None, "0"))

    def test_partial_stamps_preserve_manual_actual_and_unrelated_rows(self):
        rows = sheet()["items"]
        rows.extend([
            {"category": "焊接组件", "name": "冲压件", "mode": "weight", "product_code": "B1000", "unit_price": "1",
             "weight_source": stamp(product_code="B1000", net_weight=None, scrap_weight=None)},
            {"category": "焊接组件", "name": "副板", "mode": "weight", "weight": ".6", "unit_price": "1", "scrap_expected": True},
            {"category": "焊接组件", "name": "加强板", "product_code": "X", "mode": "weight", "weight": ".1", "unit_price": "1", "scrap_expected": True},
            {"category": "焊接组件", "name": "焊接管", "mode": "weight", "weight": ".2", "unit_price": "1"},
            {"category": "本体表面处理", "name": "电泳", "mode": "weight", "weight": ".2", "unit_price": "1"},
        ])
        r = calculate_cost(sheet(items=rows, scrap_credit="9", theoretical_scrap="99"))
        self.assertEqual((r["scrap_known_amount"], r["scrap_complete"], r["scrap_credit"], r["net_cost"]),
                         ("4", False, None, "47.09"))
        self.assertEqual(r["calculated_cost"], "47.09")
        self.assertIsNone(r["theoretical_scrap"])
        self.assertEqual((r["minimum_tax_price"], manufacturing_cost(r)), ("64.75", "47.09"))
        self.assertEqual([x["scrap_expected"] for x in r["items"]], [True, True, True, True, False, False])
        self.assertIn("缺净重", r["items"][1]["scrap_issue"])
        self.assertIn("缺产品编码", r["items"][2]["scrap_issue"])
        self.assertIn("来源待确认", r["items"][3]["scrap_issue"])
        # A sheet amount is applied once, not added to the known rows' automatic credit.
        covered = calculate_cost(sheet(items=rows[:2], scrap_credit_override="2"))
        self.assertEqual((covered["scrap_known_amount"], covered["theoretical_scrap"], covered["scrap_credit"]),
                         ("4", None, "2"))
        self.assertEqual((covered["net_cost"], manufacturing_cost(covered)), ("43.99", "43.99"))
        actual = calculate_cost(sheet(items=rows, scrap_credit_override="2"))
        self.assertEqual((actual["scrap_credit"], actual["net_cost"], actual["minimum_tax_price"], actual["status"]),
                         ("2", "45.09", "62", "ready"))
        self.assertEqual(manufacturing_cost(actual), "45.09")
        self.assertEqual(calculate_cost(sheet(items=[rows[-1]]))["scrap_credit"], "0")

    def test_unknown_weight_source_keeps_manual_inputs_without_inventing_missing_cost(self):
        rows = [{"category": "焊接组件", "name": "主板", "mode": "weight", "unit_price": "5", "weight": "4", "scrap_expected": True},
                {"category": "焊接组件", "name": "加工费", "mode": "fixed"}]
        r = self.service.create(sheet(items=rows), actor="qa")
        self.assertEqual((r["scrap_credit"], r["known_subtotal"], r["calculated_cost"], r["net_cost"],
                          r["minimum_tax_price"], r["status"]), (None, "20", "20", "20", "27.5", "ready"))
        cases = (("4", "16", "22"), ("0", "20", "27.5"), (None, "20", "27.5"))
        for override, net, minimum in cases:
            r = self.update(r, scrap_credit_override=override, suggested_tax_price_override="30")
            self.assertEqual((r["scrap_credit_override"], r["scrap_credit"], r["net_cost"], r["minimum_tax_price"]),
                             (override, override, net, minimum))
            self.assertEqual((r["suggested_tax_price_override"], r["suggested_tax_price"]), ("30", "30"))
            self.assertEqual(r["calculated_cost"], "20")
            self.assertIsNone(r["items"][1]["line_total"])
            self.assertFalse(r["scrap_complete"])
            self.assertEqual(r["status"], "ready")
        r = self.update(r, items=[r["items"][0], dict(r["items"][1], mode="estimate", amount="0")])
        for override, net, minimum in cases:
            r = self.update(r, scrap_credit_override=override)
            self.assertEqual(r["calculated_cost"], "20")
            self.assertEqual(r["items"][1]["line_total"], "0")
            self.assertEqual((r["net_cost"], r["minimum_tax_price"], r["suggested_tax_price"]), (net, minimum, "30"))

    def test_automatic_zero_credit_survives_get_edit_roundtrip(self):
        record = self.service.create({"code": "LEGACY", "items": [{"category": "焊接组件", "name": "零件", "amount": "10"}]}, actor="qa")
        before = self.service.get(record["id"])
        self.assertEqual(before["scrap_credit"], "0")
        self.assertIsNone(before["scrap_credit_override"])
        after = self.update(before, **{**before, "remark": "已复核"})
        self.assertEqual((after["scrap_credit"], after["net_cost"]), ("0", "10"))
        self.assertEqual(self.service.revisions(record["id"])[0]["after"]["scrap_credit"], "0")

    def test_unknown_credit_is_readable_filterable_and_preserved_across_sync(self):
        rows = [{"category": "焊接组件", "name": "主板", "mode": "weight", "weight": "2", "unit_price": "9.916696", "scrap_expected": True}]
        record = self.service.create(sheet(code="QA-DRAFT-FILTER", items=rows), actor="qa")
        snapshot = CostingTransferService(self.path).export_snapshot()
        broken = deepcopy(snapshot)
        for version in (broken["records"][0], broken["revisions"][0]["after"]):
            version["scrap_credit"] = "0"
        broken["digest"] = snapshot_digest(broken)
        with self.assertRaises(CostingValidationError):
            validate_costing(broken)
        target = self.path.with_name("old.sqlite3")
        initialize_costing_database(target)
        receiver = CostingTransferService(target)
        receiver.apply(snapshot, actor="qa", expected_digest=snapshot["digest"])
        installed = CostingService(target)
        reopened = installed.get(record["id"])
        self.assertEqual((reopened["calculated_cost"], reopened["scrap_credit"], reopened["net_cost"],
                          reopened["minimum_tax_price"], reopened["suggested_tax_price"], reopened["status"]),
                         ("19.833392", None, "19.833392", "27.28", "27.28", "ready"))
        self.assertFalse(reopened["scrap_complete"])
        self.assertIsNone(reopened["theoretical_scrap"])
        filters = {"scrap": "0", "net": "19.8334", "minimum_price": "27.2800", "status": "ready"}
        self.assertEqual(installed.list(q="QA-DRAFT-FILTER", column_filters=filters)["records"], [])
        options = installed.filter_options(q="QA-DRAFT-FILTER")
        current_filters = {**filters, "scrap": EMPTY_FILTER_VALUE}
        for field, value in current_filters.items():
            self.assertEqual([row["value"] for row in options[field]], [value])
        self.assertEqual(installed.list(q="QA-DRAFT-FILTER", column_filters=current_filters)["records"], [reopened])
        self.assertEqual(installed.list(column_filters={"net": EMPTY_FILTER_VALUE})["total"], 0)
        self.assertEqual(receiver.export_snapshot(), snapshot)
        updated = installed.update(record["id"], {**reopened, "remark": "已复核"},
                                   expected_version=1, actor="qa")
        self.assertEqual(updated["items"], record["items"])
        self.assertEqual((updated["scrap_credit"], updated["net_cost"]), (None, "19.833392"))
        self.assertEqual(installed.revisions(record["id"])[0]["before"], snapshot["records"][0])
        current = receiver.export_snapshot()
        self.assertEqual(validate_costing(current)["records"], current["records"])

        for field, value in (("scrap_credit", "1"), ("net_cost", "99")):
            broken = deepcopy(snapshot)
            broken["records"][0][field] = broken["revisions"][0]["after"][field] = value
            broken["digest"] = snapshot_digest(broken)
            with self.subTest(field=field), self.assertRaisesRegex(CostingValidationError, "快照"):
                validate_costing(broken)

    def test_detach_on_weight_change_and_retain_locked_history_for_unrelated_edits(self):
        raw = sheet()["items"][0]
        raw.pop("weight_source")
        raw["weight"] = "2.19"
        old = self.service.create(sheet(items=[raw], scrap_credit_override="4.38"), actor="qa")
        r = self.update(old, remark="文字")
        self.assertEqual(r["scrap_mode"], "auto")
        self.assertEqual((r["scrap_credit"], r["net_cost"]), (old["scrap_credit"], old["net_cost"]))
        r = self.update(r, scrap_credit_override="", items=[{**r["items"][0], "weight_source": stamp()}])
        self.assertEqual((r["theoretical_scrap"], r["scrap_credit"]), ("4", "3"))
        unmodified_weight = {k: v for k, v in r["items"][0].items() if k != "weight_source"}
        r = self.update(r, items=[{**unmodified_weight, "remark": "新备注"}])
        self.assertIsNotNone(r["items"][0]["weight_source"])
        r = self.update(r, items=[{**unmodified_weight, "weight": "2.25"}])
        self.assertIsNone(r["items"][0]["weight_source"])
        self.assertIsNone(r["scrap_credit"])
        self.assertEqual(r["items"][0]["weight"], "2.25")
        self.assertEqual(self.service.revisions(r["id"])[-1]["after"]["scrap_credit"], "4.38")

    def test_tube_weight_sources_are_rejected_and_unit_cost_has_no_scrap(self):
        tube = stamp(kind="tube", pieces=None, net_weight=None, scrap_weight=None)
        item = {"category": "焊接组件", "name": "焊接管", "product_code": "A1000", "mode": "unit",
                "unit_price": "3", "quantity": "2"}
        result = calculate_cost(sheet(items=[item]))
        self.assertEqual((result["scrap_complete"], result["scrap_known_weight"], result["net_cost"]), (True, "0", "6"))
        with self.assertRaisesRegex(CostingValidationError, "冲压件"):
            calculate_cost(sheet(items=[dict(item, mode="weight", weight_source=tube)]))
        for wrong in [stamp(gross_weight="-1"), stamp(net_weight="3"), stamp(scrap_weight="0.1"),
                      stamp(product_code="wrong"), stamp(kind="other"), tube, tube | {"net_weight": "1"}]:
            with self.subTest(wrong=wrong), self.assertRaises(CostingValidationError):
                calculate_cost(sheet(items=[dict(sheet()["items"][0], weight_source=wrong)]))

    def test_sync_preserves_sources_and_rejects_inconsistent_new_financial_fields(self):
        r = self.service.create(sheet(), actor="qa")
        self.update(r, scrap_credit_override="0")
        snapshot = CostingTransferService(self.path).export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        self.assertEqual(validate_costing(snapshot)["records"], snapshot["records"])
        target = self.path.with_name("target.sqlite3")
        initialize_costing_database(target)
        receiver = CostingTransferService(target)
        receiver.apply(snapshot, actor="qa", expected_digest=snapshot["digest"])
        self.assertEqual(receiver.export_snapshot(), snapshot)
        altered = deepcopy(snapshot)
        record = altered["records"][0]
        record["scrap_known_weight"] = "0.01"
        current = next(rev for rev in altered["revisions"]
                       if rev["record_id"] == record["id"] and rev["version"] == record["version"])
        current["after"] = record
        altered["digest"] = snapshot_digest(altered)
        with self.assertRaisesRegex(CostingValidationError, "快照"):
            validate_costing(altered)

    def test_current_version_rejects_tube_sources_even_in_an_earlier_revision(self):
        r = self.service.create(sheet(), actor="qa")
        self.update(r, items=[{"category": "焊接组件", "name": "人工", "amount": "3"}])
        snapshot = CostingTransferService(self.path).export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        broken = deepcopy(snapshot)
        for revision in broken["revisions"]:
            prior = revision["before"] if revision["version"] == 2 else revision["after"]
            prior["items"][0]["weight_source"] = stamp(kind="tube", pieces=None, net_weight=None, scrap_weight=None)
        broken["digest"] = snapshot_digest(broken)
        with self.assertRaises(CostingValidationError):
            validate_costing(broken)
        snapshot["format_version"] = 7
        snapshot["digest"] = snapshot_digest(snapshot)
        with self.assertRaisesRegex(CostingValidationError, "新版规范"):
            CostingTransferService(self.path).preview(snapshot)

    def test_high_precision_theory_is_derived_and_survives_text_edit_and_exchange(self):
        source = stamp(gross_weight="2.000000000000000001", net_weight="1", scrap_weight="1.000000000000000001")
        row = dict(sheet()["items"][0], weight_source=source, quantity="1.000000000000000001")
        r = self.service.create(sheet(items=[row], scrap_unit_price="2.000000000000000001"), actor="qa")
        self.assertGreater(len(r["theoretical_scrap"].split(".")[1]), 18)
        self.assertEqual(r["scrap_known_weight"], "1.000000000000000002000000000000000001")
        result = self.update(r, remark="已核对")
        self.assertEqual(r["net_cost"], result["net_cost"])
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["records"][0]["scrap_credit"],
                         r["scrap_credit"])
