"""The same release guard runs for the full, quick and costing verification paths."""
from unittest import TestCase

from scripts.check_money import browser_violations, python_violations, violations


class MoneyGateTest(TestCase):
    def test_project_business_arithmetic(self):
        self.assertEqual(violations(), [], "金额计算必须使用精确分数，最终金额统一结算。")

    def test_regressions_are_blocked_without_hard_coding_a_module_name(self):
        for code in (
            "return price * quantity", "return fraction(1.1) * quantity", "return price * 1.1", "return float(price) / 3", "return round(price, 2)",
            "return price.quantize(Decimal('0.01'))", "return math.isclose(price, boundary)",
            "return Fraction(1.1) * price", "return Fraction(float(price))",
            "intermediate = quantize(price, 4)\n    return intermediate * quantity",
            "tax = Decimal('1.10')\n    return price / tax",
        ):
            with self.subTest(code=code):
                self.assertTrue(python_violations("def new_amount(price, quantity):\n    " + code))
        for code in ("Math.round(totalPrice * 100)", "amount.toFixed(2)", "parseFloat(row.unit_price)",
                     "price + Number.EPSILON", "Number(unitPrice) * qty"):
            self.assertEqual(browser_violations(code), [1])
        self.assertEqual(python_violations("def tax_price(net): return quantize(fraction(net) * 11 / 10, 2)"), [])
        self.assertEqual(browser_violations("const amount = price * 100n / weight;"), [])
        self.assertEqual(browser_violations("const size = Math.round(width);"), [])

    def test_fraction_does_not_recover_rounded_or_implicitly_divided_values(self):
        for code in (
            "return fraction(quantize(fraction(price), 2)) * quantity",
            "rounded = quantize(fraction(price), 2)\n    restored = Fraction(rounded)\n    return restored / quantity",
            "view: Decimal = decimal_view(fraction(price))\n    return fraction(view) * quantity",
            "unit = quantize(fraction(price), 2)\n    return fraction(unit or 0) * quantity",
            "unit = fraction(price / quantity)\n    return quantize(unit, 2)",
            "return price / quantity",
            "price /= quantity",
            "scale = 1 / quantity\n    return fraction(price) * fraction(scale)",
        ):
            with self.subTest(code=code):
                self.assertTrue(python_violations("def compute(price: int, quantity: int):\n    " + code))
        self.assertTrue(python_violations("amount = 100 / 3"))
        self.assertTrue(python_violations("def compute(x, y):\n    unit_price = x / y"))
        self.assertTrue(python_violations("def compute(x, y):\n    return x.price / y"))
        for code in (
            "return quantize(fraction(price) / quantity, 2)",
            "raw = Decimal('1.10')\n    return quantize(fraction(raw) / quantity, 2)",
            "view = quantize(fraction(price), 2)\n    return Fraction(view) == fraction(price)",
            "unit = quantize(fraction(price), 2)\n    unit = fraction(price)\n    return unit / quantity",
        ):
            with self.subTest(code=code):
                self.assertEqual(python_violations("def compute(price: int, quantity: int):\n    " + code), [])
        self.assertEqual(python_violations("def compute(price: Fraction, quantity: int): return price / quantity"), [])
        self.assertEqual(python_violations("def ratio(width, height): return width / height"), [])

    def test_browser_number_origins_survive_line_breaks_and_aliases(self):
        for code, line in (
            ("const v = Number(item.unitPrice);\nconst amount = v * qty;", 2),
            ("const p = Number(\n row.price\n);\nconst q = p;\nreturn q / count;", 5),
            ("const p = Number(text);\nconst amount = p - rebate;", 2),
            ("const p = Number(row['unit_price']);\nreturn p * 3;", 2),
            ("const price = Number(text);\nreturn price * 2;", 2),
            ("let n;\nn = Number(item.line_total);\nn += extra;", 3),
            ("const amount = Number(text)\n  * qty;", 1),
        ):
            with self.subTest(code=code):
                self.assertEqual(browser_violations(code), [line])
        for code in (
            "if (Number(item.amount) < 0) reset();",
            "const page = Number(dataset.page);\nreturn page + 1;",
            "const p = Number(row.unitPrice);\nif (p > 0) show();",
            "let p = Number(row.price);\np = 3n;\nconst amount = p * 4n;",
            "function a() { const v = Number(price); }\nfunction b() { const amount = v * 2n; }",
            "const amount = 1n; // Number(price) * qty",
            "const note = 'Number(price) * qty';",
        ):
            with self.subTest(code=code):
                self.assertEqual(browser_violations(code), [])
