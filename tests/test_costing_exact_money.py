"""Regression examples at the boundary of one cent, including stored and projected costs."""
from decimal import Decimal, ROUND_CEILING, localcontext
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_fraction
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError, calculate_cost
from app.modules.costing.quote_scenarios import Scope, scope_quote
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.costing.values import read_amount
from app.modules.costing.weight_lookup import weight_choices
from app.modules.materials.weights import costing_material
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService
from app.modules.exact_money import fraction, quantize


def carton():
    return dict(name="纸箱", category="外包装", mode="package", unit_price="8", units_per_box="11", strap_rate="0")


def fixed(amount, category="焊接组件"):
    return dict(category=category, name="费用", amount=amount)


def stamp(source, price, **values):
    return dict(category="焊接组件", name="钢板", mode="weight", product_code=source["product_code"],
                weight_source=source, weight=source["gross_weight"], unit_price=price, **values)


class ExactMoneyTest(TestCase):
    def test_integer_remainder_controls_rounding_even_with_low_decimal_precision(self):
        with localcontext() as context:
            context.prec = 2
            for value, half, ceil in (("2.674999999999999999", "2.67", "2.68"), ("2.675", "2.68", "2.68"),
                                      ("-2.675", "-2.68", "-2.67"), ("2.680000000000000001", "2.68", "2.69")):
                self.assertEqual(quantize(fraction(value), 2), Decimal(half))
                self.assertEqual(quantize(fraction(value), 2, rounding=ROUND_CEILING), Decimal(ceil))
            for invalid in ("NaN", "-Infinity", "1e-999999999", False):
                with self.assertRaises(ValueError):
                    fraction(invalid)

    def test_carton_and_scrap_cancel_exactly_for_both_credit_modes_and_reduced_scope(self):
        source = dict(kind="stamping", product_code="A", name="钢板", model="K", spec="", source_id="a",
                      gross_weight="2.5", pieces="1", net_weight="1", scrap_weight="1.5")
        for fixed_amount, expected in (("9.999999999999999999", "12"), ("10", "12"),
                                       ("10.000000000000000001", "12.01")):
            for auto in (False, True):
                with self.subTest(base=fixed_amount, automatic=auto):
                    base = stamp(source, "4") if auto else fixed(fixed_amount)
                    items = [base, carton()]
                    if auto:
                        items.append(dict(name="调差", category="焊接组件", mode="adjustment",
                                          amount=str(Decimal(fixed_amount) - 10)))
                    data = dict(code="K", items=items, scrap_credit_override=None if auto else "2")
                    with localcontext() as context:
                        context.prec = 3
                        full = calculate_cost(data)
                        more = calculate_cost({**data, "items": [*items, fixed("1", "成品运费")]})
                        scope = scope_quote(more, Scope(ecoat=False, inner=False, freight=False), details=True)
                    self.assertEqual(full["scrap_credit"], "2")
                    self.assertEqual(read_amount(full, "net_cost"), Fraction(fixed_amount) + Fraction(8, 11) - 2)
                    self.assertEqual((full["minimum_tax_price"], scope["minimum_tax_price"]), (expected, expected))

    def test_gross_weight_and_scrap_start_from_exact_steel_dimensions(self):
        material = costing_material(dict(sync_id="a", code="A", part="钢板", model="K", spec_text="2×300×1000",
                                         thickness="2", width="300", length="1000", pieces="11", net_weight="0.4"))
        source, = weight_choices([material])
        self.assertEqual(Fraction(source["gross_fraction"]), Fraction(471, 1100))
        row = stamp(source, "11", processing_fee="0.01")
        sheet = calculate_cost(dict(code="K", items=[row]))
        self.assertEqual((sheet["net_cost"], sheet["minimum_tax_price"]), ("4.72", "6.49"))
        many = calculate_cost(dict(code="K", items=[dict(row, quantity="22")]))
        self.assertEqual(many["scrap_credit"], "0.24")
        self.assertEqual(manufacturing_fraction(many), Fraction("103.6"))
        for bad in ("471/0", "1/2", "942/2200", "1" * 4001 + "/2", True):
            with self.assertRaises(CostingValidationError):
                calculate_cost(dict(code="K", items=[dict(row, weight_source=dict(source, gross_fraction=bad))]))

    def test_component_caption_never_promises_unlisted_packaging(self):
        for kind, group in (("ball", "球头组件"), ("bushing", "衬套组件")):
            sheet = calculate_cost(dict(code="K", kind=kind, items=[fixed("10", group), fixed("1", "包装公共工费")]))
            for inner, outer in ((True, False), (False, True), (True, True), (False, False)):
                scope = Scope(inner=inner, outer=outer)
                for details in (True, False):
                    quote = scope_quote(sheet, scope, details=details)
                    self.assertEqual(quote["label"], "整件 · " + ("含" if inner or outer else "不含") + "包装公共工费")
                    self.assertEqual(quote["minimum_tax_price"], "15.13" if inner or outer else "13.75")


class ReferencePrecisionTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "main.sqlite3"
        connect(self.path).close()
        self.costs = CostingService(self.path)
        self.refresh = CostRefreshService(self.costs)

    def test_summary_reopen_and_transfer_keep_nonterminating_net(self):
        record = self.costs.create(dict(code="K", items=[fixed("10"), carton()], scrap_credit_override="2"), actor="qa")
        for item in (record, self.costs.get(record["id"]), self.costs.list(summary_only=True)["records"][0]):
            self.assertEqual((item["net_cost_fraction"], item["minimum_tax_price"]), ("96/11", "12"))
        exported = CostingTransferService(self.path).export_snapshot()
        target = self.path.with_name("other.sqlite3")
        connect(target).close()
        CostingTransferService(target).apply(exported, actor="qa", expected_digest=exported["digest"])
        self.assertEqual(CostingService(target).get(record["id"]), record)

    def test_tube_to_component_to_arm_holds_snapshot_and_refreshes_even_if_decimal_price_unchanged(self):
        tubes = TubeService(lambda: TubeUnitOfWork(self.path))
        tube = tubes.save(dict(code="KA123", tube_type="普通管", spec_text="Φ25×2×12",
                               weight_mode="manual", weight_kg=".2"), actor="采购")
        pricing = TubeCostService(tubes.unit_of_work_factory)

        def set_price(raw):
            pricing.save(tube, dict(pricing.get(tube), material_attribute="委外加工", raw_price=raw,
                                    processing_fee=".04"), actor="采购")

        def from_source(code, kind):
            candidate, = [c for c in self.costs.lookup_prices(code) if c["cost_source"]["kind"] == kind]
            return dict(name=candidate["name"], category="球头组件", mode="unit", quantity="1", product_code=code,
                        cost_source=candidate["cost_source"], unit_price=candidate["unit_price"],
                        part_price_mode="selected", picked_price_fraction=candidate.get("unit_price_fraction"))

        set_price("1.000000000000000001")
        picked = from_source("KA123", "tube")
        self.assertEqual(picked["unit_price"], "0.24")
        ball = self.costs.create(dict(code="BALL", kind="ball", items=[picked, fixed("1", "内包装")]), actor="qa")
        arm = self.costs.create(dict(code="ARM", items=[from_source("BALL", "component")]), actor="qa")
        self.assertEqual(arm["minimum_tax_price"], "0.34")
        self.assertEqual(manufacturing_fraction(ball), Fraction("0.2400000000000000002"))
        self.assertEqual(read_amount(arm, "net_cost"), manufacturing_fraction(ball))
        set_price("1")
        with self.assertRaises(CostingConflict):
            self.costs.create(dict(code="STALE", items=[picked]), actor="qa")
        saved = self.costs.update(arm["id"], {"items": arm["items"]}, actor="qa", expected_version=1)
        self.assertEqual(saved["minimum_tax_price"], "0.34")
        preview = self.refresh.preview()
        self.assertEqual((preview["updated_models"], preview["updated_rows"]), (2, 2))
        set_price("1.000000000000000002")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(preview["token"], actor="qa")
        self.assertEqual(self.costs.get(arm["id"]), saved)
        set_price("1")
        self.refresh.confirm(self.refresh.preview()["token"], actor="qa")
        arm = self.costs.get(arm["id"])
        self.assertEqual((arm["net_cost"], arm["minimum_tax_price"]), ("0.24", "0.33"))
        self.assertNotIn("unit_price_fraction", arm["items"][0])
        self.assertEqual(self.refresh.preview()["updated_rows"], 0)
        self.assertEqual(len(CostingTransferService(self.path).export_snapshot()["records"]), 2)
