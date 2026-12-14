"""Financial boundaries for component sales and their use inside an assembly."""
from decimal import Decimal, ROUND_CEILING
from itertools import product
import unittest

from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import calculate_cost
from app.modules.costing.quote_scenarios import Scope, scope_quote


KINDS = (("ball", "球头组件", "球销"), ("bushing", "衬套组件", "内管"))
FEES = (("内包装", "内袋"), ("外包装", "纸箱"), ("包装公共工费", "包装工费"), ("成品运费", "成品运费"))


def line(group, name, amount):
    return {"category": group, "name": name, "amount": amount}


def sheet(kind, group, name, *fees, **extra):
    return calculate_cost({"kind": kind, "code": "QA", "items": [line(group, name, 10), *fees], **extra})


class DeliveryRulesTest(unittest.TestCase):
    def test_boxing_fee_is_shared_unless_explicitly_dedicated(self):
        for kind, group, name in KINDS:
            for assigned in ("包装公共工费", "内包装", "外包装"):
                r = sheet(kind, group, name, line(assigned, "装箱费", 2), line("成品运费", "运费", 1),
                          scrap_credit_override="0.5")
                self.assertEqual((r["net_cost"], manufacturing_cost(r)), ("12.5", "9.5"))
                for i, o, f in product((False, True), repeat=3):
                    q = scope_quote(r, Scope(inner=i, outer=o, freight=f), details=True)
                    packing = {"内包装": i, "外包装": o}.get(assigned, i or o)
                    self.assertEqual(q["net_cost"], str(9.5 + 2 * packing + f))
                    self.assertEqual([row["index"] for row in q["included_lines"]],
                                     [1] + ([2] if packing else []) + ([3] if f else []))

    def test_optional_charges_and_zero_are_independent_on_both_components(self):
        for kind, group, name in KINDS:
            for amounts in product((None, 0, 1), (None, 0, 2), (None, 0, 3), (None, 0, 4)):
                rows = [line(*fee, a) for fee, a in zip(FEES, amounts) if a is not None]
                record = sheet(kind, group, name, *rows)
                for i, o, f in product((False, True), repeat=3):
                    fee_lines = [line(*fee, a) for fee, a, keep in zip(FEES, amounts, (i, o, i or o, f))
                                 if a is not None and keep]
                    net = Decimal(10 + sum(row["amount"] for row in fee_lines))
                    price = (net * Decimal("1.375")).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                    scope = Scope(inner=i, outer=o, freight=f)
                    quote = scope_quote(record, scope, details=True)
                    self.assertFalse(quote["problem"], (kind, amounts, scope))
                    self.assertEqual([r["name"] for r in quote["included_lines"]], [name, *(r["name"] for r in fee_lines)])
                    self.assertEqual((Decimal(quote["net_cost"]), Decimal(quote["minimum_tax_price"])), (net, price))
                    public = scope_quote(record, scope, details=False)
                    self.assertEqual(public["minimum_tax_price"], quote["minimum_tax_price"])
                    self.assertNotIn("included_lines", public)

    def test_absent_and_zero_freight_keep_the_detail_total_but_blank_freight_blocks_it(self):
        for k in KINDS:
            for rows in ([], [line("成品运费", "运费", "0")]):
                r = sheet(*k, *rows, suggested_tax_price_override="20")
                for s in (Scope(), Scope(inner=False), Scope(inner=False, outer=False, freight=False)):
                    self.assertEqual(scope_quote(r, s, details=True)["minimum_tax_price"], "13.75")
            incomplete = sheet(*k, line("成品运费", "运费", ""), suggested_tax_price_override="20")
            self.assertIsNone(incomplete["minimum_tax_price"])
            self.assertEqual(incomplete["suggested_tax_price"], "20")
            self.assertIsNone(scope_quote(incomplete, Scope(), details=True)["minimum_tax_price"])
            self.assertEqual(scope_quote(incomplete, Scope(freight=False), details=True)["net_cost"], "10")
        arm = sheet("arm", "焊接组件", "主板")
        self.assertIn("运费", scope_quote(arm, Scope(), details=True)["problem"])

    def test_only_the_explicit_split_can_allocate_surface_packaging_and_freight(self):
        for label in ("外箱+电泳+成品运费", "主板含运费", "PE袋+木箱", "内外包装合价", "球头和衬套"):
            for category, manufacturing in (("外包装", "10"), ("球头组件", "17")):
                for mode in ("fixed", "estimate"):
                    with self.subTest(label=label, group=category, mode=mode):
                        r = sheet(*KINDS[0], dict(line(category, label, 7), mode=mode))
                        self.assertEqual((r["net_cost"], manufacturing_cost(r)), ("17", manufacturing))
                        q = scope_quote(r, Scope(outer=False), details=True)
                        self.assertEqual(q["net_cost"], manufacturing)
        split = sheet(*KINDS[0], line("外包装", "纸箱", 1), line("球头组件", "电泳", 4), line("成品运费", "运费", 2))
        self.assertEqual((split["net_cost"], manufacturing_cost(split)), ("17", "14"))
        for ecoat in (True, False):
            q = scope_quote(split, Scope("finished", ecoat, False, False, False), details=True)
            self.assertEqual((q["net_cost"], q["minimum_tax_price"]), ("14", "19.25"))

    def test_body_and_final_assembly_are_priced_separately(self):
        rows = [line("焊接组件", "加强板", 10), line("球头组件", "球头", 5)]
        for group, mode in product(("焊接组件", "成品总装"), ("fixed", "estimate")):
            combined = dict(line(group, "主板+成品总装工费", 7), mode=mode)
            r = calculate_cost({"code": "ARM", "items": [*rows, combined]})
            quote = scope_quote(r, Scope("weld", False, False, False, False), details=True)
            self.assertEqual(quote["net_cost"], "17" if group == "焊接组件" else "10")
        rows.extend((line("焊接组件", "主板不含运费", 5), line("成品总装", "成品总装工费", 2)))
        r = calculate_cost({"code": "ARM", "items": rows})
        self.assertEqual(r["net_cost"], "22")
        q = scope_quote(r, Scope("weld", False, False, False, False), details=True)
        self.assertEqual((q["net_cost"], q["minimum_tax_price"]), ("15", "20.63"))

    def test_separate_estimates_follow_each_selected_delivery_option(self):
        r = sheet(*KINDS[0], dict(line("外包装", "纸箱", "1.20"), mode="estimate"),
                  dict(line("成品运费", "发运", "1.80"), mode="estimate"))
        for outer, freight, expected in ((False, False, "10"), (False, True, "11.8"),
                                         (True, False, "11.2"), (True, True, "13")):
            q = scope_quote(r, Scope(outer=outer, freight=freight), details=True)
            self.assertEqual(q["net_cost"], expected)
        self.assertEqual(manufacturing_cost(r), "10")

    def test_names_and_annotations_do_not_reclassify_or_block_the_selected_group(self):
        for name in ("主板 KA8057L", "球座 28C-3", "焊接辅料（每件）", "气泡袋", "焊接管", "内衬套",
                     "外包加工（冲压）", "镀锌费", "外包装人工费（左）", "打包带", "客户快递费"):
            for category, expected in (("焊接组件", "11"), ("球头组件", "11"), ("衬套组件", "11"),
                                       ("成品总装", "11"), ("内包装", "10"), ("外包装", "10"),
                                       ("包装公共工费", "10"), ("成品运费", "10")):
                with self.subTest(name=name, category=category):
                    r = sheet(*KINDS[1], line(category, name, 1))
                    self.assertEqual(r["items"][1]["category"], category)
                    self.assertEqual(manufacturing_cost(r), expected)
                    quote = scope_quote(r, Scope(inner=False, outer=False, freight=False), details=True)
                    self.assertEqual(quote["net_cost"], expected)
