from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import unittest

from app.modules.costing.domain import CostingValidationError, calculate_cost, with_pricing
from app.modules.costing.quote_scenarios import Scope, scope_quote


class CostingPricingTest(unittest.TestCase):
    @staticmethod
    def sheet(amount="100", **overrides):
        return {"code": "KTESTLA", "kind": "arm", "items": [{"name": "材料", "amount": amount}], **overrides}

    def test_minimum_reserves_management_and_profit_then_applies_tax_multiplier(self):
        result = calculate_cost(self.sheet())
        self.assertEqual(result["net_cost"], "100")
        self.assertEqual(result["minimum_tax_price"], "137.5")
        self.assertEqual(result["suggested_tax_price"], "137.5")
        self.assertIsNone(result["suggested_tax_price_override"])
        self.assertEqual(Decimal(result["minimum_tax_price"]) / Decimal("1.1") * Decimal("0.8"), Decimal("100"))

    def test_minimum_uses_approved_cost_after_actual_scrap_credit(self):
        result = calculate_cost(self.sheet(approved_cost="90", scrap_credit="10", theoretical_scrap="25"))
        self.assertEqual(result["calculated_cost"], "100")
        self.assertEqual(result["net_cost"], "80")
        self.assertEqual(result["minimum_tax_price"], "110")

    def test_minimum_rounds_only_after_tax_multiplier_without_rounding_cost(self):
        result = calculate_cost(self.sheet("1.001"))
        self.assertEqual(result["net_cost"], "1.001")
        # Rounding 1.001 / 0.8 first would yield 1.39 after tax; the correct final-only rounding is 1.38.
        self.assertEqual(result["minimum_tax_price"], "1.38")
        precise = with_pricing({"net_cost": "0.33333333333333333333333333333333333333333333333333"})
        self.assertEqual(precise["minimum_tax_price"], "0.46")

    def test_exact_cent_boundary_survives_repeating_carton_fractions_without_hiding_real_overages(self):
        for mode in ("legacy", "auto"):
            for fixed, carton, expected in (("80", "8", "111"), ("80", "11.6", "111.45"),
                                            ("80.000000000000000001", "8", "111.01"),
                                            ("79.999999999999999999", "8", "111")):
                with self.subTest(mode=mode, fixed=fixed, carton=carton):
                    sheet = self.sheet(fixed, scrap_mode=mode)
                    sheet["items"].append(dict(name="纸箱", mode="package", unit_price=carton, quantity="11", strap_rate="0"))
                    result = calculate_cost(sheet)
                    self.assertEqual(result["minimum_tax_price"], expected)
                    summary = {"net_cost": result["net_cost"], "scrap_mode": mode}
                    self.assertEqual(with_pricing(summary)["suggested_tax_price"], expected)

    def test_multiple_cartons_are_summed_before_rounding_in_both_cost_and_supply_scope(self):
        for mode in ("legacy", "auto"):
            for fixed, expected in (("80", "112.75"), ("80.000000000000000001", "112.76"),
                                    ("79.999999999999999999", "112.75")):
                items = [{"name": "主板", "amount": fixed}]
                items.extend(dict(name=name, mode="package", unit_price=price, quantity=quantity,
                                  strap_rate="0", quote_role=role)
                             for name, price, quantity, role in (("内盒", "2", "3", "inner"),
                                                                 ("中箱", "4", "6", "outer"),
                                                                 ("外箱", "8", "12", "outer")))
                for order in (items, items[::-1]):
                    with self.subTest(mode=mode, fixed=fixed, first=order[0]["name"]):
                        result = calculate_cost(self.sheet(items=order, scrap_mode=mode))
                        scope = scope_quote(result, Scope(ecoat=False, freight=False), details=True)
                        for record in (result, scope):
                            self.assertEqual(record["minimum_tax_price"], expected)
                            self.assertEqual(Decimal(record["net_cost"]), Decimal(fixed) + 2)
                        self.assertEqual(result["suggested_tax_price"], expected)

    def test_carton_strap_shares_preserve_overrides_and_historical_scope_amounts(self):
        # The strap length is 20 cm. At 5 per metre, each carton costs 2 in total.
        cartons = [dict(name="外箱", mode="package", quote_role="outer", unit_price="1", quantity="3",
                        length="1", width="1", height="1", strap_rate="5") for _ in range(3)]
        sheet = self.sheet("80", approved_cost="90", scrap_credit="10", suggested_tax_price_override="120")
        sheet["items"].extend(cartons)
        result = calculate_cost(sheet)
        self.assertEqual((result["calculated_cost"], result["net_cost"], result["minimum_tax_price"],
                          result["suggested_tax_price"]), ("82", "80", "110", "120"))
        historical = calculate_cost(self.sheet(items=[sheet["items"][0], cartons[0]]))
        historical["items"][1]["line_total"] = "2.5"
        scope = scope_quote(historical, Scope(ecoat=False, inner=False, freight=False), details=True)
        self.assertEqual(scope["net_cost"], "82.5")

    def test_manual_price_survives_cost_changes_and_blank_returns_to_automatic(self):
        original = calculate_cost(self.sheet(suggested_tax_price_override="130.1234"))
        changed = calculate_cost({**original, "items": [{"name": "材料", "amount": "120"}]})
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
        for data in (self.sheet(None), self.sheet("1", scrap_credit="2")):
            with self.subTest(data=data):
                result = calculate_cost(data)
                self.assertIsNone(result["minimum_tax_price"])
                self.assertIsNone(result["suggested_tax_price"])
                manual = calculate_cost({**data, "suggested_tax_price_override": "2.5"})
                self.assertIsNone(manual["minimum_tax_price"])
                self.assertEqual(manual["suggested_tax_price"], "2.5")

    def test_legacy_read_enrichment_preserves_source_versions_and_input(self):
        legacy = {
            "id": "stable-id", "code": "KTESTLA", "net_cost": "19.783652", "version": 7,
            "updated_at": "2026-11-05T00:00:00Z", "source_info": {"sheet": "摆臂成本核算"},
            "items": [{"id": "stable-line-id", "amount": "19.783652"}],
        }
        before = deepcopy(legacy)
        result = with_pricing(legacy)
        self.assertEqual(legacy, before)
        self.assertEqual({key: result[key] for key in legacy}, legacy)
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
