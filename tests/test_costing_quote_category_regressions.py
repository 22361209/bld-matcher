"""Historical component ownership, shared packaging and safe cost-sheet copies."""
from copy import deepcopy
from html import unescape
import json
import re
from unittest import TestCase
from uuid import uuid4

from app.modules.costing.domain import calculate_cost
from app.modules.costing.historical_categories import suggested_line_category
from app.modules.costing.line_categories import CategoryCatalog
from app.modules.costing.quote_roles import line_quote_role
from app.modules.costing.quote_scenarios import Scope, scope_quote
from tests.web_app_test_base import WebAppTestBase


def sheet(*rows):
    return calculate_cost({"code": "COST-REFERENCE", "kind": "arm", "items": [
        {"category": "焊接组件", "name": "主板", "amount": "10"},
        *({"category": group, "name": name, "amount": str(amount)} for group, name, amount in rows),
    ]})


def quote(record, stage="finished", *, inner=False, outer=False, freight=False):
    return scope_quote(record, Scope(stage, False, inner, outer, freight), details=True)


class QuoteCategoryRegressionsTest(TestCase):
    def test_historical_bushing_labor_is_removed_with_its_assembly(self):
        for old in ("衬套", "胶套", "大衬套", "小衬套"):
            with self.subTest(old=old):
                record = sheet(("衬套组件", "大衬套", 3), ("球头组件", "球头", 5), (old, "焊接工费", 2))
                before = deepcopy(record)
                result = quote(record, "without_bushing")
                self.assertEqual((result["net_cost"], result["minimum_tax_price"]), ("15", "20.63"))
                self.assertEqual([row["index"] for row in result["included_lines"]], [1, 3])
                self.assertEqual(quote(record, "without_ball")["net_cost"], "15")
                self.assertEqual(quote(record, "weld")["net_cost"], "10")
                self.assertEqual(quote(record)["net_cost"], "20")
                self.assertEqual(suggested_line_category(record["items"][-1]), "衬套组件")
                self.assertEqual(record, before)

    def test_old_bushing_heading_does_not_absorb_independent_options_or_ambiguous_totals(self):
        record = sheet(*(("衬套", name, price) for name, price in (
            ("管件", 2), ("冲压工费", 4), ("电泳", 8), ("内袋", 1), ("纸箱", 2), ("成品运费", 4))))
        result = quote(record, "without_bushing", inner=True, outer=True, freight=True)
        self.assertEqual(result["net_cost"], "17", result["problem"])
        self.assertEqual([row["index"] for row in result["included_lines"]], [1, 5, 6, 7])
        self.assertEqual([suggested_line_category(item) for item in record["items"][1:]],
                         ["衬套组件"] * 3 + ["内包装", "外包装", "成品运费"])
        for group, name in (("衬套", "衬套及球头"), ("衬套", "供应商运费"), ("衬套", "本体电泳"),
                            ("配件", "安装工费"), ("球头1", "球座"), ("衬套", "成品总装"), ("衬套", "球头"),
                            ("胶套", "安装球头")):
            with self.subTest(group=group, name=name):
                ambiguous = sheet(("衬套组件", "大衬套", 3), (group, name, 5))
                self.assertIn("第3行", quote(ambiguous, "without_bushing")["problem"])
                if group in ("衬套", "胶套"):
                    self.assertEqual(suggested_line_category(ambiguous["items"][-1]), "")
        record["items"][2]["quote_role"] = "weld"
        self.assertEqual(quote(record, "without_bushing")["net_cost"], "14")

    def test_legacy_bushing_heading_does_not_prove_unknown_packaging_is_product_cost(self):
        record = sheet(("衬套", "管件", 3), ("衬套", "木箱", 2), ("衬套", "PE袋", 4),
                       ("内包装", "内袋", 1), ("外包装", "纸箱", 1))
        self.assertEqual(quote(record, "without_bushing", inner=True, outer=True)["net_cost"], "18")
        self.assertIn("第3行", quote(record, "without_bushing", inner=True)["problem"])
        self.assertEqual([suggested_line_category(item) for item in record["items"][2:4]], ["", ""])
        self.assertEqual(suggested_line_category({"category": "", "name": "衬套"}), "衬套组件")

    def test_shared_packaging_labor_follows_either_option_exactly_once(self):
        for name in ("内外包装工费", "内包装工费", "外包装工费", "包装工费"):
            with self.subTest(name=name):
                record = sheet(("内包装", "内袋", 1), ("外包装", "纸箱", 2), ("包装公共工费", name, 3))
                amounts = [quote(record, inner=i, outer=o)["net_cost"] for i, o in
                           ((False, False), (True, False), (False, True), (True, True))]
                self.assertEqual(amounts, ["10", "14", "15", "16"])
                self.assertEqual(suggested_line_category(record["items"][-1]), "包装公共工费")
                self.assertEqual(line_quote_role({"category": "包装工时", "category_group": "包装公共工费",
                                                  "name": name}), "packing_shared")

    def test_shared_packaging_does_not_turn_mixed_charges_into_common_labor(self):
        for name in ("内外包装合计", "内盒+外箱", "外箱含运费", "包装工费含运费", "主板+外箱", "供应商运费"):
            with self.subTest(name=name):
                record = sheet(("内包装", "内袋", 1), ("外包装", "纸箱", 2), ("包装公共工费", name, 3))
                self.assertIn("第4行", quote(record, "weld", outer=True)["problem"])
                self.assertEqual(suggested_line_category(record["items"][-1]), "")
        record = sheet(("内包装", "内袋", 1), ("外包装", "纸箱", 2), ("包装公共工费", "内外包装工费", 3))
        record["items"][-1]["quote_role"] = "outer"
        self.assertEqual(quote(record, inner=True)["net_cost"], "11")

    def test_custom_group_requires_the_same_role_without_the_manual_assignment(self):
        entry = {"id": uuid4().hex, "name": "支架加工", "group_key": "焊接组件", "active": True, "keywords": []}
        catalog = CategoryCatalog([entry])
        row = {"category": "支架", "category_id": entry["id"], "category_group": "焊接组件", "quote_role": "weld"}
        self.assertEqual(suggested_line_category({**row, "name": "主板"}, catalog=catalog), "支架加工")
        self.assertEqual(suggested_line_category({**row, "name": "电泳"}, catalog=catalog), "")


