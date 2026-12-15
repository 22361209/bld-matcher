"""Financial boundaries for component sales and their use inside an assembly."""
from decimal import Decimal, ROUND_CEILING
from itertools import product
import unittest

from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import calculate_cost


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
                self.assertEqual(r["minimum_tax_price"], "17.19")

    def test_optional_charges_and_zero_are_independent_on_both_components(self):
        for kind, group, name in KINDS:
            for amounts in product((None, 0, 1), (None, 0, 2), (None, 0, 3), (None, 0, 4)):
                rows = [line(*fee, a) for fee, a in zip(FEES, amounts) if a is not None]
                record = sheet(kind, group, name, *rows)
                net = Decimal(10 + sum(row["amount"] for row in rows))
                price = (net * Decimal("1.375")).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                self.assertEqual((Decimal(record["net_cost"]), Decimal(record["minimum_tax_price"])), (net, price))
                self.assertEqual(manufacturing_cost(record), "10")

    def test_absent_zero_and_blank_freight_leave_other_amounts_unchanged(self):
        for k in KINDS:
            for rows in ([], [line("成品运费", "运费", "0")]):
                r = sheet(*k, *rows, suggested_tax_price_override="20")
                self.assertEqual(r["minimum_tax_price"], "13.75")
            incomplete = sheet(*k, line("成品运费", "运费", ""), suggested_tax_price_override="20")
            self.assertEqual(incomplete["minimum_tax_price"], "13.75")
            self.assertIsNone(incomplete["items"][-1]["line_total"])
            self.assertEqual(incomplete["suggested_tax_price"], "20")
            self.assertEqual(manufacturing_cost(incomplete), "10")
        arm = sheet("arm", "焊接组件", "主板")
        self.assertEqual(arm["minimum_tax_price"], "13.75")

    def test_only_the_explicit_split_can_allocate_surface_packaging_and_freight(self):
        for label in ("外箱+电泳+成品运费", "主板含运费", "PE袋+木箱", "内外包装合价", "球头和衬套"):
            for category, manufacturing in (("外包装", "10"), ("球头组件", "17")):
                for mode in ("fixed", "estimate"):
                    with self.subTest(label=label, group=category, mode=mode):
                        r = sheet(*KINDS[0], dict(line(category, label, 7), mode=mode))
                        self.assertEqual((r["net_cost"], manufacturing_cost(r)), ("17", manufacturing))
                        self.assertEqual(r["minimum_tax_price"], "23.38")
        split = sheet(*KINDS[0], line("外包装", "纸箱", 1), line("球头组件", "电泳", 4), line("成品运费", "运费", 2))
        self.assertEqual((split["net_cost"], manufacturing_cost(split)), ("17", "14"))
        self.assertEqual(split["minimum_tax_price"], "23.38")

    def test_body_and_final_assembly_follow_saved_groups(self):
        rows = [line("焊接组件", "加强板", 10), line("球头组件", "球头", 5)]
        for group, mode in product(("焊接组件", "成品总装"), ("fixed", "estimate")):
            combined = dict(line(group, "主板+成品总装工费", 7), mode=mode)
            r = calculate_cost({"code": "ARM", "items": [*rows, combined]})
            self.assertEqual(r["items"][-1]["category"], group)
            self.assertEqual((r["net_cost"], manufacturing_cost(r)), ("22", "22"))
        rows.extend((line("焊接组件", "主板不含运费", 5), line("成品总装", "成品总装工费", 2)))
        r = calculate_cost({"code": "ARM", "items": rows})
        self.assertEqual(r["net_cost"], "22")
        self.assertEqual(r["minimum_tax_price"], "30.25")

    def test_separate_estimates_count_once_in_delivery(self):
        r = sheet(*KINDS[0], dict(line("外包装", "纸箱", "1.20"), mode="estimate"),
                  dict(line("成品运费", "发运", "1.80"), mode="estimate"))
        self.assertEqual((r["net_cost"], r["minimum_tax_price"]), ("13", "17.88"))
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
                    self.assertEqual((r["net_cost"], r["minimum_tax_price"]), ("11", "15.13"))
