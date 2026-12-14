from copy import deepcopy
from decimal import Decimal, ROUND_CEILING
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.modules.costing.domain import calculate_cost
from app.modules.costing.quote_scenarios import OPTIONS, Scope, scope_quote
from app.modules.costing.repository import SQLiteCostingRepository, initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing.values import CostingValidationError


def model(**overrides):
    return calculate_cost({
        "code": "COST-Q1", "kind": "arm", "approved_cost": "100", "suggested_tax_price_override": "180",
        "items": [
            {"category": "焊接组件", "name": "主板", "amount": "12.345"},
            {"category": "本体表面处理", "name": "电泳", "amount": "2"},
            {"category": "衬套组件", "name": "内部胶套", "amount": "3"},
            {"category": "球头组件", "name": "球座", "amount": "4"},
            {"category": "内包装", "name": "内袋", "amount": "0.5"},
            {"category": "外包装", "name": "纸箱", "spec": "64×31×26", "amount": "1"},
            {"category": "成品运费", "name": "运费", "mode": "freight", "unit_price": ".8", "weight": "2.5"},
        ],
        **overrides,
    })


def quote(sheet, **flags):
    return scope_quote(sheet, Scope(**flags), details=True)


class CostingQuoteScenariosTest(TestCase):
    def test_all_32_combinations_and_full_sheet_approved_price(self):
        sheet = model()
        before = deepcopy(sheet)
        for stage, bits in product(("finished", "weld"), product((False, True), repeat=4)):
            with self.subTest(stage=stage, bits=bits):
                scope = Scope(stage=stage, **dict(zip(OPTIONS, bits, strict=True)))
                data = scope_quote(sheet, scope, details=True)
                gross = Decimal("12.345") + (7 if stage == "finished" else 0)
                addends = (Decimal(2), Decimal(".5"), Decimal(1), Decimal(2))
                gross += sum(v for v, include in zip(addends, bits, strict=True) if include)
                if all(bits) and stage == "finished":
                    gross = Decimal(100)
                self.assertEqual(data["problem"], "")
                self.assertEqual(Decimal(data["net_cost"]), gross)
                self.assertEqual(Decimal(data["minimum_tax_price"]),
                                 (gross * Decimal("1.375")).quantize(Decimal(".01"), rounding=ROUND_CEILING))
                self.assertEqual({row["index"] for row in data["included_lines"]} & {3, 4}, {3, 4} if stage == "finished" else set())
        self.assertEqual(sheet, before)
        self.assertEqual(sheet["suggested_tax_price"], "180")

    def test_component_quotes_include_general_assembly_and_follow_each_optional_charge(self):
        sheet = model(items=[
            {"category": "焊接组件", "name": "球头支架", "amount": "10"},
            {"category": "本体表面处理", "name": "喷塑", "amount": "2"},
            {"category": "衬套组件", "name": "橡胶件", "amount": "3"},
            {"category": "衬套组件", "name": "压装工费", "amount": "0.5"},
            {"category": "球头组件", "name": "球座", "amount": "4"},
            {"category": "球头组件", "name": "电泳", "amount": "1"},
            {"category": "成品总装", "name": "总装人工", "amount": "6"},
            {"category": "内包装", "name": "内盒", "amount": "0.2"},
            {"category": "外包装", "name": "打包带", "amount": "0.3"},
            {"category": "包装公共工费", "name": "包装工费", "amount": "0.4"},
            {"category": "成品运费", "name": "送货", "amount": "0.5"},
        ])
        before = deepcopy(sheet)
        expected = {
            "without_ball": ("整件（不带球头）", "19.5", {1, 3, 4, 7}),
            "without_bushing": ("整件（不带衬套）", "21", {1, 5, 6, 7}),
        }
        for stage, bits in product(expected, product((False, True), repeat=4)):
            label, base, lines = expected[stage]
            scope = Scope.from_query({"stage": [stage], **{k: ["1"] for k, flag in zip(OPTIONS, bits) if flag}})
            with self.subTest(stage=stage, bits=bits):
                result = scope_quote(sheet, scope, details=True)
                self.assertEqual(result["problem"], "")
                self.assertTrue(result["label"].startswith(label))
                self.assertIn("本体表面处理（电泳等）", result["label"])
                chosen = {i for i, flag in zip((2, 8, 9, 11), bits) if flag}
                if scope.inner or scope.outer:
                    chosen.add(10)
                gross = Decimal(base) + sum(Decimal(sheet["items"][i - 1]["amount"]) for i in chosen)
                self.assertEqual(Decimal(result["net_cost"]), gross)
                self.assertEqual(Decimal(result["minimum_tax_price"]),
                                 (gross * Decimal("1.375")).quantize(Decimal(".01"), rounding=ROUND_CEILING))
                self.assertEqual({row["index"] for row in result["included_lines"]}, lines | chosen)
                self.assertEqual({row["role_label"] for row in result["included_lines"] if row["index"] in lines - {1}},
                                 {"成品总装", "衬套组件" if stage == "without_ball" else "球头组件"})
        self.assertEqual(quote(sheet)["net_cost"], "100")
        self.assertEqual(quote(sheet, stage="weld", **dict.fromkeys(OPTIONS, False))["net_cost"], "10")
        self.assertEqual(sheet, before)

    def test_omission_requires_an_actual_category_and_welded_body(self):
        base = {"name": "主板", "category": "焊接组件", "amount": "10"}
        for stage, group in (("without_ball", "球头组件"), ("without_bushing", "衬套组件")):
            scope = Scope(stage, False, False, False, False)
            missing = model(items=[base])
            self.assertIn(group, scope_quote(missing, scope, details=True)["problem"])
            bodyless = model(items=[dict(base, category=group)])
            self.assertIn("焊接本体", scope_quote(bodyless, scope, details=True)["problem"])
            self.assertIsNone(scope_quote(missing, scope, details=False)["minimum_tax_price"])

    def test_query_protocol_and_read_only_paginated_public_projection(self):
        self.assertEqual(Scope.from_query({"stage": ["weld"], "inner": ["1"], "outer": ["0"]}),
                         Scope("weld", False, True, False, False))
        for query in ({"other": ["1"]}, {"stage": ["bad"]}, {"stage": ["finished"], "inner": ["1", "0"]},
                      {"stage": ["finished"], "ecoat": ["yes"]}):
            with self.assertRaises(CostingValidationError):
                Scope.from_query(query)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.sqlite"
            initialize_costing_database(path)
            service = CostingService(path)
            records = [service.create(model(code=code, kind=kind), actor="tester") for code, kind in (
                ("A1", "arm"), ("A2", "arm"), ("A3", "ball"))]
            expected_versions = [(len(service.revisions(r["id"])), service.get(r["id"])) for r in records]
            with patch.object(SQLiteCostingRepository, "get_many", autospec=True, side_effect=SQLiteCostingRepository.get_many) as many:
                result = service.list(page_size=2, page=2, quote_scope=Scope(stage="weld"), summary_only=True)
                self.assertEqual(list(result["quotes"]), ["A3"])
                self.assertIn("不适用", result["quotes"]["A3"]["problem"])
                self.assertEqual(many.call_count, 1)
                self.assertEqual(many.call_args.args[1], [records[-1]["id"]])
            result = service.list(quote_scope=Scope(), summary_only=True)["quotes"]
            for value in result.values():
                self.assertEqual(set(value), {"label", "problem", "minimum_tax_price"})
                self.assertNotIn("内部胶套", json.dumps(value, ensure_ascii=False))
            self.assertNotIn("quotes", service.list())
            self.assertEqual(expected_versions, [(len(service.revisions(r["id"])), service.get(r["id"])) for r in records])