class CopyCategoryRegressionsTest(WebAppTestBase):
    def test_copy_requires_review_only_if_removing_the_manual_role_changes_the_quote(self):
        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        service = self.web.app.extensions["costing_service"]
        code = "COPY-" + uuid4().hex[:8]
        old = service.create({"code": code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10", "quote_role": "weld"},
            {"category": "焊接组件", "name": "电泳", "amount": "2", "quote_role": "weld"},
            {"category": "外包装", "name": "内盒+外箱", "amount": "3", "quote_role": "outer"},
            {"category": "衬套组件", "name": "内袋", "amount": "1", "quote_role": "assembly"},
            {"category": "衬套", "name": "焊接工费", "amount": "4"},
        ]}, actor="test", source="excel")
        page = self.client.get("/costs/new?copy=" + old["id"]).get_data(as_text=True)
        draft = json.loads(unescape(re.findall(r'data-record="([^"]+)"', page)[0]))
        self.assertEqual([row["category"] for row in draft["items"]], ["焊接组件", "", "", "", "衬套组件"])
        self.assertTrue(all("quote_role" not in row for row in draft["items"]))
        self.assertEqual([row["line_total"] for row in draft["items"]], ["10", "2", "3", "1", "4"])
        token = re.findall(r'name="csrf_token" value="([^"]+)"', page)[0]
        response = self.client.post("/costs/new", json={**draft, "code": code + "-COPY"},
                                    headers={"Accept": "application/json", "X-CSRF-Token": token})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["field"], "items.1.category")
        self.assertEqual(service.get(old["id"]), old)
