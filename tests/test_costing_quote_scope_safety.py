"""Keep historical fees in the same supply scope on quotation and copy."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.modules.costing.domain import calculate_cost
from app.modules.costing.historical_categories import suggested_line_category
from app.modules.costing.quote_roles import line_quote_role
from app.modules.costing.quote_scenarios import Scope, scope_quote
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService


def lines(*rows):
    return [{"category": category, "name": name, "amount": str(amount)} for category, name, amount in rows]


def arm(*rows):
    return calculate_cost({"code": "QA-SCOPE", "kind": "arm", "items": lines(("焊接组件", "主板", 10), *rows)})


def quote(sheet, stage="finished", *, inner=False, outer=False, freight=False, ecoat=False):
    return scope_quote(sheet, Scope(stage, ecoat, inner, outer, freight), details=True)


class QuoteScopeSafetyTest(TestCase):
    def assert_price(self, result, cost, price, indices):
        self.assertEqual(result["problem"], "")
        self.assertEqual((result["net_cost"], result["minimum_tax_price"]), (cost, price))
        self.assertEqual([row["index"] for row in result["included_lines"]], indices)

    def assert_review(self, result, index):
        self.assertIn(f"第{index}行", result["problem"])
        self.assertIsNone(result["minimum_tax_price"])
        self.assertEqual(result["included_lines"], [])

    def test_legacy_section_conflicts_block_component_omission_and_copy(self):
        for category, name in (
            ("衬套", "成品总装工费"), ("胶套", "总装人工"), ("大衬套", "球头安装工费"),
            ("小衬套", "球头压装工费"), ("胶套", "球头总成（左）"), ("衬套", "球座（28C-3）"),
            ("衬套", "本体表面处理"), ("衬套", "本体电泳加工费"),
        ):
            with self.subTest(category=category, name=name):
                sheet = arm(("衬套组件", "橡胶套", 3), ("球头组件", "球头", 5), (category, name, 7))
                for stage in ("without_ball", "without_bushing"):
                    self.assert_review(quote(sheet, stage), 4)
                self.assertEqual(suggested_line_category(sheet["items"][-1]), "")
        sheet = arm(("衬套组件", "橡胶套", 3), ("球头组件", "球头", 5), ("成品总装", "成品总装工费", 7))
        self.assert_price(quote(sheet, "without_bushing"), "22", "30.25", [1, 3, 4])

    def test_aggregate_components_without_punctuation_require_review(self):
        for group, name in (("衬套组件", "球头衬套合计"), ("球头组件", "衬套 球头"),
                            ("成品总装", "球销胶套总计"), ("焊接组件", "主板球头合计")):
            with self.subTest(group=group, name=name):
                sheet = arm(("衬套组件", "大衬套", 3), ("球头组件", "球头", 5), (group, name, 7))
                for stage in ("without_ball", "without_bushing"):
                    self.assert_review(quote(sheet, stage), 4)
                self.assertEqual(suggested_line_category(sheet["items"][-1]), "")
                self.assert_price(quote(sheet), "25", "34.38", [1, 2, 3, 4])

    def test_weld_only_quote_cannot_split_the_body_from_a_combined_component_row(self):
        for group in ("焊接组件", "衬套组件"):
            with self.subTest(group=group):
                self.assert_review(quote(arm((group, "主板衬套合计", 7)), "weld"), 2)
        # Both components are excluded, so a subtotal of just those two is immaterial.
        self.assert_price(quote(arm(("成品总装", "球头衬套合计", 7)), "weld"), "10", "13.75", [1])

    def test_component_manufacturing_is_not_a_combined_charge(self):
        for group in ("衬套", "衬套组件"):
            with self.subTest(group=group):
                sheet = arm(("球头组件", "球头", 5), (group, "衬套冲压焊接件", 3), (group, "管件", 1),
                            (group, "焊接工费", 2), (group, "电泳", 1), (group, "衬套表面处理", 3))
                self.assert_price(quote(sheet, "without_bushing"), "15", "20.63", [1, 2])
                self.assert_price(quote(sheet, "without_ball"), "20", "27.5", [1, 3, 4, 5, 6, 7])
                self.assertEqual([suggested_line_category(row) for row in sheet["items"][2:]], ["衬套组件"] * 5)

    def test_legacy_packaging_headings_follow_each_switch_on_a_converted_bushing(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "trial.sqlite"
            initialize_costing_database(path)
            service = CostingService(path)
            old = service.create({"code": "QA-C801102", "kind": "arm", "items": lines(
                ("焊接组件", "主板", 10), ("其他", "管件", 3), ("表面处理", "电泳", 2), ("焊接组件", "焊接工费", 5),
                ("内包", "PE袋", 1), ("外包", "大箱", 2), ("成品运费", "成品运费", 3), ("未知", "另行核对", 1),
            )}, actor="test", source="excel")
            service.update(old["id"], {"kind": "bushing"}, expected_version=old["version"], actor="test")
            sheet = service.get(old["id"])
            self.assertEqual(sheet["items"][4:], old["items"][4:])
            self.assertEqual(sheet["net_cost"], "27")
            for inner, outer, freight, cost, price, options in (
                (False, False, False, "21", "28.88", []),
                (True, False, False, "22", "30.25", [5]),
                (False, True, False, "23", "31.63", [6]),
                (True, True, False, "24", "33", [5, 6]),
                (False, False, True, "24", "33", [7]),
                (True, False, True, "25", "34.38", [5, 7]),
                (False, True, True, "26", "35.75", [6, 7]),
                (True, True, True, "27", "37.13", [5, 6, 7]),
            ):
                with self.subTest(inner=inner, outer=outer, freight=freight):
                    for ecoat in (False, True):
                        result = quote(sheet, inner=inner, outer=outer, freight=freight, ecoat=ecoat)
                        self.assert_price(result, cost, price, [1, 2, 3, 4, *options, 8])
            self.assertEqual([suggested_line_category(row, kind="bushing") for row in sheet["items"]],
                             ["衬套组件"] * 4 + ["内包装", "外包装", "成品运费", ""])
            self.assertEqual(service.get(old["id"]), sheet)

    def test_unassigned_materials_with_sizes_and_shared_material_totals_are_not_labor(self):
        for group, name in (("衬套", "PE袋（中）"), ("胶套", "气泡袋 30×50"), ("球头", "木箱（出口）"),
                            ("衬套", "打包带分摊"), ("包装公共工费", "PE袋+木箱"),
                            ("包装公共工费", "气泡袋＋木箱"), ("包装公共工费", "包装合计")):
            with self.subTest(group=group, name=name):
                sheet = arm(("内包装", "内袋", 1), ("外包装", "纸箱", 2), (group, name, 3))
                before = deepcopy(sheet)
                self.assert_price(quote(sheet), "10", "13.75", [1])
                self.assert_price(quote(sheet, inner=True, outer=True), "16", "22", [1, 2, 3, 4])
                for inner in (False, True):
                    self.assert_review(quote(sheet, inner=inner, outer=not inner), 4)
                self.assertEqual(suggested_line_category(sheet["items"][-1]), "")
                self.assertEqual(sheet, before)

    def test_packaging_conflicts_and_mixed_product_costs_cannot_be_dropped(self):
        for category, name in (("外包", "内袋"), ("内包", "外箱"), ("衬套", "衬套含PE袋"),
                               ("包装公共工费", "木箱+运费"), ("包装公共工费", "主板+木箱")):
            with self.subTest(category=category, name=name):
                sheet = arm(("内包装", "内袋", 1), ("外包装", "纸箱", 2), (category, name, 3))
                for inner in (False, True):
                    self.assert_review(quote(sheet, inner=inner, outer=not inner), 4)
                self.assertEqual(suggested_line_category(sheet["items"][-1]), "")
        for category, name, expected in (("内包", "PE袋（中）", "inner"), ("外包", "大箱（出口）", "outer"),
                                         ("内包", "包装工费", "inner"), ("外包", "包装物料", "outer"),
                                         ("衬套", "内袋（小）", "inner"), ("球头", "纸箱（出口）", "outer"),
                                         ("外包装", "打包带分摊", "outer"), ("包装公共工费", "包装工费", "packing_shared")):
            self.assertEqual(line_quote_role({"category": category, "name": name}), expected)

    def test_shipping_and_packaging_conflicts_cannot_hide_in_whole_product_quotes(self):
        for category, name in (("衬套", "木箱+运费"), ("成品运费", "pe 袋（中）"), ("外包", "纸箱（含配送）")):
            with self.subTest(category=category, name=name):
                sheet = arm(("内包装", "内袋", 1), ("外包装", "纸箱", 2), ("成品运费", "成品运费", 2),
                            (category, name, 3))
                self.assert_review(quote(sheet, freight=True), 5)
                self.assert_review(quote(sheet, inner=True, outer=True), 5)
                self.assertEqual(suggested_line_category(sheet["items"][-1]), "")
        self.assertEqual(line_quote_role({"category": "焊接组件", "name": "主板（不含PE袋）"}), "weld")
        self.assertEqual(line_quote_role({"category": "外包", "name": "焊接工费"}), "weld")
