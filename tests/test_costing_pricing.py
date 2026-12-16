from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
from itertools import product
from math import ceil
import unittest

from app.modules.costing.domain import CostingValidationError, calculate_cost, with_pricing


class CostingPricingTest(unittest.TestCase):
    def test_carton_and_strap_have_independent_inputs_and_share_exact_division(self):
        box = dict(category="外包装", name="纸箱", mode="package", unit_price="8", units_per_box="11",
                   length="20", width="10", height="10", strap_rate="0.5")

        def calculate(**changes):
            return calculate_cost(dict(code="QA", items=[dict(box, **changes)]))

        for key in ("length", "width", "height", "strap_rate"):
            with self.subTest(key=key):
                record = calculate(**{key: None})
                row, = record["items"]
                self.assertIsNone(row[key])
                self.assertTrue(row["issues"])
                self.assertEqual((row["line_total_fraction"], record["minimum_tax_price"]), ("8/11", "1"))
        zero = calculate(length=None, strap_rate="0")
        self.assertEqual(zero["items"][0]["issues"], [])
        self.assertNotIn("carton_basis", zero)
        self.assertEqual(calculate(length=None, unit_price="0")["minimum_tax_price"], "0")
        for key in ("unit_price", "units_per_box"):
            record = calculate(**{key: None}, length=None)
            self.assertIsNone(record["items"][0]["line_total"])
            self.assertIsNone(record["minimum_tax_price"])
        for invalid in (dict(units_per_box=0), dict(strap_rate="-1"), dict(width="-1"),
                        dict(unit_price="1000000000000", units_per_box="0.1")):
            with self.assertRaises(CostingValidationError):
                calculate(length=None, **invalid)

    def test_exact_fraction_prices_across_package_counts_and_cent_boundaries(self):
        # Compare the exact total and the final cent against an independent calculation.
        prices = ("0.01", "10.07", "80", "79.999999999999999999", "80.000000000000000001")
        counts = (1, 3, 6, 7, 11, 12, 16, 24, 33, 100)
        checked = 0
        for price, count, reverse, override in product(prices, counts, (False, True), (None, "0")):
            rows = [
                {"category": "焊接组件", "name": "主板", "amount": price},
                {"category": "衬套组件", "name": "电泳", "amount": "0.16"},
                {"category": "球头组件", "name": "球座", "amount": "1.92"},
                {"category": "成品总装", "name": "安装工费", "amount": "0.08"},
                {"category": "本体表面处理", "name": "喷塑", "amount": "0.32"},
                {"category": "内包装", "name": "内盒", "mode": "unit", "unit_price": "0.20", "quantity": "3"},
                {"category": "外包装", "name": "外箱", "mode": "package", "unit_price": "8",
                 "units_per_box": str(count), "strap_rate": "0"},
                {"category": "成品运费", "name": "成品运费", "amount": "0.64"},
                {"category": "包装公共工费", "name": "包装工费", "amount": "0.24"},
            ]
            amounts = (Fraction(price), Fraction(16, 100), Fraction(192, 100), Fraction(8, 100), Fraction(32, 100),
                       Fraction(3, 5), Fraction(8, count), Fraction(64, 100), Fraction(24, 100))
            if reverse:
                rows.reverse()
            record = calculate_cost({"code": "QA", "kind": "arm", "items": rows, "scrap_credit_override": override,
                                     "suggested_tax_price_override": "165"})
            total = sum(amounts)
            minimum = Fraction(ceil(total * Fraction(110, 80) * 100), 100)
            case = (price, count, reverse, override)
            self.assertEqual(Fraction(record["minimum_tax_price"]), minimum, case)
            self.assertEqual(Fraction(record.get("net_cost_fraction") or record["net_cost"]), total, case)
            checked += 1
            self.assertEqual(record["suggested_tax_price"], "165")
        self.assertEqual(checked, 200)

    @staticmethod
    def sheet(amount="100", **overrides):
        return {"code": "KTESTLA", "kind": "arm", "items": [{"category": "焊接组件", "name": "材料", "amount": amount}], **overrides}

    def test_minimum_reserves_management_and_profit_then_applies_tax_multiplier(self):
        result = calculate_cost(self.sheet())
        self.assertEqual(result["net_cost"], "100")
        self.assertEqual(result["minimum_tax_price"], "137.5")
        self.assertEqual(result["suggested_tax_price"], "137.5")
        self.assertIsNone(result["suggested_tax_price_override"])
        self.assertEqual(Decimal(result["minimum_tax_price"]) / Decimal("1.1") * Decimal("0.8"), Decimal("100"))

    def test_minimum_deducts_actual_scrap_once_from_details_ignoring_supplied_totals(self):
        result = calculate_cost(self.sheet(calculated_cost="90", effective_cost="90", net_cost="80",
                                           minimum_tax_price="110", scrap_credit_override="10"))
        self.assertEqual(result["calculated_cost"], "100")
        self.assertEqual(result["effective_cost"], "100")
        self.assertEqual(result["net_cost"], "90")
        self.assertEqual(result["minimum_tax_price"], "123.75")

    def test_minimum_rounds_only_after_tax_multiplier_without_rounding_cost(self):
        result = calculate_cost(self.sheet("1.001"))
        self.assertEqual(result["net_cost"], "1.001")
        # Rounding 1.001 / 0.8 first would yield 1.39 after tax; the correct final-only rounding is 1.38.
        self.assertEqual(result["minimum_tax_price"], "1.38")
        precise = with_pricing({"net_cost": "0.33333333333333333333333333333333333333333333333333"})
        self.assertEqual(precise["minimum_tax_price"], "0.46")

    def test_exact_cent_boundary_survives_repeating_carton_fractions_without_hiding_real_overages(self):
        for override in (None, "0"):
            for fixed, carton, expected in (("80", "8", "111"), ("80", "11.6", "111.45"),
                                            ("80.000000000000000001", "8", "111.01"),
                                            ("79.999999999999999999", "8", "111")):
                with self.subTest(override=override, fixed=fixed, carton=carton):
                    sheet = self.sheet(fixed, scrap_credit_override=override)
                    sheet["items"].append(dict(name="纸箱", category="外包装", mode="package", unit_price=carton, units_per_box="11", strap_rate="0"))
                    result = calculate_cost(sheet)
                    self.assertEqual(result["minimum_tax_price"], expected)
                    summary = {"net_cost": result["net_cost"], "net_cost_fraction": result.get("net_cost_fraction")}
                    self.assertEqual(with_pricing(summary)["suggested_tax_price"], expected)

    def test_multiple_cartons_are_summed_before_rounding(self):
        for override in (None, "0"):
            for fixed, expected in (("80", "112.75"), ("80.000000000000000001", "112.76"),
                                    ("79.999999999999999999", "112.75")):
                items = [{"category": "焊接组件", "name": "主板", "amount": fixed}]
                items.extend(dict(name=name, mode="package", unit_price=price, units_per_box=count,
                                  strap_rate="0", category="外包装")
                             for name, price, count in (("小纸箱", "2", "3"), ("中箱", "4", "6"), ("外箱", "8", "12")))
                for order in (items, items[::-1]):
                    with self.subTest(override=override, fixed=fixed, first=order[0]["name"]):
                        result = calculate_cost(self.sheet(items=order, scrap_credit_override=override))
                        self.assertEqual(result["minimum_tax_price"], expected)
                        self.assertEqual(Decimal(result["net_cost"]), Decimal(fixed) + 2)
                        self.assertEqual(result["suggested_tax_price"], expected)

    def test_carton_strap_shares_preserve_overrides_and_reject_inconsistent_totals(self):
        # The strap length is 20 cm. At 5 per metre, each carton costs 2 in total.
        cartons = [dict(name="外箱", mode="package", category="外包装", unit_price="1", units_per_box="3",
                        length="1", width="1", height="1", strap_rate="5") for _ in range(3)]
        sheet = self.sheet("80", scrap_credit_override="10", suggested_tax_price_override="120")
        sheet["items"].extend(cartons)
        result = calculate_cost(sheet)
        self.assertEqual((result["calculated_cost"], result["net_cost"], result["minimum_tax_price"],
                          result["suggested_tax_price"]), ("82", "72", "99", "120"))
        for carton in cartons:
            carton["line_total"] = "2.5"
        recalculated = calculate_cost(self.sheet(items=[sheet["items"][0], *cartons]))
        self.assertEqual((recalculated["net_cost"], recalculated["minimum_tax_price"]), ("82", "112.75"))

    def test_manual_price_survives_cost_changes_and_blank_returns_to_automatic(self):
        original = calculate_cost(self.sheet(suggested_tax_price_override="130.1234"))
        changed = calculate_cost({**original, "items": [{"category": "焊接组件", "name": "材料", "amount": "120"}]})
        self.assertEqual(changed["minimum_tax_price"], "165")
        self.assertEqual(changed["suggested_tax_price"], "130.1234")
        self.assertEqual(changed["suggested_tax_price_override"], "130.1234")
        automatic = calculate_cost({**changed, "suggested_tax_price_override": ""})
        self.assertEqual(automatic["suggested_tax_price"], "165")
        self.assertIsNone(automatic["suggested_tax_price_override"])

    def test_zero_is_an_intentional_manual_price(self):
        result = calculate_cost(self.sheet(suggested_tax_price_override="0"))
        self.assertEqual(result["minimum_tax_price"], "137.5")
        self.assertEqual(result["suggested_tax_price"], "0")
        self.assertEqual(result["suggested_tax_price_override"], "0")
        self.assertEqual(calculate_cost(self.sheet("0"))["minimum_tax_price"], "0")

    def test_unknown_and_negative_net_cost_have_no_automatic_sale_price(self):
        for data in (self.sheet(None), self.sheet("1", scrap_credit_override="2")):
            with self.subTest(data=data):
                result = calculate_cost(data)
                self.assertIsNone(result["minimum_tax_price"])
                self.assertIsNone(result["suggested_tax_price"])
                manual = calculate_cost({**data, "suggested_tax_price_override": "2.5"})
                self.assertIsNone(manual["minimum_tax_price"])
                self.assertEqual(manual["suggested_tax_price"], "2.5")

    def test_read_enrichment_preserves_source_versions_and_input(self):
        snapshot = {
            "id": "stable-id", "code": "KTESTLA", "net_cost": "19.783652", "version": 7,
            "updated_at": "2026-11-05T00:00:00Z", "source_info": {"sheet": "摆臂成本核算"},
            "items": [{"id": "stable-line-id", "amount": "19.783652"}],
        }
        before = deepcopy(snapshot)
        result = with_pricing(snapshot)
        self.assertEqual(snapshot, before)
        self.assertEqual({key: result[key] for key in snapshot}, snapshot)
        self.assertEqual(result["minimum_tax_price"], "27.21")
        self.assertEqual(result["suggested_tax_price"], "27.21")
        self.assertIsNone(result["suggested_tax_price_override"])
        self.assertEqual(with_pricing(result), result)

    def test_derived_prices_cannot_be_overridden_as_inputs(self):
        result = calculate_cost(self.sheet(minimum_tax_price="1", suggested_tax_price="2"))
        self.assertEqual(result["minimum_tax_price"], "137.5")
        self.assertEqual(result["suggested_tax_price"], "137.5")

    def test_manual_price_validation_uses_existing_decimal_boundaries(self):
        for value in (True, "-0.01", "NaN", "Infinity", "bad", "1e1000000", "0.1234567890123456789"):
            with self.subTest(value=value), self.assertRaises(CostingValidationError) as error:
                calculate_cost(self.sheet(suggested_tax_price_override=value))
            self.assertEqual(error.exception.field, "suggested_tax_price_override")


if __name__ == "__main__":
    unittest.main()
