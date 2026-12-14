"""Prices and scrap must distinguish a material from a charge sharing its code."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.category_service import CategoryService
from app.modules.costing.domain import CostingValidationError, calculate_cost
from app.modules.costing.material_price_match import MaterialMatches
from app.modules.costing.quote_scenarios import Scope, scope_quote
from app.modules.costing.service import CostingService
from tests.node_test_helper import run_node_test


class StampingBoundaryTest(TestCase):
    def test_picker_does_not_refresh_expenses(self):
        root = Path(__file__).resolve().parents[1]
        run_node_test(self, root / "tests/js/costing_weight_boundaries.test.mjs", project_root=root, verify_cases=True)

    def test_a_parked_steel_rate_cannot_be_activated_as_a_finishing_price(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "test.sqlite3"
        connect(path).close()
        costs = CostingService(path)
        sheet = costs.create({"code": "FEE", "items": [
            {"category": "焊接组件", "name": "主板", "mode": "estimate", "estimate_mode": "weight",
             "weight": "0.157", "unit_price": "5", "auto_grade_price": True, "quantity": "2", "amount": "1"},
        ]}, actor="qa")
        attempted = {**sheet["items"][0], "name": "电泳", "mode": "weight"}
        with self.assertRaises(CostingValidationError) as error:
            costs.update(sheet["id"], {"items": [attempted]}, actor="qa", expected_version=1)
        self.assertEqual(error.exception.field, "unit_price")
        self.assertEqual(costs.get(sheet["id"]), sheet)
        attempted.pop("auto_grade_price")
        approved = costs.update(sheet["id"], {"items": [attempted]}, actor="qa", expected_version=1)
        self.assertEqual(approved["net_cost"], "1.57")

    def test_reclassifying_material_as_a_charge_detaches_the_source_and_preserves_the_weight(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "test.sqlite3"
        connect(path).close()
        costs = CostingService(path)
        CategoryService(path).change("create", {"name": "客户短途", "group_key": "成品运费"}, actor="qa")
        stamp = {"kind": "stamping", "product_code": "P1", "name": "主板", "model": "8057", "spec": "材质",
                 "source_id": "plate", "pieces": "1", "gross_weight": "2", "net_weight": "1", "scrap_weight": "1"}
        part = {"category": "焊接组件", "name": "主板", "mode": "weight", "weight": "2", "product_code": "P1",
                "weight_source": stamp, "unit_price": "5"}
        for ix, change in enumerate(({"category": "客户短途", "name": "客户配送"},
                                     {"category": "本体表面处理", "name": "电泳"})):
            old = costs.create({"code": f"A{ix}", "items": [part, part], "scrap_mode": "auto"}, actor="qa")
            self.assertEqual((old["scrap_credit"], old["net_cost"]), ("3", "17"))
            patch = {"items": [old["items"][0], {**old["items"][1], **change}]}
            with self.assertRaises(CostingValidationError):
                costs.preview(patch, previous=old)
            with self.assertRaises(CostingValidationError):
                costs.update(old["id"], patch, actor="qa", expected_version=1)
            self.assertEqual(costs.get(old["id"]), old)
            patch["items"][1].update(weight_source=None, scrap_expected=False)
            preview = costs.preview(patch, previous=old)
            saved = costs.update(old["id"], patch, actor="qa", expected_version=1)
            for result in (preview, saved):
                self.assertEqual((result["scrap_credit"], result["net_cost"]), ("1", "19"))
                first, second = result["items"]
                self.assertEqual(first["weight_source"], stamp)
                self.assertIsNone(second["weight_source"])
                self.assertEqual((second["weight"], second["line_total"]), ("2", "10"))
                self.assertFalse(second["scrap_expected"])
            self.assertEqual(costs.revisions(saved["id"])[0]["before"]["items"], old["items"])
        data = {"code": "MANUAL", "items": [{**part, "category": "客户短途", "name": "客户配送", "weight_source": None}], "scrap_mode": "auto"}
        for result in (costs.preview(data), costs.create(data, actor="qa")):
            self.assertTrue(result["scrap_complete"])
            self.assertFalse(result["items"][0]["scrap_expected"])
        tube = {**stamp, "kind": "tube", "pieces": None, "scrap_weight": None, "net_weight": None}
        invalid = {**part, "category": "衬套组件", "name": "镀锌费", "weight_source": tube}
        with self.assertRaisesRegex(CostingValidationError, "冲压件"):
            costs.create({"code": "REFUSED", "items": [invalid]}, actor="qa")
        original = costs.create({"code": "RENAMED", "items": [part]}, actor="qa")
        changed = {"items": [{**original["items"][0], "name": "镀锌费"}]}
        for result in (costs.preview(changed, previous=original),
                       costs.update(original["id"], changed, actor="qa", expected_version=1)):
            self.assertEqual(result["items"], changed["items"])
            self.assertEqual((result["scrap_credit"], result["net_cost"]), ("1", "9"))

    def test_only_explicit_stamping_identity_can_select_a_rate_regardless_of_name(self):
        material = {"sync_id": "m", "code": "P1", "model": "8057", "part": "主板", "material_grade": "SPHC"}
        matcher = MaterialMatches([material])
        for category in ("焊接组件", "衬套组件", "球头组件", "成品总装", "外包装", "成品运费", "本体表面处理"):
            for name in ("主板", "喷塑费", "镀锌费", "焊接管", "内管", "安装制造费", "冲压制造费", "热处理费"):
                with self.subTest(category=category, name=name):
                    row = {"category": category, "name": name, "mode": "weight", "product_code": "P1"}
                    self.assertEqual(matcher.lookup(row), (None, ""))
                    expected = material if category in {"焊接组件", "衬套组件", "球头组件", "成品总装"} else None
                    self.assertEqual(matcher.lookup(dict(row, scrap_expected=True))[0], expected)
                    row["weight_source"] = {"kind": "stamping", "source_id": "m", "product_code": "P1"}
                    self.assertEqual(matcher.lookup(row)[0], expected)

    def test_adopting_scrap_never_counts_a_stamping_snapshot_twice_for_a_separate_charge(self):
        stamp = {"kind": "stamping", "product_code": "P1", "name": "主板", "model": "8057", "spec": "材质",
                 "source_id": "plate", "pieces": "1", "gross_weight": "2", "net_weight": "1", "scrap_weight": "1"}
        rows = [{"id": str(index), "category": category, "name": name, "mode": "weight", "weight": "2",
                 "product_code": "P1", "weight_source": stamp, "unit_price": price}
                for index, (category, name, price) in enumerate(
                    (("焊接组件", "主板", "5"), ("本体表面处理", "电泳费", "3"), ("成品运费", "客户配送", "1")))]
        with self.assertRaisesRegex(CostingValidationError, "费用行"):
            calculate_cost({"code": "A", "items": rows})
        for row in rows[1:]:
            row["weight_source"] = None
        before = calculate_cost({"code": "A", "items": rows})
        result = calculate_cost({**before, "scrap_mode": "auto"}, previous=before)
        self.assertEqual([row["line_total"] for row in result["items"]], ["10", "6", "2"])
        self.assertEqual([row["scrap_total_weight"] for row in result["items"]], ["1", None, None])
        self.assertEqual((result["scrap_credit"], result["net_cost"]), ("1", "17"))
        self.assertEqual(calculate_cost(result)["net_cost"], "17")

    def test_charge_cannot_retain_a_material_credit_on_recalculation_or_edits(self):
        stamp = {"kind": "stamping", "product_code": "P1", "name": "主板", "model": "8057", "spec": "材质",
                 "source_id": "plate", "pieces": "1", "gross_weight": "2", "net_weight": "1", "scrap_weight": "1"}
        record = calculate_cost({"code": "A", "scrap_mode": "auto", "items": [
            {"id": "p", "name": "主板", "category": "焊接组件", "product_code": "P1", "mode": "weight", "weight": "2",
             "unit_price": "3", "weight_source": stamp},
        ]})
        row = record["items"][0]
        row.update(name="电泳费", category="本体表面处理")  # Simulate a pre-fix automatic sheet.
        self.assertEqual((record["scrap_credit"], record["net_cost"]), ("1", "5"))
        with self.assertRaisesRegex(CostingValidationError, "费用行"):
            calculate_cost(record)
        with self.assertRaisesRegex(CostingValidationError, "费用行"):
            calculate_cost({**record, "remark": "核对"}, previous=record)
        adopted = calculate_cost({**record, "items": [{**row, "weight_source": None, "scrap_expected": False}]},
                                 previous=record)
        self.assertEqual((adopted["scrap_credit"], adopted["net_cost"]), ("0", "6"))

    def test_manual_brackets_do_not_gain_pending_scrap_without_a_new_selection(self):
        for name in ("冲压支架", "冲压焊接件", "主 板"):
            with self.subTest(name=name):
                old = calculate_cost({"code": "A", "scrap_mode": "auto", "items": [
                    {"id": "m", "name": name, "category": "衬套组件", "mode": "weight",
                     "weight": "0.5", "unit_price": "5", "scrap_expected": False},
                ]})
                noted = calculate_cost({**old, "remark": "复核"}, previous=old)
                self.assertEqual(noted["items"], old["items"])
                self.assertEqual((noted["status"], noted["scrap_complete"], noted["net_cost"]), ("ready", True, "2.5"))

    def test_per_box_pricing_requires_outer_packaging_and_keeps_saved_category_after_disable(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "test.sqlite3"
        connect(path).close()
        costs = CostingService(path)
        rows = [
            {"category": "焊接组件", "name": "主板", "amount": "10"},
            {"category": "内包装", "name": "内袋", "amount": "1"},
            {"category": "外包装", "name": "纸箱", "spec": "32×20×10", "mode": "package", "unit_price": "6",
             "units_per_box": "2", "strap_rate": "0"},
        ]
        for change in ({"category": "内包装"}, {"quantity": "2"}):
            with self.subTest(change=change), self.assertRaises(CostingValidationError):
                costs.create({"code": "A", "items": [*rows[:2], {**rows[2], **change}]}, actor="qa")
        saved = costs.create({"code": "A", "items": rows}, actor="qa")
        CategoryService(path).change("disable", {"id": "外包装", "version": 1}, actor="qa")
        self.assertEqual(costs.get(saved["id"]), saved)
        with self.assertRaises(CostingValidationError):
            costs.create({"code": "B", "items": rows}, actor="qa")
        for outer, cost, price in ((True, "14", "19.25"), (False, "11", "15.13")):
            quote = scope_quote(saved, Scope("finished", False, True, outer, False), details=True)
            self.assertEqual((quote["net_cost"], quote["minimum_tax_price"]), (cost, price))
